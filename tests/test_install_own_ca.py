"""install.sh / uninstall.sh keep the capture CA apart from any mitmproxy the user already has.

Monitok has its own confdir (~/.local/share/monitok/mitmproxy), its own trust names (`monitok-ca.crt`
in the system store, `monitok` in NSS) and removes an old `mitmproxy` entry only when it holds OUR
certificate (same SHA-256 fingerprint). ~/.mitmproxy is read by a one-time migration, never changed.

Same fake root as test_install_clean_failure.py (real openssl for the certificates, fake certutil with
a folder as NSS store, fake pipx). Nothing needs root; nothing outside tmp_path is touched.
"""
import shutil
import subprocess

import pytest

from test_install_clean_failure import CAPTURE, Box, _snapshot

UNINSTALL = CAPTURE / "uninstall.sh"
pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def make_ca(tmp_path, cn):
    """A real self-signed CA: returns (cert pem text, key+cert pem text like mitmproxy-ca.pem)."""
    d = tmp_path / ("ca-" + cn)
    d.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", str(d / "k"), "-out", str(d / "c"), "-subj", f"/CN={cn}", "-days", "2"],
                   check=True, capture_output=True)
    cert, key = (d / "c").read_text(), (d / "k").read_text()
    return cert, key + cert


def fp(text_or_path):
    p = subprocess.run(["openssl", "x509", "-noout", "-fingerprint", "-sha256"], input=str(text_or_path) if "BEGIN" in str(text_or_path) else open(text_or_path).read(),
                       capture_output=True, text=True, check=True)
    return p.stdout.strip().split("=", 1)[1]


def put_legacy_confdir(box, cert, combined):
    d = box.home / ".mitmproxy"
    d.mkdir()
    (d / "mitmproxy-ca-cert.pem").write_text(cert)
    (d / "mitmproxy-ca-cert.cer").write_text(cert)
    (d / "mitmproxy-ca.pem").write_text(combined)
    (d / "mitmproxy-ca.pem").chmod(0o600)
    (d / "mitmproxy-ca-cert.p12").write_bytes(b"\x00p12")
    (d / "mitmproxy-dhparam.pem").write_text("dh")
    return d


SYS = "usr/local/share/ca-certificates"


def sys_file(box, name):
    return box.root / SYS / name


def uninstall(box, **extra):
    env = {
        "PATH": f"{box.bin}:/usr/bin:/bin", "HOME": str(box.root / "callerhome"),
        "MONITOK_ROOT": str(box.root), "FAKE": str(box.fake), "FAKE_HOME": str(box.home),
        "MONITOK_USER": "u", "MONITOK_PREFIX": str(box.prefix),
    }
    env.update(extra)
    return subprocess.run(["bash", str(UNINSTALL)], capture_output=True, text=True, env=env, timeout=60)


# --- fresh install: our names, our confdir ------------------------------------

def test_fresh_install_uses_own_confdir_and_names(box):
    store = box.nss()
    r = box.run()
    assert r.returncode == 0, r.stderr
    ours = fp(box.confdir / "mitmproxy-ca-cert.pem")
    assert fp(sys_file(box, "monitok-ca.crt")) == ours                       # installed under our name
    assert not sys_file(box, "mitmproxy.crt").exists()
    assert (store / "monitok").exists() and not (store / "mitmproxy").exists()
    assert fp(store / "monitok") == ours
    assert not (box.home / ".mitmproxy").exists()
    unit = (box.units / "monitok-proxy.service").read_text()
    assert f"--set confdir={box.confdir} " in unit and ".mitmproxy" not in unit
    # the env CA files are built from the new CA
    assert fp(box.prefix / "mitmproxy-ca-cert.pem") == ours
    env = (box.etc / "profile.d" / "monitok.sh").read_text()
    assert f"NODE_EXTRA_CA_CERTS={box.prefix}/mitmproxy-ca-cert.pem" in env


def test_confdir_is_still_overridable(box):
    other = box.home / "elsewhere"
    r = box.run(MONITOK_CONFDIR=str(other))
    assert r.returncode == 0, r.stderr
    assert (other / "mitmproxy-ca-cert.pem").exists() and not box.confdir.exists()
    assert f"--set confdir={other} " in (box.units / "monitok-proxy.service").read_text()


