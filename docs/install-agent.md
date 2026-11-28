# Install with an agent

For a coding agent with a shell on the target machine. Run from the repo folder, check each result before the next step.

1. Tell the human what the install changes ([README](../README.md#what-changes-on-your-machine)) and get their OK before any `sudo`. Needs `sudo -n true` to exit 0, else the human runs the `sudo` commands.
2. Proxy check: `env | grep -iE '^(https?|all)_proxy=' | sed 's/=.*/=<hidden>/'` must print nothing on a first install. Never print the values (they can hold passwords). A foreign proxy: stop and ask the human. Never add `MONITOK_FORCE=1`.
3. Packages: `sudo apt install git pipx curl iproute2 libnss3-tools`.
4. Capture: `sudo MONITOK_YES=1 ./capture/install.sh`. No questions: defaults, or values from `~/.config/monitok/monitok.env` or passed as `MONITOK_PROXY_PORT` / `MONITOK_PORT`. `MONITOK_YES=1` also restarts a running capture, which drops calls in flight: on a re-install, ask first. Expect exit 0 and a last block starting `===== Monitok capture installed`. Any other exit: the run was rolled back; show the output to the human and stop.
5. Check: `/opt/monitok/monitok-ctl.sh status | head -1` prints `state: running`. `state: off` (kept from an earlier install): `sudo MONITOK_YES=1 /opt/monitok/monitok-ctl.sh on`.
6. **HUMAN STEP:** the human logs out of the whole session (desktop or SSH) and back in, or reboots. You were started before it: you must be restarted from the new session. Then `echo $HTTPS_PROXY` prints `http://127.0.0.1:<proxy port>`.
7. Dashboard: `./start.sh`, then (optional, the human's call: dashboard back after a crash and a reboot) `./start.sh enable`, then `curl -sf --noproxy '*' -o /dev/null -w '%{http_code}\n' http://localhost:8487/` prints `200` (use the chosen port).
8. First call: make one LLM call from a captured app, then follow [verify the first call](capture.md#verify-the-first-call).

System services, errors and recovery: [capture.md](capture.md). Uninstall: `sudo ./capture/uninstall.sh`, then a HUMAN STEP: the human logs out and in (or reboots), opens a terminal from the desktop menu (not SSH, not a tmux kept from before) and runs `echo $HTTPS_PROXY`. Empty = done. Still `http://127.0.0.1:<port>` = reboot the machine (a re-login is not always enough), then check again. The agent must be restarted from the new session.
