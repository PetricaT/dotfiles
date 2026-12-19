#!/usr/bin/env python3
"""
Process knowledge shared by the terminal monitor and the "Running" tab. No Qt in here.

How a program is recognised as ours, in this order:
  * its environment names the prefix (Proton sets WINEPREFIX=<prefix>/pfx and STEAM_COMPAT_DATA_PATH=<prefix>;
    every child inherits that, whoever its parent ends up being - launchers that start the real game and quit
    are the reason this matters);
  * it hangs below one of our sandbox processes (their environment is not readable from outside);
  * it is a Wine process whose environment cannot be read (name ends in .exe).

Numbers come from /proc (psutil), per-process GPU load and VRAM from the DRM fdinfo files the kernel exposes
for AMD and Intel GPUs, or nvidia-smi on NVIDIA. Linux has no per-process power meter, so power is shown for
the machine (GPU sensor, CPU package via RAPL when readable, battery drain on laptops), never faked per process.
"""
import glob
import os
import shutil
import subprocess
import threading
import time

import psutil

# Wine's own helpers. They keep running for a moment after the last program quits and must not count as "the
# game is still running".
BACKGROUND = {"wineserver", "services.exe", "winedevice.exe", "plugplay.exe", "svchost.exe", "rpcss.exe",
              "explorer.exe", "conhost.exe", "tabtip.exe", "steam.exe", "winedbg.exe", "wineboot.exe"}
WINE_BASENAMES = BACKGROUND | {"wine-preloader", "wine64-preloader", "wine", "wine64"}


def _real(p):
    return os.path.realpath(p) if p else ""


def prefix_of_env(env):
    """The prefix (compat data folder or plain Wine prefix) an environment belongs to, or ''."""
    cd = env.get("STEAM_COMPAT_DATA_PATH")
    if cd:
        return _real(cd)
    wp = env.get("WINEPREFIX")
    if wp:
        wp = _real(wp)
        return os.path.dirname(wp) if os.path.basename(wp) == "pfx" else wp
    return ""


def env_matches(env, prefix):
    return bool(prefix) and prefix_of_env(env) == _real(prefix)


def is_background(name):
    return (name or "").lower() in BACKGROUND


def _safe(fn, default=None):
    try:
        return fn()
    except (psutil.Error, OSError, ValueError):
        return default


# -- GPU ---------------------------------------------------------------------------------------------------------
VRAM_KEYS = ("drm-memory-vram", "drm-resident-vram", "drm-total-vram", "drm-total-local0", "drm-resident-local0")


def drm_usage(pid):
    """(sum of GPU engine busy nanoseconds, VRAM bytes) over the process's DRM clients (AMD, Intel)."""
    seen, ns, vram = set(), 0, 0
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return 0, 0
    for fd in fds:
        try:
            if not os.readlink(f"/proc/{pid}/fd/{fd}").startswith("/dev/dri/"):
                continue
            lines = open(f"/proc/{pid}/fdinfo/{fd}").read().splitlines()
        except OSError:
            continue
        info = dict(l.split(":", 1) for l in lines if ":" in l)
        cid = info.get("drm-client-id", "").strip() or f"fd{fd}"
        if cid in seen:
            continue
        seen.add(cid)
        for k, v in info.items():
            if k.startswith("drm-engine-") and not k.startswith("drm-engine-capacity"):
                ns += _num(v)
        best = 0
        for k in VRAM_KEYS:
            if k in info:
                unit = 1048576 if "MiB" in info[k] else 1024 if "KiB" in info[k] else 1
                best = max(best, _num(info[k]) * unit)
        vram += best
    return ns, vram


def _num(s):
    try:
        return int(s.split()[0])
    except (ValueError, IndexError):
        return 0


