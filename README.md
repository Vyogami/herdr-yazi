# herdr-yazi

Toggleable [yazi](https://yazi-rs.github.io) right sidebar for [Herdr](https://herdr.dev).

Hiding the sidebar keeps `yazi` alive in a per-tab PTY session (tabs, selections, filters, hovered entry, and cwd stay intact). Quitting `yazi` with `q` ends the session so the next open starts fresh in the focused pane's directory.

## How it works

`yazi` runs inside a transparent Unix-socket PTY wrapper ([`bin/pty_session.py`](bin/pty_session.py)) instead of `tmux` or `screen`, passing escape sequences and Kitty graphics straight through.

- **Toggle off (`ctrl+y`):** records the sidebar width if resized from 50/50, closes the Herdr pane, and detaches without stopping `yazi`.
- **Toggle on:** opens a full-height right split (rebuilding multi-pane tabs if needed), restores your recorded width, replays terminal modes, and triggers a redraw.
- **Quit (`q`):** exits `yazi`, terminates the daemon, and closes the pane.
- **Tab / workspace close:** `tab.closed` and `workspace.closed` hooks clean up the background session.

## Requirements

- Herdr `>= 0.9.0`
- `yazi` on `PATH`
- `python3` (stdlib only)

## Install

```sh
herdr plugin install Vyogami/herdr-yazi --yes
```

Add a keybinding to `~/.config/herdr/config.toml`:

```toml
[[keys.command]]
key = "ctrl+y"
type = "plugin_action"
command = "herdr-yazi.toggle"
description = "yazi sidebar"
```

Reload Herdr config (`prefix+r` or `herdr server reload-config`).

## Layout & sizing

- Opens as a **50/50** right split on first use.
- If you resize the sidebar and toggle it off, that width share is remembered for future opens (`0.15`–`0.80`).
- Tabs with multiple panes are rebuilt around the sidebar so it spans full tab height.
- On Linux, if `herdr server` was started from a TTY, `DISPLAY`, `WAYLAND_DISPLAY`, `XAUTHORITY`, and related session variables are hydrated from `systemd --user` so GUI openers (`xdg-open`, office apps, viewers) keep working.

## License

[MIT](LICENSE)
