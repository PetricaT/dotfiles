#!/usr/bin/env python3
"""
Curses-based live resource monitor for a Proton game process.

Launched by proton-launch.sh. Fixed, non-scrolling screen (except the
log pane, which is mouse-wheel scrollable) laid out as:

    +--------------------+-------------------+
    |    PREFIX INFO             | WINE DLL OVERRIDES  |
    +--------------------+-------------------+
    |    UTILIZATION             |    PROCESS TREE    |
    +--------------------+-------------------+
    |         PROTON CONSOLE LOG                         |
    +----------------------------------------+

Requires: psutil (pacman -S python-psutil / pip install psutil)
Optional: nvidia-smi on PATH for GPU stats (skipped gracefully if absent)
"""
import curses
import fcntl
import os
import pty
import re
import struct
import subprocess
import sys
import termios
import threading
import time
import collections
import json
import textwrap
import shutil
from pathlib import Path

import proton_procs

try:
    import psutil
except ImportError:
    print("This script requires psutil. Install it with:")
    print("  sudo pacman -S python-psutil")
    print("or: pip install --break-system-packages psutil")
    sys.exit(1)


# ---------------------------------------------------------------------------
# formatting helpers
# ---------------------------------------------------------------------------

def human_size(n_bytes):
    b = float(n_bytes)
    if b < 1024:
        return f"{int(b)} B"
    elif b < 1024 ** 2:
        return f"{b / 1024:.1f} KB"
    elif b < 1024 ** 3:
        return f"{b / 1024 ** 2:.1f} MB"
    else:
        return f"{b / 1024 ** 3:.2f} GB"


def bar(pct, width):
    pct_clamped = max(0.0, min(100.0, pct))
    filled = int(round(width * pct_clamped / 100))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def parse_dll_overrides(spec):
    """Parse a WINEDLLOVERRIDES-format string ("name[,name2]=flags;...")
    into a flat list of (dll_name, flags) pairs, one row per dll."""
    entries = []
    if not spec:
        return entries
    for part in spec.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        names, flags = part.split("=", 1)
        flags = flags.strip()
        for name in names.split(","):
            name = name.strip()
            if name:
                entries.append((name, flags))
    return entries


# ---------------------------------------------------------------------------
# GPU stats - PER PROCESS, not system-wide.
#
# nvidia-smi's normal --query-gpu is whole-card only. Two other subcommands
# give per-PID numbers and both work fine on Pascal (GTX 1080 Ti), unlike
# NVML's nvmlDeviceGetProcessUtilization which really wants Volta+:
#   - `nvidia-smi pmon`            -> per-PID sm%/mem% utilization
#   - `nvidia-smi --query-compute-apps` -> per-PID VRAM (used_memory)
# We sum both across whatever PIDs belong to *this* game.
# ---------------------------------------------------------------------------

def get_gpu_util_for_pids(pids):
    if not shutil.which("nvidia-smi") or not pids:
        return None
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "pmon", "-c", "1"],
            text=True, timeout=2, stderr=subprocess.DEVNULL,
        )
    except Exception:
        return None

    sm_total = 0.0
    mem_total = 0.0
    matched = False
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            continue
        if pid not in pids:
            continue

        def to_f(x):
            try:
                return float(x)
            except ValueError:
                return 0.0

        matched = True
        sm_total += to_f(parts[3])
        mem_total += to_f(parts[4])

    return (sm_total, mem_total) if matched else None


def get_gpu_vram_for_pids(pids):
    if not shutil.which("nvidia-smi") or not pids:
        return None
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory",
             "--format=csv,noheader,nounits"],
            text=True, timeout=1, stderr=subprocess.DEVNULL,
        )
    except Exception:
        return None

    total_mb = 0.0
    matched = False
    for line in out.strip().splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0])
            mb = float(parts[1])
        except ValueError:
            continue
        if pid in pids:
            matched = True
            total_mb += mb
    return total_mb if matched else None


def get_gpu_mem_total():
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            text=True, timeout=1, stderr=subprocess.DEVNULL,
        ).strip().splitlines()[0]
        return float(out.strip())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Process discovery / sampling
