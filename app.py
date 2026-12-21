#!/usr/bin/env python3
"""wowadmin — a control panel for a local World of Warcraft emulator realm.

Built and tested for the Local Classic WoW realm (CMaNGOS Classic). Every path,
port, query, readiness signal and piece of branding comes from a TOML file, so
other cores can be configured too, unsupported. See wowadmin.example.toml.

Stdlib only. Console output is a one-way stream, so it goes to the browser over
Server-Sent Events rather than WebSockets; commands and control are ordinary
POSTs. That keeps the whole thing dependency-free.

A managed server writes to its own log file, which the panel tails, and takes
console input through a FIFO the panel opens read-write. Neither stream is a
pipe this process owns, so closing the panel leaves the servers running — and
a later panel can pick up their consoles again.
"""

from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import os
import queue
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from collections import deque

try:
    import psutil
except ImportError:                                   # pragma: no cover
    psutil = None
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from wowconfig import (BASE, WINDOWS, find_config, is_executable,
                       load_config, port_open, resolve_exe)
import wowhold

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
LOOPBACK = {"127.0.0.1", "::1", "localhost", "127.0.1.1"}

# Keeping a spawned server out of the panel's own process group means Ctrl-C
# in the terminal that started the panel does not also interrupt the realm.
# On Windows the panel never spawns a server directly: it spawns a holder
# (wowhold.py), which spawns the server. CREATE_NO_WINDOW gives the holder a
# hidden console of its own, which the server inherits; sharing it is what lets
# the holder send the server Ctrl+Break.
if WINDOWS:
    SPAWN_KWARGS = {"creationflags": (subprocess.CREATE_NEW_PROCESS_GROUP
                                      | subprocess.CREATE_NO_WINDOW)}
else:
    SPAWN_KWARGS = {"start_new_session": True}


# `app.py --hold ...` is the Windows console holder (wowhold.py), not a panel.
# It is dispatched here, before the panel parses arguments or reads a config,
# so a frozen wowadmin.exe can start copies of itself as holders.
if __name__ == "__main__" and sys.argv[1:2] == ["--hold"]:
    import wowhold
    raise SystemExit(wowhold.main(sys.argv[2:]))

ARGS = argparse.ArgumentParser(description="WoW emulator realm control panel")
ARGS.add_argument("--config", "-c", help="path to wowadmin.toml")
ARGS.add_argument("--no-browser", action="store_true",
                  help="do not open a browser on startup")
ARGS.add_argument("--print-config", action="store_true",
                  help="dump the resolved config and exit")
# Account transfer from the command line. These talk to the panel already
# running for this config (the world console belongs to it), so start the
# panel first. See [transfer] in wowadmin.example.toml.
XFER = ARGS.add_argument_group("account export/import (needs the panel running)")
XFER.add_argument("--export", metavar="ACCOUNT",
                  help="export an account and its characters to a .wowacct file")
XFER.add_argument("--out", metavar="FILE", help="where --export writes (default: here)")
XFER.add_argument("--import", dest="import_file", metavar="FILE",
                  help="import a .wowacct file; asks what to do on a clash")
XFER.add_argument("--mode", choices=["merge", "new", "overwrite"],
                  help="if the account exists with another password: add the characters "
                       "to it (merge), import under a new name (new), or replace it "
                       "(overwrite, keeps a backup export first)")
XFER.add_argument("--as", dest="as_name", metavar="ACCOUNT",
                  help="the new account name for --mode new (asks for its password)")
XFER.add_argument("--rename", action="append", default=[], metavar="OLD=NEW",
                  help="give an imported character a new name (repeatable)")
XFER.add_argument("--only", action="append", default=[], metavar="NAME",
                  help="import only these characters (repeatable)")
XFER.add_argument("--yes", action="store_true",
                  help="no questions: fail instead of asking")
OPTS = ARGS.parse_args()

CONFIG_PATH = find_config(OPTS.config)
CFG = load_config(CONFIG_PATH)
APP = CFG.get("app", {})
MAX_LINES = int(APP.get("log_max_lines", 5000))


def state_dir() -> Path:
    """Where per-server log files and console FIFOs live.

    Default is $XDG_STATE_HOME/wowadmin/<config name> (%LOCALAPPDATA% on
    Windows), so two realms driven from one checkout never share a log file
    or a console pipe.
    """
    raw = APP.get("log_dir")
    if raw:
        return Path(os.path.expanduser(os.path.expandvars(raw)))
    if WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or "~/AppData/Local"
    else:
        base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(base).expanduser() / "wowadmin" / CONFIG_PATH.stem


STATE_DIR = state_dir()


def holder_command() -> list[str]:
    """How to start a Windows console holder: this program with --hold.

    Frozen (PyInstaller, Nuitka) sys.executable is wowadmin.exe itself; from
    source it is the interpreter, and app.py has to be named.
    """
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        return [sys.executable, "--hold"]
    return [sys.executable, str(BASE / "app.py"), "--hold"]


def _is_script(path: str) -> bool:
    """True for a file that starts with #! (or a .py/.sh/.bat/.cmd/.ps1 name)."""
    if not path:
        return False
    if path.lower().endswith((".py", ".pyw", ".sh", ".bat", ".cmd", ".ps1")):
        return True
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return True             # can't tell: keep the old, wider match


