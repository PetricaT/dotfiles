#!/usr/bin/env python3
"""
Network gate for proton_sandbox.py.

Two halves that talk over a private unix socket:

  Forwarder  runs INSIDE the sandbox's network namespace (same netns as the game,
             but outside its mount/pid namespace). nftables redirects every
             outbound TCP connection to it; it reads the original destination with
             SO_ORIGINAL_DST and asks the broker. It also answers DNS with fake
             addresses (198.18.0.0/15) so a hostname lookup leaks nothing and the
             later connect() can be shown to the user by name.

  Broker     runs on the host. Applies saved rules, otherwise asks the user
             (proton_netprompt.py), and only then opens the real connection
             itself and hands the connected socket to the forwarder (SCM_RIGHTS).
             The sandbox never gets a route to the outside world.

Fails closed everywhere: any error, timeout or missing GUI means "deny".
"""
import fcntl
import ipaddress
import json
import os
import selectors
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

FAKE_NET = ipaddress.ip_network("198.18.0.0/15")
FWD_PORT = 15001
SO_ORIGINAL_DST = 80
MAX_NAMES = 4096
MAX_PROMPTS = 20          # per run; past this, unknown destinations are auto-denied
PROMPT_TIMEOUT = 30
TIMEOUT_DENY_CACHE = 120  # seconds a timed-out prompt stays a "no"

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "proton-launch"
RULES_FILE = CONFIG_DIR / "sandbox-net.json"


# ---------------------------------------------------------------------------
# persistent per-exe rules:  {exe_realpath: {"allow": [...], "deny": [...]}}
# ---------------------------------------------------------------------------

def _locked_rules(write_fn=None, path=None):
    path = Path(path or RULES_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text()) if path.exists() else {}
        except (ValueError, OSError):
            data = {}
        if write_fn:
            write_fn(data)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
            tmp.replace(path)
        return data


def load_rules(path=None):
    return _locked_rules(path=path)


def add_rule(exe, kind, key, path=None):
    def w(data):
        lst = data.setdefault(exe, {}).setdefault(kind, [])
        if key not in lst:
            lst.append(key)
    _locked_rules(w, path)


def remove_rule(exe, kind, key, path=None):
    def w(data):
        lst = data.get(exe, {}).get(kind, [])
        if key in lst:
            lst.remove(key)
        if exe in data and not data[exe].get("allow") and not data[exe].get("deny"):
            del data[exe]
    _locked_rules(w, path)


# ---------------------------------------------------------------------------
# DNS (minimal, A only; everything else gets an empty NOERROR)
# ---------------------------------------------------------------------------

def parse_question(pkt):
    """-> (qname|None, qtype, question_bytes) or None if malformed."""
    if len(pkt) < 17:
        return None
    qd, = struct.unpack("!H", pkt[4:6])
    if qd != 1 or (pkt[2] & 0x80):          # exactly one question, and it's a query
        return None
    labels, i = [], 12
    while True:
        if i >= len(pkt):
            return None
        n = pkt[i]
        if n == 0:
            i += 1
            break
        if n & 0xC0 or i + 1 + n > len(pkt):   # no compression in a question
            return None
        labels.append(pkt[i + 1:i + 1 + n])
        i += 1 + n
    if i + 4 > len(pkt):
        return None
    qtype, = struct.unpack("!H", pkt[i:i + 2])
    try:
        name = ".".join(l.decode("ascii") for l in labels).lower()
    except UnicodeDecodeError:
        name = None
    if name is not None:
        ok = set("abcdefghijklmnopqrstuvwxyz0123456789-_.")
        if not name or len(name) > 253 or not set(name) <= ok:
            name = None
    return name, qtype, pkt[12:i + 4]