#
# Two problems with a naive "walk children of the launched PID" approach:
#   1. psutil.Process.children() returns brand-new Process objects every
#      call, and cpu_percent() needs the *same* object across two points in
#      time to report anything but 0.0. So we cache Process objects by PID
#      and reuse them across frames instead of recreating them.
#   2. Wine/Proton commonly double-fork, and forked processes can get
#      re-parented away from our launched PID (frequently to PID 1),
#      silently vanishing from a pure tree walk even though they're very
#      much still part of the game. We catch those by periodically scanning
#      *all* processes system-wide and matching on WINEPREFIX in their
#      environment, which every Wine child inherits regardless of who ends
#      up as its parent.
# ---------------------------------------------------------------------------

class ProcGroupSampler:
    def __init__(self, root_pid, wineprefix, target):
        self.root_pid = root_pid
        self.wineprefix = wineprefix
        self.procs = {}          # pid -> persistent psutil.Process
        self.strong = set()      # pids that provably belong to this launch
        self._last_discovery = 0.0

        # Wine sets a process's name/comm to the actual Windows exe (Linux
        # comm is capped at 15 chars). We match on the STEM (no extension)
        # rather than the full exe name, because many engines - Unreal in
        # particular - ship a thin launcher stub (Game.exe) that execs into
        # a differently-named heavy binary (Game-Win64-Shipping.exe). A
        # literal "game.exe" substring match misses that entirely; "game"
        # catches both. Steam also launches games under its own "reaper"
        # process for cleanup tracking, so the real wine process is often
        # NOT a descendant of the PID we launched at all - a pure
        # parent/child tree walk misses it, hence the system-wide sweep.
        stem = os.path.splitext(os.path.basename(target))[0].lower()
        self._needle = stem
        self.cpu_count = psutil.cpu_count(logical=True) or 1
        # We and everything above us (the launcher script, the terminal) carry the same environment: never count them.
        me = psutil.Process(os.getpid())
        self._skip = {me.pid} | {a.pid for a in me.parents()}

    def _discover(self):
        # strong: provably part of this launch (below it, or carrying this prefix in their environment).
        # weak: only look related (same name or command line). Weak ones are shown, but never keep a session "alive".
        found, strong = set(), set()

        try:
            root = psutil.Process(self.root_pid)
            strong.add(self.root_pid)
            strong.update(c.pid for c in root.children(recursive=True))
        except psutil.NoSuchProcess:
            pass

        try:                                    # we are the subreaper: orphans of the launch hang below us
            strong.update(c.pid for c in psutil.Process(os.getpid()).children(recursive=True))
        except psutil.NoSuchProcess:
            pass

        for p in psutil.process_iter(["pid", "name"]):
            pid = p.info["pid"]
            if pid in strong or pid in self._skip:
                continue
            if pid not in self.strong:
                try:
                    if proton_procs.env_matches(p.environ(), self.wineprefix):     # Proton sets WINEPREFIX=<prefix>/pfx
                        strong.add(pid)
                        continue
                except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess):
                    pass
            else:
                strong.add(pid)
                continue
            if pid in self.procs or not self._needle:
                continue
            name = (p.info.get("name") or "").lower()
            weak = self._needle in name
            if not weak:
                try:
                    weak = self._needle in " ".join(p.cmdline()).lower()
                except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess):
                    pass
            if weak:
                found.add(pid)
        found |= strong
        self.strong |= strong

        # Register newly-found pids with persistent Process objects and
        # prime their cpu_percent baseline exactly once.
        for pid in found:
            if pid not in self.procs:
                try:
                    proc = psutil.Process(pid)
                    proc.cpu_percent(None)
                    self.procs[pid] = proc
                except psutil.NoSuchProcess:
                    pass

        # Drop anything that's gone.
        for pid in list(self.procs.keys()):
            try:
                if not self.procs[pid].is_running():
                    del self.procs[pid]
            except psutil.NoSuchProcess:
                del self.procs[pid]
        self.strong &= set(self.procs)           # forget pids that are gone, so a reused pid is never trusted

    def sample(self):
        now = time.time()
        if now - self._last_discovery > 2.0 or not self.procs:
            self._discover()
            self._last_discovery = now

        cpu_total = 0.0
        rss_total = 0
        rows = []  # (pid, ppid, name, cpu_pct, rss_bytes)
        for pid in list(self.procs.keys()):
            proc = self.procs[pid]
            try:
                cpu = proc.cpu_percent(None)
                rss = proc.memory_info().rss
                name = proc.name()
                ppid = proc.ppid()
            except psutil.NoSuchProcess:
                del self.procs[pid]
                continue
            cpu_total += cpu
            rss_total += rss
            rows.append((pid, ppid, name, cpu, rss))

        # cpu_total here is a top-style sum (can exceed 100% for a
        # multi-threaded process saturating several cores); normalize it
        # to overall machine usage out of 100% for the headline number.
        # Individual process rows keep the raw per-core figure.
        overall_cpu = cpu_total / self.cpu_count
        return overall_cpu, rss_total, rows

    def pid_set(self):
        return set(self.procs.keys())

    def still_running(self, root_pid):
        """Names of programs still alive besides the launched process and Wine's own helpers. A launcher that
        starts the real game and quits must not look like the end of the session."""
        names = []
        for pid, p in list(self.procs.items()):
            if pid == root_pid or pid not in self.strong:
                continue
            try:
                if p.status() == psutil.STATUS_ZOMBIE:
                    try:
                        os.waitpid(pid, os.WNOHANG)        # we are the subreaper: collect orphans that exited
                    except ChildProcessError:
                        pass
                    continue
                if not proton_procs.is_background(p.name()):
                    names.append(p.name())
            except psutil.NoSuchProcess:
                pass
        return names