def nvidia_procs():
    """{pid: (sm %, vram bytes)} from nvidia-smi, or {}."""
    if not shutil.which("nvidia-smi"):
        return {}
    try:
        out = subprocess.run(["nvidia-smi", "pmon", "-c", "1", "-s", "um"], capture_output=True, text=True, timeout=4).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    cols, res = [], {}
    for line in out.splitlines():
        if line.startswith("#"):
            if "pid" in line:
                cols = line.lstrip("# ").split()
            continue
        parts = line.split()
        if not cols or len(parts) < len(cols) - 1:
            continue
        row = dict(zip(cols, parts))
        try:
            pid = int(row["pid"])
        except (KeyError, ValueError):
            continue
        res[pid] = (_f(row.get("sm")), int(_f(row.get("fb")) * 1048576))
    return res


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


# -- machine-wide sensors -----------------------------------------------------------------------------------------
def _read(path):
    try:
        return open(path).read().strip()
    except OSError:
        return None


def machine_stats(state):
    """One line of facts about the whole machine. `state` carries the previous RAPL reading between calls."""
    s = {}
    for card in sorted(glob.glob("/sys/class/drm/card[0-9]*/device")):
        busy = _read(f"{card}/gpu_busy_percent")
        used, total = _read(f"{card}/mem_info_vram_used"), _read(f"{card}/mem_info_vram_total")
        hw = glob.glob(f"{card}/hwmon/hwmon*")
        if busy is None and not hw:
            continue
        if busy is not None:
            s["gpu_busy"] = _f(busy)
        if used and total:
            s["vram_used"], s["vram_total"] = int(used), int(total)
        for h in hw:
            p = _read(f"{h}/power1_average") or _read(f"{h}/power1_input")
            if p:
                s["gpu_w"] = int(p) / 1e6
            t = _read(f"{h}/temp1_input")
            if t:
                s["gpu_c"] = int(t) / 1000
        break
    if shutil.which("nvidia-smi") and "gpu_busy" not in s:
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,power.draw,temperature.gpu,memory.used,memory.total",
                                  "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=3).stdout.splitlines()[0]
            u, w, c, mu, mt = [x.strip() for x in out.split(",")]
            s.update(gpu_busy=_f(u), gpu_w=_f(w), gpu_c=_f(c), vram_used=int(_f(mu) * 1048576), vram_total=int(_f(mt) * 1048576))
        except (OSError, subprocess.SubprocessError, IndexError, ValueError):
            pass
    e = _read("/sys/class/powercap/intel-rapl:0/energy_uj")      # often root-only: then simply absent
    if e is not None:
        now = time.time()
        prev = state.get("rapl")
        state["rapl"] = (int(e), now)
        if prev and now > prev[1] and int(e) >= prev[0]:
            s["cpu_w"] = (int(e) - prev[0]) / 1e6 / (now - prev[1])
    for bat in glob.glob("/sys/class/power_supply/BAT*"):
        if _read(f"{bat}/status") == "Discharging":
            p = _read(f"{bat}/power_now")
            if p:
                s["battery_w"] = int(p) / 1e6
            break
    return s


