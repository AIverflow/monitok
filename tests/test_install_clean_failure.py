"""install.sh fails cleanly: the port is checked before any write, and when the proxy does not start or
does not answer, the variables, units, drop-ins and PREFIX files are put back as they were.

The whole script runs against a fake root (MONITOK_ROOT): every /etc path is under it, and fake
`id`, `sudo`, `getent`, `systemctl`, `ss`, `curl`, `journalctl`, `nft`, `sleep`, `update-ca-certificates`,
`pipx`, `certutil` (an NSS store in a folder) sit first in PATH; mitmdump is a fake that makes a real CA
with the real openssl. systemctl is stateful (a file lists the active and enabled units), so "the old
service runs again" can be asserted. Nothing needs root; nothing outside tmp_path is touched.
Fake switches (files in the fake dir): ss.out = what `ss` prints, FAIL_START = a unit written by
this install does not start (an old one, marked OLD, does), FAIL_PROBE = curl fails.
"""
import os
import subprocess
from pathlib import Path

import pytest

CAPTURE = Path(__file__).resolve().parent.parent / "capture"
INSTALL = CAPTURE / "install.sh"

FAKES = {
    "id": '#!/bin/bash\n[ "$1" = -u ] && echo 0 || /usr/bin/id "$@"\n',
    "sudo": '#!/bin/bash\necho "sudo $*" >> "$FAKE/calls"\nshift 3\nexec "$@"\n',   # sudo -u USER -H cmd...
    "pipx": '#!/bin/bash\n[ "$1 $2 $3" = "environment --value PIPX_LOCAL_VENVS" ] && echo "${FAKE_VENVS:-$FAKE_HOME/.local/share/pipx/venvs}"\n',
    "certutil": r'''#!/bin/bash
echo "certutil $*" >> "$FAKE/calls"
dir=; op=; name=; file=; armor=0
while [ $# -gt 0 ]; do case $1 in -d) dir=$2; shift ;; -L|-D|-A) op=$1 ;; -n) name=$2; shift ;; -i) file=$2; shift ;; -a) armor=1 ;; -t) shift ;; esac; shift; done
store=$FAKE/nss/$(echo "${dir#sql:}" | tr / _); mkdir -p "$store"
case $op in
  -L) [ -f "$store/$name" ] || exit 255; [ $armor = 0 ] || cat "$store/$name" ;;
  -D) [ -f "$store/$name" ] || exit 255; rm -f "$store/$name" ;;
  -A) [ ! -f "$store/$name" ] || exit 255; cp "$file" "$store/$name" ;;
esac
exit 0
''',
    "getent": '#!/bin/bash\necho "u:x:1000:1000::$FAKE_HOME:/bin/bash"\n',
    "sleep": "#!/bin/bash\nexit 0\n",
    "update-ca-certificates": "#!/bin/bash\nexit 0\n",
    "journalctl": '#!/bin/bash\necho "journalctl $*" >> "$FAKE/calls"\nfor i in 1 2 3; do echo "journal line $i"; done\n',
    "nft": '#!/bin/bash\necho "nft $*" >> "$FAKE/calls"\nexit 0\n',
    "curl": '#!/bin/bash\necho "curl $*" >> "$FAKE/calls"\n[ ! -e "$FAKE/FAIL_PROBE" ]\n',
    "ss": '#!/bin/bash\n[ -f "$FAKE/ss.out" ] && cat "$FAKE/ss.out"\nexit 0\n',
    "systemctl": r'''#!/bin/bash
echo "systemctl $*" >> "$FAKE/calls"
st=$FAKE/active; en=$FAKE/enabled; touch "$st" "$en"
cmd=$1; shift
units=(); now=0
for a in "$@"; do case $a in --now) now=1 ;; --*) ;; *) units+=("$a") ;; esac; done
unit_file=$MONITOK_ROOT/etc/systemd/system
can_start() {   # the unit file must exist; a file written by this install fails when FAIL_START is set
    [ -f "$unit_file/$1" ] || return 1
    [ ! -e "$FAKE/FAIL_START" ] || grep -q OLD "$unit_file/$1"
}
start() { can_start "$1" && { grep -qxF "$1" "$st" || echo "$1" >> "$st"; [ ! -e "$FAKE/ss.after" ] || cp "$FAKE/ss.after" "$FAKE/ss.out"; }; }
stop() { grep -vxF "$1" "$st" > "$st.n"; mv "$st.n" "$st"; }
case $cmd in
  is-active) for u in "${units[@]}"; do grep -qxF "$u" "$st" && exit 0; done; exit 1 ;;
  is-enabled) for u in "${units[@]}"; do grep -qxF "$u" "$en" && exit 0; done; exit 1 ;;
  disable) for u in "${units[@]}"; do [ -f "$unit_file/$u" ] || [ "$now" = 0 ] || true
           grep -vxF "$u" "$en" > "$en.n"; mv "$en.n" "$en"; [ "$now" = 0 ] || stop "$u"; done ;;
  stop) for u in "${units[@]}"; do stop "$u"; done ;;
  start) for u in "${units[@]}"; do start "$u" || exit 1; done ;;
  enable) for u in "${units[@]}"; do [ -f "$unit_file/$u" ] || exit 1; grep -qxF "$u" "$en" || echo "$u" >> "$en"
          [ "$now" = 0 ] || start "$u"; done ;;
  cat) [ -f "$unit_file/${units[0]}" ] || [ -f "$FAKE/exists/${units[0]}" ] ;;
  *) ;;
esac
exit 0
''',
}

