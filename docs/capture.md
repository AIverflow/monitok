# Capture

A local mitmproxy logs one JSON line per LLM API call. The dashboard has no other data source. Internals, units, schema and pitfalls: [capture-reference.md](capture-reference.md).

```
your app --HTTPS_PROXY--> mitmdump + monitok_capture.py (127.0.0.1:9090) --> provider API
                                   |
                                   v
                     ~/.local/share/monitok/logs/<YYYY-MM-DD>.jsonl
```

- `mitmdump` runs as a systemd service. The addon `capture/monitok_capture.py` writes the lines.
- To read HTTPS the proxy presents its own CA, which the install adds to your trust stores.
- Only the hosts in `capture/hosts.txt` (OpenAI, Anthropic, OpenRouter, DeepSeek, Google, Mistral, Groq and others) are decrypted. All other HTTPS is tunneled untouched.

## Install

```bash
sudo ./capture/install.sh
```

Needs Linux with systemd, `sudo`, `pipx`, `curl`, `ss` (iproute2), `getent`. Optional: `certutil` (libnss3-tools, browser trust), `openssl`. Safe to re-run. In order, it:

1. Settles the [settings](#settings-and-questions), then checks the proxy port (`9090`). A port held by another process stops the install before anything is written (in a terminal it asks for another one). A port held by the Monitok unit itself (a re-run) is accepted.
2. Installs `mitmproxy` 12.2.3 with `pipx` if missing. Another existing version is kept, with a warning.
3. Creates the capture CA in `~/.local/share/monitok/mitmproxy` (`MONITOK_CONFDIR`). `~/.mitmproxy` is never changed or removed ([details](capture-reference.md#monitoks-own-ca)).
4. Adds the CA to the system trust store (`monitok-ca.crt`) and to browser NSS databases (nickname `monitok`).
5. Copies the scripts to `/opt/monitok/`, writes the units, starts `monitok-proxy.service` and `monitok-guard.timer`, checks that the proxy answers.
6. Only then writes the environment (`/etc/profile.d/monitok.sh`, `/etc/environment.d/90-monitok.conf`, a block in `/etc/environment`: `HTTPS_PROXY` plus the CA variables) and the service drop-ins. No app is ever pointed at a proxy that does not answer.

If the proxy does not start or answer, the run is undone (variables, units, drop-ins, scripts), the previous service restarts, the last 20 journal lines are printed and the exit code is non-zero. Not undone: trust store, NSS entries, CA files, pipx install (harmless). Later failures are not covered: the guard restarts the proxy, which blocks HTTPS rather than lets it through.

Check before logging out: `grep HTTPS_PROXY /etc/environment` prints `HTTPS_PROXY=http://127.0.0.1:9090`.

**Log out of your whole session (or reboot) before anything else.** Until then `echo $HTTPS_PROXY` is empty and no app is captured. Apps started earlier stay uncaptured: restart terminals, browsers and editors.

Proxy mode checks first, before it changes anything:

- **Existing proxy:** if `HTTPS_PROXY`, `ALL_PROXY` or `HTTP_PROXY` (any case) is defined in `/etc/environment`, `/etc/profile.d/*.sh`, `/etc/environment.d/*.conf` or your login shell (`bash -lc env`), the install stops, lists each variable and its source, and changes nothing. The capture proxy has no upstream proxy, so apps behind a mandatory proxy would lose HTTPS. `MONITOK_FORCE=1 sudo ...` installs anyway (the capture variables then win over yours). Transparent mode is not checked. Rules: [reference](capture-reference.md#an-existing-proxy-stops-the-install-proxy-mode).
- **`NO_PROXY` / `no_proxy`:** your entries are kept, followed by `localhost,127.0.0.1,::1` when missing.
- **Your own CA variable** (`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`): merged, not replaced. The install writes a bundle in `/opt/monitok/` (your file plus the capture CA) and points the variable at it; your file is never modified. The bundle is a copy: re-run `install.sh` after changing your CA file ([details](capture-reference.md#an-existing-ca-is-merged-both-modes)).

Options (env vars for `sudo`, all optional) are listed in [configuration.md](configuration.md#capture-environment-variables). Custom log folder: start the dashboard with the same `MONITOK_LOG_DIR`. To also export spans, set `MONITOK_OTLP_ENDPOINT` ([OpenTelemetry export](capture-reference.md#opentelemetry-export)).

### Settings and questions

Shared by capture and dashboard: proxy port (`MONITOK_PROXY_PORT`, 9090), dashboard port (`MONITOK_PORT`, 8487), log folder (`MONITOK_LOG_DIR`). The install takes each from the first source that has it: a variable passed to the command (`sudo MONITOK_PROXY_PORT=9100 ./capture/install.sh`), the file `~/.config/monitok/monitok.env`, the unit of an earlier install, a question, the default.

- A question is one line with the default in brackets (`Proxy port [9090]:`). Asked only in a terminal, only for a setting nothing else gave, in this order: proxy port, dashboard port, log folder. Without a terminal, or with `MONITOK_YES=1`, defaults are used and nothing is asked.
- The file is read as text, never run, and written once the proxy answers (a failed install restores the old one). Lines you added are kept. The services never read it: to change a port, edit the file and re-run the install.
- Under `sudo` your `XDG_CONFIG_HOME` is not visible: use `~/.config/monitok/monitok.env` of the user, or `MONITOK_CONFIG=<path>` passed to `sudo`.
- The dashboard reads the same file ([configuration.md](configuration.md#config-file)). The uninstall keeps it.

## Update

```bash
git pull
sudo ./capture/install.sh   # re-run when no call is in flight: it restarts the proxy
./start.sh                  # restarts the dashboard, which runs the old code
```

After a reboot the capture comes back on its own; the dashboard does not unless you ran `./start.sh enable`, otherwise start it with `./start.sh` (its log is `tmp/dashboard.log`). The first start indexes every log day into the SQLite index, so it takes longer as the logs grow; later starts read only the new lines.

## Verify the first call

Four steps, in order. Stop at the first failure: it tells you where the problem is.

1. **The proxy answers.**

   ```bash
   curl -sf --noproxy '' -x http://127.0.0.1:9090 -o /dev/null -w '%{http_code}\n' http://mitm.it/   # 200
   /opt/monitok/monitok-ctl.sh status | head -1                                                   # state: running (...)
   ```

   No answer: `systemctl status monitok-proxy` ([troubleshooting](#troubleshooting)). `state: off`: `sudo /opt/monitok/monitok-ctl.sh on` ([states](#the-three-states)).

2. **The client is configured.** In the shell or process that makes the call:

   ```bash
   echo $HTTPS_PROXY                                              # http://127.0.0.1:9090
   tr '\0' '\n' < /proc/<pid>/environ | grep -ic '^https_proxy='  # 1 or 2, for a running app
   ```

   Empty: the app started before the install or before a new login, or it is a system service without a drop-in (`MONITOK_SERVICES`). Restart it from a fresh login session.

3. **A line is written in today's UTC file.** Make one call, then:

   ```bash
   day=$(date -u +%F)
   ls -l ~/.local/share/monitok/logs/                          # <today UTC>.jsonl exists, size grows
   tail -n 1 ~/.local/share/monitok/logs/$day.jsonl | cut -c1-200
   cat ~/.local/share/monitok/logs/skipped-$day.json 2>/dev/null
   ```

   The file name is the UTC day: near midnight it can differ from your local date. A call to a listed host that names no model (`/models` probe, telemetry) writes no line, it only raises a counter in `skipped-<day>.json`. Nothing in either file: the call did not go through the proxy (step 2) or its host is not in `capture/hosts.txt`. Custom log folder: use it instead of `~/.local/share/monitok/logs`.

4. **The dashboard shows it.** Open <http://localhost:8487> (`./start.sh`, same `MONITOK_LOG_DIR`) and reload. The header reads `updated HH:MM · last call HH:MM`; the second time must match your call, in your display time zone. The default view is the day. Empty while step 3 passed: the dashboard reads another folder.

## Proxy mode and transparent mode

| | proxy (default) | transparent |
|---|---|---|
| How | apps use `HTTPS_PROXY=http://127.0.0.1:9090` | `nftables` redirects HTTPS to known provider IPs to the proxy |
| Runs as | your user | root |
| Captures | apps that honor `HTTPS_PROXY` (Python, Node, curl, Go, Rust, Claude Code...) | everything on TCP/443 to the listed providers, even apps with no proxy setting |
| Proxy down | HTTPS of proxied apps fails; a guard timer restarts it within about 30 s | traffic flows normally, uncaptured |
| Units | `monitok-proxy.service`, `monitok-guard.timer` | `monitok-capture.service`, `monitok-refresh.timer` |

Transparent mode is experimental: `mitmdump` runs as root and writes the log files as root.

Stay on proxy mode unless an app ignores `HTTPS_PROXY`. Transparent mode misses a brand-new provider IP until the next refresh (up to 2 min) and never captures root processes or containers ([rules and pitfalls](capture-reference.md#the-nftables-layer-transparent-mode)).

Switch with `sudo MONITOK_MODE=transparent ./capture/install.sh`; re-run without `MONITOK_MODE` to go back. After proxy to transparent, apps that still hold `HTTPS_PROXY=127.0.0.1:9090` lose **all** HTTPS until restarted.

## What is recorded

One JSON line per LLM call, appended to the day's file, with:

- time (UTC), host, provider, the local process name (`app`, `unknown` if not found), method, path (query string dropped except `model`, `modelId`, `deployment`), status, latency;
- model asked for and model answered, number of messages (a count, not the text);
- token counts as reported by the provider (null when it sent no usage), cache and reasoning counts;
- `key_fp`: first 16 hex characters of the SHA-256 of the API key, to tell keys apart;
- OpenRouter only: the charge it reports.

Field list: [record schema](capture-reference.md#record-schema). A call to a listed host that names no model gets no line, only a per-host count in `skipped-<day>.json`.

Never stored: prompts, responses, headers (`Authorization`, `x-api-key`), API keys, other query parameters, money (the dashboard applies prices later: [pricing.md](pricing.md)).

The proxy itself sees keys and prompts in clear text while a call is in flight. Both services set `flow_detail=0`, so URLs stay out of the systemd journal.

Security:

- Treat `~/.local/share/monitok/mitmproxy` like a password: whoever holds the CA key can forge certificates for any site on a machine that trusts the CA.
- Log files are mode 600 in proxy mode and 666 in transparent mode (root writes them). On a shared machine: `chmod 700 ~/.local/share/monitok/logs`.

## The three states

| State | Meaning | How to get there |
|---|---|---|
| running | Proxy up, `hosts.txt` providers are captured | `sudo ./capture/install.sh`, or `sudo /opt/monitok/monitok-ctl.sh on` |
| off | Nothing decrypted, nothing logged. Proxy mode: the proxy stays up as a plain tunnel, apps keep their network, no new login. Survives a reboot | `sudo /opt/monitok/monitok-ctl.sh off` |
| uninstalled | Everything `install.sh` added is removed (logs, Monitok CA folder and pipx mitmproxy are kept) | `sudo ./capture/uninstall.sh` |

```bash
/opt/monitok/monitok-ctl.sh status           # read-only, no root; after an uninstall: ./capture/monitok-ctl.sh status
```

It prints `state: running | off | uninstalled | broken` and whether each item of [what the install touches](#what-the-install-touches) is present. `broken`: the proxy variables or a drop-in point at the proxy port and nothing answers there; use [recovery](#recovery-nothing-connects-any-more).

- `on` and `off` restart the capture, which drops calls in flight, so they ask first (`MONITOK_YES=1` skips the question).
- Do not use `systemctl stop`: in proxy mode the guard restarts the proxy within 30 s, and a really stopped proxy cuts every proxied app off from HTTPS.
- Re-running `install.sh` keeps an "off" state in proxy mode.
- How off works: [reference](capture-reference.md#on-and-off-monitok-ctlsh).

Check that off decrypts nothing (the issuer is the real one while off, `mitmproxy` while on):

```bash
openssl s_client -proxy 127.0.0.1:9090 -connect api.openai.com:443 -servername api.openai.com </dev/null 2>/dev/null | grep -i issuer
```

## Recovery: nothing connects any more

First try restarting a hung proxy:

```bash
sudo systemctl restart monitok-proxy
```

Still broken: remove the capture from the network path (one unit per `systemctl` call: a call that lists a missing unit does nothing):

```bash
for u in monitok-guard.timer monitok-refresh.timer monitok-proxy.service monitok-capture.service; do sudo systemctl disable --now "$u" 2>/dev/null; done
sudo nft delete table inet monitok 2>/dev/null
sudo rm -f /etc/profile.d/monitok.sh /etc/environment.d/90-monitok.conf /etc/systemd/system/*.service.d/monitok-proxy.conf
sudo sed -i --follow-symlinks '/^# monitok begin$/,/^# monitok end$/d' /etc/environment
sudo systemctl daemon-reload
unset HTTPS_PROXY https_proxy NO_PROXY no_proxy NODE_USE_ENV_PROXY
```

Then restart every system service that had a drop-in (`sudo systemctl restart <unit>`: a running process keeps its environment) and log out and in so desktop apps drop the old variables.

- The CA stays trusted. Harmless; `uninstall.sh` removes it later.
- One app only: `env -u HTTPS_PROXY -u https_proxy <app>`.
- Missing units and a missing nft table (proxy mode has none) are ignored.

## What the install touches

`uninstall.sh` removes every item except the three marked kept, and never touches `~/.mitmproxy`.

| Item | Path | After uninstall |
|---|---|---|
| System CA | `/usr/local/share/ca-certificates/monitok-ca.crt` (Debian, Ubuntu), `/etc/pki/ca-trust/source/anchors/monitok-ca.crt` (Fedora, Arch) | removed (an old `mitmproxy.crt` only if it holds the Monitok certificate) |
| Browser CA | `monitok` entry in each NSS database under `~/.pki`, `~/.mozilla`, `~/snap` (needs `certutil`) | removed (same rule for an old `mitmproxy` entry) |
| Environment files | `/etc/profile.d/monitok.sh`, `/etc/environment.d/90-monitok.conf` | removed |
| Environment block | lines between `# monitok begin` and `# monitok end` in `/etc/environment` | removed, your other lines kept |
| Units and timers | `/etc/systemd/system/monitok-*.service`, `monitok-guard.timer`, `monitok-refresh.timer` | removed |
| Service drop-ins | `/etc/systemd/system/<unit>.service.d/monitok-proxy.conf` (units in `MONITOK_SERVICES`, default `hermes-gateway`) | removed, whatever the list was |
| nftables table | `inet monitok` (transparent mode) | removed |
| Scripts, on/off switch | `/opt/monitok/` (`capture.env`, `monitok-ctl.sh`, merged CA bundles `ca-merged-<VARIABLE>.pem`) | removed; your own CA value applies again (never changed) |
| Monitok CA and keys | `~/.local/share/monitok/mitmproxy/` | kept (a re-install reuses it) |
| Call logs | `~/.local/share/monitok/logs` (or `MONITOK_LOG_DIR`) | kept |
| mitmproxy program | `pipx install mitmproxy==12.2.3` if missing | kept |

## Stop and remove

Three levels, each enough on its own; none touches `~/.mitmproxy`.

1. **Stop the capture, keep the install.** Apps keep their network, no new login:

   ```bash
   sudo /opt/monitok/monitok-ctl.sh off
   ```

2. **Uninstall.** Removes everything marked "removed" above, only what Monitok installed:

   ```bash
   sudo ./capture/uninstall.sh
   ```

   Then log out and in (or reboot): apps started earlier still hold `HTTPS_PROXY` and lose LLM access until restarted. Check: open a terminal from the desktop menu (not SSH, not a tmux kept from before) and run `echo $HTTPS_PROXY`. Empty = done. Still `http://127.0.0.1:<port>` = reboot the machine (a re-login is not always enough), then check again. Then `./capture/monitok-ctl.sh status` in that login shell prints `state: uninstalled`.

3. **Delete the Monitok data** (logs, price cache, the CA and its key), after the uninstall. The next install creates a new CA:

   ```bash
   rm -rf ~/.local/share/monitok
   ```

Also, only if nothing else uses mitmproxy: `pipx uninstall mitmproxy`.

## Troubleshooting

| Symptom | Check |
|---|---|
| Dashboard is empty | `ls ~/.local/share/monitok/logs`; same `MONITOK_LOG_DIR` for capture and dashboard? |
| An app is not captured | Started before the install or a new login? Does it honor `HTTPS_PROXY`? `tr '\0' '\n' < /proc/<pid>/environ \| grep -i proxy` |
| Service not running | `systemctl status monitok-proxy`, then `journalctl -u monitok-proxy -n 50` |
| Python app: `CERTIFICATE_VERIFY_FAILED` | Python ignores the system store. It needs `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` (set by the install; new login needed) |
| A system service is not captured | It reads no `/etc/environment`. Add it to `MONITOK_SERVICES` (the list replaces the default: keep `hermes-gateway` if you use it) and re-run `install.sh` when idle (it restarts the proxy), then `sudo systemctl restart <unit>`. See [system services](capture-reference.md#system-services) |
| All HTTPS fails after removing or switching mode | A leftover `HTTPS_PROXY` points at a proxy that is gone. Restart the app or service |
| Rows with `app: unknown` | Very short calls finish before the process lookup. Not fixed retroactively |

More cases: [known pitfalls](capture-reference.md#known-pitfalls).

## Adding a provider

A host must be in two places: `capture/hosts.txt` (what the proxy decrypts) and `LLM_HOSTS` in `capture/monitok_capture.py` (what gets logged). Re-run `sudo ./capture/install.sh` after editing.
