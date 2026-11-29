"""
Demo launcher for the Stock Price Alert scenario (M4, task U5).

Starts the whole scenario from one command and gives you the controls the live
demo needs: crash a process, start it again, and check that nothing was lost.

    python -m demo.run_demo                 # run from the repository root

What it starts, in this order:

    broker           python -m broker --store sqlite --db demo.db
    tech-investor    subscriber  stocks.tech
    bank-analyst     subscriber  stocks.banking crypto
    crypto-trader    subscriber  crypto
    stock-exchange   publisher A stocks.tech, stocks.banking   (demo.feeds --feed stocks)
    crypto-feed      publisher B crypto                        (demo.feeds --feed crypto)

Terminal layout:
  * Windows (default): seven titled console windows tile the whole desktop
    (everything except the taskbar), with no gaps or overlaps:

        +---------------------------------------+-------------------+
        | BROKER log                            | CONTROL PANEL     |  34%
        +-----------------------------+-------------------------------+
        | PUBLISHER stock-exchange    | PUBLISHER crypto-feed         |  22%
        +-------------------+---------+---------+-------------------+
        | tech-investor     | bank-analyst      | crypto-trader     |  44%
        +-------------------+-------------------+-------------------+

    Each window's font is sized so its typical line fits without wrapping.
    The windows use the classic console host (conhost.exe), because Windows
    Terminal does not let a program position its windows. The terminal you
    start the launcher from is minimised; the control panel opens in the grid.
    --no-tile opens plain windows in your default terminal instead.
  * Other systems, or --layout single: everything runs in this terminal and
    each output line is prefixed with the process name.
  * --print-commands prints the six commands to paste into your own terminals.

Control commands (type them at the "demo>" prompt):
    status                 which processes are running
    kill <name>            hard-kill a process (simulates a crash; no DISCONNECT)
    start <name>           start a stopped process again (same client_id)
    restart <name>         kill, then start
    stats                  per-subscriber delivery counts from the SQLite store
    help                   show this list
    quit                   stop everything and exit
  Names: broker, tech-investor, bank-analyst, crypto-trader, stock-exchange,
  crypto-feed, or the short forms broker, tech, bank, trader, exchange, feed.

By default the demo starts from a clean state: it deletes its own demo.db
(and the -wal/-shm files) and the three subscribers' .seen_<id>.txt files, so
an old run's backlog does not flood the demo. Use --keep-state to skip that,
for example to show a broker restart across two launcher runs.

Standard library only.
"""
from __future__ import annotations

import argparse
import os
import runpy
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent          # repository root
if str(ROOT) not in sys.path:                           # allow "python demo/run_demo.py" too
    sys.path.insert(0, str(ROOT))

IS_WINDOWS = os.name == "nt"

# The scenario (matches the tracker and CONTRIBUTING.md)
SUBSCRIBERS = [
    ("tech-investor", ["stocks.tech"]),
    ("bank-analyst", ["stocks.banking", "crypto"]),
    ("crypto-trader", ["crypto"]),
]
PUBLISHERS = [
    ("stock-exchange", "stocks"),
    ("crypto-feed", "crypto"),
]
ALIASES = {
    "tech": "tech-investor", "bank": "bank-analyst", "trader": "crypto-trader",
    "exchange": "stock-exchange", "stocks": "stock-exchange", "feed": "crypto-feed",
}
# Windows layout: (left, top, width, height) as fractions of the desktop work
# area, plus how many characters a line in that window should fit. The rows add
# up to the full height and each row to the full width, so the screen is covered.
TILES = {
    "broker":         (0.0,   0.00, 2 / 3, 0.34, 140),
    "_panel":         (2 / 3, 0.00, 1 / 3, 0.34, 64),
    "stock-exchange": (0.0,   0.34, 0.5,   0.22, 92),
    "crypto-feed":    (0.5,   0.34, 0.5,   0.22, 92),
    "tech-investor":  (0.0,   0.56, 1 / 3, 0.44, 84),
    "bank-analyst":   (1 / 3, 0.56, 1 / 3, 0.44, 84),
    "crypto-trader":  (2 / 3, 0.56, 1 / 3, 0.44, 84),
}


def conhost_path() -> Optional[str]:
    """The classic console host. Windows Terminal ignores window positioning,
    so tiled windows are opened in conhost.exe explicitly."""
    if not IS_WINDOWS:
        return None
    p = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "conhost.exe"
    return str(p) if p.exists() else None


