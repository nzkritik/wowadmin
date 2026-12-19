"""The console holder: what a Linux FIFO does for wowadmin, done on Windows.

On Linux a server's console input is a FIFO that outlives the panel. Windows
has nothing like it: a pipe reaches end-of-file when its last writer closes,
so a server whose stdin the panel holds dies with the panel. The holder is a
small process between the two. The panel starts it; it starts the server,
keeps the server's stdin open, and takes requests on a named pipe that any
later panel can connect to. Close the panel and the holder, and so the
server's console, carries on.

It also gives Windows a polite stop. The holder and its server share one
(hidden) console, and the server runs in its own process group, so the holder
can send it Ctrl+Break, which emulator cores handle as "shut down" (CMaNGOS
maps SIGBREAK to a clean stop). Nothing outside that console can.

Requests (multiprocessing.connection, HMAC-authenticated with a per-user key
kept in the panel's state directory):

    ("line", text)   write text and a newline to the server's stdin
    ("break",)       send the server Ctrl+Break
    ("ping",)        -> ("ok", server_pid)

The holder exits with the server's exit code once the server is gone.
Started by app.py as `app.py --hold ...` (or `wowadmin.exe --hold ...` when
frozen); stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from multiprocessing.connection import Client, Listener

WINDOWS = os.name == "nt"


def pipe_address(state_dir: Path, name: str) -> str:
    """The holder's named pipe for one server of one realm.

    Keyed by the state directory, so two realms (two configs) never collide,
    and the same realm always finds the same pipe again.
    """
    tag = hashlib.sha256(str(state_dir.resolve()).lower().encode()).hexdigest()[:12]
    return rf"\\.\pipe\wowadmin-{tag}-{name}"


def auth_key(state_dir: Path) -> bytes:
    """The shared secret for the pipes, created on first use.

    It lives in the user's own state directory (%LOCALAPPDATA% by default),
    which other users cannot read, so only this user's panels can drive the
    holders even though a named pipe itself is visible machine-wide.
    """
    path = state_dir / "holder.key"
    try:
        return path.read_bytes()
    except FileNotFoundError:
        state_dir.mkdir(parents=True, exist_ok=True)
        key = os.urandom(32)
        try:
            with open(path, "xb") as fh:
                fh.write(key)
            return key
        except FileExistsError:            # another panel won the race
            return path.read_bytes()


def call(state_dir: Path, name: str, msg: tuple, timeout: float = 5.0):
    """Send one request to a holder; None when there is no holder to ask."""
    # No os.path.exists() first: stat on a named pipe connects to it, which
    # the holder would see as a failed handshake. A missing pipe fails at
    # once anyway (ERROR_FILE_NOT_FOUND is not one the client retries).
    address = pipe_address(state_dir, name)
    try:
        conn = Client(address, family="AF_PIPE" if WINDOWS else "AF_UNIX",
                      authkey=auth_key(state_dir))
    except (OSError, EOFError):
        return None
    with conn:
        try:
            conn.send(msg)
            if conn.poll(timeout):
                return conn.recv()
        except (OSError, EOFError):
            pass
    return None


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="wowadmin --hold")
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--console", action="store_true",
                    help="give the server a stdin pipe for console commands")
    ap.add_argument("argv", nargs=argparse.REMAINDER)
    opts = ap.parse_args(argv)
    cmd = opts.argv[1:] if opts.argv[:1] == ["--"] else opts.argv
    if not cmd:
        ap.error("no server command after --")
    state_dir = Path(opts.state_dir)

    try:
        listener = Listener(pipe_address(state_dir, opts.name),
                            family="AF_PIPE" if WINDOWS else "AF_UNIX",
                            authkey=auth_key(state_dir))
    except OSError as exc:
        print(f"*** holder: cannot open its pipe: {exc} ***", flush=True)
        return 125

    # stdout is the panel's log file, inherited; the server writes there too.
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0
    try:
        server = subprocess.Popen(
            cmd, cwd=opts.cwd,
            stdin=subprocess.PIPE if opts.console else subprocess.DEVNULL,
            stdout=sys.stdout, stderr=subprocess.STDOUT,
            creationflags=flags)
    except OSError as exc:
        print(f"*** failed to start: {exc} ***", flush=True)
        listener.close()
        return 126
    write_lock = threading.Lock()

    def handle(conn) -> None:
        with conn:
            try:
                msg = conn.recv()
            except (OSError, EOFError):
                return
            reply: tuple = ("error", "unknown request")
            try:
                if msg[0] == "ping":
                    reply = ("ok", server.pid)
                elif msg[0] == "line" and server.stdin:
                    with write_lock:
                        server.stdin.write((str(msg[1]).rstrip("\n") + "\n").encode())
                        server.stdin.flush()
                    reply = ("ok", None)
                elif msg[0] == "line":
                    reply = ("error", "this server has no console")
                elif msg[0] == "break":
                    if WINDOWS:
                        os.kill(server.pid, signal.CTRL_BREAK_EVENT)
                    else:
                        server.send_signal(signal.SIGTERM)
                    reply = ("ok", None)
            except (OSError, ValueError) as exc:
                reply = ("error", str(exc))
            try:
                conn.send(reply)
            except (OSError, EOFError):
                pass

    def serve() -> None:
        while True:
            try:
                conn = listener.accept()
            except (OSError, EOFError):
                # A failed handshake (wrong key) raises here too; keep going
                # unless the listener itself is gone.
                if server.poll() is not None:
                    return
                continue
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    code = server.wait()
    try:
        listener.close()
    except OSError:
        pass
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
