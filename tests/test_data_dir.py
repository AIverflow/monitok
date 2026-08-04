"""DATA_DIR (pricing cache, price log, overrides): env, XDG default, per-file override wins.

Run in a subprocess: config reads the environment at import."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_CLEARED = ("MONITOK_DATA_DIR", "MONITOK_PRICING_FILE", "MONITOK_PRICING_LOG_FILE",
            "MONITOK_PRICE_OVERRIDES_FILE", "XDG_DATA_HOME")


def _run(code: str, **env) -> str:
    e = {k: v for k, v in os.environ.items() if k not in _CLEARED}
    e.update(env, PYTHONPATH=str(ROOT))
    out = subprocess.run([sys.executable, "-c", code], env=e, cwd=ROOT, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def test_data_dir_from_env(tmp_path):
    assert _run("import monitok.config as c; print(c.DATA_DIR)", MONITOK_DATA_DIR=str(tmp_path / "x")) == str(tmp_path / "x")


def test_data_dir_defaults_to_xdg(tmp_path):
    assert _run("import monitok.config as c; print(c.DATA_DIR)", XDG_DATA_HOME=str(tmp_path)) == str(tmp_path / "monitok")


def test_default_files_follow_data_dir(tmp_path):
    out = _run("import monitok.config as c; print(c.PRICING_FILE, c.PRICING_LOG_FILE, c.overrides_file(), sep='|')",
               MONITOK_DATA_DIR=str(tmp_path))
    assert out.split("|") == [str(tmp_path / n) for n in ("mitm_pricing.json", "pricing_refresh_log.jsonl", "price_overrides.json")]


def test_file_variable_wins_over_data_dir(tmp_path):
    out = _run("import monitok.config as c; print(c.PRICING_FILE, c.overrides_file(), sep='|')",
               MONITOK_DATA_DIR=str(tmp_path), MONITOK_PRICE_OVERRIDES_FILE=str(tmp_path / "o.json"),
               MONITOK_PRICING_FILE=str(tmp_path / "p.json"))
    assert out.split("|") == [str(tmp_path / "p.json"), str(tmp_path / "o.json")]


def test_empty_data_dir_means_no_data_and_no_directory(tmp_path):
    missing = tmp_path / "none"
    out = _run("import monitok.pricing as p, monitok.autopricing as a; print(p.load_overrides(), a.CACHE_FILE)",
               MONITOK_DATA_DIR=str(missing))
    assert not missing.exists()
    assert out.startswith("{} ")