# --- foreign entries survive --------------------------------------------------

def test_foreign_system_and_nss_entries_survive_install_and_uninstall(box, tmp_path):
    foreign, _ = make_ca(tmp_path, "my-own-mitmproxy")
    sys_file(box, "mitmproxy.crt").write_text(foreign)
    store = box.nss()
    (store / "mitmproxy").write_text(foreign)
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert sys_file(box, "mitmproxy.crt").read_text() == foreign
    assert (store / "mitmproxy").read_text() == foreign
    assert fp(sys_file(box, "monitok-ca.crt")) != fp(foreign)
    assert (store / "monitok").exists()
    # the same after a second install
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert sys_file(box, "mitmproxy.crt").read_text() == foreign and (store / "mitmproxy").read_text() == foreign
    # uninstall removes only ours
    u = uninstall(box)
    assert u.returncode == 0, u.stderr
    assert sys_file(box, "mitmproxy.crt").read_text() == foreign
    assert (store / "mitmproxy").read_text() == foreign
    assert not sys_file(box, "monitok-ca.crt").exists() and not (store / "monitok").exists()
    assert not box.prefix.exists()
    assert (box.confdir / "mitmproxy-ca.pem").exists()                      # Monitok CA keys kept on purpose


# --- migration from ~/.mitmproxy ----------------------------------------------

def test_old_install_with_our_ca_copies_it_and_leaves_old_dir_intact(box, tmp_path):
    cert, combined = make_ca(tmp_path, "monitok-old")
    legacy = put_legacy_confdir(box, cert, combined)
    sys_file(box, "mitmproxy.crt").write_text(cert)                          # what the old install put there
    store = box.nss()
    (store / "mitmproxy").write_text(cert)
    before = _snapshot(legacy)
    modes = {p.name: p.stat().st_mode & 0o7777 for p in legacy.iterdir()}
    r = box.run()
    assert r.returncode == 0, r.stderr
    want = fp(cert)
    assert fp(box.confdir / "mitmproxy-ca.pem") == want                      # same certificate, same key file
    assert fp(box.confdir / "mitmproxy-ca-cert.pem") == want
    assert (box.confdir / "mitmproxy-ca.pem").read_text() == combined       # key copied too
    for n in ("mitmproxy-ca.pem", "mitmproxy-ca-cert.pem", "mitmproxy-ca-cert.cer", "mitmproxy-ca-cert.p12"):
        assert (box.confdir / n).stat().st_mode & 0o7777 == modes[n], n
    assert not (box.confdir / "mitmproxy-dhparam.pem").exists()            # only mitmproxy-ca*
    assert _snapshot(legacy) == before and {p.name: p.stat().st_mode & 0o7777 for p in legacy.iterdir()} == modes
    # trust: our names carry the same certificate, the old entries (ours) are gone
    assert fp(sys_file(box, "monitok-ca.crt")) == want and not sys_file(box, "mitmproxy.crt").exists()
    assert fp(store / "monitok") == want and not (store / "mitmproxy").exists()
    assert fp(box.prefix / "mitmproxy-ca-cert.pem") == want
    assert "copied from" in r.stdout


def test_old_dir_with_a_foreign_ca_is_not_copied(box, tmp_path):
    mine, mine_combined = make_ca(tmp_path, "my-own-mitmproxy")
    legacy = put_legacy_confdir(box, mine, mine_combined)
    before = _snapshot(legacy)
    r = box.run()                                                            # no system entry at all
    assert r.returncode == 0, r.stderr
    assert fp(box.confdir / "mitmproxy-ca-cert.pem") != fp(mine)             # a new CA was generated
    assert (box.confdir / "mitmproxy-ca.pem").read_text() != mine_combined
    assert _snapshot(legacy) == before


def test_old_dir_whose_ca_differs_from_the_system_entry_is_not_copied(box, tmp_path):
    mine, mine_combined = make_ca(tmp_path, "my-own-mitmproxy")
    theirs, _ = make_ca(tmp_path, "other")
    legacy = put_legacy_confdir(box, mine, mine_combined)
    sys_file(box, "mitmproxy.crt").write_text(theirs)
    before = _snapshot(legacy)
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert fp(box.confdir / "mitmproxy-ca-cert.pem") not in (fp(mine), fp(theirs))
    assert sys_file(box, "mitmproxy.crt").read_text() == theirs              # not ours: kept
    assert _snapshot(legacy) == before


