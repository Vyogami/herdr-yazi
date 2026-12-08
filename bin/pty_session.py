#!/usr/bin/env python3
"""Transparent PTY attach/detach server and client for herdr-yazi.

Passes raw bytes (including Kitty graphics protocol sequences) straight between
the child PTY and the attached Herdr pane client, while keeping the child
process alive across pane closes until the child itself exits (e.g. `q`).
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import os
import pty
import re
import selectors
import signal
import socket
import struct
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path

MSG_OUTPUT = ord("O")
MSG_INPUT = ord("I")
MSG_RESIZE = ord("R")

CSI_PRIVATE_MODE_RE = re.compile(rb"\x1b\[\?([0-9;]+)([hl])")
CSI_KITTY_KBD_PUSH_RE = re.compile(rb"\x1b\[>([0-9]*)u")
CSI_KITTY_KBD_SET_RE = re.compile(rb"\x1b\[=([0-9;]+)u")
CSI_KITTY_KBD_POP_RE = re.compile(rb"\x1b\[<([0-9]*)u")

# DEC private modes replayed to a newly-attached fresh Herdr pane runtime.
REPLAYABLE_DEC_MODES = {
    25,    # DECTCEM cursor visibility
    1000,  # X10/VT200 mouse click
    1002,  # cell motion mouse
    1003,  # all motion mouse
    1004,  # focus events
    1006,  # SGR extended mouse
    1049,  # alt screen buffer + save cursor
    2004,  # bracketed paste
    2031,  # color scheme updates
    5522,  # yazi mode
}


def pack_frame(msg_type: int, payload: bytes) -> bytes:
    """Encode one length-prefixed protocol frame."""
    return struct.pack("!BI", msg_type, len(payload)) + payload


def send_all(sock: socket.socket, data: bytes) -> None:
    """Write the full byte buffer to a socket."""
    view = memoryview(data)
    while view:
        try:
            written = sock.send(view)
            if written == 0:
                raise BrokenPipeError("socket closed")
            view = view[written:]
        except BlockingIOError:
            sel = selectors.DefaultSelector()
            sel.register(sock, selectors.EVENT_WRITE)
            sel.select()
            sel.close()


def recv_exact_frame_from_buf(buf: bytearray) -> tuple[int, bytes] | None:
    """Pop one frame from buf if complete, else return None."""
    if len(buf) < 5:
        return None
    msg_type, length = struct.unpack("!BI", buf[:5])
    if len(buf) < 5 + length:
        return None
    payload = bytes(buf[5 : 5 + length])
    del buf[: 5 + length]
    return msg_type, payload


class TerminalModeTracker:
    """Track active DEC private modes and Kitty keyboard state from child output."""

    def __init__(self) -> None:
        self.dec_modes: dict[int, bool] = {}
        self.kitty_stack: list[bytes] = []
        self.tail = b""

    def feed(self, chunk: bytes) -> None:
        data = self.tail + chunk
        last_esc = data.rfind(b"\x1b")
        if last_esc != -1 and len(data) - last_esc < 32:
            tail_candidate = data[last_esc:]
            if not any(b in tail_candidate[1:] for b in b"hlum\\\x07"):
                self.tail = tail_candidate
                data = data[:last_esc]
            else:
                self.tail = b""
        else:
            self.tail = b""

        for match in CSI_PRIVATE_MODE_RE.finditer(data):
            enabled = match.group(2) == b"h"
            for raw_num in match.group(1).split(b";"):
                if raw_num.isdigit():
                    num = int(raw_num)
                    if num in REPLAYABLE_DEC_MODES:
                        self.dec_modes[num] = enabled

        for match in CSI_KITTY_KBD_PUSH_RE.finditer(data):
            self.kitty_stack.append(match.group(0))

        for match in CSI_KITTY_KBD_SET_RE.finditer(data):
            if self.kitty_stack:
                self.kitty_stack[-1] = match.group(0)
            else:
                self.kitty_stack.append(match.group(0))

        for match in CSI_KITTY_KBD_POP_RE.finditer(data):
            raw = match.group(1)
            count = int(raw) if raw.isdigit() else 1
            for _ in range(min(count, len(self.kitty_stack))):
                self.kitty_stack.pop()

    def replay_bytes(self) -> bytes:
        parts: list[bytes] = []
        if self.dec_modes.get(1049):
            parts.append(b"\x1b[?1049h")
        for mode, enabled in self.dec_modes.items():
            if mode == 1049:
                continue
            suffix = b"h" if enabled else b"l"
            parts.append(f"\x1b[?{mode}".encode("ascii") + suffix)
        parts.extend(self.kitty_stack)
        parts.append(b"\x1b[2J\x1b[H")
        return b"".join(parts)


def set_winsize(fd: int, rows: int, cols: int, xpixel: int, ypixel: int) -> None:
    """Apply TIOCSWINSZ to a TTY/PTY fd."""
    packed = struct.pack("HHHH", max(1, rows), max(1, cols), xpixel, ypixel)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


def get_winsize(fd: int) -> tuple[int, int, int, int]:
    """Read (rows, cols, xpixel, ypixel) from a TTY fd."""
    try:
        raw = fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\x00" * 8)
        return struct.unpack("HHHH", raw)
    except OSError:
        return (24, 80, 0, 0)


def write_all_fd(fd: int, data: bytes) -> None:
    """Write all bytes to a file descriptor, handling partial writes."""
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
            view = view[written:]
        except BlockingIOError:
            sel = selectors.DefaultSelector()
            sel.register(fd, selectors.EVENT_WRITE)
            sel.select()
            sel.close()


def cleanup_paths(sock_path: Path, pid_path: Path | None) -> None:
    for path in (sock_path, pid_path):
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def wait_initial_client(
    server: socket.socket, timeout: float = 2.0
) -> tuple[socket.socket | None, tuple[int, int, int, int], bytearray]:
    """Wait briefly for the first client and its initial resize frame before spawning yazi."""
    default_size = (24, 80, 0, 0)
    sel = selectors.DefaultSelector()
    sel.register(server, selectors.EVENT_READ, data="accept")
    conn: socket.socket | None = None
    buf = bytearray()
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            remaining = max(0.01, deadline - time.monotonic())
            events = sel.select(timeout=remaining)
            if not events:
                break
            for key, _ in events:
                if key.data == "accept":
                    accepted, _ = server.accept()
                    accepted.setblocking(False)
                    if conn is not None:
                        try:
                            sel.unregister(conn)
                        except Exception:
                            pass
                        try:
                            conn.close()
                        except OSError:
                            pass
                        buf.clear()
                    conn = accepted
                    sel.register(conn, selectors.EVENT_READ, data="client")
                elif key.data == "client" and conn is not None:
                    try:
                        chunk = conn.recv(4096)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        # Ignore empty probe connections and keep waiting.
                        try:
                            sel.unregister(conn)
                        except Exception:
                            pass
                        try:
                            conn.close()
                        except OSError:
                            pass
                        conn = None
                        buf.clear()
                        continue
                    buf.extend(chunk)
                    frame = recv_exact_frame_from_buf(buf)
                    if frame is not None:
                        msg_type, payload = frame
                        if msg_type == MSG_RESIZE and len(payload) == 8:
                            rows, cols, xp, yp = struct.unpack("!HHHH", payload)
                            return conn, (max(1, rows), max(1, cols), xp, yp), buf
                        buf = bytearray(pack_frame(msg_type, payload)) + buf
                        return conn, default_size, buf
    finally:
        sel.close()
    return conn, default_size, buf


def run_server(args: argparse.Namespace) -> int:
    sock_path = Path(args.sock)
    pid_path = Path(args.pid_file) if args.pid_file else None
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_sock_path = sock_path.with_name(f".{sock_path.name}.tmp.{os.getpid()}")
    for path in (sock_path, tmp_sock_path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(tmp_sock_path))
    server.listen(2)
    server.setblocking(False)
    os.replace(tmp_sock_path, sock_path)

    if pid_path is not None:
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    # Wait for the launching client so yazi spawns at the exact final pane size
    # and its terminal probes reach the live Herdr pane immediately.
    client, initial_size, client_buf = wait_initial_client(server)

    # Sync pipe ensures master_fd has TIOCSWINSZ applied before child execs.
    sync_r, sync_w = os.pipe()
    child_pid, master_fd = pty.fork()
    if child_pid == 0:
        os.close(sync_w)
        server.close()
        if client is not None:
            client.close()
        os.read(sync_r, 1)
        os.close(sync_r)
        if args.cwd:
            try:
                os.chdir(args.cwd)
            except OSError:
                pass
        os.execvp(args.command[0], args.command)
        os._exit(127)

    os.close(sync_r)
    set_winsize(master_fd, *initial_size)
    os.write(sync_w, b"1")
    os.close(sync_w)

    os.set_blocking(master_fd, False)
    tracker = TerminalModeTracker()
    current_size = initial_size
    connection_num = 1 if client is not None else 0
    needs_reattach_replay = False
    shutting_down = False

    def drop_client() -> None:
        nonlocal client, client_buf, needs_reattach_replay
        if client is not None:
            try:
                sel.unregister(client)
            except Exception:
                pass
            try:
                client.close()
            except OSError:
                pass
            client = None
            client_buf.clear()
            needs_reattach_replay = False

    def terminate_child(_signum: int, _frame: object) -> None:
        nonlocal shutting_down
        shutting_down = True

    signal.signal(signal.SIGTERM, terminate_child)
    signal.signal(signal.SIGINT, terminate_child)

    sel = selectors.DefaultSelector()
    sel.register(server, selectors.EVENT_READ, data="accept")
    sel.register(master_fd, selectors.EVENT_READ, data="pty")
    if client is not None:
        sel.register(client, selectors.EVENT_READ, data="client")

    def process_client_buf() -> None:
        nonlocal current_size, needs_reattach_replay
        while True:
            frame = recv_exact_frame_from_buf(client_buf)
            if frame is None:
                break
            msg_type, payload = frame
            if msg_type == MSG_INPUT:
                write_all_fd(master_fd, payload)
            elif msg_type == MSG_RESIZE and len(payload) == 8:
                rows, cols, xp, yp = struct.unpack("!HHHH", payload)
                new_size = (max(1, rows), max(1, cols), xp, yp)
                if needs_reattach_replay and client is not None:
                    replay = tracker.replay_bytes()
                    if replay:
                        send_all(client, pack_frame(MSG_OUTPUT, replay))
                    if new_size[:2] == current_size[:2]:
                        # Force SIGWINCH delivery when pane dimensions match previous attach.
                        nudge_cols = new_size[1] - 1 if new_size[1] > 1 else new_size[1] + 1
                        set_winsize(master_fd, new_size[0], nudge_cols, xp, yp)
                        time.sleep(0.01)
                    needs_reattach_replay = False
                set_winsize(master_fd, *new_size)
                try:
                    pgid = os.tcgetpgrp(master_fd)
                    os.killpg(pgid, signal.SIGWINCH)
                except OSError:
                    try:
                        os.kill(child_pid, signal.SIGWINCH)
                    except OSError:
                        pass
                current_size = new_size

    exit_code = 0
    try:
        if client is not None and client_buf:
            process_client_buf()

        while not shutting_down:
            try:
                waited_pid, status = os.waitpid(child_pid, os.WNOHANG)
                if waited_pid == child_pid:
                    exit_code = os.waitstatus_to_exitcode(status)
                    break
            except ChildProcessError:
                break

            events = sel.select(timeout=0.5)
            for key, _ in events:
                tag = key.data
                if tag == "accept":
                    conn, _ = server.accept()
                    conn.setblocking(False)
                    drop_client()
                    client = conn
                    connection_num += 1
                    needs_reattach_replay = connection_num > 1
                    sel.register(client, selectors.EVENT_READ, data="client")

                elif tag == "pty":
                    try:
                        chunk = os.read(master_fd, 65536)
                    except OSError as err:
                        if err.errno in (errno.EIO, errno.EBADF):
                            chunk = b""
                        elif err.errno == errno.EAGAIN:
                            continue
                        else:
                            raise
                    if not chunk:
                        shutting_down = True
                        break
                    tracker.feed(chunk)
                    if client is not None:
                        try:
                            send_all(client, pack_frame(MSG_OUTPUT, chunk))
                        except OSError:
                            drop_client()

                elif tag == "client":
                    assert client is not None
                    try:
                        chunk = client.recv(65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        drop_client()
                        continue
                    if not chunk:
                        drop_client()
                        continue
                    client_buf.extend(chunk)
                    try:
                        process_client_buf()
                    except OSError:
                        drop_client()
    finally:
        drop_client()
        sel.close()
        try:
            os.close(master_fd)
        except OSError:
            pass
        if shutting_down:
            try:
                os.killpg(child_pid, signal.SIGTERM)
            except OSError:
                try:
                    os.kill(child_pid, signal.SIGTERM)
                except OSError:
                    pass
            try:
                os.waitpid(child_pid, 0)
            except ChildProcessError:
                pass
        try:
            server.close()
        except OSError:
            pass
        cleanup_paths(sock_path, pid_path)

    return exit_code


def is_socket_alive(sock_path: Path) -> bool:
    """Return True if a PTY daemon is currently listening on sock_path."""
    if not sock_path.exists():
        return False
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(sock_path))
        return True
    except OSError:
        return False
    finally:
        try:
            probe.close()
        except OSError:
            pass


def gui_session_env() -> dict[str, str]:
    """Hydrate GUI display env vars when herdr server started from a tty."""
    keys = (
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_CURRENT_DESKTOP",
        "XDG_SESSION_TYPE",
        "XDG_SESSION_DESKTOP",
        "XDG_MENU_PREFIX",
        "GNOME_SETUP_DISPLAY",
        "QT_IM_MODULE",
    )
    env = dict(os.environ)
    missing = [k for k in keys if not env.get(k) or (k == "XDG_SESSION_TYPE" and env.get(k) == "tty")]
    if missing:
        try:
            out = subprocess.check_output(
                ["systemctl", "--user", "show-environment"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            )
            systemd_env: dict[str, str] = {}
            for line in out.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    systemd_env[k] = v
            for k in missing:
                if systemd_env.get(k):
                    env[k] = systemd_env[k]
        except Exception:
            pass
    return env


def spawn_detached_server(
    sock_path: Path, pid_path: Path, cwd: str | None, command: list[str]
) -> None:
    """Start the PTY daemon detached from the current pane's controlling TTY."""
    cmd = [
        sys.executable,
        os.path.abspath(__file__),
        "serve",
        "--sock",
        str(sock_path),
        "--pid-file",
        str(pid_path),
    ]
    if cwd:
        cmd.extend(["--cwd", cwd])
    cmd.append("--")
    cmd.extend(command)

    subprocess.Popen(
        cmd,
        env=gui_session_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def run_client(args: argparse.Namespace) -> int:
    sock_path = Path(args.sock)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(sock_path))
    sock.setblocking(False)

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    is_tty = os.isatty(stdin_fd)
    old_termios = termios.tcgetattr(stdin_fd) if is_tty else None

    resize_pending = False

    def on_sigwinch(_signum: int, _frame: object) -> None:
        nonlocal resize_pending
        resize_pending = True

    signal.signal(signal.SIGWINCH, on_sigwinch)

    def send_resize() -> None:
        rows, cols, xp, yp = get_winsize(stdin_fd)
        send_all(sock, pack_frame(MSG_RESIZE, struct.pack("!HHHH", rows, cols, xp, yp)))

    if is_tty:
        tty.setraw(stdin_fd)

    os.set_blocking(stdin_fd, False)
    sel = selectors.DefaultSelector()
    sel.register(stdin_fd, selectors.EVENT_READ, data="stdin")
    sel.register(sock, selectors.EVENT_READ, data="sock")

    sock_buf = bytearray()
    try:
        send_resize()
        while True:
            if resize_pending:
                resize_pending = False
                send_resize()
            try:
                events = sel.select(timeout=0.2)
            except InterruptedError:
                continue

            for key, _ in events:
                if key.data == "stdin":
                    try:
                        data = os.read(stdin_fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        return 0
                    if not data:
                        return 0
                    send_all(sock, pack_frame(MSG_INPUT, data))

                elif key.data == "sock":
                    try:
                        data = sock.recv(65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        return 0
                    if not data:
                        return 0
                    sock_buf.extend(data)
                    while True:
                        frame = recv_exact_frame_from_buf(sock_buf)
                        if frame is None:
                            break
                        msg_type, payload = frame
                        if msg_type == MSG_OUTPUT and payload:
                            write_all_fd(stdout_fd, payload)
    except (BrokenPipeError, OSError):
        return 0
    finally:
        sel.close()
        if old_termios is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_termios)
            except OSError:
                pass
        try:
            sock.close()
        except OSError:
            pass
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Transparent PTY attach/detach helper")
    sub = parser.add_subparsers(dest="mode", required=True)

    serve_p = sub.add_parser("serve")
    serve_p.add_argument("--sock", required=True)
    serve_p.add_argument("--pid-file", default="")
    serve_p.add_argument("--cwd", default="")
    serve_p.add_argument("command", nargs=argparse.REMAINDER)

    client_p = sub.add_parser("client")
    client_p.add_argument("--sock", required=True)

    args = parser.parse_args()
    if args.mode == "serve":
        cmd = list(args.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            print("serve requires a command after --", file=sys.stderr)
            return 2
        args.command = cmd
        return run_server(args)
    return run_client(args)


if __name__ == "__main__":
    raise SystemExit(main())