def build_reply(pkt, question, rcode=0, answer_ip=None):
    flags = 0x8180 | rcode                    # QR, RD, RA
    hdr = pkt[:2] + struct.pack("!HHHHH", flags, 1, 1 if answer_ip else 0, 0, 0)
    out = hdr + question
    if answer_ip:
        out += b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 300, 4) + socket.inet_aton(answer_ip)
    return out


# ---------------------------------------------------------------------------
# relay
# ---------------------------------------------------------------------------

def relay(a, b):
    sel = selectors.DefaultSelector()
    a.setblocking(False)
    b.setblocking(False)
    sel.register(a, selectors.EVENT_READ, b)
    sel.register(b, selectors.EVENT_READ, a)
    open_ = 2
    try:
        while open_:
            for key, _ in sel.select(timeout=60):
                src, dst = key.fileobj, key.data
                try:
                    data = src.recv(65536)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    data = b""
                if data:
                    try:
                        dst.setblocking(True)
                        dst.sendall(data)
                        dst.setblocking(False)
                    except OSError:
                        open_ = 0
                        break
                else:
                    sel.unregister(src)
                    open_ -= 1
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
    finally:
        sel.close()
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Forwarder (inside the netns)
# ---------------------------------------------------------------------------

class Forwarder:
    def __init__(self, broker_path, mode, log):
        self.broker_path, self.mode, self.log = broker_path, mode, log
        self.by_ip, self.by_name = {}, {}
        self.lock = threading.Lock()

    def start(self):
        tcp = socket.socket()
        tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tcp.bind(("127.0.0.1", FWD_PORT))
        tcp.listen(128)
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("127.0.0.1", 53))
        threading.Thread(target=self._tcp_loop, args=(tcp,), daemon=True).start()
        threading.Thread(target=self._dns_loop, args=(udp,), daemon=True).start()

    # -- dns --
    def _fake_ip(self, name):
        with self.lock:
            ip = self.by_name.get(name)
            if ip:
                return ip
            if len(self.by_name) >= MAX_NAMES:
                return None
            ip = str(FAKE_NET[len(self.by_name) + 1])
            self.by_name[name], self.by_ip[ip] = ip, name
            return ip

    def _dns_loop(self, sock):
        while True:
            try:
                pkt, addr = sock.recvfrom(1500)
                q = parse_question(pkt)
                if q is None:
                    continue
                name, qtype, question = q
                if self.mode != "gated" or name is None:
                    reply = build_reply(pkt, question, rcode=3)
                elif qtype == 1:
                    ip = self._fake_ip(name)
                    reply = build_reply(pkt, question, rcode=0, answer_ip=ip) if ip \
                        else build_reply(pkt, question, rcode=2)
                else:
                    reply = build_reply(pkt, question)      # NODATA (AAAA etc.)
                sock.sendto(reply, addr)
            except OSError:
                continue

    # -- tcp --
    def _tcp_loop(self, srv):
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c):
        try:
            o = c.getsockopt(socket.SOL_IP, SO_ORIGINAL_DST, 16)
            port, = struct.unpack("!2xH", o[:4])
            ip = socket.inet_ntoa(o[4:8])
        except OSError:                      # not redirected (someone hit us directly)
            c.close()
            return
        name = self.by_ip.get(ip) if ipaddress.ip_address(ip) in FAKE_NET else None
        if name is None and ipaddress.ip_address(ip) in FAKE_NET:
            c.close()                         # fake address nobody resolved
            return
        remote = self._ask(ip, port, name)
        if remote is None:
            try:   # RST rather than a clean FIN so the game sees a refusal
                c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            except OSError:
                pass
            c.close()
            return
        relay(c, remote)

    def _ask(self, ip, port, name):
        try:
            b = socket.socket(socket.AF_UNIX)
            b.settimeout(PROMPT_TIMEOUT + 40)
            b.connect(self.broker_path)
            b.sendall(json.dumps({"ip": ip, "port": port, "name": name}).encode() + b"\n")
            msg, fds, _, _ = socket.recv_fds(b, 4096, 1)
            b.close()
            if json.loads(msg.decode()).get("ok") and fds:
                return socket.socket(fileno=fds[0])
            for fd in fds:
                os.close(fd)
        except (OSError, ValueError):
            pass
        return None


