#!/usr/bin/env python3
"""Herdr plugin controller for a full-height toggleable yazi right sidebar.

- `Ctrl+y` (via `toggle` action) opens or hides the yazi right sidebar.
- Hiding via `toggle` closes only the Herdr pane while keeping the underlying
  `yazi` PTY daemon alive per tab (preserving tabs, selections, filters,
  scroll position, hovered entry, and cwd).
- Pressing `q` inside `yazi` exits `yazi`, terminates the tab's PTY daemon, and
  closes the pane so the next `Ctrl+y` starts fresh at the focused pane's cwd.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from pty_session import is_socket_alive, run_client, spawn_detached_server

PLUGIN_ID = os.environ.get("HERDR_PLUGIN_ID", "herdr-yazi")
MIN_SIDEBAR_SHARE = 0.15
MAX_SIDEBAR_SHARE = 0.80
READY_POLL_TIMEOUT_S = 2.0
SOCKET_WAIT_TIMEOUT_S = 3.0
GUILLOTINE_GAP = 2


def state_dir() -> Path:
    raw = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    if raw:
        return Path(raw)
    return Path.home() / ".local" / "state" / "herdr-yazi"


def resolve_herdr_bin() -> str:
    """Return a working herdr binary path, falling back if HERDR_BIN_PATH is stale."""
    candidate = os.environ.get("HERDR_BIN_PATH", "")
    if candidate and os.access(candidate, os.X_OK):
        return candidate
    return shutil.which("herdr-fast") or shutil.which("herdr") or "herdr"


def herdr_json(*args: str) -> dict:
    """Run a herdr CLI command and decode its JSON output."""
    proc = subprocess.run(
        [resolve_herdr_bin(), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def herdr_run(*args: str) -> None:
    subprocess.run(
        [resolve_herdr_bin(), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def tab_key(tab_id: str) -> str:
    """Encode `workspace:tab` into a collision-free filename stem."""
    return tab_id.replace(":", "__")


def tab_state_path(tab_id: str) -> Path:
    return state_dir() / "tabs" / f"{tab_key(tab_id)}.json"


def socket_path(tab_id: str) -> Path:
    return state_dir() / "sockets" / f"{tab_key(tab_id)}.sock"


def pid_path(tab_id: str) -> Path:
    return state_dir() / "sockets" / f"{tab_key(tab_id)}.pid"


def sidebar_size_path() -> Path:
    return state_dir() / "sidebar-size"


def load_sidebar_share() -> float | None:
    try:
        val = float(sidebar_size_path().read_text(encoding="utf-8").strip())
        if MIN_SIDEBAR_SHARE <= val <= MAX_SIDEBAR_SHARE:
            return val
    except (OSError, ValueError):
        pass
    return None


def save_sidebar_share(share: float) -> None:
    clamped = max(MIN_SIDEBAR_SHARE, min(MAX_SIDEBAR_SHARE, share))
    path = sidebar_size_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{clamped:.4f}\n", encoding="utf-8")


def load_tab_state(tab_id: str) -> dict:
    path = tab_state_path(tab_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_tab_state(tab_id: str, data: dict) -> None:
    path = tab_state_path(tab_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def remove_tab_state(tab_id: str) -> None:
    try:
        tab_state_path(tab_id).unlink(missing_ok=True)
    except OSError:
        pass


@dataclass(frozen=True)
class PaneRect:
    pane_id: str
    x: int
    y: int
    w: int
    h: int


@dataclass(frozen=True)
class MoveStep:
    pane: str
    direction: str  # "right" or "down"
    target: str
    ratio: float


def find_guillotine_cut(
    rects: list[PaneRect], lo: int, hi: int, vertical: bool
) -> int | None:
    start = (lambda r: r.x) if vertical else (lambda r: r.y)
    extent = (lambda r: r.w) if vertical else (lambda r: r.h)
    end = lambda r: start(r) + extent(r)

    edges = sorted({end(r) for r in rects if lo + GUILLOTINE_GAP < end(r) < hi - GUILLOTINE_GAP})
    for cut_pos in edges:
        before = [r for r in rects if end(r) <= cut_pos]
        after = [r for r in rects if end(r) > cut_pos]
        if not before or not after:
            continue
        if min(start(r) for r in after) >= max(end(r) for r in before):
            return cut_pos
    return None


def partition_rects(rects: list[PaneRect]) -> tuple[str, list[MoveStep]]:
    """Compute a guillotine rebuild plan `(anchor_pane, move_steps)`."""
    if len(rects) == 1:
        return rects[0].pane_id, []

    x0 = min(r.x for r in rects)
    y0 = min(r.y for r in rects)
    x1 = max(r.x + r.w for r in rects)
    y1 = max(r.y + r.h for r in rects)

    for direction, lo, hi, vertical in (
        ("right", x0, x1, True),
        ("down", y0, y1, False),
    ):
        cut_pos = find_guillotine_cut(rects, lo, hi, vertical)
        if cut_pos is None:
            continue
        start = (lambda r: r.x) if vertical else (lambda r: r.y)
        extent = (lambda r: r.w) if vertical else (lambda r: r.h)
        first = [r for r in rects if start(r) + extent(r) <= cut_pos]
        second = [r for r in rects if start(r) + extent(r) > cut_pos]
        first_head, first_steps = partition_rects(first)
        second_head, second_steps = partition_rects(second)
        ratio = (cut_pos - lo) / max(1, hi - lo)
        steps = [
            MoveStep(pane=second_head, direction=direction, target=first_head, ratio=ratio),
            *first_steps,
            *second_steps,
        ]
        return first_head, steps

    raise ValueError(f"layout is not guillotine-partitionable ({len(rects)} rects)")


def sidebar_width_share(layout: dict, sidebar_pane: str) -> float | None:
    area = layout.get("area") or {}
    area_w = int(area.get("width", 0))
    area_h = int(area.get("height", 0))
    area_y = int(area.get("y", 0))
    if area_w <= 0 or area_h <= 0:
        return None
    for entry in layout.get("panes", []):
        if entry.get("pane_id") != sidebar_pane:
            continue
        rect = entry.get("rect") or {}
        w = int(rect.get("width", rect.get("w", 0)))
        h = int(rect.get("height", rect.get("h", 0)))
        y = int(rect.get("y", -1))
        if y == area_y and h == area_h and 0 < w < area_w:
            return w / area_w
    return None


def restore_sidebar_width(tab_id: str, sidebar_pane: str, target_share: float) -> None:
    try:
        snapshot = herdr_json("api", "snapshot")["result"]["snapshot"]
    except Exception:
        return
    layout = next((l for l in snapshot.get("layouts", []) if l.get("tab_id") == tab_id), None)
    if not layout:
        return
    current = sidebar_width_share(layout, sidebar_pane)
    if current is None:
        return
    delta = target_share - current
    if abs(delta) < 0.01:
        return
    direction = "left" if delta > 0 else "right"
    try:
        herdr_run(
            "pane",
            "resize",
            "--pane",
            sidebar_pane,
            "--direction",
            direction,
            "--amount",
            f"{abs(delta):.4f}",
        )
    except subprocess.CalledProcessError:
        pass


def resolve_context(snapshot: dict) -> tuple[str, str, str, str]:
    """Return `(workspace_id, tab_id, focused_pane_id, cwd)`."""
    ctx = {}
    raw_ctx = os.environ.get("HERDR_PLUGIN_CONTEXT_JSON", "")
    if raw_ctx:
        try:
            ctx = json.loads(raw_ctx)
        except ValueError:
            ctx = {}

    workspace_id = (
        os.environ.get("HERDR_WORKSPACE_ID")
        or ctx.get("workspace_id")
        or snapshot.get("focused_workspace_id")
        or ""
    )
    focused_pane_id = (
        os.environ.get("HERDR_PANE_ID")
        or ctx.get("pane_id")
        or (ctx.get("pane") or {}).get("pane_id")
        or (ctx.get("focused_pane") or {}).get("pane_id")
        or snapshot.get("focused_pane_id")
        or ""
    )
    tab_id = (
        os.environ.get("HERDR_TAB_ID")
        or ctx.get("tab_id")
        or (ctx.get("pane") or {}).get("tab_id")
        or (ctx.get("focused_pane") or {}).get("tab_id")
        or snapshot.get("focused_tab_id")
        or ""
    )
    if not tab_id and focused_pane_id:
        for pane in snapshot.get("panes", []):
            if pane.get("pane_id") == focused_pane_id:
                tab_id = pane.get("tab_id", "")
                break

    cwd = ctx.get("focused_pane_cwd") or ctx.get("workspace_cwd") or ""
    if not cwd and focused_pane_id:
        for pane in snapshot.get("panes", []):
            if pane.get("pane_id") == focused_pane_id:
                cwd = pane.get("foreground_cwd") or pane.get("cwd") or ""
                break
    if not cwd or not Path(cwd).is_dir():
        cwd = str(Path.home())

    return workspace_id, tab_id, focused_pane_id, cwd


def open_sidebar_pane(anchor_pane: str, cwd: str, marker: Path) -> str:
    res = herdr_json(
        "plugin",
        "pane",
        "open",
        "--plugin",
        PLUGIN_ID,
        "--entrypoint",
        "sidebar",
        "--placement",
        "split",
        "--target-pane",
        anchor_pane,
        "--direction",
        "right",
        "--cwd",
        cwd,
        "--env",
        f"HERDR_YAZI_READY_MARKER={marker}",
        "--focus",
    )
    return res["result"]["plugin_pane"]["pane"]["pane_id"]


def open_full_height_sidebar(
    workspace_id: str, tab_id: str, focused_pane_id: str, cwd: str, layout: dict
) -> str:
    if layout.get("zoomed"):
        zoom_target = layout.get("focused_pane_id") or focused_pane_id
        if zoom_target:
            try:
                herdr_run("pane", "zoom", "--pane", zoom_target, "--off")
            except subprocess.CalledProcessError:
                pass

    raw_panes = layout.get("panes", [])
    rects = [
        PaneRect(
            pane_id=p["pane_id"],
            x=int(p["rect"]["x"]),
            y=int(p["rect"]["y"]),
            w=int(p["rect"].get("width", p["rect"].get("w", 0))),
            h=int(p["rect"].get("height", p["rect"].get("h", 0))),
        )
        for p in raw_panes
    ]

    marker_dir = state_dir() / "markers"
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker = marker_dir / f"{tab_key(tab_id)}-{time.time_ns()}-{os.getpid()}.ready"

    sidebar_pane = ""
    try:
        if len(rects) <= 1:
            anchor = rects[0].pane_id if rects else focused_pane_id
            sidebar_pane = open_sidebar_pane(anchor, cwd, marker)
        else:
            try:
                anchor, steps = partition_rects(rects)
            except ValueError:
                anchor = focused_pane_id or rects[0].pane_id
                sidebar_pane = open_sidebar_pane(anchor, cwd, marker)
            else:
                created = herdr_json(
                    "tab", "create", "--workspace", workspace_id, "--no-focus"
                )
                parking_tab = created["result"]["tab"]["tab_id"]
                placeholder = created["result"]["root_pane"]["pane_id"]
                parked = [r.pane_id for r in rects if r.pane_id != anchor]

                for pane_id in parked:
                    herdr_run(
                        "pane",
                        "move",
                        pane_id,
                        "--tab",
                        parking_tab,
                        "--split",
                        "right",
                        "--no-focus",
                    )

                sidebar_pane = open_sidebar_pane(anchor, cwd, marker)

                for step in steps:
                    herdr_run(
                        "pane",
                        "move",
                        step.pane,
                        "--tab",
                        tab_id,
                        "--target-pane",
                        step.target,
                        "--split",
                        step.direction,
                        "--ratio",
                        f"{step.ratio:.4f}",
                        "--no-focus",
                    )

                try:
                    herdr_run("pane", "close", placeholder)
                except subprocess.CalledProcessError:
                    pass

        saved_share = load_sidebar_share()
        if saved_share is not None:
            restore_sidebar_width(tab_id, sidebar_pane, saved_share)
    finally:
        # Always release the waiting sidebar pane so it never hangs on marker poll.
        try:
            marker.write_text("", encoding="utf-8")
        except OSError:
            pass

    return sidebar_pane


def cmd_toggle() -> int:
    sdir = state_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    lock_file = (sdir / "toggle.lock").open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)

        snapshot = herdr_json("api", "snapshot")["result"]["snapshot"]
        workspace_id, tab_id, focused_pane_id, cwd = resolve_context(snapshot)
        if not tab_id or not workspace_id:
            print("herdr-yazi: missing tab or workspace context", file=sys.stderr)
            return 1

        tab_panes = {
            p["pane_id"]: p
            for p in snapshot.get("panes", [])
            if p.get("tab_id") == tab_id
        }
        tab_state = load_tab_state(tab_id)
        existing_sidebar = tab_state.get("sidebar_pane")

        if existing_sidebar and existing_sidebar in tab_panes:
            # Hide: record width if the user resized away from 50/50 (or already
            # has a recorded preference), then close only the Herdr pane so the
            # tab's yazi PTY daemon stays alive.
            layout = next(
                (l for l in snapshot.get("layouts", []) if l.get("tab_id") == tab_id),
                None,
            )
            if layout:
                share = sidebar_width_share(layout, existing_sidebar)
                if share is not None and (
                    sidebar_size_path().exists() or abs(share - 0.5) >= 0.02
                ):
                    save_sidebar_share(share)

            herdr_run("pane", "close", existing_sidebar)
            tab_state["sidebar_pane"] = None
            save_tab_state(tab_id, tab_state)
            return 0

        # Open: attach to existing background yazi daemon for this tab if alive,
        # or spawn a fresh one in cwd.
        layout = next(
            (l for l in snapshot.get("layouts", []) if l.get("tab_id") == tab_id),
            {"panes": [], "zoomed": False},
        )
        sidebar_pane = open_full_height_sidebar(
            workspace_id, tab_id, focused_pane_id, cwd, layout
        )
        save_tab_state(
            tab_id,
            {
                "workspace_id": workspace_id,
                "tab_id": tab_id,
                "sidebar_pane": sidebar_pane,
            },
        )
        return 0
    finally:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()


def wait_for_ready_marker() -> None:
    raw = os.environ.get("HERDR_YAZI_READY_MARKER", "")
    if not raw:
        return
    marker = Path(raw)
    deadline = time.monotonic() + READY_POLL_TIMEOUT_S
    while time.monotonic() < deadline:
        if marker.exists():
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                pass
            return
        time.sleep(0.015)


def cmd_sidebar() -> int:
    wait_for_ready_marker()

    tab_id = os.environ.get("HERDR_TAB_ID", "")
    if not tab_id:
        raw_ctx = os.environ.get("HERDR_PLUGIN_CONTEXT_JSON", "")
        if raw_ctx:
            try:
                ctx = json.loads(raw_ctx)
                tab_id = (
                    ctx.get("tab_id")
                    or (ctx.get("pane") or {}).get("tab_id")
                    or (ctx.get("focused_pane") or {}).get("tab_id")
                    or ""
                )
            except ValueError:
                pass
    if not tab_id:
        snapshot = herdr_json("api", "snapshot")["result"]["snapshot"]
        _, tab_id, _, _ = resolve_context(snapshot)
    if not tab_id:
        print("herdr-yazi: sidebar could not determine tab_id", file=sys.stderr)
        return 1

    cwd = os.getcwd()
    sock = socket_path(tab_id)
    pidf = pid_path(tab_id)

    if not is_socket_alive(sock):
        try:
            sock.unlink(missing_ok=True)
        except OSError:
            pass
        spawn_detached_server(sock, pidf, cwd, ["yazi"])
        deadline = time.monotonic() + SOCKET_WAIT_TIMEOUT_S
        while time.monotonic() < deadline:
            if sock.exists():
                break
            time.sleep(0.015)
        else:
            print(f"herdr-yazi: timed out waiting for {sock}", file=sys.stderr)
            return 1

    class ClientArgs:
        sock = str(socket_path(tab_id))

    return run_client(ClientArgs)


def stop_daemon_for_stem(stem: str) -> None:
    sock = state_dir() / "sockets" / f"{stem}.sock"
    pidf = state_dir() / "sockets" / f"{stem}.pid"
    statef = state_dir() / "tabs" / f"{stem}.json"

    try:
        pid = int(pidf.read_text(encoding="utf-8").strip())
        os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass

    for path in (sock, pidf, statef):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def cmd_on_event() -> int:
    raw = os.environ.get("HERDR_PLUGIN_EVENT_JSON", "")
    if not raw:
        return 0
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0

    data = payload.get("data") or {}
    event_type = data.get("type")
    if event_type == "tab_closed":
        tid = data.get("tab_id")
        if isinstance(tid, str) and tid:
            stop_daemon_for_stem(tab_key(tid))
    elif event_type == "workspace_closed":
        wid = data.get("workspace_id")
        if isinstance(wid, str) and wid:
            prefix = f"{wid}__"
            stems: set[str] = set()
            for sub in ("sockets", "tabs"):
                folder = state_dir() / sub
                if folder.is_dir():
                    for p in folder.iterdir():
                        if p.name.startswith(prefix):
                            stems.add(p.stem)
            for stem in stems:
                stop_daemon_for_stem(stem)
    return 0


def cmd_gc() -> int:
    try:
        snapshot = herdr_json("api", "snapshot")["result"]["snapshot"]
    except Exception:
        return 0
    live_stems = {tab_key(t["tab_id"]) for t in snapshot.get("tabs", []) if t.get("tab_id")}
    stems: set[str] = set()
    for sub in ("sockets", "tabs"):
        folder = state_dir() / sub
        if folder.is_dir():
            for p in folder.iterdir():
                stems.add(p.stem)
    for stem in stems - live_stems:
        stop_daemon_for_stem(stem)
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: herdr_yazi.py <toggle|sidebar|on-event|gc>", file=sys.stderr)
        return 2
    subcmd = sys.argv[1]
    if subcmd == "toggle":
        return cmd_toggle()
    if subcmd == "sidebar":
        return cmd_sidebar()
    if subcmd == "on-event":
        return cmd_on_event()
    if subcmd == "gc":
        return cmd_gc()
    print(f"unknown subcommand: {subcmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
