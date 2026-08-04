"""Edition gate: public serves the core pages only, full serves everything."""

import http.client
import threading
import urllib.error
import urllib.request

import pytest

from monitok import aggregator, config, server
from tests.conftest import DEV_PAGES, needs_dev_pages

PUBLIC_OK = ["/", "/scope", "/money", "/health", "/pricing", "/v4/app.js", "/v4/app.css",
             "/v4/v4-scope.html", "/v4/v4-pricing.html", "/v4/charts/spend.js", "/api/prices"]
FULL_ONLY = ["/v4", "/v4/", "/v4/index.html", "/v4/v4-showcase.html", "/v4/v4-live.html",
             "/v4/v4-charts.html", "/v4/v4-overview.html", "/v4/shared.css",
             "/to-improve", "/to-improve.html", "/v4/v4-to-improve.html"]
# Removed pages: 404 in both editions.
GONE = ["/legacy", "/legacy.html", "/index.html", "/analytics", "/analytics.html", "/speed",
        "/analytics-v3", "/monitok.html", "/v3/core.js"]
# Un-normalised spellings of full-only pages; sent as-is (urllib would not keep them).
BYPASS = ["/v4/./index.html", "/v4//v4-showcase.html", "/./v4/v4-live.html", "/v4/./shared.css",
          "/x/../v4/shared.css", "//to-improve", "/./to-improve", "/v4//v4-to-improve.html",
          "/./v4/v4-charts.html", "/x/../to-improve"]


@pytest.fixture
def base(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(server, "LOG_DIR", str(logs))
    aggregator._records.clear()
    server.DashboardHandler.cursors = {}
    httpd = server.create_server("127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    aggregator._records.clear()


def _status(url: str) -> int:
    try:
        with urllib.request.urlopen(url) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


@pytest.mark.parametrize("path", PUBLIC_OK)
def test_public_serves_core_pages(base, monkeypatch, path):
    monkeypatch.setattr(config, "EDITION", "public")
    assert _status(base + path) == 200


@pytest.mark.parametrize("path", FULL_ONLY)
def test_public_hides_full_only_pages(base, monkeypatch, path):
    monkeypatch.setattr(config, "EDITION", "public")
    assert _status(base + path) == 404


@needs_dev_pages
@pytest.mark.parametrize("path", FULL_ONLY)
def test_full_serves_everything(base, monkeypatch, path):
    monkeypatch.setattr(config, "EDITION", "full")
    assert _status(base + path) == 200


@pytest.mark.parametrize("edition", ["public", "full"])
@pytest.mark.parametrize("path", GONE)
def test_removed_pages_are_404(base, monkeypatch, edition, path):
    monkeypatch.setattr(config, "EDITION", edition)
    assert _status(base + path) == 404


def _raw_status(base: str, path: str) -> int:
    host, port = base.removeprefix("http://").split(":")
    conn = http.client.HTTPConnection(host, int(port))
    try:
        conn.request("GET", path)  # http.client sends the path untouched
        return conn.getresponse().status
    finally:
        conn.close()


@pytest.mark.parametrize("path", BYPASS)
def test_public_blocks_unnormalised_paths(base, monkeypatch, path):
    monkeypatch.setattr(config, "EDITION", "public")
    assert _raw_status(base, path) == 404


@needs_dev_pages
@pytest.mark.parametrize("path", BYPASS)
def test_full_serves_unnormalised_paths(base, monkeypatch, path):
    monkeypatch.setattr(config, "EDITION", "full")
    assert _raw_status(base, path) == 200


def test_legacy_pricing_url_still_redirects_in_public(base, monkeypatch):
    monkeypatch.setattr(config, "EDITION", "public")

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    with pytest.raises(urllib.error.HTTPError) as e:
        opener.open(base + "/pricing-gaps")
    assert e.value.code == 302


def test_header_menu_follows_edition(base, monkeypatch):
    for ed in ("public", "full"):
        monkeypatch.setattr(config, "EDITION", ed)
        body = urllib.request.urlopen(base + "/v4/app.js").read().decode()
        assert f'const DASHBOARD_EDITION = "{ed}";' in body


def test_to_improve_link_is_full_only(base, monkeypatch):
    """The nav entry is added by app.js only when DASHBOARD_EDITION is full; the page itself is 404 in public."""
    monkeypatch.setattr(config, "EDITION", "full")
    body = urllib.request.urlopen(base + "/v4/app.js").read().decode()
    assert 'DASHBOARD_EDITION === "full" ? [["to-improve", "To improve", "/to-improve"]]' in body
    if DEV_PAGES:
        page = urllib.request.urlopen(base + "/to-improve").read().decode()
        assert "<title>To improve" in page and "chartCostSplit" in page
    monkeypatch.setattr(config, "EDITION", "public")
    body = urllib.request.urlopen(base + "/v4/app.js").read().decode()
    assert 'const DASHBOARD_EDITION = "public";' in body


def test_default_edition_is_public(monkeypatch):
    import importlib
    monkeypatch.delenv("MONITOK_EDITION", raising=False)
    try:
        assert importlib.reload(config).EDITION == "public"
    finally:
        monkeypatch.setenv("MONITOK_EDITION", "full")
        importlib.reload(config)
