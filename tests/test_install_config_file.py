"""install.sh and the settings file (monitok.env): where the proxy port, dashboard port and log folder come from.

Order: variable passed to the command > settings file > value of the unit already installed > question
(terminal only) > default. The file is read as text and written once the proxy answers; lines the user
added are kept; a failed install puts the old file back. Same fake machine as test_install_clean_failure.py.
"""
import os
import subprocess

import pytest

from test_install_clean_failure import INSTALL, Box


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def _conf(box):
    return box.home / ".config" / "monitok" / "monitok.env"


def _no_log_dir(box, **extra):
    """Run without the test harness's MONITOK_LOG_DIR, so the default applies."""
    return box.run(MONITOK_LOG_DIR="", **extra)


def test_no_file_no_terminal_defaults_and_file_written(box):
    r = _no_log_dir(box)
    assert r.returncode == 0, r.stderr
    text = _conf(box).read_text()
    assert "MONITOK_PROXY_PORT=9090\n" in text and "MONITOK_PORT=8487\n" in text
    assert f"MONITOK_LOG_DIR={box.home}/.local/share/monitok/logs\n" in text
    assert "\nMONITOK_TIMEZONE=UTC\n" in text and "\nMONITOK_DATE_FORMAT=iso\n" in text   # fake machine: no zone, no locale
    assert (_conf(box).stat().st_mode & 0o777) == 0o644 or (_conf(box).stat().st_mode & 0o777) == 0o664
    assert "http://localhost:8487" in r.stdout and str(_conf(box)) in r.stdout


def test_file_values_are_used_without_question(box):
    _conf(box).parent.mkdir(parents=True)
    _conf(box).write_text("MONITOK_PROXY_PORT=9777\nMONITOK_PORT=8600\nMONITOK_LOG_DIR=" + str(box.home / "mylogs") + "\n")
    r = _no_log_dir(box)
    assert r.returncode == 0, r.stderr
    assert "--listen-port 9777" in (box.units / "monitok-proxy.service").read_text()
    assert "HTTPS_PROXY=http://127.0.0.1:9777" in (box.etc / "environment").read_text()
    assert f"Environment=MONITOK_LOG_DIR={box.home}/mylogs" in (box.units / "monitok-proxy.service").read_text()
    assert "http://localhost:8600" in r.stdout


def test_variable_beats_file_and_file_is_updated(box):
    _conf(box).parent.mkdir(parents=True)
    _conf(box).write_text("MONITOK_PROXY_PORT=9777\n")
    r = _no_log_dir(box, MONITOK_PROXY_PORT="9888")
    assert r.returncode == 0, r.stderr
    assert "--listen-port 9888" in (box.units / "monitok-proxy.service").read_text()
    assert "MONITOK_PROXY_PORT=9888\n" in _conf(box).read_text() and "9777" not in _conf(box).read_text()


def test_lines_added_by_the_user_are_kept(box):
    _conf(box).parent.mkdir(parents=True)
    _conf(box).write_text("# mine\nMONITOK_DATE_FORMAT=iso\nMONITOK_PROXY_PORT = 9777\nMONITOK_RESPONSE_CACHE_S=3\n")
    assert _no_log_dir(box).returncode == 0
    lines = _conf(box).read_text().splitlines()
    assert "# mine" in lines and "MONITOK_DATE_FORMAT=iso" in lines and "MONITOK_RESPONSE_CACHE_S=3" in lines
    assert lines.count("MONITOK_PROXY_PORT=9777") == 1
    assert not any(line.startswith("# MONITOK_DATE_FORMAT") for line in lines)     # already set: no commented copy
    assert lines.count("MONITOK_DATE_FORMAT=iso") == 1


def test_existing_unit_without_file_keeps_its_port_and_log_dir(box):
    (box.units / "monitok-proxy.service").write_text(f"[Service]\n# OLD\nEnvironment=MONITOK_PROXY_PORT=9191\nEnvironment=MONITOK_LOG_DIR={box.home}/oldlogs\n")
    r = _no_log_dir(box)
    assert r.returncode == 0, r.stderr
    text = _conf(box).read_text()
    assert "MONITOK_PROXY_PORT=9191\n" in text and f"MONITOK_LOG_DIR={box.home}/oldlogs\n" in text
    assert "--listen-port 9191" in (box.units / "monitok-proxy.service").read_text()


