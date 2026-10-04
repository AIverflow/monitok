# capture

A mitmproxy addon that logs one JSON line per LLM API call (token counts, never prompts), plus the installer that sets it up as a systemd service.

| File | Role |
|---|---|
| `install.sh`, `uninstall.sh` | Set up and remove the capture on Linux (`sudo ./capture/install.sh`) |
| `monitok_capture.py` | The mitmproxy addon; writes `~/.local/share/monitok/logs/<YYYY-MM-DD>.jsonl` |
| `hosts.txt` | LLM provider hosts that get intercepted |
| `monitok-guard.sh` | Proxy mode: probes the proxy every 30 s and restarts it |
| `monitok-nft.sh` | Transparent mode: nftables redirect of provider IPs |
| `monitok-ctl.sh` | `status` (read-only), `on`, `off`: show or switch the capture state |
| `stream_check.py` | Manual check, not installed: one tiny real OpenRouter call through the proxy, tells whether a streamed answer arrives progressively or in one block |

Documentation:

- [docs/capture.md](../docs/capture.md): install, verify, what is recorded, states, recovery, uninstall
- [docs/capture-reference.md](../docs/capture-reference.md): units, TLS trust, nftables, record schema, pitfalls
