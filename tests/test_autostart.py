"""./start.sh enable|disable (systemd user unit) and the unit removal of uninstall.sh.

Everything is fake: a copy of the monitok/ folder in tmp_path stands in for the clone, and fake
`systemctl`, `loginctl`, `python3`, `curl`, `ss`, `sleep`, `tail` sit first in PATH and log their calls
to $FAKE/calls. HOME and XDG_CONFIG_HOME are temp folders. No real unit, session or port is touched.
Fake switches: files in the fake dir, NO_MANAGER (systemctl --user show-environment fails).
"""
import os
import shutil
import subprocess
import sys

import pytest

from test_install_clean_failure import Box
from test_install_own_ca import uninstall

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FAKES = {
    "systemctl": r'''#!/bin/bash
echo "systemctl $*" >> "$FAKE/calls"
[ "$1" = --user ] || exit 2
shift
cmd=$1; shift
unit=monitok-dashboard.service
f=$XDG_CONFIG_HOME/systemd/user/$unit
case $cmd in
  show-environment) [ ! -e "$FAKE/NO_MANAGER" ] || exit 1 ;;
  enable) [ -f "$f" ] || exit 1; touch "$FAKE/enabled" ;;
  disable) rm -f "$FAKE/enabled" ;;
  is-enabled) if [ -e "$FAKE/enabled" ]; then echo enabled; else echo disabled; exit 1; fi ;;
  is-failed) exit 1 ;;
  show) if [ -e "$FAKE/CRASH" ] && [ "$2" = NRestarts ]; then echo $(( $(wc -l < "$FAKE/CRASH") )); echo x >> "$FAKE/CRASH"; else echo 4242; fi ;;
esac
exit 0
''',
    "loginctl": '#!/bin/bash\necho "loginctl $*" >> "$FAKE/calls"\necho "Linger=${FAKE_LINGER:-no}"\n',
    "python3": f'''#!/bin/bash
if [ "$1" = -c ]; then exec {sys.executable} "$@"; fi
echo "python3 $*" >> "$FAKE/calls"
# serve_stays: `serve` keeps running long enough to beat start.sh's pid check (no race)
if [ -e "$FAKE/serve_stays" ] && [ "$*" = "-m monitok serve" ]; then
  exec {sys.executable} -c "import time; time.sleep(5)"
fi
''',
    "curl": r'''#!/bin/bash
if [ -e "$FAKE/serve_stays" ]; then
  for _ in $(seq 1 200); do grep -q "python3 -m monitok serve" "$FAKE/calls" 2>/dev/null && break; done
fi
exit 0
''',
    "ss": "#!/bin/bash\nexit 0\n",
    "sleep": "#!/bin/bash\nexit 0\n",
    "tail": '#!/bin/bash\necho "tail $*" >> "$FAKE/calls"\n',
}
SYSTEM_TOOLS = ["bash", "dirname", "mkdir", "sed", "mv", "rm", "cat", "seq", "grep", "id", "cut", "head", "touch", "wc"]


class Clone:
    def __init__(self, tmp_path, with_systemctl=True):
        self.repo = tmp_path / "clone"
        shutil.copytree(os.path.join(REPO, "monitok"), self.repo / "monitok",
                        ignore=shutil.ignore_patterns("__pycache__", "web"))
        self.fake = tmp_path / "fake"
        self.fake.mkdir()
        self.home = tmp_path / "home"
        self.xdg = tmp_path / "xdg"
        self.home.mkdir()
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name, body in FAKES.items():
            if name == "systemctl" and not with_systemctl:
                continue
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.sysbin = tmp_path / "sysbin"
        self.sysbin.mkdir()
        for t in SYSTEM_TOOLS:
            (self.sysbin / t).symlink_to(shutil.which(t))
        self.unit = self.xdg / "systemd/user/monitok-dashboard.service"

    def run(self, *args, **env):
        e = {"PATH": f"{self.bin}:{self.sysbin}", "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.xdg),
             "FAKE": str(self.fake), "USER": "u", "MONITOK_PORT": "58487",
             "MONITOK_CONFIG": str(self.fake / "missing.env"), "PYTHONPATH": str(self.repo)}
        e.update(env)
        return subprocess.run(["bash", str(self.repo / "monitok/start.sh"), *args],
                              capture_output=True, text=True, env=e, timeout=60, cwd=str(self.fake))

    def calls(self):
        f = self.fake / "calls"
        return f.read_text().splitlines() if f.exists() else []


@pytest.fixture
def clone(tmp_path):
    return Clone(tmp_path)


def test_enable_writes_unit_and_disable_removes_it(clone):
    r = clone.run("enable")
    assert r.returncode == 0, r.stderr
    text = clone.unit.read_text()
    assert f"ExecStart={clone.repo}/monitok/start.sh unit-run" in text
    assert "Restart=always" in text and "RestartSec=2" in text
    assert f"StandardOutput=append:{clone.repo}/tmp/dashboard.log" in text
    assert f"StandardError=append:{clone.repo}/tmp/dashboard.log" in text
    assert "WantedBy=default.target" in text and "@REPO@" not in text
    assert "systemctl --user enable --now monitok-dashboard.service" in clone.calls()
    assert "http://localhost:58487" in r.stdout
    assert "enable-linger" in r.stdout                      # linger off: told how, never turned on
    assert not any("enable-linger" in c for c in clone.calls())
    r = clone.run("disable")
    assert r.returncode == 0, r.stderr
    assert not clone.unit.exists()
    assert "systemctl --user disable --now monitok-dashboard.service" in clone.calls()


