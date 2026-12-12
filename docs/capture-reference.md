# Capture reference

Components, units, TLS trust, nftables, the addon, record schema, operations and pitfalls. Install, verify, recovery and removal are in [capture.md](capture.md).

## Components

All scripts live in `capture/`, are copied to `/opt/monitok/` (`MONITOK_PREFIX`) by `install.sh`, and the units are generated in `/etc/systemd/system/`: edit `hosts.txt` and re-run `install.sh`, not the units. Both mitmdump command lines set `flow_detail=0`, so URLs stay out of the journal.

| Piece | Role |
|---|---|
| `hosts.txt` | The one host list: feeds the nft sets (transparent) and mitmproxy `allow_hosts` (both modes) |
| `monitok_capture.py` | mitmproxy addon: filters LLM hosts, parses usage, appends JSONL |
| `monitok-nft.sh` | Builds, refreshes, flushes the `inet monitok` nft table (transparent) |
| `monitok-ctl.sh` | `status` (read-only), `on`, `off` |
| Proxy mode units | `monitok-proxy.service` (mitmdump as your user on `127.0.0.1`), `monitok-guard.service` + `.timer` (every 30 s; `monitok-guard.sh` probes `http://mitm.it/` through the proxy, restarts the unit, sends a desktop notification) |
| Transparent units | `monitok-capture.service` (mitmdump as root), `monitok-refresh.service` + `.timer` (re-resolves provider IPs every 2 min) |

Output: `~/.local/share/monitok/logs/<YYYY-MM-DD>.jsonl`, one file per UTC day (readers with a cursor reset it on date change).

## Install details