def kill_tree(proc: subprocess.Popen) -> None:
    """Hard-kill a process and everything it started (on Windows the tracked
    process may be conhost.exe with the Python program as its child)."""
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def place_console_window(slot: str, title: str) -> None:
    """Windows only: give this process's console window a title, a font size
    that fits its tile, and the tile's position. Best effort: any failure
    leaves the window where it is and the demo carries on."""
    if not IS_WINDOWS:
        return
    import ctypes
    from ctypes import wintypes

    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    try:
        k32.SetConsoleTitleW(title)
    except Exception:
        pass
    if slot not in TILES:
        return
    try:
        # Work in physical pixels so positions are right on scaled (125%, 150%) displays.
        try:
            u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))   # per-monitor v2
        except Exception:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                pass
        k32.GetConsoleWindow.restype = wintypes.HWND
        k32.GetStdHandle.restype = wintypes.HANDLE
        hwnd = k32.GetConsoleWindow()
        if not hwnd:
            return
        cls = ctypes.create_unicode_buffer(64)
        u32.GetClassNameW(hwnd, cls, 64)
        if cls.value == "PseudoConsoleWindow":       # hosted by Windows Terminal
            print("[layout] this window is in Windows Terminal, which cannot be tiled; "
                  "run without --no-tile so the launcher uses conhost", flush=True)
            return

        area = wintypes.RECT()
        u32.SystemParametersInfoW(0x0030, 0, ctypes.byref(area), 0)   # SPI_GETWORKAREA
        aw, ah = area.right - area.left, area.bottom - area.top
        fx, fy, fw, fh, cols = TILES[slot]
        x = area.left + round(fx * aw)
        y = area.top + round(fy * ah)
        w = area.left + round((fx + fw) * aw) - x     # computed from edges: no 1 px gaps
        h = area.top + round((fy + fh) * ah) - y

        # Font: Consolas characters are about 0.55 x their height wide.
        class COORD(ctypes.Structure):
            _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

        class CONSOLE_FONT_INFOEX(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("nFont", ctypes.c_ulong),
                        ("dwFontSize", COORD), ("FontFamily", ctypes.c_uint),
                        ("FontWeight", ctypes.c_uint), ("FaceName", ctypes.c_wchar * 32)]

        height = max(10, min(20, int((w - 30) / (cols * 0.55))))
        font = CONSOLE_FONT_INFOEX()
        font.cbSize = ctypes.sizeof(CONSOLE_FONT_INFOEX)
        font.dwFontSize = COORD(0, height)
        font.FontFamily = 54                           # FF_MODERN | TMPF_TRUETYPE | TMPF_VECTOR
        font.FontWeight = 400
        font.FaceName = "Consolas"
        k32.SetCurrentConsoleFontEx(k32.GetStdHandle(-11), False, ctypes.byref(font))

        u32.ShowWindow(hwnd, 9)                        # SW_RESTORE (in case it opened maximised)
        u32.MoveWindow(hwnd, x, y, w, h, True)
        # Windows 10/11 draw an invisible resize border around each window. Grow
        # the window by that border so the visible edges meet exactly.
        try:
            outer, visible = wintypes.RECT(), wintypes.RECT()
            u32.GetWindowRect(hwnd, ctypes.byref(outer))
            ctypes.windll.dwmapi.DwmGetWindowAttribute(
                hwnd, 9, ctypes.byref(visible), ctypes.sizeof(visible))  # DWMWA_EXTENDED_FRAME_BOUNDS
            dl, dt = visible.left - outer.left, visible.top - outer.top
            dr, db = outer.right - visible.right, outer.bottom - visible.bottom
            if 0 <= dl < 30 and 0 <= dr < 30 and 0 <= db < 30:
                u32.MoveWindow(hwnd, x - dl, y - dt, w + dl + dr, h + dt + db, True)
        except Exception:
            pass
    except Exception:
        pass

_print_lock = threading.Lock()


def say(msg: str) -> None:
    """Thread-safe print for launcher messages."""
    with _print_lock:
        print(f"[launcher] {msg}", flush=True)


# ---------------------------------------------------------------- processes

