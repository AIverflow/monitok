<p align="center"><img src="docs/media/monitok-header.png" alt="Monitok: where your LLM spend goes, model health and value" width="100%"></p>

# Monitok

Monitok shows where your LLM spend goes and how your models behave. A local proxy (mitmproxy) captures the LLM API calls of your apps, and local web pages chart them. It runs on Linux with systemd, in Python's standard library, with a SQLite index of the logs (no database server).

It keeps metadata only (time, model, token counts, latency, status), never prompts or responses. It has three parts:

- **Capture:** a local mitmproxy logs every LLM API call. It keeps per-call metadata only (time, host, path, app, model, token counts, latency, status, a short fingerprint of the key), never prompts or responses.
- **Pricing:** collected rates turn tokens into cost. Costs are estimates, not a bill ([why a cost can be wrong](docs/pricing.md#why-a-cost-can-be-wrong)).
- **Dashboard:** local web pages with detailed charts of spend, usage and model health. The server keeps the calls in a SQLite index (`monitok.db` in the data dir) and reads only the window of each page, so memory follows the window you open, not the whole history. The index is rebuilt from the logs when it is deleted or the parser changes.

Everything stays on your machine, unless you turn on the [OpenTelemetry export](docs/capture-reference.md#opentelemetry-export). Monitok runs on Linux; contributions and ports to other systems are welcome.

### What you see

Five pages, all local. Chart names are the card titles in the UI.

- **`/` (Scope):** KPI cards, Where it goes (app to provider to model flow), Spend by app and model, Watch list (errors grouped into episodes), Over time, Cost by model, Tokens, Health & Value studio, Usage scorecard.
- **`/money`:** Spend over time, Spend by model (or by app or provider), App × model cost, Burn-up, Subscription limits (Claude and Codex windows), Token share vs cost share, Speed × price, Price × volume, When you work, Why the cost changed, Savings levers.
- **`/cache`:** Cache hit per model, Cache discount, Price paid vs cache share.
- **`/health`:** Provider health, Errors over time, Latency range per model, Bubble timeline, Context size per call, Model report cards, Subscription limit alerts.
- **`/pricing`:** the rate used for every model, with manual overrides when a rate is wrong.

Costs are estimates, except the cost OpenRouter reports in its answers.

Terminal view: `python3 -m monitok cli --period day`.

## System capture

The capture is a local proxy that logs every LLM call of the apps that use it. Proxy mode is the default: it captures apps that honor `HTTPS_PROXY` (Python, Node, curl, Go, Rust, Claude Code, VS Code with Zoo Code...).

Known not to be captured:

- Apps that ignore `HTTPS_PROXY`: use [transparent mode](docs/capture.md#proxy-mode-and-transparent-mode).
- Apps started before your next login, until restarted.
- System services, until listed in `MONITOK_SERVICES` ([below](#system-services)).
- Docker containers on the default bridge network. Host-network containers work with a manual setup: [Docker containers](docs/capture-reference.md#docker-containers).
- Apps that pin their TLS certificate (rare among LLM SDKs): they refuse the local CA and fail.

### Requirements

- Linux with systemd, `sudo` and Python 3.12+. Tested on Ubuntu 24.04.
- No proxy of your own in `HTTPS_PROXY`: the install stops if it finds one ([details](docs/capture.md#install)).

### What changes on your machine

- Every app started after your next login sends its HTTPS traffic through the local proxy. If the proxy is down, HTTPS fails until the guard restarts it (about 30 s).
- Only the LLM hosts in `capture/hosts.txt` are decrypted. All other traffic passes through untouched.
- A local certificate authority is added to the system and browser trust stores. Its key is in `~/.local/share/monitok/mitmproxy`: keep that folder private.
- Details: [what the install touches](docs/capture.md#what-the-install-touches), [recovery](docs/capture.md#recovery-nothing-connects-any-more), [stop and remove](docs/capture.md#stop-and-remove).

### Install

Installing with a coding agent? Point it at [docs/install-agent.md](docs/install-agent.md).

> **The agent cannot finish the install alone: you have a step of your own.** After the capture install, **log out of your desktop session** (or SSH session) and log back in, or reboot. Closing the terminal is not enough. This also ends the agent's session and closes your open apps, so save your work first. Then start the agent again to finish the checks.

From the repo folder:

1. Packages (`libnss3-tools` is optional: browser trust):

   ```bash
   sudo apt install git pipx curl iproute2 libnss3-tools
   ```

2. Capture. It asks for the proxy and dashboard ports (Enter keeps `9090` and `8487`) and saves them in `~/.config/monitok/monitok.env`:

   ```bash
   sudo ./capture/install.sh
   grep HTTPS_PROXY /etc/environment   # worth a check before logging out: HTTPS_PROXY=http://127.0.0.1:9090
   ```

3. **Log out of your whole session (desktop or SSH), not just the terminal, or reboot.** Apps started before that are not captured. Then check:

   ```bash
   echo $HTTPS_PROXY                   # http://127.0.0.1:9090
   /opt/monitok/monitok-ctl.sh status  # state: running
   ```

4. Dashboard:

   ```bash
   ./start.sh
   ```

   To have it back after a crash and after a reboot, run `./start.sh enable` once (a systemd user unit, no sudo; `./start.sh disable` removes it). For a start at boot, not only at login, also run `loginctl enable-linger $USER`.

   Open <http://localhost:8487>. It stays empty until a captured app makes an LLM call; if nothing shows up, see [verify the first call](docs/capture.md#verify-the-first-call). On a remote machine: `ssh -L 8487:localhost:8487 <host>`.

### Stop or uninstall

Something stops connecting, or you want it gone? Each of these is safe and quick:

```bash
./start.sh stop                          # stop the dashboard (with autostart on, it stays stopped until the next ./start.sh or login)
./start.sh disable                       # remove the dashboard autostart unit
sudo /opt/monitok/monitok-ctl.sh off     # pause the capture: traffic passes through, nothing logged
sudo ./capture/uninstall.sh              # remove the capture (keeps logs and CA keys), then log out
```

After the uninstall, log out and in (or reboot). Open a terminal from the desktop menu (not SSH, not a tmux kept from before) and run `echo $HTTPS_PROXY`. Empty = done. Still `http://127.0.0.1:<port>` = reboot the machine (a re-login is not always enough), then check again.

An install that fails partway can leave the CA in your trust stores; `sudo ./capture/uninstall.sh` removes it.

More: [recovery](docs/capture.md#recovery-nothing-connects-any-more), [stop and remove](docs/capture.md#stop-and-remove).

### System services

A systemd system service does not read your login session, so it does not get `HTTPS_PROXY`. List such units in `MONITOK_SERVICES` and re-run the install; each one gets a proxy drop-in. Then restart them.

```bash
sudo MONITOK_SERVICES="hermes-gateway my-agent" ./capture/install.sh
```

The list replaces the default (`hermes-gateway`), it does not add to it. Names go without `.service`; missing units are skipped.

### Dashboard as a command (optional)

```bash
pipx install '.[cli]'   # '.' alone without the terminal view
monitok serve           # dashboard on http://localhost:8487
monitok cli --period day
```

## Privacy and security

- The proxy decrypts HTTPS only to the hosts in `capture/hosts.txt`. While a call is in flight it sees API keys and prompts in clear text, in memory.
- Stored per call, in `~/.local/share/monitok/logs/`: time, host, path, app, model, token counts, latency, status and a short fingerprint of the key. Never stored: prompts, responses, headers, keys.
- The dashboard listens on `127.0.0.1` only.
- The local API has no authentication: anything that can reach `127.0.0.1:8487` can read it and change price overrides. A request whose `Host` is not a loopback name (or the bound host) is refused, so a web page cannot reach it by DNS rebinding.
- Old log days are gzipped at dashboard start (`MONITOK_GZIP_AFTER_DAYS`, default 7). `MONITOK_PURGE_AFTER_DAYS` deletes them (off by default).

## Learn more

- Install with a coding agent: [docs/install-agent.md](docs/install-agent.md)
- Capture: [how it works](docs/capture.md), [update](docs/capture.md#update), [verify the first call](docs/capture.md#verify-the-first-call), [what is recorded](docs/capture.md#what-is-recorded), [on, off and status](docs/capture.md#the-three-states), [troubleshooting](docs/capture.md#troubleshooting), [adding a provider](docs/capture.md#adding-a-provider)
- Capture internals: [reference](docs/capture-reference.md), [Docker containers](docs/capture-reference.md#docker-containers), [system services](docs/capture-reference.md#system-services), [record schema](docs/capture-reference.md#record-schema), [OpenTelemetry export](docs/capture-reference.md#opentelemetry-export), [known pitfalls](docs/capture-reference.md#known-pitfalls)
- Pricing: [how cost is computed](docs/pricing.md), [why a cost can be wrong](docs/pricing.md#why-a-cost-can-be-wrong), [price sources](docs/pricing.md#where-the-rates-come-from), [manual overrides](docs/pricing.md#manual-overrides)
- Settings: [config file and variables](docs/configuration.md) (ports, log folder, time zone, date format)
- Terminal and server commands: [docs/cli.md](docs/cli.md)
- Contributing: [architecture and tests](docs/development.md)
- Reading the Cache page, card by card: [docs/cache-guide.md](docs/cache-guide.md)

## Screenshots

Sample data: made-up volumes, real public model names.

**Scope: where the money goes, spend by app, provider and model, traffic and tokens over time**

![Scope page: Where it goes flow, Spend by app x provider x model, requests and cost over time, tokens](docs/media/1-scope-overview.png)

**Scope: health and value studio, usage scorecard**

![Scope page: health and value radars, health x value map, usage scorecard](docs/media/2-scope-studio-scorecard.png)

**Money: spend over time, by model, app x model cost, burn-up**

![Money page: spend over time, spend by model, app x model cost, burn-up](docs/media/3-money-spend.png)

**Money: token share against cost share, cache savings**

![Money page: token share vs cost share per model, cache discount, price paid vs cache share](docs/media/4-money-tokens-cache.png)
