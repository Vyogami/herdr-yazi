"""Unit and PTY integration tests for herdr-yazi."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import pty_session  # noqa: E402


def load_herdr_yazi():
    loader = importlib.machinery.SourceFileLoader(
        "herdr_yazi", str(BIN_DIR / "herdr-yazi")
    )
    spec = importlib.util.spec_from_loader("herdr_yazi", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["herdr_yazi"] = mod
    loader.exec_module(mod)
    return mod


herdr_yazi = load_herdr_yazi()


class TestManifest(unittest.TestCase):
    def test_manifest_entrypoints_exist_and_are_executable(self) -> None:
        manifest = tomllib.loads((ROOT / "herdr-plugin.toml").read_text(encoding="utf-8"))
        self.assertEqual(manifest["id"], "herdr-yazi")
        cmds = (
            [a["command"] for a in manifest.get("actions", [])]
            + [p["command"] for p in manifest.get("panes", [])]
            + [e["command"] for e in manifest.get("events", [])]
            + [s["command"] for s in manifest.get("startup", [])]
        )
        self.assertTrue(cmds)
        for cmd in cmds:
            self.assertIn("/", cmd[0])
            target = ROOT / cmd[0]
            self.assertTrue(target.is_file(), f"missing {target}")
            self.assertTrue(os.access(target, os.X_OK), f"not executable: {target}")


class TestLayoutAndWidth(unittest.TestCase):
    def test_guillotine_partition_three_panes(self) -> None:
        rects = [
            herdr_yazi.PaneRect("p1", 0, 0, 40, 100),
            herdr_yazi.PaneRect("p2", 40, 0, 60, 30),
            herdr_yazi.PaneRect("p3", 40, 30, 60, 70),
        ]
        anchor, steps = herdr_yazi.partition_rects(rects)
        self.assertEqual(anchor, "p1")
        self.assertEqual(len(steps), 2)

    def test_sidebar_width_share_uses_width_and_height(self) -> None:
        layout = {
            "area": {"x": 0, "y": 0, "width": 160, "height": 44},
            "panes": [
                {"pane_id": "p1", "rect": {"x": 0, "y": 0, "width": 100, "height": 44}},
                {"pane_id": "p2", "rect": {"x": 100, "y": 0, "width": 60, "height": 44}},
            ],
        }
        share = herdr_yazi.sidebar_width_share(layout, "p2")
        self.assertAlmostEqual(share or 0.0, 60 / 160)

    def test_sidebar_width_share_none_when_not_full_height(self) -> None:
        layout = {
            "area": {"x": 0, "y": 0, "width": 160, "height": 44},
            "panes": [
                {"pane_id": "p2", "rect": {"x": 100, "y": 22, "width": 60, "height": 22}},
            ],
        }
        self.assertIsNone(herdr_yazi.sidebar_width_share(layout, "p2"))


class TestEventCleanup(unittest.TestCase):
    def test_tab_and_workspace_closed_cleanup(self) -> None:
        old_state = os.environ.get("HERDR_PLUGIN_STATE_DIR")
        old_event = os.environ.get("HERDR_PLUGIN_EVENT_JSON")
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["HERDR_PLUGIN_STATE_DIR"] = tmp
            sdir = Path(tmp)
            (sdir / "sockets").mkdir()
            (sdir / "tabs").mkdir()

            p1 = subprocess.Popen(["sleep", "30"])
            p2 = subprocess.Popen(["sleep", "30"])
            try:
                (sdir / "sockets" / "w9__t1.pid").write_text(f"{p1.pid}\n", encoding="utf-8")
                (sdir / "sockets" / "w9__t1.sock").write_text("", encoding="utf-8")
                (sdir / "tabs" / "w9__t1.json").write_text("{}", encoding="utf-8")

                (sdir / "sockets" / "w9__t2.pid").write_text(f"{p2.pid}\n", encoding="utf-8")
                (sdir / "sockets" / "w9__t2.sock").write_text("", encoding="utf-8")
                (sdir / "tabs" / "w9__t2.json").write_text("{}", encoding="utf-8")

                os.environ["HERDR_PLUGIN_EVENT_JSON"] = json.dumps(
                    {
                        "event": "tab_closed",
                        "data": {"type": "tab_closed", "tab_id": "w9:t1", "workspace_id": "w9"},
                    }
                )
                self.assertEqual(herdr_yazi.cmd_on_event(), 0)
                p1.wait(timeout=3)
                self.assertFalse((sdir / "sockets" / "w9__t1.sock").exists())
                self.assertTrue((sdir / "sockets" / "w9__t2.sock").exists())

                os.environ["HERDR_PLUGIN_EVENT_JSON"] = json.dumps(
                    {
                        "event": "workspace_closed",
                        "data": {"type": "workspace_closed", "workspace_id": "w9"},
                    }
                )
                self.assertEqual(herdr_yazi.cmd_on_event(), 0)
                p2.wait(timeout=3)
                self.assertFalse((sdir / "sockets" / "w9__t2.sock").exists())
                self.assertFalse((sdir / "tabs" / "w9__t2.json").exists())
            finally:
                for p in (p1, p2):
                    if p.poll() is None:
                        p.kill()
                        p.wait()
                if old_state is None:
                    os.environ.pop("HERDR_PLUGIN_STATE_DIR", None)
                else:
                    os.environ["HERDR_PLUGIN_STATE_DIR"] = old_state
                if old_event is None:
                    os.environ.pop("HERDR_PLUGIN_EVENT_JSON", None)
                else:
                    os.environ["HERDR_PLUGIN_EVENT_JSON"] = old_event


class TestPtySession(unittest.TestCase):
    def test_mode_tracker_replays_active_modes(self) -> None:
        tracker = pty_session.TerminalModeTracker()
        tracker.feed(b"\x1b[?1049h\x1b[?2004h\x1b[?25l\x1b[>29u\x1b[?25h")
        replay = tracker.replay_bytes()
        self.assertTrue(replay.startswith(b"\x1b[?1049h"))
        self.assertIn(b"\x1b[?2004h", replay)
        self.assertIn(b"\x1b[?25h", replay)
        self.assertIn(b"\x1b[>29u", replay)

    def test_frame_roundtrip_and_detach_reattach(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock = Path(tmp) / "pty.sock"
            pidf = Path(tmp) / "pty.pid"
            pty_session.spawn_detached_server(
                sock,
                pidf,
                tmp,
                ["sh", "-c", "stty raw -echo; printf '\\033[?1049hREADY\\n'; head -c 1 >/dev/null"],
            )
            for _ in range(100):
                if sock.exists():
                    break
                time.sleep(0.02)
            self.assertTrue(sock.exists())

            def connect(rows: int, cols: int) -> tuple[socket.socket, bytes]:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(sock))
                s.sendall(
                    pty_session.pack_frame(
                        pty_session.MSG_RESIZE, struct.pack("!HHHH", rows, cols, 0, 0)
                    )
                )
                s.setblocking(False)
                buf = bytearray()
                out = bytearray()
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline:
                    r, _, _ = select.select([s], [], [], 0.05)
                    if r:
                        chunk = s.recv(65536)
                        if not chunk:
                            break
                        buf.extend(chunk)
                        while True:
                            frame = pty_session.recv_exact_frame_from_buf(buf)
                            if frame is None:
                                break
                            if frame[0] == pty_session.MSG_OUTPUT:
                                out.extend(frame[1])
                return s, bytes(out)

            c1, c2 = None, None
            try:
                c1, out1 = connect(30, 80)
                self.assertIn(b"READY", out1)
                c1.close()
                c1 = None
                time.sleep(0.05)
                self.assertTrue(pty_session.is_socket_alive(sock))

                c2, out2 = connect(30, 80)
                self.assertIn(b"\x1b[?1049h", out2)
                # Sending 1 byte finishes `head -c 1` and cleans up daemon socket + pidfile.
                c2.sendall(pty_session.pack_frame(pty_session.MSG_INPUT, b"q"))
                for _ in range(100):
                    if not sock.exists():
                        break
                    time.sleep(0.02)
                c2.close()
                c2 = None
                self.assertFalse(sock.exists())
                self.assertFalse(pidf.exists())
            finally:
                for conn in (c1, c2):
                    if conn is not None:
                        conn.close()
                if pidf.exists():
                    try:
                        os.kill(int(pidf.read_text(encoding="utf-8").strip()), 15)
                    except (OSError, ValueError):
                        pass


if __name__ == "__main__":
    unittest.main()
