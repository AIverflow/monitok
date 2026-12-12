# Command line

Run from the repo root. As an installed command (`pipx install '.[cli]'`), `python3 -m monitok` becomes `monitok`.

## Terminal view

```bash
python3 -m monitok cli --period day
```

Prints a Rich view: spend, requests, tokens, cache-hit rate, cost over time, models by cost, top API keys (by fingerprint, never the key) and an app audit table. Needs `rich` (`pip install rich`); the web dashboard does not.

| Option | Meaning |
|---|---|
| `--period {month,week,day,h3,h1}` | Window (default `day`); `h3` and `h1` are the last 3 hours and last hour |
| `--json` | Print the API JSON (same data as `/api/mitm-dashboard`) |
| `--statusline` | One line of today's totals from the running dashboard, for a status line (Claude Code `statusLine`). Prints `monitok: offline` when the server does not answer. Never fails |
| `--live DURATION` | Refresh every 30 s for `DURATION` (`1h`, `30m`, `90s`, `2d`). Ctrl+C exits |

It reads the same logs as the dashboard: `~/.local/share/monitok/logs` or `MONITOK_LOG_DIR` ([configuration.md](configuration.md)). It catches the SQLite index up with them first, then reads the window from it.

## Server

```bash
python3 -m monitok serve    # foreground, 127.0.0.1:8487
./start.sh                  # background; also: stop, restart, fg
```

`./start.sh` writes the PID to `start.pid` and the log to `tmp/dashboard.log`. `./start.sh enable` installs a systemd user unit that keeps the dashboard up (restart after a crash, start at login; at boot too once `loginctl enable-linger $USER` is set); then `start`, `fg` and `stop` go through `systemctl --user`, the PID is the unit's `MainPID` and the log is still `tmp/dashboard.log`. `./start.sh disable` removes it. `fg` stays in the foreground (supervisor, tmux pane); inside tmux, `./start.sh` with no argument does this by itself.

## Inspect a log file

```bash
python3 -m monitok parse --file ~/.local/share/monitok/logs/2026-11-14.jsonl --limit 5
```

Prints the first `--limit` parsed records (tokens, provider, app, price label, cost); all of them without `--limit`.