def test_dashboard_port_equal_to_proxy_port_stops_before_any_write(box):
    r = _no_log_dir(box, MONITOK_PORT="9090")
    assert r.returncode == 1 and "dashboard port" in r.stderr
    assert not _conf(box).exists() and not (box.units / "monitok-proxy.service").exists()


def test_not_a_port_stops_before_any_write(box):
    r = _no_log_dir(box, MONITOK_PROXY_PORT="abc")
    assert r.returncode == 1 and "proxy port must be a number" in r.stderr
    assert not _conf(box).exists()


def test_comment_at_the_end_of_a_value(box):
    _conf(box).parent.mkdir(parents=True)
    _conf(box).write_text(f"MONITOK_PROXY_PORT=9777 # the proxy\nMONITOK_PORT=8600\t# the dashboard\nMONITOK_LOG_DIR={box.home}/mylogs  # where they go\n")
    r = _no_log_dir(box)
    assert r.returncode == 0, r.stderr
    unit = (box.units / "monitok-proxy.service").read_text()
    assert "--listen-port 9777" in unit and "http://localhost:8600" in r.stdout
    assert f"Environment=MONITOK_LOG_DIR={box.home}/mylogs" in unit


def test_a_hash_glued_to_the_value_stays_in_it(box):
    _conf(box).parent.mkdir(parents=True)
    _conf(box).write_text(f"MONITOK_LOG_DIR={box.home}/logs#2\n")
    r = _no_log_dir(box)
    assert r.returncode == 0, r.stderr
    assert f"Environment=MONITOK_LOG_DIR={box.home}/logs#2" in (box.units / "monitok-proxy.service").read_text()


def test_not_a_port_in_the_file_names_the_file_and_the_key(box):
    _conf(box).parent.mkdir(parents=True)
    _conf(box).write_text("MONITOK_PROXY_PORT=9777#proxy\n")
    r = _no_log_dir(box)
    assert r.returncode == 1
    assert "proxy port must be a number" in r.stderr
    assert "MONITOK_PROXY_PORT" in r.stderr and str(_conf(box)) in r.stderr
    assert not (box.units / "monitok-proxy.service").exists()


def test_failed_start_puts_the_old_file_back(box):
    _conf(box).parent.mkdir(parents=True)
    _conf(box).write_text("MONITOK_PORT=8600\n# keep\n")
    box.flag("FAIL_START")
    r = _no_log_dir(box, MONITOK_PROXY_PORT="9888")
    assert r.returncode != 0
    assert _conf(box).read_text() == "MONITOK_PORT=8600\n# keep\n"


def test_failed_start_without_old_file_leaves_none(box):
    box.flag("FAIL_START")
    assert _no_log_dir(box).returncode != 0
    assert not _conf(box).exists()


def _tty_run(box, answers, **extra):
    """Run install.sh with a terminal on stdin (a pty) holding *answers*, one per line."""
    master, slave = os.openpty()
    os.write(master, answers.encode())
    env = {
        "PATH": f"{box.bin}:/usr/bin:/bin", "HOME": str(box.root / "callerhome"),
        "MONITOK_ROOT": str(box.root), "MONITOK_LOGIN_ENV": str(box.root / "login.env"),
        "FAKE": str(box.fake), "FAKE_HOME": str(box.home),
        "MONITOK_USER": "u", "MONITOK_PREFIX": str(box.prefix), "MONITOK_MODE": "proxy",
        "TMPDIR": str(box.root / "tmp"),
    }
    (box.root / "tmp").mkdir(exist_ok=True)
    env.update(extra)
    try:
        return subprocess.run(["bash", str(INSTALL)], stdin=slave, capture_output=True, text=True, env=env, timeout=60)
    finally:
        os.close(master)
        os.close(slave)


def test_questions_in_a_terminal(box, tmp_path):
    logs = tmp_path / "answered-logs"
    r = _tty_run(box, f"9555\n8600\n{logs}\n")
    assert r.returncode == 0, r.stderr
    assert "Proxy port [9090]" in r.stderr and "Dashboard port [8487]" in r.stderr and "Log folder [" in r.stderr
    text = _conf(box).read_text()
    assert "MONITOK_PROXY_PORT=9555\n" in text and "MONITOK_PORT=8600\n" in text and f"MONITOK_LOG_DIR={logs}\n" in text
    assert "--listen-port 9555" in (box.units / "monitok-proxy.service").read_text()