def become_subreaper():
    """Orphaned grandchildren re-parent to us instead of init, so no descendant of the launch can slip away."""
    try:
        import ctypes
        ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)            # PR_SET_CHILD_SUBREAPER
    except Exception:
        pass


def kill_all(sampler, proc):
    """Terminate every pid we know about, plus a fresh recursive child walk
    of the root pid in case something spawned since the last discovery."""
    pids = set(sampler.pid_set())
    try:
        root = psutil.Process(sampler.root_pid)
        pids.add(sampler.root_pid)
        for c in root.children(recursive=True):
            pids.add(c.pid)
    except psutil.NoSuchProcess:
        pass

    for pid in pids:
        try:
            psutil.Process(pid).terminate()
        except psutil.NoSuchProcess:
            pass
    try:
        proc.terminate()
    except Exception:
        pass
    return pids


def force_kill(pids):
    for pid in pids:
        try:
            psutil.Process(pid).kill()
        except psutil.NoSuchProcess:
            pass


def build_tree_lines(rows, root_pid):
    """Turn a flat (pid, ppid, name, cpu, rss) list into an ordered list of
    (prefix, pid, name, cpu, rss) using box-drawing connectors, walking down
    from root_pid. Anything whose parent isn't in our set (re-parented,
    e.g. to init) is shown as its own top-level branch so nothing is lost."""
    info = {pid: (ppid, name, cpu, rss) for pid, ppid, name, cpu, rss in rows}
    all_pids = set(info.keys())

    children_map = collections.defaultdict(list)
    roots = []
    for pid, (ppid, *_rest) in info.items():
        if ppid in all_pids and ppid != pid:
            children_map[ppid].append(pid)
        else:
            roots.append(pid)

    roots = sorted(set(roots), key=lambda p: (p != root_pid, p))
    for k in children_map:
        children_map[k].sort()

    lines = []

    def walk(pid, prefix, is_last, depth):
        ppid, name, cpu, rss = info[pid]
        if depth == 0:
            connector = ""
        else:
            connector = "\u2514\u2500 " if is_last else "\u251c\u2500 "
        lines.append((prefix + connector, pid, name, cpu, rss))
        kids = children_map.get(pid, [])
        if depth == 0:
            new_prefix = prefix
        else:
            new_prefix = prefix + ("   " if is_last else "\u2502  ")
        for i, kid in enumerate(kids):
            walk(kid, new_prefix, i == len(kids) - 1, depth + 1)

    for r in roots:
        walk(r, "", True, 0)

    return lines