class Managed:
    """One supervised process: its output ring buffer and its subscribers."""

    def __init__(self, name: str, spec: dict):
        self.name = name
        self.spec = spec
        self.display = spec.get("display_name", name)
        # A page the server serves (a realm website). {host} is filled in by
        # the browser, so the link works from this PC and from the LAN alike.
        url = str(spec.get("url", ""))
        self.url = url if re.match(r"https?://", url) else ""
        self.wants_console = bool(spec.get("console", False))
        # manage = false: a database run as a system service, say. The panel
        # reports on it and the roster still works, but it never starts or
        # stops something it does not own.
        self.managed = bool(spec.get("manage", True))
        self.retries = 0
        self.retry_pending = False
        # Output goes to a file the panel tails, and console input arrives
        # through a FIFO. Neither is a pipe this process owns, so closing the
        # panel cannot take the server down with it.
        self.log_path = Path(spec.get("log_file") or (STATE_DIR / f"{name}.log"))
        self.fifo_path = STATE_DIR / f"{name}.stdin"
        self.generation = 0          # retires the tail thread of an old run
        self.fifo_fd: int | None = None
        self.exe = resolve_exe(spec.get("executable", ""))
        # What to look for when identifying a running copy of this server.
        # Defaults to the executable, but a launcher that execs something else
        # (a wrapper script, a shell that backgrounds the real binary) needs to
        # name the process that actually runs.
        self.match_exe = resolve_exe(spec.get("match_executable", "")) or self.exe
        # Only a script runs as its interpreter with its own path among the
        # arguments. For a real binary an argument match is some other program
        # looking at it (ldd, file, a debugger), never the server itself.
        self.match_is_script = _is_script(self.match_exe)
        self.cwd = (os.path.expanduser(spec.get("working_dir", ""))
                    or os.path.dirname(self.exe))
        self.proc: subprocess.Popen | None = None
        self.lines: deque[str] = deque(maxlen=MAX_LINES)
        self.subscribers: list[queue.Queue] = []
        self.lock = threading.Lock()
        self.started_at: float | None = None
        self.state = "stopped"          # stopped | starting | running | stopping
        self.last_error: str = ""
        # A server we did not spawn (started from a terminal, or left behind
        # when the panel restarted). We can report and stop it, but its stdout
        # belongs to whoever launched it, so there is no console for it.
        self.adopted_pid: int | None = None

    # -- output fan-out ----------------------------------------------------

    def emit(self, line: str) -> None:
        line = ANSI.sub("", line.rstrip("\n"))
        with self.lock:
            self.lines.append(line)
            dead = []
            for q in self.subscribers:
                try:
                    q.put_nowait(line)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self.subscribers.remove(q)

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=2000)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def snapshot(self) -> list[str]:
        with self.lock:
            return list(self.lines)

    # -- lifecycle ---------------------------------------------------------

    def owns_process(self) -> bool:
        """True when this panel spawned the process (so it has a console)."""
        return self.proc is not None and self.proc.poll() is None

    def _scan_external(self) -> int | None:
        """Find a live process running our executable that we didn't spawn.

        Identity is not the executable alone: two realms of the same core run
        the same binary, and each panel would happily adopt the other's world
        server. So candidates are preferred by working directory — but a match
        is still accepted when it is the only one on the machine, because
        plenty of servers chdir after starting (mariadbd moves to its data
        directory). Several candidates and no directory match is genuinely
        ambiguous, and nothing is adopted.
        """
        if psutil is None:
            return None
        exe = os.path.realpath(self.match_exe)
        if not exe:
            return None
        want_cwd = os.path.realpath(self.cwd) if self.cwd else ""
        candidates: list[int] = []
        for p in psutil.process_iter(["pid", "exe", "name", "cmdline"]):
            try:
                pexe = p.info.get("exe")
                hit = bool(pexe) and os.path.realpath(pexe) == exe
                if not hit and self.match_is_script:
                    # A script's exe is its interpreter, so also accept the
                    # path appearing among the arguments.
                    args = p.info.get("cmdline") or []
                    hit = any(os.path.realpath(a) == exe
                              for a in args[1:] if os.path.isabs(a))
                if not hit:
                    continue
                # A Windows console holder names the server in its own
                # command line (`--hold ... -- <server>`): it is not the server.
                if "--hold" in (p.info.get("cmdline") or []):
                    continue
                candidates.append(p.info["pid"])
                if want_cwd:
                    try:
                        if os.path.realpath(p.cwd()) == want_cwd:
                            return p.info["pid"]
                    except (psutil.AccessDenied, OSError):
                        pass            # unreadable cwd: fall through
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return candidates[0] if len(candidates) == 1 else None

    def refresh(self) -> None:
        """Reconcile state with reality before reporting it."""
        if self.owns_process():
            self.adopted_pid = None
            return
        held = None
        if WINDOWS:
            # A server some earlier panel started through a holder: the
            # holder knows its PID, and answering at all means it is alive.
            reply = self.hold("ping", timeout=2.0)
            if reply and reply[0] == "ok":
                held = int(reply[1])
        if self.adopted_pid is not None:
            if held == self.adopted_pid:
                return
            if (held is None and psutil is not None
                    and psutil.pid_exists(self.adopted_pid)):
                return
            self.adopted_pid = None
        found = held or self._scan_external()
        if found:
            newly = self.adopted_pid != found
            self.adopted_pid = found
            if self.state in ("stopped", "starting"):
                self.state = "running"
            # Its log file is still being written, so the console works even
            # though this panel never owned the process.
            if newly and self.log_path.is_file():
                self.generation += 1
                threading.Thread(target=self._tail,
                                 args=(self.generation, False),
                                 daemon=True).start()
        elif self.state not in ("starting", "stopping"):
            self.state = "stopped"

    def is_running(self) -> bool:
        return self.owns_process() or self.adopted_pid is not None

    def _tail(self, generation: int, from_start: bool) -> None:
        """Follow this server's log file into the console ring buffer.

        Reading a file rather than a pipe is the whole point: the server's
        stdout belongs to the file, not to this process, so the panel can come
        and go — or crash — without the server ever seeing a broken pipe.
        """
        deadline = time.time() + 10
        while not self.log_path.exists() and time.time() < deadline:
            time.sleep(0.1)
        try:
            fh = open(self.log_path, "r", errors="replace")
        except OSError as exc:
            self.emit(f"*** cannot read {self.log_path}: {exc} ***")
            return
        with fh:
            if not from_start:
                # Adopting a server already running: show the recent tail, not
                # a whole session's backlog.
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - 64_000))
                fh.readline()                       # discard a partial line
            pending = ""
            while self.generation == generation:
                chunk = fh.readline()
                if chunk:
                    pending += chunk
                    if pending.endswith("\n"):
                        self.emit(pending)
                        pending = ""
                    continue
                # Caught up. If the process is gone and nothing more arrives,
                # flush whatever partial line is left and stop.
                if not self.is_running():
                    time.sleep(0.3)
                    if not fh.readline() and self.generation == generation:
                        if pending:
                            self.emit(pending)
                        return
                    fh.seek(fh.tell())
                time.sleep(0.2)

    def _reap(self) -> None:
        assert self.proc
        code = self.proc.wait()

        # Decide and record what happens next BEFORE pausing for the tail.
        # Anything watching this server — start_all, above all — reads state
        # and retry_pending continuously, and a gap in which a server that is
        # about to be retried reads as plainly dead makes the start chain give
        # up on it.
        was_starting = self.state == "starting"
        # A server that dies before it is ready usually lost a race with its
        # database. Retry, but only during startup and only if asked: a crash
        # after a good start is news, not something to paper over, and a
        # deliberate stop must stay stopped.
        delay = float(self.spec.get("retry_delay", 0) or 0)
        limit = int(self.spec.get("max_retries", 0) or 0)
        retrying = (code != 0 and was_starting and delay > 0
                    and self.retries < limit)
        if retrying:
            self.retries += 1
            self.retry_pending = True
            self.state = "starting"          # still mid-attempt, not stopped
        else:
            self.state = "stopped"
            self.started_at = None

        # Now let the tail catch the server's last words before the notice.
        time.sleep(0.5)
        self.emit(f"*** {self.display} exited (code {code}) ***")
        if retrying:
            self.emit(f"*** retrying in {delay:g}s "
                      f"({self.retries}/{limit}) ***")
            threading.Timer(delay, self._retry_start).start()

    def _retry_start(self) -> None:
        """A scheduled retry, cancelled simply by clearing the flag."""
        if self.retry_pending:
            self.start()

    def start(self) -> tuple[bool, str]:
        self.refresh()
        if not self.managed:
            return False, "monitored only — start it yourself"
        if self.is_running():
            return False, "already running"
        exe = self.exe
        if not exe:
            return False, f"no executable configured for {self.name}"
        if not is_executable(exe):
            self.retry_pending = False
            return False, f"not executable: {exe}"

        self.state = "starting"
        self.retry_pending = False
        self.last_error = ""
        cwd = self.cwd or os.path.dirname(exe)
        env = os.environ.copy()
        env.update({k: str(v) for k, v in self.spec.get("env", {}).items()})

        try:
            log_fd, stdin_fd = self._open_streams()
        except OSError as exc:
            self.state = "stopped"
            self.retry_pending = False
            self.last_error = str(exc)
            self.emit(f"*** cannot prepare {self.log_path}: {exc} ***")
            return False, str(exc)

        self.generation += 1
        generation = self.generation
        self.emit(f"*** starting {self.display} ***")
        argv = [exe, *self.spec.get("args", [])]
        if WINDOWS:
            argv = [*holder_command(), "--state-dir", str(STATE_DIR),
                    "--name", self.name, "--cwd", cwd,
                    *(["--console"] if self.wants_console else []), "--", *argv]
        try:
            self.proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=stdin_fd,
                stdout=log_fd,
                stderr=subprocess.STDOUT,
                **SPAWN_KWARGS,
            )
        except OSError as exc:
            self.state = "stopped"
            self.retry_pending = False
            self.last_error = str(exc)
            self.emit(f"*** failed to start: {exc} ***")
            return False, str(exc)
        finally:
            # The child holds its own copies. This process keeps neither, so
            # nothing it does later can disturb the server's streams.
            os.close(log_fd)
            # Only a real descriptor is ours to close: DEVNULL and PIPE are
            # negative sentinels subprocess interprets, not file descriptors.
            if isinstance(stdin_fd, int) and stdin_fd >= 0:
                os.close(stdin_fd)

        self.started_at = time.time()
        if WINDOWS:
            # The holder needs a moment to start and open its pipe; until it
            # answers, console commands and a polite stop would find nobody.
            deadline = time.time() + 15
            while time.time() < deadline and self.proc.poll() is None:
                if self.hold("ping", timeout=1.0):
                    break
                time.sleep(0.2)
        threading.Thread(target=self._tail, args=(generation, True), daemon=True).start()
        threading.Thread(target=self._reap, daemon=True).start()
        threading.Thread(target=self._await_ready, daemon=True).start()
        return True, "starting"

    def _open_streams(self) -> tuple[int, int]:
        """A fresh log file, and console input for servers that take it.

        Output is a file on both platforms, so no server's stdout is ever a
        pipe this panel owns. Console *input* is where the two diverge — see
        has_fifo().
        """
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        mode = os.O_WRONLY | os.O_CREAT
        mode |= os.O_APPEND if self.spec.get("log_append", False) else os.O_TRUNC
        mode |= getattr(os, "O_BINARY", 0)   # Windows defaults to text mode
        log_fd = os.open(self.log_path, mode, 0o644)

        if not self.wants_console:
            return log_fd, subprocess.DEVNULL

        if WINDOWS:
            # No FIFO on Windows: a pipe reaches EOF as soon as its last
            # writer closes. The holder (wowhold.py) owns the server's stdin
            # instead and outlives the panel, so the panel gives it nothing.
            return log_fd, subprocess.DEVNULL

        self.fifo_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.fifo_path.is_fifo():
            self.fifo_path.unlink(missing_ok=True)
            os.mkfifo(self.fifo_path, 0o600)
        # O_RDWR is the point: the descriptor the child inherits is itself a
        # writer, so the FIFO never reaches end-of-file. A world server whose
        # console sees EOF shuts itself down, and that is exactly what would
        # happen every time this panel closed.
        return log_fd, os.open(self.fifo_path, os.O_RDWR)

    def has_fifo(self) -> bool:
        """Whether this server has a console pipe outliving the panel."""
        return not WINDOWS and self.fifo_path.is_fifo()

    def hold(self, *msg, timeout: float = 5.0):
        """Ask this server's Windows holder something; None if there is none."""
        if not WINDOWS:
            return None
        return wowhold.call(STATE_DIR, self.name, msg, timeout)

    def can_send(self) -> bool:
        """Whether a console command can reach this server right now.

        On POSIX the FIFO is enough, so even a server an earlier panel started
        can be driven. On Windows the holder's pipe plays the same part.
        """
        if not self.wants_console:
            return False
        if WINDOWS:
            reply = self.hold("ping")
            return bool(reply and reply[0] == "ok")
        return self.has_fifo()

    def _await_ready(self) -> None:
        """Flip to 'running' once the readiness signal appears."""
        timeout = float(self.spec.get("ready_timeout", 60.0))
        pattern = self.spec.get("ready_pattern")
        rport = self.spec.get("ready_port")
        deadline = time.time() + timeout
        rx = re.compile(pattern) if pattern else None

        while time.time() < deadline:
            if not self.is_running():
                return
            if rport and port_open(int(rport)):
                break
            if rx and any(rx.search(l) for l in self._this_run()[-400:]):
                break
            if not rport and not rx:
                break
            time.sleep(0.5)

        if self.is_running():
            self.state = "running"
            self.emit(f"*** {self.display} ready ***")

    def _this_run(self) -> list[str]:
        """The console lines since the latest start.

        The ring buffer keeps earlier runs too, and a readiness pattern
        matched in the previous run's output would call a server that has
        only just been started ready.
        """
        lines = self.snapshot()
        marker = f"*** starting {self.display} ***"
        for i in range(len(lines) - 1, -1, -1):
            if lines[i] == marker:
                return lines[i + 1:]
        return lines

    def send(self, text: str) -> tuple[bool, str]:
        """Write one command into the server's console FIFO.

        Because the FIFO outlives any one panel process, this also works for a
        server started by an earlier panel from the same config — the case
        that used to be answerable only with "restart it here".
        """
        if not self.wants_console:
            return False, "this process has no console"
        self.refresh()
        if not self.is_running():
            return False, "not running"
        if not self.can_send():
            return False, ("no console pipe for this server — it was started "
                           "outside the panel, so start it here to get one")
        # Echo before writing: the server can answer faster than this thread
        # gets to run again, and a reply printed above its own command makes
        # the transcript lie about the order.
        self.emit(f"> {text}")
        line = text.rstrip("\n") + "\n"
        try:
            if WINDOWS:
                reply = self.hold("line", line)
                if not reply or reply[0] != "ok":
                    raise OSError(reply[1] if reply else "the console holder "
                                  "did not answer")
            else:
                if self.fifo_fd is None:
                    # O_NONBLOCK turns "nobody is reading this" into an
                    # immediate ENXIO rather than a hang.
                    self.fifo_fd = os.open(self.fifo_path,
                                           os.O_WRONLY | os.O_NONBLOCK)
                os.write(self.fifo_fd, line.encode())
        except (OSError, ValueError) as exc:
            if self.fifo_fd is not None:
                try:
                    os.close(self.fifo_fd)
                except OSError:
                    pass
                self.fifo_fd = None
            return False, str(exc)
        return True, "sent"

    def _terminate(self, force: bool = False) -> None:
        """End whichever process we have — ours or an adopted one.

        On POSIX this is SIGTERM, which a core handles by saving and exiting,
        then SIGKILL. Windows has no polite equivalent: both map to
        TerminateProcess, so a Windows realm should be stopped through its
        console, or through a stop_command, not through this.
        """
        if WINDOWS:
            # Politely first: the holder shares the server's console and can
            # send it Ctrl+Break, which cores treat as "shut down".
            if not force:
                reply = self.hold("break")
                if reply and reply[0] == "ok":
                    return
            # Otherwise TerminateProcess, on the server itself. Killing only
            # the holder would leave the server running; the holder exits on
            # its own once the server is gone.
            reply = self.hold("ping", timeout=2.0)
            pid = int(reply[1]) if reply and reply[0] == "ok" else self.adopted_pid
            if pid:
                try:
                    os.kill(pid, signal.SIGTERM)   # Windows: TerminateProcess
                except OSError:
                    pass
            elif self.owns_process() and self.proc:
                self.proc.kill()
            return

        sig = signal.SIGKILL if force else signal.SIGTERM
        if self.owns_process() and self.proc:
            try:
                # The whole group, so a server that forked helpers takes them
                # with it rather than leaving them behind.
                os.killpg(os.getpgid(self.proc.pid), sig)
                return
            except OSError:
                try:
                    self.proc.send_signal(sig)
                    return
                except OSError:
                    pass
        if self.adopted_pid:
            try:
                os.kill(self.adopted_pid, sig)
            except OSError:
                pass

    def stop(self) -> tuple[bool, str]:
        self.refresh()
        if not self.managed:
            return False, "monitored only — stop it yourself"
        if not self.is_running():
            # Between attempts there is no process to signal, but the panel
            # has still been told to stop: drop the scheduled retry.
            if self.retry_pending:
                self.retry_pending = False
                self.retries = 0
                self.state = "stopped"
                self.emit("*** retry cancelled ***")
                return True, "stopped"
            return False, "not running"
        adopted = not self.owns_process()
        self.state = "stopping"
        self.emit(f"*** stopping {self.display}"
                  f"{' (started outside the panel)' if adopted else ''} ***")
        timeout = float(APP.get("shutdown_timeout", 300))

        # Preferred: the server's own graceful path. Thanks to the FIFO this
        # is available even for a server an earlier panel started.
        if self.can_send():
            template = self.spec.get("stop_console_command",
                                     "server shutdown {delay}")
            delay = int(APP.get("shutdown_delay", 1))
            try:
                self.send(template.format(delay=delay))
            except (KeyError, IndexError) as exc:
                self.emit(f"*** stop_console_command is not a valid template "
                          f"({exc}) — terminating instead ***")
                self._terminate()
        elif self.spec.get("stop_command"):
            try:
                subprocess.run([resolve_exe(self.spec["stop_command"][0]),
                                *self.spec["stop_command"][1:]], timeout=60,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as exc:                      # noqa: BLE001
                self.emit(f"*** stop command failed: {exc} ***")
        else:
            # On POSIX, emulator cores shut down cleanly on SIGTERM, the
            # only graceful lever over a process we do not own. On Windows
            # there is no such lever, which is why stop_command matters more
            # there.
            self._terminate()

        deadline = time.time() + timeout
        nudge = time.time() + 3
        while time.time() < deadline:
            self.refresh()
            if not self.is_running():
                break
            # A Windows core unblocks its console thread at shutdown by
            # faking an Enter key into its console (CMaNGOS: Master.cpp,
            # WriteConsoleInput). Our server's stdin is a pipe, so that key
            # never arrives and the process sits at "Halting process..."
            # until killed. An empty line does the same job, and a running
            # core ignores empty lines.
            if WINDOWS and self.wants_console and time.time() >= nudge:
                nudge = time.time() + 3
                self.hold("line", "", timeout=1.0)
            time.sleep(0.5)

        self.refresh()
        if self.is_running():
            self.emit("*** graceful stop timed out — "
                      + ("sending Ctrl+Break ***" if WINDOWS else "terminating ***"))
            self._terminate()
            for _ in range(10):
                time.sleep(0.5)
                self.refresh()
                if not self.is_running():
                    break
        self.refresh()
        if self.is_running():
            self.emit("*** still alive — killing ***")
            self._terminate(force=True)
            time.sleep(1)
            self.refresh()

        self.state = "stopped"
        self.started_at = None
        self.adopted_pid = None
        self.retry_pending = False
        self.retries = 0
        return True, "stopped"

    def status(self) -> dict:
        self.refresh()
        running = self.is_running()
        owned = self.owns_process()
        pid = self.proc.pid if owned and self.proc else self.adopted_pid
        uptime = int(time.time() - self.started_at) if owned and self.started_at else 0
        if running and not owned and psutil is not None and pid:
            try:
                uptime = int(time.time() - psutil.Process(pid).create_time())
            except Exception:                              # noqa: BLE001
                uptime = 0
        return {
            "name": self.name,
            "display": self.display,
            "url": self.url,
            "state": self.state if running or self.state == "stopping" else "stopped",
            "running": running,
            "adopted": running and not owned,
            "pid": pid,
            "uptime": uptime,
            "console": self.wants_console,
            "console_ready": self.can_send(),
            "managed": self.managed,
            "error": self.last_error,
        }


# Ordered as declared in the TOML, e.g. database -> auth -> world.
SERVERS: dict[str, Managed] = {
    name: Managed(name, spec)
    for name, spec in CFG.get("servers", {}).items()
    if spec.get("enabled", True)
}
ORDER = list(SERVERS)


def start_all() -> None:
    """Start in order, waiting for each to report ready before the next."""
    for name in ORDER:
        srv = SERVERS[name]
        if srv.is_running() or not srv.managed:
            continue
        srv.retries = 0
        srv.start()
        # Allow for the retry budget as well, or the chain moves on while a
        # server is still between attempts.
        budget = (float(srv.spec.get("retry_delay", 0) or 0)
                  * int(srv.spec.get("max_retries", 0) or 0))
        deadline = time.time() + float(srv.spec.get("ready_timeout", 60.0)) + budget
        while (time.time() < deadline and srv.state == "starting"
               and (srv.is_running() or srv.retry_pending)):
            time.sleep(0.5)

        # Starting a world server whose database just died only buries the
        # real error under a second one. Stop the chain and say so where the
        # user is already looking.
        srv.refresh()
        if not srv.is_running():
            # Let the exit notice land first, so the console reads in order.
            time.sleep(0.7)
            srv.emit(f"*** {srv.display} did not come up — "
                     f"not starting the rest ***")
            for later in ORDER[ORDER.index(name) + 1:]:
                SERVERS[later].emit(f"*** skipped: {srv.display} "
                                    f"did not start ***")
            return


def stop_all() -> None:
    for name in reversed(ORDER):
        if SERVERS[name].is_running() and SERVERS[name].managed:
            SERVERS[name].stop()


# --- database panel --------------------------------------------------------

DB = CFG.get("database", {})
DB_CLIENT = resolve_exe(DB.get("client", ""))
RAW_DB = CFG.get("_raw", {}).get("database", {})


def bots_enabled() -> bool:
    """Whether this realm runs bots, and so whether bot-only views apply.

    Explicit [database].bots wins. Otherwise it is inferred from the pattern:
    a realm that never defined one has nothing to tell bots apart by.
    """
    if "bots" in DB:
        return bool(DB["bots"])
    return bool(str(CFG.get("vars", {}).get("bot_pattern", "")).strip())


BOTS = bots_enabled()


def filter_sql(value) -> str:
    """A filter is either the SQL itself, or a table with sql = '…'."""
    if isinstance(value, dict):
        return str(value.get("sql", ""))
    return str(value)


def needs_bots(value) -> bool:
    """Whether a filter is meaningless without bots.

    Declared per filter rather than guessed from the SQL. Mentioning
    ${bot_pattern} is not the test: an account list that merely excludes bots
    still lists accounts perfectly well on a realm that has none.
    """
    return isinstance(value, dict) and bool(value.get("needs_bots", False))


def visible_filters() -> dict[str, str]:
    """The roster filters this realm should actually offer."""
    return {name: filter_sql(value)
            for name, value in DB.get("filters", {}).items()
            if BOTS or not needs_bots(value)}


def db_probe_port() -> int | None:
    """The port to probe for "is the database up?".

    Explicit [database].port wins. Otherwise borrow the readiness port of the
    managed server named by [database].server, falling back to the first
    managed server that has one — so renaming [servers.mysql] cannot silently
    break the probe.
    """
    if DB.get("port"):
        return int(DB["port"])
    named = DB.get("server")
    specs = CFG.get("servers", {})
    if named and specs.get(named, {}).get("ready_port"):
        return int(specs[named]["ready_port"])
    for spec in specs.values():
        if spec.get("ready_port") and not spec.get("console"):
            return int(spec["ready_port"])
    return None


DB_PORT = db_probe_port()


def db_online() -> bool:
    # With no port to probe we cannot pre-check; let the query itself answer.
    return True if DB_PORT is None else port_open(DB_PORT,
                                                 DB.get("host", "127.0.0.1"))


def db_command(sql: str) -> tuple[list[str], dict[str, str]]:
    """Build the client argv and the extra env for one query.

    Two styles are supported: a --defaults-file (credentials stay in a file
    only the user can read) or explicit host/port/user. The password is only
    ever passed through MYSQL_PWD — never in argv, where every user on the box
    could read it out of /proc.
    """
    cmd = [DB_CLIENT]
    env: dict[str, str] = {}
    if DB.get("defaults_file"):
        cmd.append(f"--defaults-file={os.path.expanduser(DB['defaults_file'])}")
    else:
        if DB.get("socket"):
            cmd += ["--protocol=SOCKET", f"--socket={DB['socket']}"]
        else:
            cmd += [f"--host={DB.get('host', '127.0.0.1')}"]
            if DB.get("port"):
                cmd.append(f"--port={int(DB['port'])}")
        if DB.get("user"):
            cmd.append(f"--user={DB['user']}")
        if DB.get("password"):
            env["MYSQL_PWD"] = str(DB["password"])
    if DB.get("database"):
        cmd.append(f"--database={DB['database']}")
    cmd += ["--batch", "--raw", "-e", sql]
    return cmd, env


def run_query(sql: str) -> dict:
    if not DB.get("enabled", False) or not os.path.isfile(DB_CLIENT):
        return {"error": "database client not configured"}
    if not db_online():
        # Expected whenever the database is simply stopped — not worth
        # surfacing as an error the user can do nothing about.
        return {"offline": True, "columns": [], "rows": []}
    cmd, extra = db_command(sql)
    env = {**os.environ, **extra} if extra else None
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                             env=env)
    except subprocess.TimeoutExpired:
        return {"error": "query timed out"}
    if out.returncode != 0:
        msg = (out.stderr or "query failed").strip().splitlines()[-1][:300]
        # The port was open a moment ago but the server went away mid-query,
        # or is still starting up. Same situation, same quiet handling.
        if any(code in msg for code in ("2002", "2003", "2013")):
            return {"offline": True, "columns": [], "rows": []}
        return {"error": msg}
    rows = [r.split("\t") for r in out.stdout.rstrip("\n").split("\n") if r]
    if not rows:
        return {"columns": [], "rows": []}
    return {"columns": rows[0], "rows": rows[1:]}