MITMDUMP = r'''#!/bin/bash
[ "$1" = --version ] && { echo "Mitmproxy: 12.2.3"; exit 0; }
for a in "$@"; do case $a in confdir=*) c=${a#confdir=} ;; esac; done
mkdir -p "$c"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout "$c/key.tmp" -out "$c/mitmproxy-ca-cert.pem" -subj "/CN=fresh-$RANDOM" -days 2 2>/dev/null
cat "$c/key.tmp" "$c/mitmproxy-ca-cert.pem" > "$c/mitmproxy-ca.pem"; rm -f "$c/key.tmp"; chmod 600 "$c/mitmproxy-ca.pem"
'''

OLD_PROFILE = "export HTTPS_PROXY=http://127.0.0.1:9090\n"
OLD_ENVD = "HTTPS_PROXY=http://127.0.0.1:9090\n"
OLD_ENVIRONMENT = 'PATH="/usr/bin"\n# monitok begin\nHTTPS_PROXY=http://127.0.0.1:9090\n# monitok end\nLANG=C\n'
OLD_UNIT = "[Service]\n# OLD proxy unit\nExecStart=/bin/true\n"
OLD_DROPIN = '[Service]\nEnvironment="HTTPS_PROXY=http://127.0.0.1:9090"\n'
OLD_CAPTURE_ENV = "MONITOK_CAPTURE=off\n"
OLD_SCRIPT = "#!/bin/sh\n# OLD guard\n"


def _snapshot(root):
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() or p.is_symlink():
            out[str(p.relative_to(root))] = (p.read_bytes() if p.is_file() else "link:" + os.readlink(p), p.stat().st_mode & 0o7777 if p.is_file() else 0)
    return out