def test_enter_accepts_defaults_and_a_taken_port_is_asked_again(box, tmp_path):
    box.listener(pid=5151, ours=False)                   # something else holds 9090 (and only 9090)
    ss = box.bin / "ss"
    ss.write_text('#!/bin/bash\ncase "$*" in *":9090"*) [ -f "$FAKE/ss.out" ] && cat "$FAKE/ss.out" ;; esac\nexit 0\n')
    r = _tty_run(box, f"\n9556\n\n{tmp_path / 'l'}\n")
    assert r.returncode == 0, r.stderr
    assert "already in use" in r.stderr
    text = _conf(box).read_text()
    assert "MONITOK_PROXY_PORT=9556\n" in text and "MONITOK_PORT=8487\n" in text


def test_no_question_when_the_file_has_every_value(box, tmp_path):
    _conf(box).parent.mkdir(parents=True)
    _conf(box).write_text(f"MONITOK_PROXY_PORT=9777\nMONITOK_PORT=8600\nMONITOK_LOG_DIR={tmp_path / 'l'}\n")
    r = _tty_run(box, "")
    assert r.returncode == 0, r.stderr
    assert "Proxy port [" not in r.stderr and "Log folder [" not in r.stderr


def _machine(box, zone="America/New_York", lang="en_US.UTF-8"):
    """A fake machine in `zone` whose user logs in with LANG=`lang`."""
    (box.etc / "localtime").symlink_to(f"/usr/share/zoneinfo/{zone}")
    (box.root / "login.env").write_text(f"HOME=/home/u\nLANG={lang}\n")


def test_zone_and_format_written_in_clear_and_printed(box):
    _machine(box)
    r = _no_log_dir(box)
    assert r.returncode == 0, r.stderr
    lines = _conf(box).read_text().splitlines()
    assert "MONITOK_TIMEZONE=America/New_York" in lines and "MONITOK_DATE_FORMAT=us" in lines
    assert any(l.startswith("#") and "MONITOK_TIMEZONE" not in l and "IANA" in l for l in lines)   # one comment says how to change it
    assert f"Timezone: America/New_York, date format: us (change in {_conf(box)})" in r.stdout.splitlines()


@pytest.mark.parametrize("lang,want", [("fr_FR.UTF-8", "eu"), ("C", "iso"), ("en_PH.UTF-8", "us")])
def test_format_detected_from_the_users_locale(box, lang, want):
    _machine(box, "Europe/Berlin", lang)
    assert _no_log_dir(box).returncode == 0
    assert f"MONITOK_DATE_FORMAT={want}" in _conf(box).read_text().splitlines()
    assert "MONITOK_TIMEZONE=Europe/Berlin" in _conf(box).read_text().splitlines()


def test_lc_time_wins_over_lang(box):
    _machine(box, lang="en_US.UTF-8")
    (box.root / "login.env").write_text("HOME=/home/u\nLANG=en_US.UTF-8\nLC_TIME=fr_FR.UTF-8\n")
    assert _no_log_dir(box).returncode == 0
    assert "MONITOK_DATE_FORMAT=eu" in _conf(box).read_text().splitlines()


def test_existing_zone_and_format_lines_are_left_alone_commented_or_not(box):
    _machine(box)
    _conf(box).parent.mkdir(parents=True)
    _conf(box).write_text("MONITOK_TIMEZONE=Asia/Tokyo\n# MONITOK_DATE_FORMAT=iso\n")
    r = _no_log_dir(box)
    assert r.returncode == 0, r.stderr
    text = _conf(box).read_text()
    assert text.count("MONITOK_TIMEZONE") == 1 and text.count("MONITOK_DATE_FORMAT") == 1
    assert "MONITOK_TIMEZONE=Asia/Tokyo" in text.splitlines() and "# MONITOK_DATE_FORMAT=iso" in text.splitlines()
    assert "Timezone: Asia/Tokyo, date format: us (change in" in r.stdout