def population() -> dict:
    """The one-number online count for the header, from [database].count_query."""
    sql = DB.get("count_query")
    if not sql or not DB.get("enabled", False):
        return {}
    res = run_query(sql)
    if res.get("rows"):
        return {"label": (res["columns"] or ["Online"])[0],
                "value": res["rows"][0][0]}
    return {}


# --- network: who the realm is open to -------------------------------------
#
# The servers themselves usually listen on every interface already. What keeps
# a realm "this PC only" is the address the realm list hands out (127.0.0.1)
# and the firewall. So the toggle rewrites that address through the profile's
# own SQL, and runs the profile's firewall commands — the panel never touches
# the firewall by itself, because doing so needs root and this panel is not.

NET = CFG.get("network", {})
# Substituted into SQL, so it must be an IP literal or a hostname, nothing else.
ADDRESS_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}\Z")  # \Z: no trailing newline


def detect_lan() -> tuple[str, str]:
    """This machine's LAN address and network, from the default route.

    Connecting a UDP socket sends nothing; it only makes the kernel pick the
    source address it would use for the outside world.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))          # TEST-NET-1: never routed
            ip = s.getsockname()[0]
    except OSError:
        return "", ""
    if ip.startswith("127."):
        return "", ""
    subnet = ""
    if not WINDOWS and shutil.which("ip"):
        try:
            out = subprocess.run(["ip", "-o", "-4", "addr", "show"],
                                 capture_output=True, text=True, timeout=5).stdout
            for m in re.finditer(r"inet (\d+\.\d+\.\d+\.\d+/\d+)", out):
                iface = ipaddress.ip_interface(m.group(1))
                if str(iface.ip) == ip:
                    subnet = str(iface.network)
                    break
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    elif WINDOWS and shutil.which("powershell"):
        # The prefix length of the interface holding that address.
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-NetIPAddress -AddressFamily IPv4 -IPAddress '{ip}')"
                 ".PrefixLength"],
                capture_output=True, text=True, timeout=15,
                stdin=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW).stdout.split()
            if out and out[0].isdigit():
                subnet = str(ipaddress.ip_interface(f"{ip}/{out[0]}").network)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return ip, subnet


_LAN_CACHE: tuple[float, tuple[str, str]] = (0.0, ("", ""))


def lan_address() -> tuple[str, str]:
    global _LAN_CACHE
    override = str(NET.get("lan_address", "")).strip()
    # Cached briefly: on Windows the subnet comes from PowerShell, which
    # takes a second or so, and the card is read on every refresh.
    if time.time() - _LAN_CACHE[0] > 30:
        _LAN_CACHE = (time.time(), detect_lan())
    ip, subnet = _LAN_CACHE[1]
    return (override or ip), subnet


def run_hook(key: str, **values: str) -> tuple[int | None, str]:
    """Run one of [network]'s firewall commands; None when it is not set.

    The command is an argv list from the config. Values are substituted per
    argument and never through a shell.
    """
    argv = NET.get(key)
    if not argv:
        return None, ""
    argv = [str(a).format(**values) for a in argv]
    try:
        out = subprocess.run([resolve_exe(argv[0]), *argv[1:]],
                             capture_output=True, text=True, timeout=120,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)
    text = (out.stdout + out.stderr).strip()
    return out.returncode, text[-500:]


def network_state() -> dict:
    if not NET.get("enabled", False):
        return {"enabled": False}
    local = str(NET.get("local_address", "127.0.0.1"))
    lan, subnet = lan_address()
    state = {"enabled": True, "local_address": local, "lan_address": lan,
             "lan_subnet": subnet, "ports": NET.get("ports", [])}

    res = run_query(NET.get("address_query", ""))
    if res.get("offline"):
        state["offline"] = True
    elif res.get("error"):
        state["error"] = res["error"]
    elif res.get("rows"):
        current = res["rows"][0][0]
        state["address"] = current
        state["mode"] = ("local" if current == local
                         else "lan" if lan and current == lan else "other")

    # Exit 0 open, 3 closed; anything else (sudo refusing, helper missing) is
    # unknown rather than "closed", which would be a guess.
    code, _ = run_hook("firewall_status")
    state["firewall"] = ({0: "open", 3: "closed"}.get(code, "unknown")
                         if code is not None else "unmanaged")
    if state["firewall"] in ("unknown", "unmanaged") and NET.get("firewall_hint"):
        try:
            state["firewall_hint"] = str(NET["firewall_hint"]).format(
                subnet=subnet or "<your LAN>/24",
                ports=",".join(str(p) for p in NET.get("ports", [])))
        except (KeyError, IndexError, ValueError):
            state["firewall_hint"] = str(NET["firewall_hint"])
    return state


def set_network(mode: str) -> dict:
    """Open the realm to the LAN, or close it to this PC only.

    Opening: firewall first, so the address is never handed out while the
    ports are still shut. Closing: address first, so nobody new is sent here,
    then the firewall.
    """
    if not NET.get("enabled", False):
        return {"error": "network toggle disabled"}
    if mode not in ("local", "lan"):
        return {"error": "mode must be local or lan"}
    lan, subnet = lan_address()
    if mode == "lan" and not lan:
        return {"error": "no LAN address found — set [network].lan_address"}
    address = lan if mode == "lan" else str(NET.get("local_address", "127.0.0.1"))
    if not ADDRESS_RX.match(address):
        return {"error": f"refusing odd address {address!r}"}

    values = {"address": address, "subnet": subnet}
    notes = []
    if mode == "lan":
        code, out = run_hook("firewall_open", **values)
        if code not in (None, 0):
            hint = network_state().get("firewall_hint", "")
            return {"error": f"firewall not opened, realm left as it was: "
                             f"{out or f'exit {code}'}"
                             + (f" — set the helper up with: {hint}" if hint else "")}

    sql = str(NET.get("address_update", "")).replace("{address}", address)
    res = run_query(sql)
    if res.get("offline"):
        return {"error": "the database is not running — start it first"}
    if res.get("error"):
        return {"error": res["error"]}

    if mode == "local":
        code, out = run_hook("firewall_close", **values)
        if code not in (None, 0):
            notes.append(f"firewall not closed: {out or f'exit {code}'}")
    return {"ok": True, "address": address, "notes": notes}


# --- account transfer --------------------------------------------------------

TR = CFG.get("transfer", {})


def transfer_console():
    """The server pdump commands go to: [transfer].server, else the first
    server with a console."""
    named = TR.get("server")
    if named in SERVERS and SERVERS[named].wants_console:
        return SERVERS[named]
    return next((s for s in SERVERS.values() if s.wants_console), None)


def transfer_dir() -> Path:
    raw = TR.get("dir")
    return (Path(os.path.expanduser(str(raw))) if raw
            else STATE_DIR / "transfers")


TRANSFER = None
if TR.get("enabled", False):
    import wowtransfer
    TRANSFER = wowtransfer.Transfer(TR, run_query, transfer_console, transfer_dir(),
                                    str(CFG.get("realm", {}).get("name", "")))


# --- replacing an out-of-date panel ----------------------------------------
#
# Closing the browser tab does not stop the panel, so after an update the
# launcher used to land on the old process, still serving old code. A launch
# now replaces a panel whose code differs from its own (the game servers do
# not belong to the panel and keep running), unless that panel is busy.

def code_fingerprint() -> str:
    """Hash of the code this process serves, taken once at startup."""
    import hashlib
    h = hashlib.sha256()
    files = sorted(BASE.glob("*.py")) + sorted(
        f for f in (BASE / "static").rglob("*") if f.is_file())
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        files.append(Path(sys.executable))
    for f in files:
        try:
            h.update(f.name.encode() + b"\0" + f.read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:16]


CODE_ID = code_fingerprint()


def panel_busy() -> str:
    """Why this panel should not be replaced right now, or ''."""
    if TRANSFER is not None and TRANSFER.lock.locked():
        return "an account export or import is running"
    moving = [SERVERS[n].display for n in ORDER
              if SERVERS[n].state in ("starting", "stopping")]
    if moving:
        return f"{', '.join(moving)} is starting or stopping"
    return ""


def _panel_pid_on_port(port: int) -> int | None:
    """The pid listening on PORT, for panels too old to report it."""
    if psutil is None:
        return None
    try:
        for c in psutil.net_connections(kind="tcp"):
            if (c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port
                    and c.pid):
                return c.pid
    except (psutil.AccessDenied, OSError):
        pass
    return None


def _is_wowadmin(pid: int) -> bool:
    """Only ever signal a process that is visibly this program."""
    if psutil is None:
        return False
    try:
        proc = psutil.Process(pid)
        if proc.username() != psutil.Process().username():
            return False
        argv = proc.cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return False
    if "--hold" in argv:
        return False
    mine = {os.path.realpath(BASE / "app.py"), os.path.realpath(sys.executable)}
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        return bool(argv) and os.path.realpath(argv[0]) in mine
    return any(os.path.isabs(a) and os.path.realpath(a) in mine
               or a == "app.py" and _cwd_is_base(proc) for a in argv[1:2])


def _cwd_is_base(proc) -> bool:
    try:
        return os.path.realpath(proc.cwd()) == os.path.realpath(BASE)
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return False


def replace_old_panel(url: str, port: int) -> tuple[bool, str]:
    """Stop the panel on URL if it runs other code and is idle.

    Returns (replaced, message). Not replaced means: open the running one."""
    info = None
    try:
        with urllib.request.urlopen(f"{url}/api/version", timeout=3) as resp:
            got = json.load(resp)
            if isinstance(got, dict) and got.get("app") == "wowadmin":
                info = got
    except Exception:                                      # noqa: BLE001
        pass                    # a panel from before /api/version existed
    if info is not None:
        if info.get("code") == CODE_ID:
            return False, "already running this version"
        if info.get("busy"):
            return False, (f"it runs other code but {info['busy']}; "
                           f"reopen the panel once that is done")
        pid = info.get("pid")
    else:
        pid = _panel_pid_on_port(port)
    if not isinstance(pid, int) or pid == os.getpid():
        return False, "it runs other code, but its process could not be found"
    if not _is_wowadmin(pid):
        return False, (f"it runs other code, but pid {pid} is not confirmed "
                       f"as this install's panel" + (" (needs psutil)" if psutil is None else ""))
    try:
        os.kill(pid, signal.SIGTERM)    # no handler: exits, servers keep running
    except OSError as exc:
        return False, f"could not stop pid {pid}: {exc}"
    for _ in range(50):
        try:
            gone = psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            gone = True
        if gone:
            return True, f"stopped the out-of-date panel (pid {pid})"
        time.sleep(0.1)
    return False, f"pid {pid} did not exit"


# --- branding --------------------------------------------------------------

BRAND = CFG.get("branding", {})
# Image assets are resolved by NAME, exactly like editable configs: the browser
# asks for /api/asset?name=logo and the server looks the path up here, so a
# user's artwork can live anywhere without the panel accepting paths.
ASSET_KEYS = ("logo", "banner", "favicon", "apple_icon")
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".svg": "image/svg+xml", ".gif": "image/gif",
        ".ico": "image/x-icon", ".avif": "image/avif"}


def asset_path(name: str) -> Path | None:
    raw = BRAND.get(name) if name in ASSET_KEYS else None
    if not raw:
        return None
    p = Path(os.path.expanduser(str(raw)))
    # A relative setting is relative to the config file, which is where a
    # per-install theme folder naturally sits.
    return p if p.is_absolute() else (CONFIG_PATH.parent / p)


def realm_summary() -> str:
    """The header line, from whichever realm keys the user actually set.

    An explicit [realm].summary wins. Otherwise the pieces present are joined,
    so a core without a separate auth port simply shows one port instead of
    the word "undefined".
    """
    realm = CFG.get("realm", {})
    if realm.get("summary"):
        return str(realm["summary"])
    bits = []
    if realm.get("name"):
        bits.append(str(realm["name"]))
    if realm.get("realm_port"):
        bits.append(f"realm {realm['realm_port']}")
    if realm.get("world_port"):
        bits.append(f"world {realm['world_port']}")
    if realm.get("server_build"):
        bits.append(str(realm["server_build"]))
    return " · ".join(bits)


def branding_payload() -> dict:
    return {
        "title": BRAND.get("title") or CFG.get("realm", {}).get("name")
                 or "wowadmin",
        "logo": "/api/asset?name=logo" if asset_path("logo") else None,
        "logo_alt": BRAND.get("logo_alt", ""),
        "logo_height": BRAND.get("logo_height", 46),
        "banner": "/api/asset?name=banner" if asset_path("banner") else None,
        "banner_opacity": BRAND.get("banner_opacity", 0.30),
        "banner_position": BRAND.get("banner_position", "center 38%"),
        "favicon": "/api/asset?name=favicon" if asset_path("favicon") else None,
        "apple_icon": ("/api/asset?name=apple_icon"
                       if asset_path("apple_icon") else None),
        "theme": BRAND.get("theme", {}),
        "console_hint": BRAND.get("console_hint", ""),
    }


# --- config editor ---------------------------------------------------------

CONFIGS = CFG.get("configs", {})


def config_path(name: str) -> Path | None:
    """Resolve an editable file by NAME only.

    The browser never supplies a path, so there is nothing to traverse: an
    unknown name simply has no entry here.
    """
    if not CONFIGS.get("enabled", False):
        return None
    raw = CONFIGS.get("files", {}).get(name)
    return Path(os.path.expanduser(raw)) if raw else None


def read_config(name: str) -> dict:
    path = config_path(name)
    if path is None:
        return {"error": "unknown or disabled config"}
    if not path.is_file():
        return {"error": f"missing on disk: {path}"}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"error": str(exc)}
    st = path.stat()
    return {"name": name, "path": str(path), "content": text,
            "mtime": int(st.st_mtime), "bytes": st.st_size,
            "syntax": "toml" if path.suffix == ".toml" else "ini"}


def write_config(name: str, content: str, mtime: int | None) -> dict:
    path = config_path(name)
    if path is None:
        return {"error": "unknown or disabled config"}
    if not path.is_file():
        return {"error": f"missing on disk: {path}"}

    # Refuse to clobber an edit made outside the panel since this tab loaded.
    if mtime and int(path.stat().st_mtime) != int(mtime):
        return {"error": "file changed on disk since you opened it — reload first"}

    if CONFIGS.get("backup", True):
        bak = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            shutil.copy2(path, bak)
        except OSError as exc:
            return {"error": f"backup failed, nothing written: {exc}"}

    # Write via a temp file in the same directory, then rename: a crash midway
    # leaves the original intact rather than a half-written config.
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        return {"error": str(exc)}

    return {"ok": True, "mtime": int(path.stat().st_mtime),
            "bytes": path.stat().st_size}


# --- HTTP ------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "wowadmin"

    def log_message(self, *args):        # keep the panel's own console quiet
        pass

    # helpers
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self) -> None:                                   # noqa: N802
        url = urlparse(self.path)
        path, qs = url.path, parse_qs(url.query)

        if path in ("/", "/index.html"):
            f = BASE / "static" / "index.html"
            return self._send(200, f.read_bytes(), "text/html; charset=utf-8")

        if path.startswith("/static/"):
            # Resolve inside static/ and verify containment before reading.
            rel = path[len("/static/"):]
            target = (BASE / "static" / rel).resolve()
            root = (BASE / "static").resolve()
            if not str(target).startswith(str(root) + os.sep) or not target.is_file():
                return self._json({"error": "not found"}, 404)
            ctype = MIME.get(target.suffix, {".css": "text/css",
                             ".js": "text/javascript"}.get(target.suffix,
                             "application/octet-stream"))
            return self._send(200, target.read_bytes(), ctype)

        if path == "/api/asset":
            target = asset_path(qs.get("name", [""])[0])
            if target is None or not target.is_file():
                return self._json({"error": "not found"}, 404)
            return self._send(200, target.read_bytes(),
                              MIME.get(target.suffix.lower(),
                                       "application/octet-stream"))

        if path == "/api/version":
            return self._json({"app": "wowadmin", "pid": os.getpid(),
                               "code": CODE_ID, "busy": panel_busy()})

        if path == "/api/state":
            filters = list(visible_filters())
            default = DB.get("default_filter", "")
            return self._json({
                "servers": [SERVERS[n].status() for n in ORDER],
                "realm": CFG.get("realm", {}),
                "realm_summary": realm_summary(),
                "branding": branding_payload(),
                "population": population(),
                "log_max_lines": MAX_LINES,
                "poll_interval": float(APP.get("poll_interval", 3.0)),
                "db_interval": float(DB.get("interval", 15.0)),
                "filters": filters,
                # Fall back to the first filter if default_filter names one
                # that no longer exists, so a typo cannot blank the panel.
                "default_filter": default if default in filters
                                  else (filters[0] if filters else ""),
            })

        if path == "/api/history":
            name = qs.get("server", [""])[0]
            if name not in SERVERS:
                return self._json({"error": "unknown server"}, 404)
            return self._json({"lines": SERVERS[name].snapshot()})

        if path == "/api/db":
            if not DB.get("enabled", False):
                return self._json({"error": "database panel disabled"}, 400)
            filters = visible_filters()
            want = qs.get("filter", [DB.get("default_filter", "")])[0]
            if want not in filters:
                return self._json({"error": f"unknown filter {want!r}"}, 400)
            return self._json(run_query(filters[want]))

        if path == "/api/configs":
            return self._json({
                "enabled": bool(CONFIGS.get("enabled", False)),
                "files": list(CONFIGS.get("files", {})),
            })

        if path == "/api/config":
            res = read_config(qs.get("name", [""])[0])
            return self._json(res, 200 if "error" not in res else 400)

        if path == "/api/network":
            return self._json(network_state())

        if path == "/api/transfer":
            if TRANSFER is None:
                return self._json({"enabled": False})
            TRANSFER.cleanup()
            out = TRANSFER.ready()
            try:
                out["accounts"] = TRANSFER.accounts()
            except wowtransfer.TransferError as exc:
                out["accounts_error"] = str(exc)
            out["files"] = TRANSFER.exported()
            out["dir"] = str(TRANSFER.dir)
            return self._json(out)

        if path == "/api/transfer/file":
            target = TRANSFER.file_path(qs.get("name", [""])[0]) if TRANSFER else None
            if target is None:
                return self._json({"error": "not found"}, 404)
            body = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", f'attachment; filename="{target.name}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/stream":
            name = qs.get("server", [""])[0]
            if name not in SERVERS:
                return self._json({"error": "unknown server"}, 404)
            return self._stream(SERVERS[name])

        self._json({"error": "not found"}, 404)

    def _stream(self, srv: Managed) -> None:
        """Server-Sent Events: one console line per event."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q = srv.subscribe()
        try:
            while True:
                try:
                    line = q.get(timeout=15)
                    payload = json.dumps({"line": line})
                    self.wfile.write(f"data: {payload}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")   # keep proxies honest
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            srv.unsubscribe(q)

    def do_POST(self) -> None:                                  # noqa: N802
        url = urlparse(self.path)
        # A page on another site can make the browser POST here, but only as a
        # "simple" request: a form or text/plain body. Insisting on JSON forces
        # a CORS preflight, which this server never answers, so only the
        # panel's own page gets through. Matters most for the firewall toggle.
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip()
        if ctype != "application/json":
            return self._json({"error": "expected application/json"}, 415)
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > 40 * 1024 * 1024:
            return self._json({"error": "request too large"}, 413)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "bad json"}, 400)

        path = url.path
        name = body.get("server", "")

        if path == "/api/start-all":
            threading.Thread(target=start_all, daemon=True).start()
            return self._json({"ok": True})
        if path == "/api/stop-all":
            threading.Thread(target=stop_all, daemon=True).start()
            return self._json({"ok": True})

        if path in ("/api/start", "/api/stop", "/api/restart"):
            if name not in SERVERS:
                return self._json({"error": "unknown server"}, 404)
            srv = SERVERS[name]
            if path == "/api/start":
                srv.retries = 0
                ok, msg = srv.start()
            elif path == "/api/stop":
                ok, msg = srv.stop()
            else:
                srv.stop()
                srv.retries = 0
                ok, msg = srv.start()
            return self._json({"ok": ok, "message": msg})

        if path == "/api/network":
            res = set_network(str(body.get("mode", "")))
            return self._json(res, 200 if "error" not in res else 400)

        if path == "/api/config-save":
            res = write_config(body.get("name", ""), body.get("content", ""),
                               body.get("mtime"))
            return self._json(res, 200 if "error" not in res else 400)

        if path.startswith("/api/transfer/"):
            if TRANSFER is None:
                return self._json({"error": "account transfer is not enabled "
                                            "([transfer] in the config)"}, 400)
            try:
                if path == "/api/transfer/export":
                    return self._json(TRANSFER.export(str(body.get("account", ""))))
                if path == "/api/transfer/inspect":
                    try:
                        data = base64.b64decode(str(body.get("data", "")), validate=True)
                    except ValueError:
                        return self._json({"error": "the upload was garbled"}, 400)
                    return self._json(TRANSFER.inspect(data))
                if path == "/api/transfer/import":
                    return self._json(TRANSFER.run_import(str(body.get("token", "")), body))
            except wowtransfer.TransferError as exc:
                return self._json({"error": str(exc)}, 400)
            return self._json({"error": "not found"}, 404)

        if path == "/api/command":
            target = body.get("server") or ""
            srv = SERVERS.get(target) if target in SERVERS else None
            if srv is None or not srv.wants_console:
                srv = next((s for s in SERVERS.values() if s.wants_console), None)
            if srv is None:
                return self._json({"error": "no console-capable server"}, 400)
            ok, msg = srv.send(body.get("command", ""))
            return self._json({"ok": ok, "message": msg})

        self._json({"error": "not found"}, 404)