class Box:
    """A fake machine under tmp_path/root plus the fake commands."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "root"
        self.fake = tmp_path / "fake"
        self.bin = tmp_path / "bin"
        self.prefix = self.root / "opt" / "monitok"
        self.home = self.root / "home"
        self.etc = self.root / "etc"
        self.units = self.etc / "systemd" / "system"
        for d in (self.etc / "profile.d", self.etc / "environment.d", self.units, self.prefix, self.fake / "exists",
                  self.root / "usr/local/share/ca-certificates", self.root / "etc/pki/ca-trust/source/anchors", self.bin):
            d.mkdir(parents=True, exist_ok=True)
        for name, body in FAKES.items():
            f = self.bin / name
            f.write_text(body)
            f.chmod(0o755)
        self.venvs = self.home / ".local/share/pipx/venvs"
        self.place_mitmdump(self.venvs)
        self.confdir = self.home / ".local/share/monitok/mitmproxy"
        (self.etc / "environment").write_text('PATH="/usr/bin"\n')
        (self.root / "login.env").write_text("HOME=/home/u\n")
        (self.fake / "active").write_text("")
        (self.fake / "enabled").write_text("")
        (self.fake / "exists" / "hermes-gateway.service").write_text("")   # a service that takes a drop-in

    def place_mitmdump(self, venvs):
        mitm = venvs / "mitmproxy/bin/mitmdump"
        mitm.parent.mkdir(parents=True, exist_ok=True)
        mitm.write_text(MITMDUMP)
        mitm.chmod(0o755)

    def nss(self, profile="firefox/p1"):
        """A Firefox profile with an NSS database; returns its fake store folder."""
        db = self.home / ".mozilla" / profile / "cert9.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_text("")
        store = self.fake / "nss" / str(db.parent).replace("/", "_")
        store.mkdir(parents=True, exist_ok=True)
        return store

    def install_old(self):
        """An earlier proxy-mode install: variables, unit, drop-in, scripts, capture off, running."""
        (self.etc / "profile.d" / "monitok.sh").write_text(OLD_PROFILE)
        (self.etc / "environment.d" / "90-monitok.conf").write_text(OLD_ENVD)
        (self.etc / "environment").write_text(OLD_ENVIRONMENT)
        (self.etc / "environment").chmod(0o640)
        (self.units / "monitok-proxy.service").write_text(OLD_UNIT)
        (self.units / "monitok-guard.service").write_text("[Service]\n# OLD guard\n")
        (self.units / "monitok-guard.timer").write_text("[Timer]\n# OLD\n")
        d = self.units / "hermes-gateway.service.d"
        d.mkdir()
        (d / "monitok-proxy.conf").write_text(OLD_DROPIN)
        (self.prefix / "capture.env").write_text(OLD_CAPTURE_ENV)
        (self.prefix / "monitok-guard.sh").write_text(OLD_SCRIPT)
        (self.prefix / "ca-merged-SSL_CERT_FILE.pem").write_text("old bundle")
        (self.fake / "active").write_text("monitok-proxy.service\nmonitok-guard.timer\n")
        (self.fake / "enabled").write_text("monitok-proxy.service\nmonitok-guard.timer\n")
        # the old proxy listens on the port, as one of our units
        self.listener(pid=4242, ours=True)

    def listener(self, pid, ours):
        (self.fake / "ss.out").write_text(f'LISTEN 0 4096 127.0.0.1:9090 0.0.0.0:* users:(("mitmdump",pid={pid},fd=7))\n')
        cg = self.root / "proc" / str(pid)
        cg.mkdir(parents=True, exist_ok=True)
        cg.joinpath("cgroup").write_text("0::/system.slice/monitok-proxy.service\n" if ours else "0::/user.slice/user-1000.slice/app.scope\n")

    def flag(self, name):
        (self.fake / name).write_text("")

    def calls(self):
        f = self.fake / "calls"
        return f.read_text().splitlines() if f.exists() else []

    def active(self):
        return set((self.fake / "active").read_text().split())

    def run(self, mode="proxy", **extra):
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.root / "callerhome"),
            "MONITOK_ROOT": str(self.root), "MONITOK_LOGIN_ENV": str(self.root / "login.env"),
            "FAKE": str(self.fake), "FAKE_HOME": str(self.home),
            "MONITOK_USER": "u", "MONITOK_PREFIX": str(self.prefix), "MONITOK_LOG_DIR": str(self.home / "logs"), "MONITOK_YES": "1", "MONITOK_MODE": mode,
            "TMPDIR": str(self.root / "tmp"),
        }
        (self.root / "tmp").mkdir(exist_ok=True)
        env.update(extra)
        return subprocess.run(["bash", str(INSTALL)], capture_output=True, text=True, env=env, timeout=60)


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def _state(box):
    """Everything the install may touch, except the fake's own bookkeeping and the trust store
    (the CA copy there and the CA files in the Monitok confdir are not rolled back: harmless without a proxy variable)."""
    snap = _snapshot(box.root)
    return {k: v for k, v in snap.items() if not k.startswith(("tmp/", "home/logs", "usr/local/share/ca-certificates", "home/.local/share/monitok/mitmproxy"))}


# --- port check ---------------------------------------------------------------

def test_port_held_by_another_process_exits_before_any_write(box):
    box.listener(pid=555, ours=False)
    box.install_old()
    box.listener(pid=555, ours=False)            # install_old restored our listener: put the stranger back
    before = _state(box)
    r = box.run()
    assert r.returncode == 1, r.stderr
    assert "port 9090 is already in use" in r.stderr and "pid=555" in r.stderr
    assert "Nothing was changed" in r.stderr and "MONITOK_PROXY_PORT" in r.stderr
    assert _state(box) == before
    assert not any(c.startswith(("systemctl disable", "systemctl enable", "systemctl stop", "nft")) for c in box.calls())


def test_port_held_by_a_listener_without_pid_is_refused(box):
    (box.fake / "ss.out").write_text("LISTEN 0 4096 0.0.0.0:9090 0.0.0.0:*\n")
    before = _state(box)
    r = box.run()
    assert r.returncode == 1 and "port 9090 is already in use" in r.stderr
    assert _state(box) == before


def test_port_held_by_our_own_unit_is_fine_on_a_rerun(box):
    box.install_old()
    r = box.run(MONITOK_FORCE="1")
    assert r.returncode == 0, r.stderr
    assert "port 9090" not in r.stderr
    assert "monitok-proxy.service" in box.active()
    assert (box.units / "monitok-proxy.service").read_text() != OLD_UNIT        # replaced by the new unit


def test_port_check_is_before_the_first_change_in_install_sh():
    src = INSTALL.read_text()
    call = src.index("check_port_free || exit 1")
    for first_change in ("as_user pipx install", "update-ca-certificates >", "\nbegin_rollback_scope ", "SVC_TOUCHED=1\n"):
        assert call < src.index(first_change), first_change


# --- a fresh install that fails -----------------------------------------------

@pytest.mark.parametrize("flag", ["FAIL_START", "FAIL_PROBE"])
def test_fresh_install_failing_leaves_no_variable_unit_or_dropin(box, flag):
    box.flag(flag)
    before = _state(box)
    r = box.run()
    assert r.returncode != 0
    assert "install failed" in r.stderr
    assert "Last 20 lines of the journal of monitok-proxy.service" in r.stderr
    assert "journal line 1" in r.stderr and "journal line 3" in r.stderr
    assert any(c.startswith("journalctl -u monitok-proxy.service -n 20") for c in box.calls())
    after = _state(box)
    for k in ("etc/profile.d/monitok.sh", "etc/environment.d/90-monitok.conf"):
        assert k not in after
    assert after["etc/environment"] == before["etc/environment"]               # no monitok block
    assert not [k for k in after if k.startswith("etc/systemd/system/monitok") or ".service.d" in k]
    assert not [k for k in after if k.startswith("opt/monitok/")]              # scripts removed again
    assert box.active() == set()


def test_unit_that_does_not_start_never_publishes_variables(box):
    """The variables come AFTER the verification: they are not even written, then removed."""
    box.flag("FAIL_START")
    r = box.run()
    assert r.returncode != 0
    assert "monitok-proxy.service is not active" in r.stderr
    assert not (box.etc / "profile.d" / "monitok.sh").exists()
    assert "monitok" not in (box.etc / "environment").read_text()


def test_success_publishes_variables_and_dropins_only_after_verification(box):
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert "HTTPS_PROXY=http://127.0.0.1:9090" in (box.etc / "profile.d" / "monitok.sh").read_text()
    assert "# monitok begin" in (box.etc / "environment").read_text()
    assert (box.units / "hermes-gateway.service.d" / "monitok-proxy.conf").exists()
    assert "monitok-proxy.service" in box.active()
    calls = box.calls()
    probe = next(i for i, c in enumerate(calls) if c.startswith("curl"))
    assert probe < max(i for i, c in enumerate(calls) if c == "systemctl daemon-reload")   # drop-ins loaded after it
    assert not [p for p in box.root.rglob("*.monitok-*")], "temporary file left behind"


# --- an upgrade that fails ----------------------------------------------------

@pytest.mark.parametrize("flag", ["FAIL_START", "FAIL_PROBE"])
def test_failed_upgrade_restores_old_config_and_old_service_runs(box, flag):
    box.install_old()
    box.flag(flag)
    before = _state(box)
    r = box.run(MONITOK_FORCE="1")
    assert r.returncode != 0
    assert _state(box) == before                                           # same bytes, same modes
    assert box.active() == {"monitok-proxy.service", "monitok-guard.timer"}
    assert set((box.fake / "enabled").read_text().split()) == {"monitok-proxy.service", "monitok-guard.timer"}
    assert "restored  " in r.stderr and "monitok-proxy.service running again" in r.stderr
    assert "Last 20 lines of the journal of monitok-proxy.service" in r.stderr
    assert (box.etc / "environment").stat().st_mode & 0o777 == 0o640
    assert (box.prefix / "capture.env").read_text() == OLD_CAPTURE_ENV          # "off" kept
    assert (box.units / "hermes-gateway.service.d" / "monitok-proxy.conf").read_text() == OLD_DROPIN


def test_failed_switch_to_transparent_keeps_proxy_variables_and_no_redirect(box):
    box.install_old()
    box.flag("FAIL_START")
    before = _state(box)
    r = box.run(mode="transparent", MONITOK_FORCE="1")
    assert r.returncode != 0
    assert _state(box) == before
    assert not (box.units / "monitok-capture.service").exists()
    assert "monitok-proxy.service" in box.active() and "monitok-capture.service" not in box.active()
    calls = box.calls()
    last_start = next(i for i, c in enumerate(calls) if c.startswith("systemctl enable --now monitok-capture.service"))
    assert any(c == "nft delete table inet monitok" for c in calls[last_start:]), "redirect removed on failure"
    assert any(c.startswith("systemctl disable --now monitok-capture.service") for c in calls[last_start:])


def test_transparent_failure_on_a_fresh_box_removes_everything(box):
    box.flag("FAIL_START")
    before = _state(box)
    r = box.run(mode="transparent")
    assert r.returncode != 0
    assert "Last 20 lines of the journal of monitok-capture.service" in r.stderr
    assert "nft delete table inet monitok" in box.calls()
    after = _state(box)
    assert not [k for k in after if "monitok" in k and k != "etc/environment"] and after["etc/environment"] == before["etc/environment"]


def test_transparent_needs_a_listener_on_the_port(box):
    """Unit active but nothing listens: still a failure, rolled back."""
    r = box.run(mode="transparent")
    assert r.returncode != 0 and "nothing listens on port 9090" in r.stderr
    assert not (box.etc / "profile.d" / "monitok.sh").exists()


def test_transparent_success_with_a_listener(box):
    (box.fake / "ss.after").write_text('LISTEN 0 4096 *:9090 *:* users:(("mitmdump",pid=77,fd=7))\n')
    r = box.run(mode="transparent")
    assert r.returncode == 0, r.stderr
    assert "monitok-capture.service" in box.active()
    assert "HTTPS_PROXY" not in (box.etc / "profile.d" / "monitok.sh").read_text()


def test_a_failure_while_writing_the_variables_is_rolled_back_too(box):
    """The trap covers the publish step: /etc/environment unwritable -> everything back, old service runs."""
    box.install_old()
    # a directory where the environment.d file goes makes `echo > file` fail inside the publish step
    f = box.etc / "environment.d" / "90-monitok.conf"
    f.unlink()
    f.mkdir()
    (box.units / "monitok-proxy.service").write_text(OLD_UNIT)
    r = box.run(MONITOK_FORCE="1")
    assert r.returncode != 0
    assert "could not write the proxy variables" in r.stderr
    assert (box.etc / "profile.d" / "monitok.sh").read_text() == OLD_PROFILE
    assert (box.etc / "environment").read_text() == OLD_ENVIRONMENT
    assert (box.units / "monitok-proxy.service").read_text() == OLD_UNIT
    assert "monitok-proxy.service" in box.active()


def test_foreign_proxy_refusal_and_force_are_kept(box):
    (box.etc / "environment").write_text("HTTPS_PROXY=http://proxy.corp:3128\n")
    before = _state(box)
    r = box.run()
    assert r.returncode == 1 and "a proxy is already defined" in r.stderr
    assert _state(box) == before
    r = box.run(MONITOK_FORCE="1")
    assert r.returncode == 0, r.stderr
    assert "MONITOK_FORCE=1" in r.stderr


def test_capture_off_state_is_kept_by_a_successful_rerun(box):
    box.install_old()
    r = box.run(MONITOK_FORCE="1")
    assert r.returncode == 0, r.stderr
    assert (box.prefix / "capture.env").read_text() == OLD_CAPTURE_ENV
    assert "Capture is OFF" in r.stdout


def test_stale_dropin_of_an_unlisted_service_is_removed_on_success_and_back_on_failure(box):
    d = box.units / "other.service.d"
    d.mkdir()
    (d / "monitok-proxy.conf").write_text(OLD_DROPIN)
    before = _state(box)
    r = box.run(MONITOK_SERVICES="hermes-gateway")
    assert r.returncode == 0, r.stderr
    assert not (d / "monitok-proxy.conf").exists()                         # removal by glob, as before
    # now the same on a box where the run fails: the stale drop-in is back
    (box.fake / "active").write_text("")
    d.mkdir(exist_ok=True)
    (d / "monitok-proxy.conf").write_text(OLD_DROPIN)
    (box.fake / "ss.out").unlink(missing_ok=True)
    box.flag("FAIL_START")
    r = box.run(MONITOK_SERVICES="hermes-gateway")
    assert r.returncode != 0
    assert (d / "monitok-proxy.conf").read_text() == OLD_DROPIN
    assert before  # silence unused


def test_script_syntax():
    for name in ("install.sh", "uninstall.sh", "monitok-ctl.sh", "monitok-guard.sh", "monitok-nft.sh"):
        assert subprocess.run(["bash", "-n", str(CAPTURE / name)]).returncode == 0, name
