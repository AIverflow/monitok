# Configuration

Everything works with defaults. The dashboard reads its settings once at start: restart it (`./start.sh restart`) after a change.

## Config file

`~/.config/monitok/monitok.env` (`$XDG_CONFIG_HOME/monitok/monitok.env` when set; `MONITOK_CONFIG=<path>` points elsewhere). One `MONITOK_NAME=value` per line, `#` starts a comment, no quotes, no `$` expansion. A `#` after a space or a tab also starts a comment at the end of a value; a `#` glued to the value (`a#b`) stays in it. A bad line is skipped with a warning. Priority: environment variable, then the file, then the default. A missing file changes nothing.

Every dashboard setting below can go in the file, for the dashboard, `monitok cli` and `serve`. `start.sh` also loads a git-ignored `.env.local` at the repo root (`VAR=value` lines).

## Defaults at a glance

| Thing | Default |
|---|---|
| Dashboard address | `http://localhost:8487`; port `MONITOK_PORT`, host always `127.0.0.1` |
| Capture proxy | `127.0.0.1:9090` |
| Call logs | `~/.local/share/monitok/logs/<YYYY-MM-DD>.jsonl` (UTC days) |
| Price cache, overrides | `mitm_pricing.json`, `price_overrides.json` in the data dir (`~/.local/share/monitok/`) |
| Server log, PID file | `tmp/dashboard.log`, `start.pid` (repo, git-ignored) |
| Display time zone | the machine's zone |

## Dashboard environment variables

| Variable | Default | Effect |
|---|---|---|
| `MONITOK_LOG_DIR` | `~/.local/share/monitok/logs` | Folder of `*.jsonl` call logs. Set it to the capture's log folder if you changed that at install. Also read by the terminal view ([cli.md](cli.md)) |
| `MONITOK_PORT` | `8487` | Dashboard port, for `./start.sh`, `serve` and `monitok cli` |
| `MONITOK_TIMEZONE` | machine zone | IANA zone (`America/New_York`) for buckets, day boundaries and pages. `capture/install.sh` writes the zone it detects for your user in the settings file. Unset or invalid: `TZ`, then `/etc/localtime`, then `/etc/timezone`, else UTC. Records and file names stay UTC |
| `MONITOK_DATE_FORMAT` | from the machine locale | `eu` (17/11/2026 16:34, year hidden when current), `us` (11/17/2026 4:34 PM) or `iso` (2026-11-17 16:34). Unset: guessed from the first of `LC_ALL`, `LC_TIME`, `LANG`: `en_US`, `en_PH`, `es_US`, `fil_PH`, `tl_PH` give `us`, `C`, `POSIX` or nothing give `iso`, anything else `eu`; `capture/install.sh` writes the guess in the settings file. Unknown value: the same guess, with a server-log warning. Date pickers are native browser inputs and follow the browser language |
| `MONITOK_AUTOPRICING` | on | `0` disables price downloads; the static table is used |
| `MONITOK_PRICING_SOURCE` | `direct` | `direct`, `llm-pricing` or `models-pricing` ([pricing.md](pricing.md)) |
| `MONITOK_DATA_DIR` | `~/.local/share/monitok` (`$XDG_DATA_HOME/monitok`) | Price cache, price-refresh log, manual overrides |
| `MONITOK_DB_FILE` | `<data dir>/monitok.db` | SQLite request index. Safe to delete: rebuilt from the logs at the next start (`python3 -m monitok reindex` does it now) |
| `MONITOK_PRICING_FILE` | `<data dir>/mitm_pricing.json` | Dated price cache |
| `MONITOK_PRICE_OVERRIDES_FILE` | `<data dir>/price_overrides.json` | Manual rate overrides |
| `LLM_PRICING_REPO_DIR`, `MODELS_PRICING_REPO_DIR` | `../llm-pricing`, `../models-pricing` | Local catalogs for the matching `MONITOK_PRICING_SOURCE` |
| `MONITOK_DEBUG_JSON` | off | `1` pretty-prints JSON API replies |
| `MONITOK_GZIP_AFTER_DAYS` | `7` | At dashboard start, gzips log days older than this; they stay readable (`0` = never). Today and yesterday (UTC) are never touched |
| `MONITOK_PURGE_AFTER_DAYS` | unset | At dashboard start, deletes log days older than this. Off when unset |

```bash
MONITOK_PORT=8500 MONITOK_LOG_DIR=/path/to/logs python3 -m monitok serve   # ./start.sh honors MONITOK_PORT too
```

## Capture environment variables

For `sudo ./capture/install.sh` (full list in the script header):

| Variable | Default | Effect |
|---|---|---|
| `MONITOK_MODE` | `proxy` | `proxy` or `transparent` ([capture.md](capture.md#proxy-mode-and-transparent-mode)) |
| `MONITOK_USER` | the `sudo` user | User whose traffic, logs and CA these are |
| `MONITOK_LOG_DIR` | `~user/.local/share/monitok/logs` | Where the proxy writes JSONL |
| `MONITOK_PREFIX` | `/opt/monitok` | Where scripts are installed |
| `MONITOK_CONFDIR` | `~user/.local/share/monitok/mitmproxy` | mitmproxy config folder (the CA lives here) |
| `MONITOK_PROXY_PORT` | `9090` | Proxy port. Also asked by the install and kept in the settings file ([capture.md](capture.md#settings-and-questions)) |
| `MONITOK_SERVICES` | `hermes-gateway` | **The complete list** of system units that get a proxy and CA drop-in (proxy mode), space separated, no `.service`. It replaces the default: `"my-agent"` alone removes the `hermes-gateway` drop-in, so write `"hermes-gateway my-agent"`. Missing units are skipped; a unit installed later needs a re-run. User-scope units need none |
| `MONITOK_OTLP_ENDPOINT` | off | Also export each call as an OpenTelemetry span (`http://localhost:4318`) |
| `MONITOK_FORCE` | unset | `1`: proxy mode installs even though a proxy (`HTTPS_PROXY`, `ALL_PROXY`...) is defined on the machine. Without it the install refuses and changes nothing |
| `MONITOK_MITMPROXY_VERSION` | `12.2.3` | mitmproxy version pipx installs on a fresh install. An existing install of another version is kept, with a warning |
| `MONITOK_YES` | unset | `1` skips the question before restarting a running capture, and all setting questions |

`uninstall.sh` reads `MONITOK_USER` and `MONITOK_PREFIX` and removes every drop-in the installer wrote, whatever `MONITOK_SERVICES` was. The installer passes the log folder to the proxy as `MONITOK_LOG_DIR`, which `monitok_capture.py` reads. Transparent mode: the nft script also honors `MONITOK_HOSTS`, `MONITOK_PROXY_UID` (default `0`), `MONITOK_SET_TIMEOUT` (default `1h`).

Intercepted providers: `capture/hosts.txt` ([adding a provider](capture.md#adding-a-provider)).