# -- the process table -------------------------------------------------------------------------------------------
class Collector:
    """Background sampler. snapshot() is cheap and returns the latest {'rows': [...], 'machine': {...}}."""

    def __init__(self, interval=1.5):
        self.interval = interval
        self.active = threading.Event()
        self._lock = threading.Lock()
        self._snap = {"rows": [], "machine": {}, "at": 0}
        self._procs, self._env_cache, self._gpu_prev, self._state = {}, {}, {}, {}
        self._thread = None
        self._stop = False

    def start(self):
        if not self._thread:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def stop(self):
        self._stop = True
        self.active.set()

    def snapshot(self):
        with self._lock:
            return self._snap

    def _loop(self):
        while not self._stop:
            self.active.wait()
            if self._stop:
                return
            try:
                snap = self.collect()
                with self._lock:
                    self._snap = snap
            except Exception:                          # a vanished process must never kill the sampler
                pass
            time.sleep(self.interval)

    def _prefix_for(self, p):
        key = (p.pid, _safe(p.create_time, 0))
        if key not in self._env_cache:
            env = _safe(p.environ, None)
            self._env_cache[key] = prefix_of_env(env) if env is not None else None    # None = unreadable
        return self._env_cache[key]

    def collect(self):
        now = time.time()
        found = {}                                     # pid -> (psutil.Process, prefix label)
        sandbox_roots = []
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            name = (p.info.get("name") or "").lower()
            cmd = p.info.get("cmdline") or []
            if any(c.endswith("proton_sandbox.py") for c in cmd[:3]):
                sandbox_roots.append(p)
                continue
            if any(c.endswith(("proton_monitor.py", "proton-launch.sh", "proton-launch-config.py")) for c in cmd[:3]):
                continue                                   # our own tools carry the prefix environment too
            pre = self._prefix_for(p)
            if pre:
                found[p.pid] = (p, pre)
            elif pre is None and (name.endswith(".exe") or name in WINE_BASENAMES):
                found[p.pid] = (p, "?")
        for r in sandbox_roots:
            for c in _safe(lambda: r.children(recursive=True), []):
                found.setdefault(c.pid, (c, "sandbox"))
        nv = nvidia_procs()
        rows, live = [], set()
        for pid, (p, pre) in found.items():
            live.add(pid)
            if pid not in self._procs:
                self._procs[pid] = p
                _safe(lambda: p.cpu_percent(None))
            p = self._procs[pid]
            try:
                with p.oneshot():
                    name, status = p.name(), p.status()
                    row = {"pid": pid, "ppid": p.ppid(), "name": name, "status": status, "prefix": pre,
                           "cpu": p.cpu_percent(None), "rss": p.memory_info().rss, "threads": p.num_threads(),
                           "age": now - p.create_time(), "nice": _safe(p.nice, 0), "background": is_background(name),
                           "cmd": " ".join(_safe(p.cmdline, []) or [name])}
            except psutil.Error:
                continue
            ns, vram = (0, 0) if row["background"] else drm_usage(pid)
            prev = self._gpu_prev.get(pid)
            self._gpu_prev[pid] = (ns, now)
            gpu = 0.0
            if prev and now > prev[1] and ns >= prev[0]:
                gpu = min(100.0, (ns - prev[0]) / ((now - prev[1]) * 1e9) * 100)
            if pid in nv:
                gpu, vram = nv[pid]
            row["gpu"], row["vram"] = gpu, vram
            rows.append(row)
        for d in (self._procs, self._gpu_prev):
            for pid in [k for k in d if k not in live]:
                del d[pid]
        if len(self._env_cache) > 5000:
            self._env_cache.clear()
        rows.sort(key=lambda r: (r["prefix"], r["pid"]))
        m = machine_stats(self._state)
        m["cpus"] = psutil.cpu_count() or 1
        return {"rows": rows, "machine": m, "at": now}


# -- controls ----------------------------------------------------------------------------------------------------
def _each(pids, fn):
    n = 0
    for pid in pids:
        try:
            fn(psutil.Process(pid))
            n += 1
        except psutil.Error:
            pass
    return n


def suspend(pids):          # SIGSTOP: the process stays in memory, uses no CPU and cannot respond to anything
    return _each(pids, lambda p: p.suspend())


def resume(pids):
    return _each(pids, lambda p: p.resume())


def terminate(pids):        # SIGTERM: Wine runs the program's shutdown path
    return _each(pids, lambda p: p.terminate())


def kill(pids):             # SIGKILL
    return _each(pids, lambda p: p.kill())


def tree(pid):
    try:
        return [pid] + [c.pid for c in psutil.Process(pid).children(recursive=True)]
    except psutil.Error:
        return [pid]


def set_nice(pids, value):
    return _each(pids, lambda p: p.nice(value))


def graceful_close(name, wine, env):
    """Like clicking the window's X: Wine's own taskkill asks the program to close, so it can save. Only for
    names Wine can address (<= 15 chars comm names may be cut, so those fall back to SIGTERM in the caller)."""
    if not wine or not name.lower().endswith(".exe") or len(name) >= 15:
        return False
    try:
        subprocess.Popen([wine, "taskkill", "/im", name], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        return False
    return True