def resolve_browser(spec: str) -> list[str] | None:
    """Turn the configured browser into an argv prefix, or None if unusable.

    Accepts a bare command on PATH, an absolute path, or either with extra
    arguments. Returning None is the caller's cue to fall back to the default.
    """
    spec = (spec or "").strip()
    if not spec:
        return None
    try:
        parts = shlex.split(spec)
    except ValueError:                       # unbalanced quotes in the TOML
        print(f"browser setting {spec!r} is not parseable — using system default")
        return None
    if not parts:
        return None
    exe = shutil.which(parts[0])
    if not exe:
        cand = os.path.expanduser(parts[0])
        if is_executable(cand):
            exe = cand
    if not exe:
        print(f"browser {parts[0]!r} not found — using system default")
        return None
    return [exe, *parts[1:]]


def open_panel(url: str) -> None:
    """Open the panel, preferring the configured browser."""
    argv = resolve_browser(APP.get("browser", ""))
    if argv:
        try:
            subprocess.Popen([*argv, url], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **SPAWN_KWARGS)
            print(f"opened in {os.path.basename(argv[0])}")
            return
        except OSError as exc:
            print(f"could not launch {argv[0]}: {exc} — using system default")

    # webbrowser honours $BROWSER and then the xdg default.
    try:
        if webbrowser.open(url):
            print("opened in the system default browser")
            return
    except Exception:                                      # noqa: BLE001
        pass
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **SPAWN_KWARGS)
        print("opened via xdg-open")
    else:
        print(f"open {url} manually")