One mode at a time per machine; re-running with the other mode switches ([comparison](capture.md#proxy-mode-and-transparent-mode)).

- Proxy mode: no root at runtime. Captures Python httpx/requests/urllib, Node with `NODE_USE_ENV_PROXY=1` (set by the install), Go, Rust, curl. Misses `aiohttp` without `trust_env=True` and apps that ignore the variable (they keep working, uncaptured). Fail-closed: `Restart=always` plus the guard (probe every 30 s, 5 tries 1 s apart, restart, desktop notification).
- Transparent mode: root. Captures everything on TCP/443 to `hosts.txt` providers (closed apps included), misses root processes and containers. Fail-open: rules removed, traffic flows uncaptured.

```bash
sudo ./capture/install.sh                                # proxy mode
sudo MONITOK_MODE=transparent ./capture/install.sh      # transparent mode
sudo ./capture/uninstall.sh                              # both modes; keeps logs and CA keys
```

Needs `getent`, `ss`, `systemctl`, `curl`, `pipx`, `nft` (transparent only), optionally `certutil`. Options: [configuration.md](configuration.md#capture-environment-variables). Run order and rollback: [capture.md](capture.md#install).

### Monitok's own CA

- The CA lives in `~/.local/share/monitok/mitmproxy` (`MONITOK_CONFDIR`). Trust names: `monitok-ca.crt` (system store), `monitok` (NSS). `~/.mitmproxy` is never written, changed or removed.
- Migration: if the new folder has no CA and `~/.mitmproxy/mitmproxy-ca.pem` has the same SHA-256 fingerprint as the `mitmproxy.crt` an earlier Monitok install put in the system store, the `mitmproxy-ca*` files are copied. Otherwise (foreign CA, no `openssl`) mitmproxy makes a new CA.
- An old `mitmproxy.crt` (system store) or `mitmproxy` NSS entry is removed at install and uninstall only when it holds the Monitok certificate. Any other is yours.
- Fresh installs pin mitmproxy `12.2.3`, the only version `allow_hosts` targeting was verified on (`MONITOK_MITMPROXY_VERSION` overrides). Another existing version is kept, with a warning.

Variables written (see [Picking up the variables](#picking-up-the-variables)): `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`; in proxy mode also `HTTPS_PROXY`, `https_proxy`, `NO_PROXY`, `no_proxy`, `NODE_USE_ENV_PROXY=1`.

`NO_PROXY` / `no_proxy` get one merged list: your entries from every source below (deduplicated, your order first), then `localhost,127.0.0.1,::1` when missing. It is sourced unquoted by every login shell, so an entry with a character outside `A-Za-z0-9._:/*+@%[]-` (space, `;`, `$`, quotes...) is left out with a warning.

### An existing proxy stops the install (proxy mode)

mitmdump has no upstream proxy, so a network with a mandatory proxy would lose HTTPS. Before any change, `install.sh` reads `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY` (either case) from:

- `/etc/environment` (minus our `# monitok begin` ... `# monitok end` block), `/etc/profile.d/*.sh` (except `monitok.sh`), `/etc/environment.d/*.conf` (except `90-monitok.conf`): `NAME=value` or `export NAME=value` lines, read as text (a line inside an `if` counts);
- the login shell: `env -i ... bash -lc env` as `MONITOK_USER`. Only bash startup files are read: a variable set only in a zsh file is not seen.

Values pointing at `127.0.0.1:<port>`, or equal to one our own files carry, are ignored. Anything else is listed (variable, value, source) and the script exits, changing nothing. `MONITOK_FORCE=1` prints the list as a warning and installs anyway. Transparent mode is not checked.

### An existing CA is merged (both modes)

Each CA variable names ONE file, so writing ours would replace a corporate or personal CA. Per variable with a foreign value (same sources as the proxy check):

- the install writes `$PREFIX/ca-merged-<VARIABLE>.pem` = your file + our CA, and sets the variable to it in the environment files and service drop-ins. Your file is never modified;
- values under `$PREFIX`, the system bundle (it holds our CA), our CA, or equal to one our own files carry are ignored, so a re-run never nests bundles;
- when sources differ, the last wins (login shell last);
- file missing, relative or not PEM: one warning, the variable gets the capture value.

Stale bundles are deleted at each run and by `uninstall.sh`. Limits: a bundle is a copy (re-run `install.sh` after your CA changes); a `~/.profile` that re-exports its own value still overrides ours.

### On and off (`monitok-ctl.sh`)

A stopped proxy cuts every proxied app off from HTTPS, so "off" keeps the proxy up and changes only what it decrypts:

- The unit has `Environment=MONITOK_ALLOW=<hosts.txt regex>`, then `EnvironmentFile=-/opt/monitok/capture.env` (its value wins), and `ExecStart` passes `--set allow_hosts=${MONITOK_ALLOW}`.
- `off` writes `MONITOK_ALLOW=(?!)` (matches nothing), `on` writes `^(host1|host2|...)(:[0-9]+)?$` with dots escaped as `[.]`. The anchors matter: mitmproxy only searches, so an unanchored `chatgpt[.]com` also decrypts `ab.chatgpt.com`. Each switch restarts the proxy. `install.sh` and `monitok-ctl.sh` build the same string (`tests/test_capture_allow_hosts.py`). The trailing `$` is literal in `Environment=` and `capture.env`, `$$` in the transparent unit's `ExecStart`. The script never writes an empty value (it would decrypt every host); `status` warns about one.
- mitmproxy (checked on 12.2.3): `allow_hosts` is a list of case-insensitive regexes searched in the `host:port`, `SNI:port`, `Host:port` names; a connection matching none passes as raw TCP (no flow, no line). The guard's probe URL `http://mitm.it/` is answered by the proxy itself, so the guard stays green while off.
- `status` reads the live `allow_hosts` from `/proc/<MainPID>/cmdline`.
- Transparent mode: `off` runs `systemctl disable --now` on the refresh timer, then on `monitok-capture.service` (its stop removes the rules); `on` enables both.
- A unit from an older `install.sh` ignores `capture.env`: re-run `install.sh` once before `off`.

### Picking up the variables

- `/etc/environment` (our block) covers every shell: pam_env reads it at each login (SSH, console, desktop; bash, zsh, fish). Plain `KEY=value`, no `export`, no quotes (pam_env does not expand `$`); a value with a character outside `A-Za-z0-9._:/*+@%,[]-` is left out with a warning. Each install rewrites the block atomically; your other lines stay byte for byte. Transparent mode: CA variables only.
- `/etc/profile.d/monitok.sh`: bash and sh login shells only. A new terminal tab inherits the old environment; tmux and screen keep theirs until restarted (`tmux kill-server`).
- `/etc/environment.d/90-monitok.conf`: `systemd --user` and the graphical session (next desktop login), not SSH.
- Test without logging out: `source /etc/profile.d/monitok.sh`, then start the app from that shell. Single-instance apps (VS Code, Claude Desktop): close all windows first.
- `chatgpt.com`, `openrouter.ai`, `opencode.ai` serve both website and API: through the proxy they are decrypted, but only the schema fields are written, never page or chat content. Browser chat on other sites (claude.ai) is never captured.
- Apps started before a mode switch keep their old environment. Not covered: Docker ([manual setup](#docker-containers)), macOS.

### System services

A system service reads no `/etc/environment`, `/etc/environment.d` or `/etc/profile.d`, so without a drop-in nothing is captured. For each unit in `MONITOK_SERVICES` (default `hermes-gateway`, skipped if missing), proxy mode writes `/etc/systemd/system/<unit>.service.d/monitok-proxy.conf` with the variables of the `/etc/environment` block, CA variables included (Python SDKs use their own bundle: without them every call fails with `CERTIFICATE_VERIFY_FAILED`).

- `MONITOK_SERVICES` is the complete list, not an addition: `my-agent` alone drops the `hermes-gateway` drop-in. Write `"hermes-gateway my-agent"`.
- Removal ignores the list: transparent mode and `uninstall.sh` delete every `*.service.d/monitok-proxy.conf` and print each unit. A proxy-mode re-run also removes drop-ins of units no longer listed.
- The installer does not restart the unit (that kills calls in flight); no logout needed. Restart when idle: `sudo systemctl restart <unit>`. Service installed after the capture? Re-run `sudo capture/install.sh` when idle, then restart it.
- User-scope units (`systemctl --user`) read `/etc/environment.d`: no drop-in.
- A leftover drop-in cuts the service off when nothing answers on the proxy port (proxy uninstalled, or transparent mode). Find hand-made ones with `systemctl cat <unit>`, remove, `systemctl daemon-reload`, restart.
- What a running service really has: `tr '\0' '\n' < /proc/$(systemctl show -p MainPID --value <unit>)/environ | grep -i proxy`

### Docker containers

The installer does not configure containers (baseline for a personal machine). The proxy listens on `127.0.0.1:9090` only, and the nft rules do not see container traffic, so bridge-network containers are missed. A container on `network_mode: host` shares the host loopback and works with three things: the network mode, the proxy variables, trust in the CA.

```yaml
x-mitm-capture: &mitm-capture
  network_mode: host
  environment:
    HTTPS_PROXY: http://127.0.0.1:9090
    https_proxy: http://127.0.0.1:9090
    NO_PROXY: localhost,127.0.0.1,::1
    no_proxy: localhost,127.0.0.1,::1
    SSL_CERT_FILE: /etc/monitok/host-ca.crt        # Python, curl
    REQUESTS_CA_BUNDLE: /etc/monitok/host-ca.crt
    CURL_CA_BUNDLE: /etc/monitok/host-ca.crt
    NODE_EXTRA_CA_CERTS: /etc/monitok/mitmproxy-ca.pem   # Node: adds to its own bundle
    NODE_USE_ENV_PROXY: "1"
  volumes:
    # host bundle (Debian/Ubuntu path; Fedora/RHEL: /etc/pki/tls/certs/ca-bundle.crt)
    - /etc/ssl/certs/ca-certificates.crt:/etc/monitok/host-ca.crt:ro
    - /opt/monitok/mitmproxy-ca-cert.pem:/etc/monitok/mitmproxy-ca.pem:ro

services:
  my-agent:
    image: ...
    <<: *mitm-capture
```

- `<<:` replaces whole keys: a service with its own `environment:` or `volumes:` must repeat these entries. `docker run`: `--network host -e HTTPS_PROXY=... -v ...:ro`.
- Recreate after a change (`docker compose up -d`; a restart keeps the old environment). That cuts calls in flight: do it when idle, after backing up `compose.yaml` and the app config.

Costs of host network:

- No compose DNS: use `127.0.0.1:<published port>`. `ports:` is ignored. If the proxy stops, the container loses HTTPS.
- **Port clashes:** a port the container listens on must be free on the host. Compare `docker exec <c> cat /proc/net/tcp` (state `0A`) with `ss -ltn`, and change the port in the app's config (Hermes gateway: `API_SERVER_PORT`, default 8642).
- **Bind loopback, not `0.0.0.0`:** every container listener becomes a host listener, so `0.0.0.0` exposes it to the LAN. Set the app's bind host to `127.0.0.1` (Hermes `webapp.host`, `public_url` on the new port) and drop `ports:`.

If the container already sets its own:

- `HTTPS_PROXY`: replaced, the other proxy is skipped. Not supported.
- `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`: replaced, its CA is lost. Mount one file = its CA + `/opt/monitok/mitmproxy-ca-cert.pem`.
- Calls to other containers by name go to the proxy, which cannot resolve them: add the names to `NO_PROXY`.

Avoid Docker's global proxy (`proxies` in `~/.docker/config.json`): bridge containers and `docker build` get `HTTPS_PROXY` and lose HTTPS. A host-network row shows the process name inside the container, not the container name, and can be `unknown` when the process runs as another user than the proxy. Not supported: bridge containers, container names as app names.

## The nftables layer (transparent mode)

```
table inet monitok                          (IPv4 + IPv6 in one table)
  set llm4 / llm6  { flags timeout; timeout 1h }
  chain output (nat hook output)
    meta skuid 0 return                      (proxy's own upstream: no loop)
    ip  daddr @llm4 tcp dport 443 redirect to :9090
    ip6 daddr @llm6 tcp dport 443 redirect to :9090
```

- No `User=` line (nft needs root). Rules are applied by `ExecStartPre` and flushed by `ExecStopPost`: they exist only while the service runs.
- **Owner guard** `meta skuid 0 return`: mitmdump runs as root, so its own upstream connections bypass the redirect. Root processes are never captured.
- **IP sets, not hostnames:** netfilter cannot match names. `refresh` resolves `hosts.txt` with `getent ahosts` and re-adds every IP; `monitok-refresh.timer` runs it every 2 min. An IP expires 1 h after it was last seen. A brand-new IP is missed until the next refresh.
- `refresh` does nothing if the table is absent: a stopped service stays fail-open while the timer fires.
- `apply` recreates the table, `flush` deletes it. Env: `MONITOK_HOSTS`, `MONITOK_PROXY_UID` (default `0`), `MONITOK_SET_TIMEOUT` (default `1h`).

Verify: `sudo nft list table inet monitok`.

## TLS trust layer

Each client family reads a different trust store, and all must trust the Monitok CA:

| Client | Trust store | Covered by |
|---|---|---|
| System tools, Electron | `/etc/ssl/certs/ca-certificates.crt` | `monitok-ca.crt` in `/usr/local/share/ca-certificates/` + `update-ca-certificates` (Debian/Ubuntu); `/etc/pki/ca-trust/source/anchors/` + `update-ca-trust` (Fedora/RHEL/Arch) |
| Python SDKs (httpx, requests, openai) | certifi's own bundle | `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` / `CURL_CA_BUNDLE` pointing at the system bundle |
| Node | its own bundle | `NODE_EXTRA_CA_CERTS` |
| Firefox, Chromium | NSS: each profile's `cert9.db`, `~/.pki/nssdb`, snap Chromium `~/snap/chromium/current/.pki/nssdb` | `certutil -d sql:<db> -A -t "C,," -n monitok -i ~/.local/share/monitok/mitmproxy/mitmproxy-ca-cert.pem` (the installer does it for every DB under `~/.pki`, `~/.mozilla`, `~/snap`) |

Classic failure: `curl` works but a Python client fails with `CERTIFICATE_VERIFY_FAILED` (the certifi gap). Check the running process, not the unit file: `tr '\0' '\n' < /proc/<pid>/environ | grep -iE 'SSL|CERT|CA_'`. A drop-in that has no `[Service]` header is silently ignored. Restart browsers after importing the CA.

## Life of a captured call

1. An app opens HTTPS to a provider, through the proxy (proxy mode) or redirected by nft (transparent). mitmdump does the TLS handshake with the Monitok CA.
2. The `request` hook resolves the calling process (the client connection is surely still open) and stores it in `flow.metadata`. The proxy then opens its own TLS connection to the provider.
3. The `response` hook resolves the host, filters on LLM hosts, extracts model and message count from the request and token usage from the response (streamed SSE included), and appends one JSONL line, flushed at once. No model anywhere: no line.

An SSE response (`text/event-stream`, uncompressed, LLM host) is forwarded live (`responseheaders` turns streaming on); the addon keeps a bounded copy only to read usage. Other responses are buffered and read whole. `latency_s` is the whole proxied round trip. A call cut before its end (client abort, upstream drop) triggers the `error` hook, not `response`: no line.

## The addon (`monitok_capture.py`)

### Host filter

`LLM_HOSTS` is a substring list matched against the host name. In transparent mode `request.host` comes from the destination IP, so the addon prefers the Host header, then SNI, then `request.host`. `provider` (`_provider_for`) is the first known name in the host name, with aliases for hosts whose domain lacks it. A host must be in `hosts.txt` (decrypted) and in `LLM_HOSTS` (logged).

### App attribution

Resolved in the `request` hook, because a short-lived client connection may be closed by response time. The client source port is mapped to a process with `ss -tHnp state established`:

- With a state filter iproute2 omits the state column, so fields are indexed from the end.
- The same client port appears twice (the caller and the proxy's own socket). The proxy's entry is skipped by pid, never by name, or every row would say `mitmdump`.
- The cache is replaced on each fresh snapshot (2 s TTL; a young unknown connection forces one refresh), so a reused ephemeral port cannot inherit an old name.
- Fallback `"unknown"`, with `peer` kept.

### Model and message extraction

`_extract_model` reads OpenAI `messages` and Responses-API `input` (a list, or a plain string counted as one message), and falls back to the query parameters `model`, `modelId`, `deployment`. Prompt text is never recorded, only counts.

### Skipped calls

A call to a listed host that names no model (request, query or response) is not a generation (telemetry, `/models` probes, pages). `response()` writes no line and bumps a per-host counter, saved to `skipped-<YYYY-MM-DD>.json` in the log folder:

    {"day": "2026-11-15", "updated": "<UTC ISO time>", "skipped": {"api.anthropic.com": 1234}}

The same file can hold `limits_watch` ([Subscription limits](#subscription-limits)).

- Rewritten atomically, at most every 30 s while calls are skipped, at the UTC day change and in the `done` hook. A same-day restart continues from the saved counts; after a quiet spell the latest counts stay unsaved until the next skipped call or a normal shutdown (a hard kill loses them).
- Not a `*.jsonl`: the parser never reads it as requests. A write failure goes to stderr and never stops the addon.
- A chat host's count jumping while its chat rows stop means the model can no longer be read. Only the HTTP `response()` hook skips.

### Usage extraction (tokens, no cost)

- OpenAI chat/completions: top-level `usage`. Responses API: `response.usage` of the `response.completed` SSE event.
- Anthropic: `message.usage`. `message_start` has only input tokens, so the final `message_delta` usage is merged: a delta `input_tokens` of `0` counts as absent, cache counts of both events add up.

`cached_tokens` comes from, in order: `prompt_tokens_details.cached_tokens` (OpenAI), `input_tokens_details.cached_tokens` (Responses), Anthropic `cache_read_input_tokens` (`cache_creation_input_tokens` when only writes are reported), top-level `usage.cached_tokens`. SSE scanning reads `data:` lines and skips `[DONE]`.

A live-forwarded SSE body is never stored whole: the addon keeps the first 64 KiB (Anthropic `message_start`) and the last 512 KiB (`message_delta`, last chat chunk, `response.completed`). A cut event at either seam is discarded, so one event bigger than the 512 KiB tail is lost (null tokens). A response with a `Content-Encoding` other than `identity` stays on the buffered path. If the copy fails the forwarded bytes are untouched and the row has null tokens (a call whose model is only in the stream then counts as skipped). At most 64 streams are tapped at once.

Anthropic rows show `reasoning_tokens: 0`: thinking tokens are folded into `output_tokens`.

**Cost is not computed in the addon.** The dashboard applies the rate in force at each record's timestamp ([pricing.md](pricing.md)). One exception: for HTTP OpenRouter responses a finite non-negative `usage.cost` is kept verbatim (zero included) as `reported_cost_usd` with `reported_cost_source: "openrouter.usage.cost"`. Other providers' `usage.cost` is not assumed to be USD.

### Responses API over WebSockets

The addon watches server-side text events on WebSockets to `api.openai.com/v1/responses` and `chatgpt.com/backend-api/codex/responses`. `response.created` starts timing; only a matching `response.completed` emits a row, correlated by response ID. Failed or incomplete responses emit nothing; a completion with no observed creation has null latency; the HTTP 101 handshake is not a generation. Rows have `transport: "websocket"`, `response_status: "completed"`, `status: null`, only bounded metadata and validated numbers, and are JSONL only (no OTLP). Limits per connection: 128 active responses, 4096 terminal IDs, 1 h TTL, 4 MiB per event; beyond that capture stops until it reconnects.

### Record schema

| Field | Meaning |
|---|---|
| `ts` | UTC time the call finished |
| `host`, `provider` | provider host and a short name derived from it |
| `app`, `peer` | local process name (`unknown` if not found); client `ip:port` to trace `unknown` rows |
| `method`, `path` | HTTP method and path; query string dropped except `model`, `modelId`, `deployment` |
| `status`, `latency_s` | HTTP status and full round-trip time |
| `model`, `resp_model` | model asked for; the one the response names, only when different (relayed calls) |
| `request_msgs` | number of messages in the request |
| `prompt_tokens`, `completion_tokens`, `total_tokens` | provider-reported counts |
| `cached_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`, `reasoning_tokens` | cache and reasoning counts, when reported |
| `key_fp` | first 16 hex characters of the SHA-256 of the API key. The key is never stored |
| `reported_cost_usd`, `reported_cost_source` | OpenRouter only: the charge it reports |
| `transport`, `response_id`, `response_status`, `latency_basis` | Responses-API WebSocket calls only |
| `limits` | subscription limit windows, only when the response carries them ([Subscription limits](#subscription-limits)) |

Token fields can be `null`. Lines are appended and flushed per write. Files are mode 600 in proxy mode, 666 in transparent mode (root writes, the dashboard user must read); existing files and the folder keep their permissions. A failed write (full disk) goes to stderr, is retried on the next call and never kills the addon.

### Request and response facts

Each key below is absent when unknown (like `limits`), an unreadable field is a missing key, nothing raises, and no content is kept (no text, key or prompt): only short raw labels (capped, 128 chars at most), counters and ids.

Indexed fields go through the parser (`parser_mitm.RAW_FACTS`) into SQLite columns (schema v5, `PARSER_VERSION` 3); capture-only fields stay in the JSONL (the parser leaves them in `extra`), the log is the source and `reindex` rebuilds the index.

The capture does not log headers, so the header names come from client code and binaries, not from logged traffic.

| Field | Source | Absent when | Kept |
| --- | --- | --- | --- |
| `session_id` + `session_src` | first of headers `X-Claude-Code-Session-Id` (`claude-code`), `x-opencode-session` (`opencode`), `x-grok-conv-id` (`grok`), then body `session_id` (`body`, OpenRouter), then body `prompt_cache_key` (`prompt_cache_key`) | none is sent (Hermes to Anthropic sends none: no fallback) | indexed |
| `cache_write_5m`, `cache_write_1h` | `usage.cache_creation.ephemeral_5m_input_tokens` / `ephemeral_1h_input_tokens`, plain JSON or SSE (largest value across events); 0 is kept | the usage has no `cache_creation` object | indexed |
| `reasoning` | requested level: `reasoning_effort`, `reasoning.effort`, `output_config.effort`; else `budget:<n>` from `thinking.budget_tokens` or `reasoning.max_tokens`; else the `thinking.type` (`adaptive`, `enabled`, `disabled`) or `none` for `reasoning.enabled` false | the request asks for nothing | indexed |
| `stop_reason` | `stop_reason` (Anthropic, also the SSE `message_delta`) or `finish_reason` (OpenAI-like, OpenRouter), raw, last one seen | no value in the body | indexed |
| `error_type` | status >= 400: body `error.type`, else `error.code` | status < 400 or no readable error | indexed |
| `ttft_s` | seconds from request start to the first streamed chunk, stamped in `_sse_tap` | not a tapped SSE stream | capture only |
| `n_tools` | length of the request `tools` list (0 kept) | no `tools` list | capture only |
| `resp_id` | response `id` (also `message.id`, `response.id`) | none | capture only |
| `request_id` | response header `request-id` or `x-request-id` | none | capture only |
| `or_upstream` | OpenRouter response `provider` (the upstream that served the call) | other providers, or none | capture only |
| `server_tools` | counters of `usage.server_tool_use` | none | capture only |
| `service_tier` | `{"req": ..., "resp": ...}`: request `service_tier`, response `usage.service_tier` | neither side | capture only |
| `retry_after` | response header `retry-after`, status >= 400 only | status < 400 or no header | capture only |

The parser adds two derived record fields at read time (also columns): `reasoning_level` = `none|low|medium|high|max|budget:<n>|other` from `reasoning`, and `stop_class` = `end|cut|tool|refusal|other` from `stop_reason` (`parser_mitm.STOP_CLASSES`).

The old record key `session_id` (a hash of ts, model and prompt preview, unique per call) is now `call_hash`; `session_id` is the client session.

### Subscription limits

A line has `limits` only when the provider sent a readable limit header or event for that response. The fields are absent when the provider sends none: API-key Anthropic calls and other providers' lines have no `limits` key. Within a window, an unknown field is absent, never `null`. Example (Codex):

    "limits": [{"window": "5h", "window_min": 300, "used_pct": 27.0, "resets_at": 1795643071}]

| Field | Meaning |
|---|---|
| `window` | window name: `5h`, `7d`; Codex lengths other than 300 and 10080 minutes are `<n>m` |
| `used_pct` | percent used (0-1000 accepted). A window without a valid one is not written |
| `resets_at` | reset time, unix seconds |
| `window_min` | window length in minutes, Codex only |
| `status` | window status, Anthropic only |

Only these names are read:

- Anthropic, HTTP headers: `anthropic-ratelimit-unified-<window>-utilization` (a fraction, stored x 100), `-reset`, `-status`, with `<window>` like `5h` or `7d` (a suffix such as `7d_<name>` is accepted, none was observed).
- OpenAI Codex, HTTP headers: `x-codex-{primary,secondary}-{used-percent,window-minutes,reset-at}`. A window without positive minutes is dropped. Other limit families are not written.
- OpenAI Codex, WebSocket: the server event `codex.rate_limits`, `rate_limits.{primary,secondary}.{used_percent,window_minutes,reset_at}`. The 101 handshake is not read. An event whose `metered_limit_name` or `limit_name` names another limit than `codex` is not written. The event has no response id: it waits for the next `response.created` and goes on that response's completed line, once. It is dropped, unused, when a response ends first (`response.completed`, `failed`, `incomplete`, `cancelled` or `error`, with or without a line) or when a server message cannot be read (binary, over 4 MiB, not a JSON object). This assumes one request at a time per connection: pipelined requests can lose their limits. No event, or no `response.created` seen: no `limits`.
- Gemini: not captured.

These names are not a documented contract. To make a format change visible, `skipped-<day>.json` has a `limits_watch` key for the two subscription hosts, `api.anthropic.com` and `chatgpt.com` (no other host), with names and counts, never values:

    "limits_watch": {"api.anthropic.com": {"seen": 12, "missing": 1, "unparsed": {"anthropic-ratelimit-unified-5h-usage": 3}}}

- `seen`, `missing`: written chat lines with and without `limits`: `/v1/messages` with status 200 on `api.anthropic.com`, `/backend-api/codex/responses` with HTTP status 200 or a completed WebSocket response on `chatgpt.com` (a warm-up response counts too). API-key Anthropic calls count as `missing`.
- `unparsed`, HTTP: response headers (any path of the two hosts) whose name contains `ratelimit`, `rate-limit`, `used-percent` or `reset` and that gave no fact (unknown name, rejected value, dropped window). Known headers that carry no window fact are left out, and so are the documented API-key families (`anthropic-ratelimit-{requests,tokens,input-tokens,output-tokens}-*`, `anthropic-priority-*`).
- `unparsed`, WebSocket: `codex.rate_limits` when it cannot be read in full or names another limit, any other server event type containing `rate_limit`, and `additional_rate_limits` when that key is not null.
- At most 100 distinct names per host and day (128 characters each); the rest count as `other`. Saved like the [skipped counts](#skipped-calls).

The dashboard shows the reads in a "Subscription limits" card on `/money` (no card without a read in the window). `/health` lists format alerts (the card exists only with an alert or a read in the window): a window no longer read while chat calls go on, and the `unparsed` names of the two newest `skipped-<day>.json` files, except a short list of known names (`LIMITS_ALERT_IGNORED` in `monitok/config.py`; the capture still counts them).

## OpenTelemetry export

`MONITOK_OTLP_ENDPOINT=http://<collector>:4318` (pass it to `install.sh`) also sends each record as one OTLP/JSON span to `<endpoint>/v1/traces`. The JSONL stays the source of truth. Export is batched (5 s) on a daemon thread, best effort, one stderr line per outage, never blocks a flow.

Mapping (JSONL field -> span attribute):

- provider (plus host for Google) -> `gen_ai.provider.name`; path -> `gen_ai.operation.name` (`chat`, `embeddings`, `text_completion`) and `url.path`
- model, resp_model -> `gen_ai.request.model`, `gen_ai.response.model`
- prompt plus cache -> `gen_ai.usage.input_tokens` (includes cached tokens, per the convention); cache read, write -> `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens`; completion, reasoning -> `gen_ai.usage.output_tokens`, `gen_ai.usage.reasoning.output_tokens`
- host, method, status -> `server.address`, `http.request.method`, `http.response.status_code`, `error.type` (status >= 400)
- app -> `process.executable.name`; request_msgs, key_fp -> `mitm.request_msgs`, `mitm.key_fp`

Span name `{operation} {model}`, kind CLIENT. The GenAI conventions are still "Development": names may change.

## Operations cheat-sheet

```bash
# proxy mode
/opt/monitok/monitok-ctl.sh status               # running | off | uninstalled | broken
systemctl status monitok-proxy; systemctl list-timers monitok-guard
journalctl -u monitok-proxy -f                    # live proxy log
journalctl -u monitok-guard --since -10min        # guard restarts and failures
sudo systemctl restart monitok-proxy              # drops in-flight calls

# transparent mode
systemctl status monitok-capture; systemctl list-timers monitok-refresh
sudo nft list table inet monitok                  # rules and provider IP sets live?
sudo /opt/monitok/monitok-nft.sh refresh          # force re-resolve now
sudo systemctl restart monitok-capture            # drops in-flight calls
```

After a restart, `journalctl -u <unit> --since -2min | grep -c 'Addon error'` must print 0.

Streaming check (after changing streaming code, or when a client shows answers in one block): `OPENROUTER_API_KEY=... python3 capture/stream_check.py` makes one real call (about 600 output tokens). `--direct` is the no-proxy reference, `--gzip` adds `Accept-Encoding: gzip`.

## Known pitfalls

**Network and interception**

1. **Stale provider IPs (transparent):** CDN rotation makes calls bypass the proxy until the next refresh. A provider vanished from today's file: check `systemctl list-timers monitok-refresh`, run `refresh` by hand.
2. **`block_global`:** mitmproxy's default kills client connections from a public source IP, so with global IPv6 every IPv6 LLM call dies silently. The transparent unit runs `--set block_global=false`; never remove it.
3. **One interceptor at a time:** no interactive mitmproxy on the same port or nft redirect while the service runs.
4. **Containers are not captured** unless on host network ([Docker containers](#docker-containers)). Certificate-pinned apps fail TLS against the Monitok CA (rare among LLM SDKs).

**Service and privilege**

5. **A restart kills in-flight calls.** Restart when idle.
6. **Rules left behind (transparent):** a crashed service (`kill -9`) can leave a redirect to a dead port, and all provider calls fail with connection refused. `monitok-nft.sh flush` clears it.
7. **Mode switch leaves the old mitmdump running:** `systemctl disable --now a b c d` aborts entirely if any listed unit file is missing, so the scripts stop units one by one. After a switch, `ps -eo user,lstart,args | grep mitmdump` should show one process, started just now.
8. **Never deploy a half-edited addon:** a syntax or name error makes every response hook raise (`Addon error` in the journal) until the next restart. Deploy only a copy that passes `python3 -m pytest`, then check the journal.

**Data quality**

9. **Streamed 200 with null tokens:** some streamed calls finish without the usage chunk in the proxied body. The row has status 200 and null tokens; the dashboard flags "no usage". Not fixable at the proxy.
10. **`/models` probes, telemetry, other non-chat endpoints:** no line, only a count in `skipped-<day>.json`. Old logs hold `model: null` lines; the dashboard ignores them.
11. **Attribution races:** calls under about 2 s can miss the process lookup (`unknown`). Old rows are never retrofitted.
12. **Timezones:** `ts` and file names are UTC; the dashboard displays in `MONITOK_TIMEZONE` or the machine zone. Never compare a local day with a UTC file directly.

## Several writers, one log

More than one process may append to the same day file (the addon, a plugin). Every writer follows these rules:

- File `<LOG_DIR>/<YYYY-MM-DD>.jsonl`, the UTC day of the call.
- Open with `os.open(path, O_WRONLY | O_APPEND | O_CREAT, 0o600)`. Build the whole line (JSON + `\n`) first, write it with ONE `os.write`. Keep a line under 4 KB.
- `json.dumps` with the default separators (the parser looks for the exact text `"model": null`). Never write a line with no model at all: `model` may be `null` only when the response names the model in a string `resp_model` (a relayed call), which the parser reads.
- Never rewrite, truncate, rename or compress a file (the dashboard compresses old days).
- Field `source` = who wrote the line (`mitm` by default). Extra fields are ignored by the parser.
- Facts only: never an estimated cost, a prompt, a response or a key.
- No de-duplication: two writers logging the same call count it twice. One writer per app.

Reader side: the parser does not read a last line that lacks `\n` (still being written); its cursor stays at the start of that line and the next read takes it whole. `.jsonl.gz` files are closed days and read normally.
