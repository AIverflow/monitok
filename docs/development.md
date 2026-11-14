# Development

## Pipeline

```
capture/monitok_capture.py -> <day>.jsonl -> parser_mitm -> aggregator -> presenter -> server (HTTP) / CLI
```

- `monitok/parser_mitm.py`: reads the JSONL incrementally (byte cursor) and prices each record.
- `aggregator.py`: buckets records into the five periods (`month`, `week`, `day`, `h3`, `h1`), totals, sparklines.
- `presenter.py`: shapes API and CLI output, resamples to `config.MAX_POINTS`.
- `server.py`: stdlib `http.server`, JSON API under `/api/`, pages from `web/v4/`.
- `pricing.py`, `autopricing.py`, `pricing_sources.py`: rates; see [pricing.md](pricing.md).

State is in memory only: every start re-parses all logs. After a backend change: `./start.sh restart`. `AGENTS.md` has the full file map, conventions and pitfalls.

## Tests

```bash
python3 -m pytest                              # fast suite, parallel, browser tests excluded (~17 s)
python3 -m pytest tests/test_scope_page.py -m e2e  # one file (browser files need -m e2e)
python3 -m pytest -m e2e -n 4                  # every browser test (~15 s); more workers crash Chromium
python3 -m pytest tests/test_e2e.py -m e2e -v  # the E2E that boots the real server (needs :8487 free)
```

Browser tests need `playwright` (`pip install playwright pytest pytest-xdist`, then `playwright install chromium`). `pytest.ini` defaults: `-n auto`, `-m "not e2e"`. Tests isolate themselves from your data with the variables in [configuration.md](configuration.md). Scratch and log files go under `tmp/` (git-ignored).

## Capture changes

`monitok_capture.py` runs from `/opt/monitok/`, a copy made by the installer. After editing: run the tests, then `sudo ./capture/install.sh` (drops calls in flight: do it when idle). See [known pitfalls](capture-reference.md#known-pitfalls).

## Versions

- The number is `__version__` in `monitok/__init__.py`, the only place it is written. `pyproject.toml` reads it from there.
- `0.x.y`: `y` for a fix, `x` for a feature. Stays `0.x` while the API shape can change.
- Release: bump `__version__`, then tag `vX.Y.Z`.
- `python3 -m monitok --version` and `meta.version` in `/api/mitm-dashboard` and `/api/prices` show it.
