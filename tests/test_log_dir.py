"""LOG_DIR default derives from $HOME; MONITOK_LOG_DIR overrides it."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
CODE = "from monitok import server, cli as c; print(server.LOG_DIR, c.LOG_DIR, sep='|')"


def _dirs(env_extra, home):
    env = {k: v for k, v in os.environ.items() if k != "MONITOK_LOG_DIR"}
    env.update(HOME=str(home), PYTHONPATH=ROOT, **env_extra)
    out = subprocess.run([sys.executable, "-c", CODE], env=env, cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout.strip()
    return out.split("|")


def test_default_is_home_derived(tmp_path):
    want = str(tmp_path / ".local" / "share" / "monitok" / "logs")
    assert _dirs({}, tmp_path) == [want] * 2


def test_env_override_wins(tmp_path):
    custom = str(tmp_path / "custom")
    assert _dirs({"MONITOK_LOG_DIR": custom}, tmp_path) == [custom] * 2