class Managed:
    """One demo process (broker, subscriber or publisher) and its lifecycle."""

    def __init__(self, name: str, title: str, module_args: List[str], layout: str, tile: bool):
        self.name = name
        self.title = title
        self.module_args = module_args          # e.g. ["-m", "broker", "--port", "5555"]
        self.layout = layout
        self.tile = tile
        self.proc: Optional[subprocess.Popen] = None
        self.killed_by_us = False

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        if self.running():
            say(f"{self.name} is already running (pid {self.proc.pid})")
            return
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"           # show output immediately
        env["PYTHONIOENCODING"] = "utf-8"
        self.killed_by_us = False
        if self.layout == "windows":
            # Run through this module's child mode so the window gets a title,
            # font and tile position before the real program starts.
            cmd = [sys.executable, "-m", "demo.run_demo", "--_child", self.title,
                   self.name if self.tile else "-", "--", *self.module_args]
            host = conhost_path() if self.tile else None
            if host:                            # classic console window we can position
                self.proc = subprocess.Popen([host, *cmd], cwd=ROOT, env=env)
            else:                               # the user's default terminal
                self.proc = subprocess.Popen(cmd, cwd=ROOT, env=env,
                                             creationflags=subprocess.CREATE_NEW_CONSOLE)
        else:
            kwargs = {}
            if IS_WINDOWS:                      # keep Ctrl+C in this terminal away from children
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs["start_new_session"] = True
            self.proc = subprocess.Popen([sys.executable, *self.module_args], cwd=ROOT, env=env,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                         errors="replace", bufsize=1, **kwargs)
            threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
        say(f"started {self.name} (pid {self.proc.pid})")

    def _pump(self, proc: subprocess.Popen) -> None:
        """Single layout: copy the child's output here, prefixed with its name."""
        assert proc.stdout is not None
        for line in proc.stdout:
            with _print_lock:
                print(f"{self.name:<14}| {line.rstrip()}", flush=True)

    def kill(self) -> None:
        """Hard kill (TerminateProcess / SIGKILL): the process gets no chance to
        send DISCONNECT, exactly like a crash or a closed laptop lid."""
        if not self.running():
            say(f"{self.name} is not running")
            return
        self.killed_by_us = True
        kill_tree(self.proc)
        say(f"killed {self.name}")

    def stop(self) -> None:
        """Used on quit. On Windows there is no polite signal for a process in
        another console, so it is the same hard kill; elsewhere SIGTERM first."""
        if not self.running():
            return
        self.killed_by_us = True
        if IS_WINDOWS:
            kill_tree(self.proc)
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def build_processes(args: argparse.Namespace) -> Dict[str, Managed]:
    host, port = args.host, str(args.port)
    procs: Dict[str, Managed] = {}

    broker_args = ["-m", "broker", "--host", host, "--port", port, "--store", args.store,
                   "--ack-timeout", str(args.ack_timeout)]
    if args.store == "sqlite":
        broker_args += ["--db", args.db]
    procs["broker"] = Managed("broker", "BROKER", broker_args, args.layout, not args.no_tile)

    for cid, topics in SUBSCRIBERS:
        procs[cid] = Managed(cid, f"SUBSCRIBER {cid} ({', '.join(topics)})",
                             ["-m", "subscriber.client", "--id", cid, "--topics", *topics,
                              "--host", host, "--port", port], args.layout,
                             not args.no_tile)
    for cid, feed in PUBLISHERS:
        procs[cid] = Managed(cid, f"PUBLISHER {cid}",
                             ["-m", "demo.feeds", "--feed", feed, "--host", host, "--port", port,
                              "--interval", str(args.interval)], args.layout,
                             not args.no_tile)
    return procs


def resolve(procs: Dict[str, Managed], name: str) -> Optional[Managed]:
    name = ALIASES.get(name.lower(), name.lower())
    if name not in procs:
        say(f"unknown process '{name}'. Use one of: {', '.join(procs)}")
        return None
    return procs[name]


# ---------------------------------------------------------------- helpers

