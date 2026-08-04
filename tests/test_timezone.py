"""MONITOK_TIMEZONE: config default/validation and day-bucket boundaries per zone.

config.TIMEZONE is read at import (and aggregator copies it), so each case runs
in a fresh interpreter with its own environment.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PROBE = """
import json
from datetime import datetime
from monitok import config
from monitok.aggregator import calendar_window
now = datetime(2026, 11, 14, 15, 30)
day = calendar_window("day", 0, now)
yday = calendar_window("day", 1, now)
print(json.dumps({"tz": config.TIMEZONE, "day": [str(day[0]), str(day[1])], "yday": [str(yday[0]), str(yday[1])]}))
"""


def _probe(**env: str) -> dict:
    e = {k: v for k, v in os.environ.items() if k not in ("MONITOK_TIMEZONE", "TZ")}
    e.update(env, PYTHONPATH=str(ROOT))
    out = subprocess.run([sys.executable, "-c", PROBE], env=e, cwd=ROOT, capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_utc_day_starts_at_utc_midnight():
    r = _probe(MONITOK_TIMEZONE="UTC")
    assert r["tz"] == "UTC"
    assert r["day"] == ["2026-11-14 00:00:00", "2026-11-14 15:30:00"]
    assert r["yday"] == ["2026-11-13 00:00:00", "2026-11-14 00:00:00"]


def test_tokyo_day_starts_at_previous_utc_15h():
    r = _probe(MONITOK_TIMEZONE="Asia/Tokyo")  # UTC+9, no DST; 15:30 UTC is already 00:30 on the 15th there
    assert r["tz"] == "Asia/Tokyo"
    assert r["day"] == ["2026-11-14 15:00:00", "2026-11-14 15:30:00"]
    assert r["yday"] == ["2026-11-13 15:00:00", "2026-11-14 15:00:00"]


def test_paris_day_is_cet_in_november():
    r = _probe(MONITOK_TIMEZONE="Europe/Paris")
    assert r["day"][0] == "2026-11-13 23:00:00"


def test_invalid_override_falls_back_to_machine_zone():
    r = _probe(MONITOK_TIMEZONE="Not/AZone", TZ="Asia/Tokyo")
    assert r["tz"] == "Asia/Tokyo"


def test_tz_env_is_the_default_when_no_override():
    assert _probe(TZ="Asia/Tokyo")["tz"] == "Asia/Tokyo"


def test_everything_invalid_ends_in_valid_zone():
    from zoneinfo import ZoneInfo
    r = _probe(MONITOK_TIMEZONE="nope", TZ="nope")
    ZoneInfo(r["tz"])  # whatever the machine says, it is a real zone (UTC at worst)


def test_server_injects_zone_into_pages():
    from monitok import config, server
    assert f"const DASHBOARD_TZ = {json.dumps(config.TIMEZONE)};" in server._colors_js()