def test_enable_with_linger_on_prints_no_linger_hint(clone):
    r = clone.run("enable", FAKE_LINGER="yes")
    assert r.returncode == 0, r.stderr
    assert "linger" not in r.stdout.lower()


def test_disable_without_unit_says_so(clone):
    r = clone.run("disable")
    assert r.returncode == 0
    assert "not enabled" in r.stdout
    assert clone.calls() == []


@pytest.mark.parametrize("action", ["start", "restart", "fg"])
def test_enabled_start_and_fg_restart_the_unit(clone, action):
    assert clone.run("enable").returncode == 0
    clone.fake.joinpath("calls").write_text("")
    r = clone.run(action)
    assert r.returncode == 0, r.stderr
    calls = clone.calls()
    assert "systemctl --user restart monitok-dashboard.service" in calls
    assert not any(c.startswith("python3 -m") for c in calls)      # no server of its own
    if action == "fg":
        assert "Ctrl-C" in r.stdout
        assert any(c.startswith("tail -n 20 -F ") and c.endswith("tmp/dashboard.log") for c in calls)
    assert not (clone.repo / "start.pid").exists()


def test_enabled_stop_uses_systemctl(clone):
    assert clone.run("enable").returncode == 0
    clone.fake.joinpath("calls").write_text("")
    r = clone.run("stop")
    assert r.returncode == 0, r.stderr
    assert "systemctl --user stop monitok-dashboard.service" in clone.calls()
    assert not any(c.startswith("python3 -m") for c in clone.calls())


def test_not_enabled_start_runs_python_itself(clone):
    (clone.fake / "serve_stays").write_text("")
    r = clone.run("start")
    assert r.returncode == 0, r.stderr
    assert any(c.startswith("python3 -m monitok serve") for c in clone.calls())
    assert not any("restart" in c for c in clone.calls())


def test_unit_run_never_calls_systemctl(clone):
    (clone.repo / ".env.local").write_text("MONITOK_PORT=1\n")
    r = clone.run("unit-run")
    assert r.returncode == 0, r.stderr
    assert clone.calls() == ["python3 -m monitok serve"]
    assert (clone.repo / "tmp").is_dir()


def test_enable_without_systemctl_changes_nothing(tmp_path):
    c = Clone(tmp_path, with_systemctl=False)
    r = c.run("enable")
    assert r.returncode == 1
    assert "systemctl --user is not usable" in r.stderr
    assert not c.unit.exists() and not c.xdg.exists()


def test_enable_without_user_manager_changes_nothing(clone):
    (clone.fake / "NO_MANAGER").write_text("")
    r = clone.run("enable")
    assert r.returncode == 1
    assert "not usable" in r.stderr
    assert not clone.unit.exists()


# --- uninstall.sh --------------------------------------------------------------

def put_unit(box):
    d = box.home / ".config/systemd/user"
    (d / "default.target.wants").mkdir(parents=True)
    (d / "monitok-dashboard.service").write_text("[Service]\n")
    (d / "default.target.wants/monitok-dashboard.service").symlink_to(d / "monitok-dashboard.service")
    return d


def test_uninstall_removes_unit_and_wants_link(tmp_path):
    box = Box(tmp_path)
    d = put_unit(box)
    (box.root / "run/user/0").mkdir(parents=True)
    (box.root / "run/user/0/bus").write_text("")             # a running user manager
    r = uninstall(box)
    assert r.returncode == 0, r.stderr
    assert not (d / "monitok-dashboard.service").exists()
    assert not (d / "default.target.wants/monitok-dashboard.service").is_symlink()
    calls = (box.fake / "calls").read_text()
    assert "systemctl --user disable --now monitok-dashboard.service" in calls
    assert "removed the dashboard autostart unit" in r.stdout


def test_uninstall_without_manager_still_removes_files(tmp_path):
    box = Box(tmp_path)
    d = put_unit(box)
    r = uninstall(box)
    assert r.returncode == 0, r.stderr
    assert not (d / "monitok-dashboard.service").exists()
    assert not (d / "default.target.wants/monitok-dashboard.service").is_symlink()
    assert "--user" not in ((box.fake / "calls").read_text() if (box.fake / "calls").exists() else "")


def test_uninstall_without_unit_prints_nothing_about_it(tmp_path):
    box = Box(tmp_path)
    r = uninstall(box)
    assert r.returncode == 0, r.stderr
    assert "dashboard autostart unit" not in r.stdout


def test_enable_reports_a_crash_loop(clone):
    (clone.fake / "CRASH").write_text("x\n")
    r = clone.run("enable")
    assert r.returncode == 1
    assert "crashed at start" in r.stderr


def test_enable_refuses_a_clone_path_with_a_space(tmp_path):
    c = Clone(tmp_path / "a b")
    r = c.run("enable")
    assert r.returncode == 1
    assert "plain path" in r.stderr
    assert not c.unit.exists()