def port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def wait_for_port(host: str, port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_open(host, port):
            return True
        time.sleep(0.2)
    return False


def clean_state(db: str, store: str) -> None:
    """Delete this demo's database and the subscribers' seen-ID files."""
    removed = []
    paths = [ROOT / f".seen_{cid}.txt" for cid, _ in SUBSCRIBERS]
    if store == "sqlite":
        dbp = (ROOT / db).resolve()
        paths += [dbp, Path(str(dbp) + "-wal"), Path(str(dbp) + "-shm")]
    for p in paths:
        try:
            p.unlink()
            removed.append(p.name)
        except FileNotFoundError:
            pass
    if removed:
        say("clean start, removed: " + ", ".join(removed))


def print_stats(db: str, store: str) -> None:
    """Show, per subscriber, how many messages the broker routed to it (one
    delivery row each), how many it ACKed and how many are still pending in
    storage. 'displayed' counts the ids in the subscriber's own seen-ID file,
    i.e. what it actually showed. The check compares the two independent sides:
    displayed must equal acked, or be one more if a message was shown and its
    ACK is still on the way (or the subscriber was killed in between). Once the
    subscriber has caught up, pending is 0 and displayed equals routed: no
    message was lost and none was shown twice."""
    if store != "sqlite":
        say("stats need --store sqlite (the in-memory store is inside the broker process)")
        return
    dbp = (ROOT / db).resolve()
    if not dbp.exists():
        say(f"{dbp.name} does not exist yet")
        return
    try:
        con = sqlite3.connect(dbp.as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            total = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            rows = con.execute(
                "SELECT client_id, COUNT(*), COALESCE(SUM(acked), 0) "
                "FROM deliveries GROUP BY client_id ORDER BY client_id").fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        say(f"could not read {dbp.name}: {exc}")
        return
    with _print_lock:
        print(f"\n  messages stored: {total}")
        print(f"  {'subscriber':<15}{'routed':>8}{'acked':>8}{'pending':>9}{'displayed':>11}  check")
        for cid, routed, acked in rows:
            pending = routed - acked                    # still owed, kept in storage
            seen_file = ROOT / f".seen_{cid}.txt"
            displayed: Optional[int] = None
            if seen_file.exists():
                with open(seen_file, encoding="utf-8") as fh:
                    displayed = sum(1 for line in fh if line.strip())
            # Broker side (acked) against subscriber side (displayed): every ACKed
            # message must have been shown, and nothing routed may disappear.
            if displayed is None:
                check = "no seen-ID file (run from the repository root?)"
            elif displayed < acked:
                check = "MISMATCH: broker has ACKs for messages never shown"
            elif displayed > acked + 1:
                check = f"{displayed - acked} shown but not ACKed yet (ACK in flight)"
            elif pending == 0:
                check = "OK: every routed message shown and ACKed"
            else:
                check = f"OK: {pending} waiting in storage for this subscriber"
            print(f"  {cid:<15}{routed:>8}{acked:>8}{pending:>9}"
                  f"{'-' if displayed is None else displayed:>11}  {check}")
        print(flush=True)


def print_commands(procs: Dict[str, Managed]) -> None:
    print("Run each line in its own terminal, from the repository root, in this order:\n")
    for m in procs.values():
        print("  python " + " ".join(m.module_args))
    print()


HELP = """commands:
  status            which processes are running
  kill <name>       hard-kill a process (simulated crash)
  start <name>      start it again (same client_id)
  restart <name>    kill, then start
  stats             routed / acked / pending per subscriber (no-loss check)
  help              this list
  quit              stop everything and exit
names: broker, tech, bank, trader, exchange, feed (or the full ids)"""


def watch(procs: Dict[str, Managed], stop: threading.Event) -> None:
    """Report processes that exit without the launcher killing them."""
    reported = set()
    while not stop.is_set():
        for m in list(procs.values()):
            if m.proc is None:
                continue
            code = m.proc.poll()
            key = (m.name, m.proc.pid)
            if code is not None and not m.killed_by_us and key not in reported:
                reported.add(key)
                say(f"{m.name} exited on its own (exit code {code})")
        stop.wait(0.5)


# ---------------------------------------------------------------- main

def run(args: argparse.Namespace) -> int:
    procs = build_processes(args)
    if args.print_commands:
        print_commands(procs)
        return 0

    if port_open(args.host, args.port):
        say(f"something is already listening on {args.host}:{args.port}. "
            f"Stop the other broker or use --port.")
        return 1
    if not args.keep_state:
        clean_state(args.db, args.store)

    stop = threading.Event()
    try:
        procs["broker"].start()
        if not wait_for_port(args.host, args.port, 10):
            say("the broker did not start listening within 10 s; check its window/output")
        for cid, _ in SUBSCRIBERS:
            procs[cid].start()
        time.sleep(1.5)                          # let subscribers CONNECT and SUBSCRIBE first
        for cid, _ in PUBLISHERS:
            procs[cid].start()
        threading.Thread(target=watch, args=(procs, stop), daemon=True).start()

        say("scenario running. Type 'help' for commands.")
        if args.layout == "windows":
            say("each process is in its own window; this window is the control panel.")
        while True:
            try:
                line = input("demo> ").strip()
            except EOFError:
                break
            if not line:
                continue
            cmd, *rest = line.split()
            cmd = cmd.lower()
            if cmd in ("quit", "exit", "q"):
                break
            elif cmd == "help":
                print(HELP)
            elif cmd == "status":
                for m in procs.values():
                    state = f"running (pid {m.proc.pid})" if m.running() else "stopped"
                    print(f"  {m.name:<15}{state}")
            elif cmd == "stats":
                print_stats(args.db, args.store)
            elif cmd in ("kill", "start", "restart") and rest:
                m = resolve(procs, rest[0])
                if m is None:
                    continue
                if cmd in ("kill", "restart"):
                    m.kill()
                if cmd in ("start", "restart"):
                    m.start()
            else:
                print("unknown command; type 'help'")
    except KeyboardInterrupt:
        print()
    finally:
        stop.set()
        say("stopping everything (subscriptions and pending messages stay in the store)")
        # Publishers first, broker last, so no publish hits a dead broker.
        for name in ["stock-exchange", "crypto-feed", "tech-investor", "bank-analyst",
                     "crypto-trader", "broker"]:
            procs[name].stop()
    return 0


def child_main(argv: List[str]) -> int:
    """Windows layout: runs inside the new console window. Sets the window title
    and grid position, then runs the real module as if started with python -m."""
    title, slot = argv[0], argv[1]               # slot "-" means: do not tile
    rest = argv[3:]                              # argv[2] is "--"
    place_console_window(slot, title)
    module, sys.argv = rest[1], [rest[1], *rest[2:]]
    code = 0
    try:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        if exc.code not in (None, 0) and not isinstance(exc.code, int):
            print(exc.code)
    except KeyboardInterrupt:
        code = 0
    except BaseException:
        traceback.print_exc()
        code = 1
    if code != 0:                                # keep the window open so the error is readable
        try:
            input(f"\n[{title}] exited with code {code}. Press Enter to close this window.")
        except EOFError:
            pass
    return code


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "--_child":
        return child_main(argv[1:])

    ap = argparse.ArgumentParser(prog="python -m demo.run_demo",
                                 description="Start the Stock Price Alert demo "
                                             "(broker + 2 publishers + 3 subscribers).")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5555)
    ap.add_argument("--store", choices=["sqlite", "memory"], default="sqlite")
    ap.add_argument("--db", default="demo.db", help="SQLite file for the demo broker (default demo.db)")
    ap.add_argument("--ack-timeout", type=float, default=5.0,
                    help="broker redelivery timeout in seconds (use 1 for the lost-ACK demo)")
    ap.add_argument("--interval", type=float, default=2.0, help="seconds between price updates")
    ap.add_argument("--layout", choices=["windows", "single"],
                    default="windows" if IS_WINDOWS else "single",
                    help="windows = one console per process (Windows only); "
                         "single = all output in this terminal")
    ap.add_argument("--keep-state", action="store_true",
                    help="keep demo.db and the seen-ID files from the previous run")
    ap.add_argument("--print-commands", action="store_true",
                    help="only print the six commands for running in separate terminals")
    ap.add_argument("--no-tile", action="store_true",
                    help="Windows: open plain windows in your default terminal, without tiling")
    ap.add_argument("--_panel", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.layout == "windows" and not IS_WINDOWS:
        ap.error("--layout windows needs Windows; use --layout single")

    tiled = IS_WINDOWS and args.layout == "windows" and not args.no_tile
    if tiled and not args._panel and not args.print_commands and conhost_path():
        return open_control_panel(argv)
    if args._panel:
        place_console_window("_panel", "DEMO CONTROL PANEL  (type help)")
    return run(args)


def open_control_panel(argv: List[str]) -> int:
    """Windows tiled layout: run the launcher itself in a conhost window placed
    in its tile, minimise the terminal it was started from, and wait for it."""
    cmd = [conhost_path(), sys.executable, "-m", "demo.run_demo", *argv, "--_panel"]
    panel = subprocess.Popen(cmd, cwd=ROOT)
    print("[launcher] the demo is opening in tiled windows; use the CONTROL PANEL "
          "window (top right) to type commands.", flush=True)
    try:
        import ctypes
        from ctypes import wintypes
        ctypes.windll.kernel32.GetConsoleWindow.restype = wintypes.HWND
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            time.sleep(1.0)
            ctypes.windll.user32.ShowWindow(hwnd, 6)        # SW_MINIMIZE
    except Exception:
        pass
    while True:
        try:
            return panel.wait()
        except KeyboardInterrupt:
            print("[launcher] type 'quit' in the CONTROL PANEL window to stop the demo.",
                  flush=True)


if __name__ == "__main__":
    sys.exit(main())