def read_output(master_fd, log_lines, lock, logfile=None):
    """Reads raw bytes from the pty master (not a line-buffered pipe) so we
    keep ANSI escape codes intact, then splits into lines ourselves."""
    buf = b""
    while True:
        try:
            chunk = os.read(master_fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            with lock:
                log_lines.append(line.decode(errors="replace"))
            if logfile:
                try:
                    logfile.write(line + b"\n")
                    logfile.flush()
                except OSError:
                    logfile = None
    if buf:
        with lock:
            log_lines.append(buf.decode(errors="replace"))


ANSI_RE = re.compile(r"\x1b\[([0-9;]*)m")
ANSI_PAIR_BASE = 10  # curses pairs 10-17 reserved for the 8 basic ANSI colors
_ANSI_COLORS = [
    curses.COLOR_BLACK, curses.COLOR_RED, curses.COLOR_GREEN, curses.COLOR_YELLOW,
    curses.COLOR_BLUE, curses.COLOR_MAGENTA, curses.COLOR_CYAN, curses.COLOR_WHITE,
]


def init_ansi_pairs():
    for i, col in enumerate(_ANSI_COLORS):
        curses.init_pair(ANSI_PAIR_BASE + i, col, -1)


def parse_ansi_line(line, has_color):
    """Split a raw line into (text, curses_attr) segments, translating SGR
    color/bold codes and stripping the escape sequences themselves so they
    don't render as garbage characters."""
    segments = []
    pos = 0
    attr = 0
    for m in ANSI_RE.finditer(line):
        if m.start() > pos:
            segments.append((line[pos:m.start()], attr))
        codes = m.group(1)
        if codes == "":
            attr = 0
        else:
            for code_str in codes.split(";"):
                if code_str == "":
                    continue
                code = int(code_str)
                if code == 0:
                    attr = 0
                elif code == 1:
                    attr |= curses.A_BOLD
                elif code == 22:
                    attr &= ~curses.A_BOLD
                elif code == 39:
                    attr &= curses.A_BOLD
                elif has_color and 30 <= code <= 37:
                    attr = (attr & curses.A_BOLD) | curses.color_pair(ANSI_PAIR_BASE + (code - 30))
                elif has_color and 90 <= code <= 97:
                    attr = curses.A_BOLD | curses.color_pair(ANSI_PAIR_BASE + (code - 90))
        pos = m.end()
    if pos < len(line):
        segments.append((line[pos:], attr))
    return segments


def draw_ansi_line(win, row, x, max_width, line, has_color):
    for text, attr in parse_ansi_line(line, has_color):
        if max_width <= 0:
            break
        chunk = text[:max_width]
        safe_addnstr(win, row, x, chunk, len(chunk), attr)
        x += len(chunk)
        max_width -= len(chunk)


def safe_addnstr(win, y, x, text, n, attr=0):
    try:
        win.addnstr(y, x, text, max(0, n), attr)
    except curses.error:
        pass


def bordered_win(h, w, y, x, title=None, title_attr=0):
    win = curses.newwin(h, w, y, x)
    win.box()
    if title and w > len(title) + 4:
        safe_addnstr(win, 0, 2, f" {title} ", w - 4, title_attr)
    return win


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(stdscr, proton, target, prefix, size_str, dll_overrides_str=""):
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.timeout(300)
    curses.mousemask(-1)
    curses.mouseinterval(0)

    WHEEL_UP = getattr(curses, "BUTTON4_PRESSED", 0x00080000)
    WHEEL_DOWN = getattr(curses, "BUTTON5_PRESSED", 0x00200000)

    has_color = curses.has_colors()
    if has_color:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)      # PID
        curses.init_pair(2, curses.COLOR_WHITE, -1)     # NAME
        curses.init_pair(3, curses.COLOR_GREEN, -1)     # low usage
        curses.init_pair(4, curses.COLOR_YELLOW, -1)    # medium usage
        curses.init_pair(5, curses.COLOR_RED, -1)       # high usage
        curses.init_pair(6, curses.COLOR_MAGENTA, -1)   # RSS
        curses.init_pair(7, curses.COLOR_BLUE, -1)      # box titles
        init_ansi_pairs()
        PID_ATTR = curses.color_pair(1)
        NAME_ATTR = curses.color_pair(2) | curses.A_BOLD
        RSS_ATTR = curses.color_pair(6)
        TITLE_ATTR = curses.color_pair(7) | curses.A_BOLD
    else:
        PID_ATTR = NAME_ATTR = RSS_ATTR = TITLE_ATTR = 0

    def cpu_attr(pct):
        if not has_color:
            return 0
        if pct < 15:
            return curses.color_pair(3)
        elif pct < 50:
            return curses.color_pair(4)
        return curses.color_pair(5) | curses.A_BOLD

    master_fd, slave_fd = pty.openpty()
    try:
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 220, 0, 0))
    except OSError:
        pass

    try:
        launch = json.loads(os.environ.get("PROTON_LAUNCH") or "{}")
    except ValueError:
        launch = {}
    if os.environ.get("PROTON_SANDBOX"):
        cmd = [proton, "run", target]            # the sandbox reads PROTON_LAUNCH itself
    else:
        cmd = [str(x) for x in launch.get("wrap", [])] + [proton] + \
            [str(x) for x in launch.get("args", ["run", target])]
        cmd += exe_args()
    become_subreaper()
    proc = subprocess.Popen(
        cmd,
        cwd=run_dir(target),
        stdout=slave_fd,
        stderr=slave_fd,
        stdin=subprocess.DEVNULL,
        close_fds=True,
    )
    os.close(slave_fd)

    log_lines = collections.deque(maxlen=5000)
    lock = threading.Lock()
    run_log = None
    try:
        state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "proton-launch"
        state.mkdir(parents=True, exist_ok=True)
        run_log = open(state / "last-run.log", "wb")
    except OSError:
        pass
    for note in filter(None, os.environ.get("PROTON_PROFILE_NOTES", "").split("\n")):
        log_lines.append(f"[profile] {note}")
    threading.Thread(target=read_output, args=(master_fd, log_lines, lock, run_log), daemon=True).start()

    started_at = time.time()
    try:
        import proton_assist
        proton_assist.write_last_run(exe=target, prefix=prefix, runner=os.environ.get("PROTON_REAL", proton),
                                     sandbox=bool(os.environ.get("PROTON_SANDBOX")), started=started_at, exit=None, seconds=None)
    except Exception:
        pass
    sampler = ProcGroupSampler(proc.pid, prefix, target)
    total_ram = psutil.virtual_memory().total
    gpu_mem_total = None

    exit_code = None
    root_exit, leftovers = None, []
    last_gpu = None          # (sm%, mem%)
    last_gpu_vram = None     # MB
    last_stats_check = 0.0
    cpu_total, rss_total, rows = 0.0, 0, []
    pids = set()
    scroll_offset = 0
    kill_requested_at = None
    kill_pids = set()
    force_killed = False
    closing_start = None
    hints = []

    header_lines = [
        f"Proton : {os.environ.get('PROTON_REAL', proton)}",
        f"Target : {target}",
        f"Prefix : {prefix}",
        f"Size   : {size_str}",
    ]
    if os.environ.get("PROTON_PROFILE_SUMMARY"):
        header_lines.append(f"Profile: {os.environ['PROTON_PROFILE_SUMMARY']}")
    if os.environ.get("PROTON_SANDBOX"):
        header_lines.append("Sandbox: ON - private display, network gated (events in log below)")
    dll_entries = parse_dll_overrides(dll_overrides_str)
    dll_name_w = max([len(n) for n, _ in dll_entries], default=0)
    dll_lines = [
        f"{name.ljust(dll_name_w)} - {(flags.replace(',', ', ') if flags else '(disabled)')}"
        for name, flags in dll_entries
    ] or ["(none set)"]
    DLL_TITLE = "WINE DLL OVERRIDES"
    dll_content_w = max(len(DLL_TITLE), max(len(l) for l in dll_lines))
    dll_w_wanted = dll_content_w + 4

    while True:
        H, W = stdscr.getmaxyx()
        if H < 16 or W < 55:
            stdscr.erase()
            safe_addnstr(stdscr, 0, 0, "Terminal too small - resize and restart.", W - 1)
            stdscr.refresh()
            time.sleep(0.3)
            stdscr.getch()
            continue

        header_h = max(len(header_lines), len(dll_entries), 1) + 2
        remaining = H - header_h
        mid_h = max(11, remaining // 3)
        log_h = remaining - mid_h
        if log_h < 5:
            log_h = 5
            mid_h = remaining - log_h

        left_w = max(30, W // 3)
        right_w = W - left_w

        now = time.time()
        if now - last_stats_check >= 1.0:
            cpu_total, rss_total, rows = sampler.sample()
            pids = sampler.pid_set()
            last_gpu = get_gpu_util_for_pids(pids)
            last_gpu_vram = get_gpu_vram_for_pids(pids)
            if gpu_mem_total is None:
                gpu_mem_total = get_gpu_mem_total()
            last_stats_check = now

        if exit_code is None:
            ret = proc.poll()
            if ret is not None:
                root_exit = ret
                leftovers = sampler.still_running(proc.pid)
                if leftovers:
                    ret = None                                   # the launcher left, the program did not
            if ret is not None:
                exit_code = ret
                try:
                    import proton_assist
                    proton_assist.write_last_run(update=True, exit=ret, seconds=time.time() - started_at)
                except Exception:
                    pass

        key = stdscr.getch()
        if key == curses.KEY_MOUSE:
            try:
                _, mx, my, mz, bstate = curses.getmouse()
                if bstate & WHEEL_UP:
                    scroll_offset += 3
                elif bstate & WHEEL_DOWN:
                    scroll_offset = max(0, scroll_offset - 3)
            except curses.error:
                pass
        elif key == curses.KEY_PPAGE:
            scroll_offset += 5
        elif key == curses.KEY_NPAGE:
            scroll_offset = max(0, scroll_offset - 5)
        elif exit_code is not None and key in (curses.KEY_ENTER, 10, 13):
            break
        elif exit_code is None and key in (ord("q"), ord("Q")) and kill_requested_at is None:
            kill_pids = kill_all(sampler, proc)
            kill_requested_at = time.time()

        if (kill_requested_at is not None and not force_killed
                and exit_code is None and time.time() - kill_requested_at > 3.0):
            force_kill(kill_pids)
            force_killed = True

        stdscr.erase()
        stdscr.noutrefresh()

        # ---- header row: prefix info (left, wide) + dll overrides (right, slim) ----
        dll_w = max(12, min(dll_w_wanted, W - 20))
        prefix_w = W - dll_w

        hdr = bordered_win(header_h, prefix_w, 0, 0, "PREFIX INFO", TITLE_ATTR)
        for i, line in enumerate(header_lines):
            safe_addnstr(hdr, i + 1, 2, line, prefix_w - 4)
        hdr.noutrefresh()

        dllwin = bordered_win(header_h, dll_w, 0, prefix_w, DLL_TITLE, TITLE_ATTR)
        max_dll_rows = header_h - 2
        shown_dll = dll_lines[:max_dll_rows]
        for i, line in enumerate(shown_dll):
            safe_addnstr(dllwin, i + 1, 2, line, dll_w - 4)
        hidden = len(dll_lines) - len(shown_dll)
        if hidden > 0 and len(shown_dll) < max_dll_rows:
            safe_addnstr(dllwin, len(shown_dll) + 1, 2, f"... +{hidden} more", dll_w - 4)
        dllwin.noutrefresh()

        # ---- utilization box (left) ----
        util = bordered_win(mid_h, left_w, header_h, 0, "UTILIZATION", TITLE_ATTR)
        ram_pct = (rss_total / total_ram * 100) if total_ram else 0.0
        bar_w = max(10, left_w - 8)
        r = 1
        safe_addnstr(util, r, 2, f"CPU  {cpu_total:5.1f}%", left_w - 4, cpu_attr(cpu_total)); r += 1
        safe_addnstr(util, r, 2, bar(cpu_total, bar_w), left_w - 4, cpu_attr(cpu_total)); r += 2
        safe_addnstr(util, r, 2, f"RAM  {human_size(rss_total)} ({ram_pct:.1f}%)", left_w - 4, RSS_ATTR); r += 1
        safe_addnstr(util, r, 2, bar(ram_pct, bar_w), left_w - 4, RSS_ATTR); r += 2

        if last_gpu:
            sm_pct, gpu_mem_pct = last_gpu
            safe_addnstr(util, r, 2, f"GPU  {sm_pct:.0f}% (this game)", left_w - 4, cpu_attr(sm_pct)); r += 1
            safe_addnstr(util, r, 2, bar(sm_pct, bar_w), left_w - 4, cpu_attr(sm_pct)); r += 2
            if last_gpu_vram is not None:
                vram_line = f"VRAM {last_gpu_vram:.0f} MB"
                if gpu_mem_total:
                    vram_line += f" / {gpu_mem_total:.0f} MB"
                safe_addnstr(util, r, 2, vram_line, left_w - 4, RSS_ATTR); r += 1
        else:
            safe_addnstr(util, r, 2, "GPU  n/a", left_w - 4); r += 1
            safe_addnstr(util, r, 2, "(no compute context yet,", left_w - 4); r += 1
            safe_addnstr(util, r, 2, " or nvidia-smi unavailable)", left_w - 4); r += 1
        r += 1
        safe_addnstr(util, r, 2, f"procs: {len(rows)}", left_w - 4)
        util.noutrefresh()

        # ---- process tree box (right) ----
        tree = bordered_win(mid_h, right_w, header_h, left_w, "PROCESS TREE", TITLE_ATTR)
        tree_lines = build_tree_lines(rows, sampler.root_pid)

        CPU_COL = 7
        RSS_COL_MIN = 9
        needed_tree_w = max([len(f"{p}{pid}") for p, pid, *_ in tree_lines] + [len("PID/TREE")])
        TREE_COL = needed_tree_w + 1
        NAME_COL = max(6, right_w - 4 - TREE_COL - CPU_COL - RSS_COL_MIN - 2)

        safe_addnstr(tree, 1, 2, "PID/TREE".ljust(TREE_COL) + "NAME".ljust(NAME_COL) + "CPU%".rjust(CPU_COL) + "  RSS",
                     right_w - 4, curses.A_UNDERLINE)

        row = 2
        max_rows = mid_h - 3
        shown = tree_lines[:max_rows]
        for prefix_str, pid, name, cpu, rss in shown:
            pid_col = f"{prefix_str}{pid}"
            safe_addnstr(tree, row, 2, pid_col.ljust(TREE_COL)[:TREE_COL], TREE_COL, PID_ATTR)
            safe_addnstr(tree, row, 2 + TREE_COL, name[:NAME_COL].ljust(NAME_COL), NAME_COL, NAME_ATTR)
            safe_addnstr(tree, row, 2 + TREE_COL + NAME_COL, f"{cpu:5.1f}%".rjust(CPU_COL), CPU_COL, cpu_attr(cpu))
            safe_addnstr(tree, row, 2 + TREE_COL + NAME_COL + CPU_COL, "  " + human_size(rss),
                         right_w - (2 + TREE_COL + NAME_COL + CPU_COL) - 2, RSS_ATTR)
            row += 1
        remaining_count = len(tree_lines) - len(shown)
        if remaining_count > 0 and row < mid_h - 1:
            safe_addnstr(tree, row, 2, f"... +{remaining_count} more", right_w - 4)
        tree.noutrefresh()

        # ---- log box (bottom, scrollable) ----
        if exit_code is None:
            if kill_requested_at is not None:
                log_status = "Terminating..."
            elif root_exit is not None:
                log_status = f"Launcher exited ({root_exit}), still running: {', '.join(sorted(set(leftovers))[:3])} - q to kill"
            else:
                log_status = "Running - q to kill"
        else:
            log_status = f"Exited {exit_code}"
        following = scroll_offset == 0
        log_title = f"PROTON CONSOLE LOG ({log_status}{'' if following else ', scrolled - wheel down to follow'})"
        logwin = bordered_win(log_h, W, header_h + mid_h, 0, None)
        safe_addnstr(logwin, 0, 2, f" {log_title[:W - 6]} ", W - 4, TITLE_ATTR)

        visible_rows = log_h - 2
        with lock:
            total_lines = len(log_lines)
            scroll_offset = min(scroll_offset, max(0, total_lines - visible_rows))
            end = total_lines - scroll_offset
            start = max(0, end - visible_rows)
            visible_log = list(log_lines)[start:end]

        row = 1
        for line in visible_log:
            draw_ansi_line(logwin, row, 2, W - 4, line, has_color)
            row += 1
        logwin.noutrefresh()

        # ---- exit overlay: big, hard to miss. Auto-closes, unless the log shows a known problem ----
        should_break = False
        if exit_code is not None:
            if closing_start is None:
                closing_start = time.time()
                if exit_code != 0:
                    try:
                        import proton_profile
                        with lock:
                            hints = proton_profile.scan_log("\n".join(log_lines))
                    except Exception:
                        hints = []
            elapsed = time.time() - closing_start
            remaining = max(0, 3 - int(elapsed))

            alert_attr = (curses.color_pair(5) | curses.A_BOLD) if has_color else (curses.A_BOLD | curses.A_REVERSE)

            ow = min(max(46, W - 10), 78) if hints else 46
            ow = min(ow, W)
            wrapped = []
            for h in hints[:4]:
                wrapped += textwrap.wrap("- " + h, max(10, ow - 4)) or []
            oh = 7 + (len(wrapped) + 1 if hints else 0)
            oh = min(oh, H)
            oy = max(0, (H - oh) // 2)
            ox = max(0, (W - ow) // 2)
            overlay = curses.newwin(oh, ow, oy, ox)
            overlay.erase()
            overlay.attron(alert_attr)
            overlay.box()
            overlay.attroff(alert_attr)
            safe_addnstr(overlay, 1, 2, "PROCESS ENDED", ow - 4, alert_attr | curses.A_UNDERLINE)
            safe_addnstr(overlay, 2, 2, f"Exit code: {exit_code}", ow - 4)
            row = 3
            if hints:
                safe_addnstr(overlay, row, 2, "Possible causes:", ow - 4, curses.A_BOLD)
                row += 1
                for line in wrapped:
                    if row >= oh - 3:
                        break
                    safe_addnstr(overlay, row, 2, line, ow - 4)
                    row += 1
                safe_addnstr(overlay, oh - 3, 2, "Press Enter to close", ow - 4, alert_attr)
            else:
                dots = "." * (remaining + 1) if remaining > 0 else "!"
                safe_addnstr(overlay, 4, 2, f"Closing window in {remaining}{dots}", ow - 4, alert_attr)
                safe_addnstr(overlay, 5, 2, "(Enter to close now)", ow - 4)
            overlay.noutrefresh()

            if elapsed >= 3.0 and not hints:
                should_break = True

        curses.doupdate()

        if should_break:
            break


def exe_args():
    """Extra arguments for the program itself (a link handed over by the desktop), as a JSON list."""
    try:
        v = json.loads(os.environ.get("PROTON_EXE_ARGS") or "[]")
        return [str(a) for a in v] if isinstance(v, list) else []
    except ValueError:
        return []


def run_dir(target):
    """Start the program in its own folder, like Steam does. Many games load files relative to it.
    (The sandbox sets its own working folder.)"""
    d = os.path.dirname(os.path.realpath(target))
    return d if os.path.isdir(d) and not os.environ.get("PROTON_SANDBOX") else None


def headless(proton, target, prefix, size_str, dll_overrides_str=""):
    """Run without a terminal: same command, output to last-run.log, a notification if it fails."""
    import proton_profile
    try:
        launch = json.loads(os.environ.get("PROTON_LAUNCH") or "{}")
    except ValueError:
        launch = {}
    if os.environ.get("PROTON_SANDBOX"):
        cmd = [proton, "run", target]
    else:
        cmd = [str(x) for x in launch.get("wrap", [])] + [proton] + [str(x) for x in launch.get("args", ["run", target])]
        cmd += exe_args()
    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "proton-launch"
    state.mkdir(parents=True, exist_ok=True)
    log = state / "last-run.log"
    import proton_assist
    t0 = time.time()
    proton_assist.write_last_run(exe=target, prefix=prefix, runner=os.environ.get("PROTON_REAL", proton),
                                 sandbox=bool(os.environ.get("PROTON_SANDBOX")), started=t0, exit=None, seconds=None)
    with open(log, "wb") as f:
        for note in filter(None, os.environ.get("PROTON_PROFILE_NOTES", "").split("\n")):
            f.write(f"[profile] {note}\n".encode())
        f.flush()
        become_subreaper()
        p = subprocess.Popen(cmd, cwd=run_dir(target), stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        sampler = ProcGroupSampler(p.pid, prefix, target)
        code = p.wait()
        # The launcher may quit while the program it started keeps running: wait for the whole session, not just the first process.
        while True:
            sampler.sample()
            if not sampler.still_running(p.pid):
                break
            time.sleep(2)
    seconds = time.time() - t0
    proton_assist.write_last_run(update=True, exit=code, seconds=seconds)
    hints = proton_profile.scan_log(log.read_text(errors="replace")) if (code != 0 or seconds < proton_assist.SHORT_RUN_SECONDS) else []
    body = proton_assist.finish_message(target, code, seconds, hints)
    if os.environ.get("PROTON_QUIET_SHORT") and code == 0:
        body = ""                      # handing a link to a running program is supposed to be over quickly
    if body:
        fix = None
        try:
            import proton_smart
            smart = proton_smart.after_run(target, code, seconds, log.read_text(errors="replace"))
            if smart["extra"]:
                body = body.split(" Open the crash helper")[0] + " " + smart["extra"]
            fix = smart["fix"]
            proton_smart.notify(body, target, fix, bool(os.environ.get("PROTON_SANDBOX")))
        except Exception:
            if shutil.which("notify-send"):
                subprocess.run(["notify-send", "-u", "critical", "Run with Proton", body])
        print(body, file=sys.stderr)
    return code


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--headless":
        if len(sys.argv) not in (6, 7):
            sys.exit(1)
        sys.exit(headless(*sys.argv[2:7]))
    if len(sys.argv) not in (5, 6):
        print("usage: proton_monitor.py PROTON TARGET PREFIX SIZE_STR [DLL_OVERRIDES]")
        sys.exit(1)
    curses.wrapper(main, *sys.argv[1:6])
