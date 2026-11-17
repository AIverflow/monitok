"""Capture log files: listing (plain and gzip) and housekeeping (compress / purge old days).

A day is ``<YYYY-MM-DD>.jsonl`` while the capture may still write it and
``<YYYY-MM-DD>.jsonl.gz`` once it was compressed. ``skipped-<day>.json`` is never
listed, compressed or purged. Imports nothing from the rest of the package.
"""

from __future__ import annotations

import gzip
import logging
import os
import re
import shutil
from datetime import date, datetime, timezone

from monitok import config

logger = logging.getLogger(__name__)

_DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl(\.gz)?$")
# Listing keeps accepting any ``*.jsonl`` name (as the old glob did); only day-named files are compressed.
_ANY_LOG = re.compile(r"^(.+)\.jsonl(\.gz)?$")

#: Never compress or purge today's file nor the previous day's (UTC): the capture may
#: still append to it around midnight.
MIN_AGE_DAYS = 2


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def list_logs(log_dir: str) -> list[str]:
    """Sorted capture log paths, one per day: the ``.jsonl.gz`` when a day has both.

    Order is by day (name), the same as sorting the plain ``*.jsonl`` names.
    """
    try:
        names = os.listdir(log_dir)
    except OSError:
        return []
    by_day: dict[str, str] = {}
    dup: set[str] = set()
    for name in names:
        m = _ANY_LOG.match(name)
        if not m:
            continue
        day, gz = m.group(1), m.group(2)
        if day in by_day:
            dup.add(day)
            if not gz:
                continue
        by_day[day] = os.path.join(log_dir, name)
    for day in sorted(dup):
        logger.warning("logfiles: %s.jsonl and %s.jsonl.gz both present, reading the .gz only", day, day)
    return [by_day[d] for d in sorted(by_day)]


def _same_content(plain: str, gz: str) -> bool:
    with open(plain, "rb") as a, gzip.open(gz, "rb") as b:
        while True:
            x, y = a.read(1 << 20), b.read(1 << 20)
            if x != y:
                return False
            if not x:
                return True


def _compress(path: str) -> None:
    tmp = path + ".gz.tmp"
    try:
        with open(path, "rb") as src, gzip.open(tmp, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst)
        if not _same_content(path, tmp):
            raise OSError("verification failed")
        shutil.copymode(path, tmp)
        os.replace(tmp, path + ".gz")
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    os.remove(path)


def housekeeping(log_dir: str, gzip_after_days: int, purge_after_days: int | None = None) -> dict[str, list[str]]:
    """Purge then compress old days. Returns ``{"purged": [...], "compressed": [...]}`` (names).

    *gzip_after_days* 0 = never compress; *purge_after_days* None (or <= 0) = never purge.
    Both are raised to ``MIN_AGE_DAYS``. Compression writes ``<file>.gz.tmp``, verifies it,
    ``os.replace`` it, then removes the original. A day that already has its ``.gz`` is left
    as is. Nothing is done (and the reason logged) when the folder is not readable and writable.
    """
    done: dict[str, list[str]] = {"purged": [], "compressed": []}
    do_gzip = gzip_after_days > 0
    do_purge = purge_after_days is not None and purge_after_days > 0
    if not (do_gzip or do_purge) or not os.path.isdir(log_dir):
        return done
    if not os.access(log_dir, os.R_OK | os.W_OK | os.X_OK):
        logger.warning("logfiles: %s is not readable and writable by this user, nothing compressed or purged", log_dir)
        return done
    today = _utc_today()
    for name in sorted(os.listdir(log_dir)):
        m = _DAY_FILE.match(name)
        if not m:
            continue
        path = os.path.join(log_dir, name)
        try:
            age = (today - date.fromisoformat(m.group(1))).days
        except ValueError:
            continue
        try:
            if do_purge and age >= max(purge_after_days, MIN_AGE_DAYS):
                os.remove(path)
                done["purged"].append(name)
            elif do_gzip and not m.group(2) and age >= max(gzip_after_days, MIN_AGE_DAYS):
                if os.path.exists(path + ".gz"):
                    continue  # duplicate: list_logs reads the .gz, leave both for the user
                if not os.access(path, os.R_OK):
                    logger.warning("logfiles: %s not readable, not compressed", path)
                    continue
                _compress(path)
                done["compressed"].append(name)
        except OSError as exc:
            logger.warning("logfiles: %s not processed: %s", path, exc)
    if done["purged"] or done["compressed"]:
        logger.warning("logfiles: compressed %d, purged %d old log file(s)", len(done["compressed"]), len(done["purged"]))
    return done


def settings_from_env() -> tuple[int, int | None]:
    """``(MONITOK_GZIP_AFTER_DAYS default 7, MONITOK_PURGE_AFTER_DAYS default None)``; see ``config.log_retention``."""
    return config.log_retention()