def preflight() -> list[str]:
    """Problems worth naming at startup rather than discovering in the UI."""
    warn = []
    if psutil is None:
        warn.append("psutil is not installed: servers started outside the "
                    "panel will not be detected, and their uptime is unknown")
    if not SERVERS:
        warn.append("no [servers.*] sections are enabled — nothing to manage")
    for srv in SERVERS.values():
        if not srv.managed:
            continue
        if not srv.exe:
            warn.append(f"{srv.name}: no executable configured")
        elif not os.path.isfile(srv.exe):
            warn.append(f"{srv.name}: executable not found: {srv.exe}")
        if srv.spec.get("url") and not srv.url:
            warn.append(f"{srv.name}: url must start with http:// or https://")
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        probe = STATE_DIR / ".writable"
        probe.touch()
        probe.unlink()
    except OSError as exc:
        warn.append(f"log directory is not writable ({STATE_DIR}): {exc} — "
                    f"consoles will be empty. Set [app].log_dir.")
    if DB.get("enabled") and not os.path.isfile(DB_CLIENT):
        warn.append(f"database client not found: {DB_CLIENT or '(unset)'}")
    if DB.get("enabled") and DB.get("defaults_file"):
        # The client's own message for this is "Fatal error in defaults
        # handling. Program aborted", which says nothing about which file.
        df = Path(os.path.expanduser(DB["defaults_file"]))
        if not df.is_file():
            warn.append(f"[database].defaults_file not found: {df}")
        elif df.stat().st_mode & 0o077:
            warn.append(f"{df} is readable by other users; chmod 600 it")
    if DB.get("enabled"):
        declared = DB.get("filters", {})
        pattern = str(CFG.get("vars", {}).get("bot_pattern", ""))
        bot_only = [n for n, v in declared.items() if needs_bots(v)]
        if BOTS and bot_only and not pattern.strip():
            # "LIKE ''" matches nothing and raises no error, so these would
            # quietly come back empty for ever.
            warn.append("bot filters are declared but [vars].bot_pattern is "
                        "empty — they will silently match nothing. Set a "
                        "pattern, or [database].bots = false to hide them.")
        if not BOTS and bot_only:
            warn.append(f"no bots configured — hiding: {', '.join(bot_only)}")
        if declared and not visible_filters():
            warn.append("every roster filter is declared needs_bots and no "
                        "bots are configured — the roster will be empty.")
        for name, value in declared.items():
            if not filter_sql(value).strip():
                warn.append(f"roster filter {name!r} has no sql")
    if DB.get("enabled") and DB.get("password") and not DB.get("defaults_file"):
        warn.append("[database].password sits in this config file; a "
                    "--defaults-file with 0600 permissions is safer")
    if NET.get("enabled"):
        if not DB.get("enabled"):
            warn.append("[network] needs [database] enabled: it reads and sets "
                        "the realm address with SQL")
        for key in ("address_query", "address_update"):
            if not str(NET.get(key, "")).strip():
                warn.append(f"[network].{key} is not set")
        if "{address}" not in str(NET.get("address_update", "{address}")):
            warn.append("[network].address_update has no {address} placeholder")
        for key in ("firewall_open", "firewall_close", "firewall_status"):
            argv = NET.get(key)
            if argv and not isinstance(argv, list):
                warn.append(f"[network].{key} must be a list (an argv)")
    for key in ASSET_KEYS:
        if BRAND.get(key) and not (asset_path(key) or Path()).is_file():
            warn.append(f"branding.{key} not found: {BRAND[key]}")
    for name, raw in CONFIGS.get("files", {}).items():
        if not Path(os.path.expanduser(raw)).is_file():
            warn.append(f"editable config {name!r} not found: {raw}")
    return warn