def test_migration_does_not_overwrite_an_existing_new_ca(box, tmp_path):
    cert, combined = make_ca(tmp_path, "monitok-old")
    put_legacy_confdir(box, cert, combined)
    sys_file(box, "mitmproxy.crt").write_text(cert)
    box.confdir.mkdir(parents=True)
    (box.confdir / "mitmproxy-ca.pem").write_text("already here")
    (box.confdir / "mitmproxy-ca-cert.pem").write_text(cert)
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert (box.confdir / "mitmproxy-ca.pem").read_text() == "already here"


# --- uninstall of an old (pre-rename) install ----------------------------------

def test_uninstall_removes_an_old_mitmproxy_entry_only_when_it_is_ours(box, tmp_path):
    cert, _ = make_ca(tmp_path, "monitok-old")
    foreign, _ = make_ca(tmp_path, "my-own-mitmproxy")
    # an old install: PREFIX holds the CA copy, the system store holds it as mitmproxy.crt
    box.prefix.mkdir(exist_ok=True)
    (box.prefix / "mitmproxy-ca-cert.pem").write_text(cert)
    sys_file(box, "mitmproxy.crt").write_text(cert)
    a, b = box.nss("firefox/ours"), box.nss("firefox/foreign")
    (a / "mitmproxy").write_text(cert)
    (b / "mitmproxy").write_text(foreign)
    legacy = put_legacy_confdir(box, cert, cert)
    before = _snapshot(legacy)
    u = uninstall(box)
    assert u.returncode == 0, u.stderr
    assert not sys_file(box, "mitmproxy.crt").exists()
    assert not (a / "mitmproxy").exists()
    assert (b / "mitmproxy").read_text() == foreign
    assert _snapshot(legacy) == before                                       # ~/.mitmproxy never touched


def test_uninstall_keeps_a_foreign_mitmproxy_crt_of_an_old_install(box, tmp_path):
    cert, _ = make_ca(tmp_path, "monitok-old")
    foreign, _ = make_ca(tmp_path, "my-own-mitmproxy")
    box.prefix.mkdir(exist_ok=True)
    (box.prefix / "mitmproxy-ca-cert.pem").write_text(cert)
    sys_file(box, "mitmproxy.crt").write_text(foreign)
    u = uninstall(box)
    assert u.returncode == 0, u.stderr
    assert sys_file(box, "mitmproxy.crt").read_text() == foreign


# --- pipx ----------------------------------------------------------------------

def test_venvs_folder_comes_from_pipx_and_mitmdump_runs_as_the_user(box):
    venvs = box.home / "elsewhere" / "venvs"
    box.place_mitmdump(venvs)
    shutil.rmtree(box.venvs)
    r = box.run(FAKE_VENVS=str(venvs))
    assert r.returncode == 0, r.stderr
    mitm = f"{venvs}/mitmproxy/bin/mitmdump"
    assert f"ExecStart={mitm} " in (box.units / "monitok-proxy.service").read_text()
    calls = box.calls()
    assert "sudo -u u -H pipx environment --value PIPX_LOCAL_VENVS" in calls
    assert f"sudo -u u -H {mitm} --version" in calls
    assert all(f"{mitm} " not in c or c.startswith("sudo -u u -H") for c in calls)


def test_install_stops_when_pipx_cannot_tell_the_venvs_folder(box):
    r = box.run(FAKE_VENVS="not-absolute")
    assert r.returncode == 1 and "PIPX_LOCAL_VENVS" in r.stderr
    assert not (box.etc / "profile.d" / "monitok.sh").exists()


def test_no_hardcoded_old_names_left():
    for name in ("install.sh", "uninstall.sh", "monitok-ctl.sh"):
        src = (CAPTURE / name).read_text()
        assert "venvs/mitmproxy" not in src.replace("$PIPX_VENVS/mitmproxy", ""), name
    assert "mitmproxy.crt" not in (CAPTURE / "monitok-ctl.sh").read_text()
    assert "rm -f /usr/local/share/ca-certificates/mitmproxy.crt" not in UNINSTALL.read_text()