# ---------------------------------------------------------------------------
# Broker (host)
# ---------------------------------------------------------------------------

def is_public(ip):
    a = ipaddress.ip_address(ip)
    return a.is_global and not a.is_multicast


class Broker:
    def __init__(self, exe, sock_path, log, prompt_cmd, rules_path=None,
                 resolver=socket.getaddrinfo, public_check=is_public, connect_timeout=10):
        self.exe, self.sock_path, self.log = exe, sock_path, log
        self.prompt_cmd, self.rules_path = prompt_cmd, rules_path
        self.resolver, self.public_check, self.connect_timeout = resolver, public_check, connect_timeout
        self.session = {}                 # key -> (allowed, expires|None)
        self.pending = {}                 # key -> threading.Event
        self.lock = threading.Lock()
        self.prompt_lock = threading.RLock()
        self.prompts = 0
        self.scopes = {}                  # key -> 'host' | 'domain', the scope chosen in the last prompt

    def start(self):
        if os.path.exists(self.sock_path):
            os.unlink(self.sock_path)
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(self.sock_path)
        os.chmod(self.sock_path, 0o600)
        srv.listen(64)
        threading.Thread(target=self._loop, args=(srv,), daemon=True).start()

    def _loop(self, srv):
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c):
        try:
            req = json.loads(c.makefile("rb").readline().decode())
            ip, port, name = str(req["ip"]), int(req["port"]), req.get("name")
            ipaddress.ip_address(ip)
            if name is not None:
                name = str(name)[:253]
            sock = self.connect(ip, port, name)
            if sock is None:
                c.sendall(b'{"ok": false}\n')
            else:
                socket.send_fds(c, [b'{"ok": true}\n'], [sock.fileno()])
                sock.close()
        except Exception as e:             # fail closed
            self.log(f"net: error handling request: {e}")
            try:
                c.sendall(b'{"ok": false}\n')
            except OSError:
                pass
        finally:
            c.close()

    # -- decision --
    @staticmethod
    def candidates(key):
        """Rule keys that cover `key`: itself and wildcard domains ('*.example.com' covers example.com and below)."""
        out = [key, "*." + key]
        labels = key.split(".")
        if not key.replace(".", "").isdigit() and ":" not in key:
            out += ["*." + ".".join(labels[i:]) for i in range(1, len(labels) - 1)]
        return out

    @staticmethod
    def domain_key(name):
        parts = name.lower().strip(".").split(".")
        keep = 3 if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("co", "com", "org", "net", "gov", "edu", "ac", "or", "ne", "go") else 2
        return "*." + ".".join(parts[-keep:])

    def connect(self, ip, port, name):
        key = (name or ip).lower()
        shown = f"{name} ({ip}:{port})" if name else f"{ip}:{port}"
        if not self.decide(key, ip, port, name):
            self.log(f"net: DENY  {shown}")
            return None
        try:
            if name:
                infos = self.resolver(name, port, socket.AF_INET, socket.SOCK_STREAM)
                targets = [i[4][0] for i in infos]
                bad = [t for t in targets if not self.public_check(t)]
                if bad or not targets:
                    # DNS rebinding guard: an approved *name* must not reach loopback/LAN
                    self.log(f"net: BLOCK {shown} resolves to non-public {bad or targets}")
                    return None
                dest = targets[0]
            else:
                dest = ip
            s = socket.create_connection((dest, port), timeout=self.connect_timeout)
            s.settimeout(None)
            self.log(f"net: ALLOW {shown}" + (f" -> {dest}" if name else ""))
            return s
        except OSError as e:
            self.log(f"net: FAIL  {shown}: {e}")
            return None

    def decide(self, key, ip, port, name):
        rules = load_rules(self.rules_path).get(self.exe, {})
        cands = self.candidates(key)
        if any(c in rules.get("deny", []) for c in cands):
            return False
        if any(c in rules.get("allow", []) for c in cands):
            return True
        while True:
            with self.lock:
                for c in cands:
                    hit = self.session.get(c)
                    if hit and (hit[1] is None or hit[1] > time.time()):
                        return hit[0]
                ev = self.pending.get(key)
                if ev is None:
                    self.pending[key] = ev = threading.Event()
                    mine = True
                else:
                    mine = False
            if not mine:
                ev.wait(PROMPT_TIMEOUT + 35)
                continue
            try:
                # Prompts are shown one at a time. A host that queued behind another prompt may already be
                # covered by its answer (e.g. "any server in example.com"), so look again before asking.
                with self.prompt_lock:
                    ans = self._known(cands)
                    if ans is None:
                        verdict = self._prompt(key, ip, port, name)
                        ans = self._record(key, name, verdict)
            finally:
                with self.lock:
                    self.pending.pop(key).set()
            return ans[0]

    def _known(self, cands):
        """(allowed, None) when saved rules or an earlier answer this run already cover the host, else None."""
        rules = load_rules(self.rules_path).get(self.exe, {})
        if any(c in rules.get("deny", []) for c in cands):
            return (False, None)
        if any(c in rules.get("allow", []) for c in cands):
            return (True, None)
        with self.lock:
            for c in cands:
                hit = self.session.get(c)
                if hit and (hit[1] is None or hit[1] > time.time()):
                    return hit
        return None

    def _record(self, key, name, verdict):
        with self.lock:
            scope = self.scopes.pop(key, "host")
            rkey = self.domain_key(name) if (scope == "domain" and name) else key     # what the answer covers
            if verdict == "allow_always":
                add_rule(self.exe, "allow", rkey, self.rules_path)
                self.session[rkey] = ans = (True, None)
            elif verdict == "deny_always":
                add_rule(self.exe, "deny", rkey, self.rules_path)
                self.session[rkey] = ans = (False, None)
            elif verdict == "allow_once":
                self.session[rkey] = ans = (True, None)
            elif verdict == "deny":
                self.session[rkey] = ans = (False, None)
            else:                      # timeout / error
                self.session[key] = ans = (False, time.time() + TIMEOUT_DENY_CACHE)
            return ans

    def _icon(self):
        """The program's cached icon (made when a menu shortcut was created), if there is one."""
        import hashlib
        p = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "proton-launcher/icons" / \
            (hashlib.md5(os.path.realpath(self.exe).encode()).hexdigest()[:10] + ".png")
        return str(p) if p.is_file() else None

    def _prompt(self, key, ip, port, name):
        with self.prompt_lock:
            if self.prompts >= MAX_PROMPTS:
                self.log("net: too many prompts this run, auto-deny")
                return "deny"
            self.prompts += 1
            cmd = list(self.prompt_cmd) + [
                "--exe", os.path.basename(self.exe), "--ip", ip, "--port", str(port),
                "--timeout", str(PROMPT_TIMEOUT)]
            if name:
                cmd += ["--host", name]
            icon = self._icon()
            if icon:
                cmd += ["--icon", icon]
            cmd += ["--path", self.exe]
            if not self.public_check(ip) and not name:
                cmd.append("--local")
            self.log(f"net: asking user about {name or ip}:{port}")
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=PROMPT_TIMEOUT + 15)
                reply = json.loads(r.stdout.strip().splitlines()[-1])
                v = reply["verdict"]
                self.scopes[key] = "domain" if reply.get("scope") == "domain" else "host"
                return v if v in ("allow_once", "allow_always", "deny", "deny_always") else "timeout"
            except Exception as e:
                self.log(f"net: prompt failed ({e}); denying")
                return "timeout"