def main() -> int:
    if OPTS.export or OPTS.import_file:
        import wowtransfer
        url = f"http://{APP.get('bind', '127.0.0.1')}:{int(APP.get('port', 8090))}"
        if APP.get("bind") in (None, "0.0.0.0", "::"):
            url = f"http://127.0.0.1:{int(APP.get('port', 8090))}"
        return wowtransfer.cli(OPTS, url)
    if OPTS.print_config:
        json.dump(CFG, sys.stdout, indent=2, default=str)
        print()
        return 0

    # Unbuffered-ish: started from a .desktop entry or with output redirected,
    # startup warnings must not sit in a buffer until the process exits.
    sys.stdout.reconfigure(line_buffering=True)

    host = APP.get("bind", "127.0.0.1")
    port = int(APP.get("port", 8090))
    if not (BASE / "static" / "index.html").is_file():
        print("static/index.html missing", file=sys.stderr)
        return 1

    # The panel has no authentication: anyone who can reach it can edit server
    # configs and type arbitrary commands into the world console. Binding it
    # off-loopback has to be a deliberate act, not a typo.
    if host not in LOOPBACK and not APP.get("allow_remote_without_auth", False):
        print(f"refusing to bind {host}: this panel has NO authentication.\n"
              f"Reach it remotely over an SSH tunnel:\n"
              f"  ssh -N -L {port}:127.0.0.1:{port} user@host\n"
              f"To bind anyway, set allow_remote_without_auth = true "
              f"under [app].", file=sys.stderr)
        return 2

    httpd, err = None, None
    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        err = exc
        # Almost always another panel already on this port. If it is one of
        # ours, a desktop launch should land on it rather than fail with an
        # error nobody sees (Terminal=false) -- or replace it, if it is still
        # serving code older than this.
        url = f"http://{host}:{port}"
        try:
            with urllib.request.urlopen(f"{url}/api/state", timeout=3) as resp:
                ours = resp.status == 200 and isinstance(json.load(resp), dict)
        except Exception:                                  # noqa: BLE001
            ours = False
        if ours:
            replaced, why = replace_old_panel(url, port)
            print(f"wowadmin is already running on {url}: {why}")
            if replaced:
                for _ in range(50):
                    try:
                        httpd = ThreadingHTTPServer((host, port), Handler)
                        break
                    except OSError as again:
                        err = again
                        time.sleep(0.1)
            if httpd is None and replaced:
                print(f"cannot listen on {host}:{port}: {err}", file=sys.stderr)
                return 2
            if httpd is None:
                if not OPTS.no_browser:
                    open_panel(url)
                return 0
    if httpd is None:
        print(f"cannot listen on {host}:{port}: {err}\n"
              f"Another wowadmin (or something else) may already be there. "
              f"Change [app].port, or stop the other one.", file=sys.stderr)
        return 2
    httpd.daemon_threads = True
    print(f"wowadmin on http://{host}:{port}  (Ctrl-C to stop the panel)")
    print(f"config: {CONFIG_PATH}")
    if SERVERS:
        print(f"managing: {', '.join(SERVERS[n].display for n in ORDER)}")
    for line in preflight():
        print(f"  ! {line}")

    if APP.get("autostart", False):
        threading.Thread(target=start_all, daemon=True).start()

    if not OPTS.no_browser:
        # Slight delay so the listener is accepting before the tab opens.
        threading.Timer(0.8, open_panel, args=(f"http://{host}:{port}",)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down panel (servers are left running)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
