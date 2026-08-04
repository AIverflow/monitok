"""The settings file (monitok.env): read by config.py, below the environment, above the defaults."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(env_extra: dict[str, str], code: str = "from monitok import config; print(config.PORT)", config: str | None = None, text: str | None = None, tmp: Path | None = None):
    import os
    env = {k: v for k, v in os.environ.items() if not k.startswith("MONITOK_PORT")}
    if text is not None:
        assert tmp is not None
        path = tmp / "monitok.env"
        path.write_text(text, encoding="utf-8")
        env["MONITOK_CONFIG"] = str(path)
    elif config is not None:
        env["MONITOK_CONFIG"] = config
    env.update(env_extra)
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)


def test_missing_file_keeps_defaults(tmp_path):
    r = _run({}, config=str(tmp_path / "nope.env"))
    assert r.returncode == 0 and r.stdout.strip() == "8487" and r.stderr == ""


def test_value_from_file(tmp_path):
    r = _run({}, text="MONITOK_PORT=8599\n", tmp=tmp_path)
    assert r.stdout.strip() == "8599"


def test_env_beats_file(tmp_path):
    r = _run({"MONITOK_PORT": "8600"}, text="MONITOK_PORT=8599\n", tmp=tmp_path)
    assert r.stdout.strip() == "8600"


def test_comments_and_blank_lines(tmp_path):
    r = _run({}, text="# a comment\n\n  # indented\nMONITOK_PORT = 8601 \n", tmp=tmp_path)
    assert r.stdout.strip() == "8601" and r.stderr == ""


def test_comment_at_the_end_of_a_value(tmp_path):
    r = _run({}, code="from monitok import config; print(config.PORT, config.LOG_DIR)",
             text="MONITOK_PORT=8605 # dashboard\nMONITOK_LOG_DIR=/x/logs\t# where they go\n", tmp=tmp_path)
    assert r.stdout.split() == ["8605", "/x/logs"] and r.stderr == ""


def test_a_hash_glued_to_the_value_stays_in_it(tmp_path):
    r = _run({}, code="from monitok import config; print(config.LOG_DIR)", text="MONITOK_LOG_DIR=/x/log#2\n", tmp=tmp_path)
    assert r.stdout.strip() == "/x/log#2"


def test_a_port_that_is_not_a_number_names_the_file_and_the_key(tmp_path):
    r = _run({}, text="MONITOK_PORT=8500#dashboard\n", tmp=tmp_path)
    assert r.returncode == 1
    assert str(tmp_path / "monitok.env") in r.stderr and "MONITOK_PORT" in r.stderr
    assert "Traceback" not in r.stderr


def test_invalid_line_ignored_with_warning(tmp_path):
    r = _run({}, text="what is this\nPATH=/evil\nMONITOK_PORT=8602\n", tmp=tmp_path)
    assert r.stdout.strip() == "8602"
    assert r.stderr.count("ignored line") == 2


def test_other_setting_from_file(tmp_path):
    r = _run({}, code="from monitok import config; print(config.DATE_FORMAT, config.LOG_DIR)", text="MONITOK_DATE_FORMAT=iso\nMONITOK_LOG_DIR=/x/logs\n", tmp=tmp_path)
    assert r.stdout.split() == ["iso", "/x/logs"]


def test_file_is_not_copied_into_environ(tmp_path):
    r = _run({}, code="import os; from monitok import config; print('MONITOK_PORT' in os.environ)", text="MONITOK_PORT=8603\n", tmp=tmp_path)
    assert r.stdout.strip() == "False"


def test_xdg_default_path(tmp_path):
    import os
    d = tmp_path / "monitok"
    d.mkdir()
    (d / "monitok.env").write_text("MONITOK_PORT=8604\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("MONITOK_PORT", "MONITOK_CONFIG")}
    env["XDG_CONFIG_HOME"] = str(tmp_path)
    r = subprocess.run([sys.executable, "-c", "from monitok import config; print(config.PORT)"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == "8604"
