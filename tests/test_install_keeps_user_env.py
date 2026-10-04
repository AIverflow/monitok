"""install.sh, proxy mode: a proxy the user already has stops the install, an existing NO_PROXY is kept.
A CA the user already declares (SSL_CERT_FILE & co) is merged with ours into a bundle, not replaced.
Our variables also go in a marked block of /etc/environment (any shell, SSH included): written, replaced
at each install, removed by uninstall.sh, other lines kept, and never taken for the user's own proxy.

The check is cut out of the real script (from "user environment readers" to "end existing proxy")
and run against a fake root (MONITOK_ROOT) with an injected login environment (MONITOK_LOGIN_ENV),
so nothing needs root and nothing outside tmp_path is read or written.
"""
import re
import subprocess
from pathlib import Path

import pytest

INSTALL = Path(__file__).resolve().parent.parent / "capture" / "install.sh"
OURS = "HTTPS_PROXY=http://127.0.0.1:9090\nhttps_proxy=http://127.0.0.1:9090\nNO_PROXY=localhost,127.0.0.1,::1\n"


def _block():
    src = INSTALL.read_text().splitlines()
    a = next(i for i, l in enumerate(src) if l.startswith("# --- user environment readers"))
    b = next(i for i, l in enumerate(src) if l.startswith("# --- end existing proxy"))
    return "\n".join(src[a:b + 1])


def _snapshot(root):
    return sorted((str(p.relative_to(root)), p.read_bytes()) for p in root.rglob("*") if p.is_file())


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "root"
    (r / "etc" / "profile.d").mkdir(parents=True)
    (r / "etc" / "environment.d").mkdir(parents=True)
    (r / "etc" / "environment").write_text('PATH="/usr/bin:/bin"\n')
    (r / "login.env").write_text("HOME=/home/u\nPATH=/usr/bin\n")
    return r


def _run(root, mode="proxy", force=False, port=9090):
    """Run the cut-out check; stdout = the NO_PROXY value the install would write."""
    script = f"""set -euo pipefail
USER_NAME=u; USER_HOME={root}/home; PORT={port}; MODE={mode}
as_user() {{ echo "as_user must not run in tests" >&2; exit 99; }}
{_block()}
if [ "$MODE" = proxy ]; then
    USER_DEFS=$(user_env_defs "$PROXY_VARS|$NO_PROXY_VARS")
    check_foreign_proxy || exit 1
    merge_no_proxy
fi
printf '%s' "$NO_PROXY_LIST"
"""
    env = {"PATH": "/usr/bin:/bin", "MONITOK_ROOT": str(root), "MONITOK_LOGIN_ENV": str(root / "login.env")}
    if force:
        env["MONITOK_FORCE"] = "1"
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)


def test_nothing_foreign_passes(root):
    r = _run(root)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "localhost,127.0.0.1,::1"
    assert r.stderr == ""


def test_foreign_proxy_is_refused_and_nothing_is_written(root):
    (root / "etc" / "environment").write_text('HTTPS_PROXY="http://proxy.corp:3128"\n')
    (root / "etc" / "profile.d" / "corp.sh").write_text("export ALL_PROXY=socks5://gw:1080  # corp\n")
    (root / "etc" / "environment.d" / "50-net.conf").write_text("http_proxy=http://p2:8080\n")
    (root / "login.env").write_text("HOME=/home/u\nhttps_proxy=http://login-proxy:1\n")
    before = _snapshot(root)
    r = _run(root)
    assert r.returncode == 1
    for needle in (
        "HTTPS_PROXY=http://proxy.corp:3128", "etc/environment)",
        "ALL_PROXY=socks5://gw:1080", "corp.sh)",
        "http_proxy=http://p2:8080", "50-net.conf)",
        "https_proxy=http://login-proxy:1", "login shell environment",
        "MONITOK_FORCE=1", "Nothing was changed",
    ):
        assert needle in r.stderr, needle
    assert _snapshot(root) == before


def test_a_proxy_url_with_credentials_is_printed_without_them(root):
    # A proxy URL can carry user:password@: the refusal names the variable, its origin and the
    # endpoint, never the credentials.
    (root / "etc" / "environment").write_text("HTTPS_PROXY=http://alice:s3cret@corp:3128\n")
    r = _run(root)
    assert r.returncode == 1
    assert "HTTPS_PROXY=http://corp:3128" in r.stderr
    assert "etc/environment)" in r.stderr
    assert "alice" not in r.stderr and "s3cret" not in r.stderr


def test_force_overrides_the_refusal_and_says_so(root):
    (root / "etc" / "environment").write_text("HTTPS_PROXY=http://proxy.corp:3128\n")
    r = _run(root, force=True)
    assert r.returncode == 0, r.stderr
    assert "MONITOK_FORCE=1" in r.stderr and "proxy.corp:3128" in r.stderr


def test_reinstall_over_our_own_values_passes(root):
    (root / "etc" / "profile.d" / "monitok.sh").write_text("".join(f"export {l}\n" for l in OURS.splitlines()))
    (root / "etc" / "environment.d" / "90-monitok.conf").write_text(OURS)
    # a login shell that sourced our profile.d file sees our values too
    (root / "login.env").write_text("HOME=/home/u\n" + OURS)
    r = _run(root)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "localhost,127.0.0.1,::1"


def test_reinstall_with_another_port_passes(root):
    (root / "etc" / "environment.d" / "90-monitok.conf").write_text(OURS)
    (root / "login.env").write_text("https_proxy=http://127.0.0.1:9090\n")
    assert _run(root, port=9191).returncode == 0


def test_transparent_mode_checks_nothing(root):
    (root / "etc" / "environment").write_text("HTTPS_PROXY=http://proxy.corp:3128\n")
    assert _run(root, mode="transparent").returncode == 0


def test_existing_no_proxy_is_kept_and_completed(root):
    (root / "etc" / "environment").write_text('NO_PROXY="intranet.corp, .internal.example"\n')
    (root / "login.env").write_text("no_proxy=10.0.0.0/8,localhost,intranet.corp\n")
    r = _run(root)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "intranet.corp,.internal.example,10.0.0.0/8,localhost,127.0.0.1,::1"


def test_no_proxy_alone_does_not_refuse(root):
    (root / "login.env").write_text("NO_PROXY=a.corp\n")
    r = _run(root)
    assert r.returncode == 0
    assert r.stdout == "a.corp,localhost,127.0.0.1,::1"


def test_no_proxy_entry_unsafe_in_a_shell_file_is_left_out(root):
    # The list is written unquoted into /etc/profile.d/monitok.sh: ; < > $( ) and spaces must not get there.
    (root / "login.env").write_text("NO_PROXY=*.corp,[::1],localhost;<local>,$(id),a b,10.0.0.0/8\n")
    r = _run(root)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "*.corp,[::1],10.0.0.0/8,localhost,127.0.0.1,::1"
    assert r.stderr.count("left out of the merged list") == 3


def test_the_check_runs_before_the_first_change_in_install_sh():
    src = INSTALL.read_text()
    call = src.index("check_foreign_proxy || exit 1")
    for first_change in ("as_user pipx install", "update-ca-certificates >", '> "$R/etc/profile.d/$OWN_PROFILE"'):
        assert call < src.index(first_change), first_change
    assert "NO_PROXY=$NO_PROXY_LIST" in src and "no_proxy=$NO_PROXY_LIST" in src


# --- existing CA: merged, not replaced ---------------------------------------

CA_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS")
OUR_CA = "-----BEGIN CERTIFICATE-----\nOURCA\n-----END CERTIFICATE-----\n"
USER_CA = "-----BEGIN CERTIFICATE-----\nCORPCA\n-----END CERTIFICATE-----\n"


def _ca_block():
    src = INSTALL.read_text().splitlines()
    a = next(i for i, l in enumerate(src) if l.startswith("# --- user environment readers"))
    b = next(i for i, l in enumerate(src) if l.startswith("# --- end existing CA"))
    return "\n".join(src[a:b + 1])


@pytest.fixture
def ca(root):
    prefix = root / "opt"
    prefix.mkdir()
    (prefix / "mitmproxy-ca-cert.pem").write_text(OUR_CA)
    system = root / "system-bundle.crt"
    system.write_text("-----BEGIN CERTIFICATE-----\nSYSTEM\n-----END CERTIFICATE-----\n")
    return prefix, system


def _run_ca(root, prefix, system, bundle=True):
    """Run merge_user_ca + ca_env_lines as step 3 does; stdout = ENV_LINES, the say/warning lines go to stderr."""
    script = f"""set -euo pipefail
USER_NAME=u; USER_HOME={root}/home; PREFIX={prefix}; CA_PEM=$PREFIX/mitmproxy-ca-cert.pem
BUNDLE={system if bundle else ""}
say() {{ echo "==> $*" >&2; }}
as_user() {{ echo "as_user must not run in tests" >&2; exit 99; }}
{_ca_block()}
merge_user_ca
ENV_LINES=$(ca_env_lines)
printf '%s' "$ENV_LINES"
"""
    env = {"PATH": "/usr/bin:/bin", "MONITOK_ROOT": str(root), "MONITOK_LOGIN_ENV": str(root / "login.env")}
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)


def _lines(out):
    return dict(l.split("=", 1) for l in out.splitlines())


def test_foreign_ca_is_merged_with_ours_and_variable_points_at_it(root, ca):
    prefix, system = ca
    corp = root / "corp-ca.pem"
    corp.write_text(USER_CA.rstrip("\n"))                      # no trailing newline on purpose
    (root / "etc" / "environment").write_text(f"SSL_CERT_FILE={corp}\n")
    (root / "login.env").write_text(f"HOME=/home/u\nNODE_EXTRA_CA_CERTS={corp}\n")
    before = corp.read_bytes()
    r = _run_ca(root, prefix, system)
    assert r.returncode == 0, r.stderr
    got = _lines(r.stdout)
    ssl = prefix / "ca-merged-SSL_CERT_FILE.pem"
    node = prefix / "ca-merged-NODE_EXTRA_CA_CERTS.pem"
    assert got["SSL_CERT_FILE"] == str(ssl)
    assert got["NODE_EXTRA_CA_CERTS"] == str(node)
    assert got["REQUESTS_CA_BUNDLE"] == got["CURL_CA_BUNDLE"] == str(system)    # no foreign value: as before
    for b in (ssl, node):
        text = b.read_text()
        assert text == USER_CA + OUR_CA
        assert b.stat().st_mode & 0o777 == 0o644
    assert not (prefix / "ca-merged-REQUESTS_CA_BUNDLE.pem").exists()
    assert corp.read_bytes() == before                           # the user's file is never modified
    assert f"==> CA: SSL_CERT_FILE={corp} ({root}/etc/environment) merged with the capture CA in {ssl}" in r.stderr
    assert "login shell environment (bash -lc env)) merged" in r.stderr


def test_nothing_foreign_output_is_identical_to_before(root, ca):
    prefix, system = ca
    r = _run_ca(root, prefix, system)
    assert r.returncode == 0, r.stderr
    legacy = "\n".join(f"{v}={system}" for v in CA_VARS[:3]) + f"\nNODE_EXTRA_CA_CERTS={prefix}/mitmproxy-ca-cert.pem"
    assert r.stdout == legacy
    assert r.stderr == ""
    assert sorted(p.name for p in prefix.iterdir()) == ["mitmproxy-ca-cert.pem"]
    # no system bundle: only the Node line, as before
    r = _run_ca(root, prefix, system, bundle=False)
    assert r.stdout == f"NODE_EXTRA_CA_CERTS={prefix}/mitmproxy-ca-cert.pem"


def test_reinstall_over_our_own_values_makes_no_bundle_inside_a_bundle(root, ca):
    prefix, system = ca
    corp = root / "corp-ca.pem"
    corp.write_text(USER_CA)
    (root / "etc" / "environment").write_text(f"SSL_CERT_FILE={corp}\n")
    first = _run_ca(root, prefix, system)
    assert first.returncode == 0, first.stderr
    merged = prefix / "ca-merged-SSL_CERT_FILE.pem"
    assert merged.read_text() == USER_CA + OUR_CA
    # the first run's output is now in our two files, and a login shell that sourced them sees it
    own = "".join(f"{l}\n" for l in first.stdout.splitlines())
    (root / "etc" / "profile.d" / "monitok.sh").write_text("".join(f"export {l}\n" for l in own.splitlines()))
    (root / "etc" / "environment.d" / "90-monitok.conf").write_text(own)
    (root / "login.env").write_text("HOME=/home/u\n" + own)
    second = _run_ca(root, prefix, system)
    assert second.returncode == 0, second.stderr
    assert second.stdout == first.stdout
    assert merged.read_text() == USER_CA + OUR_CA                 # one copy of our CA, not two
    assert sorted(p.name for p in prefix.iterdir()) == ["ca-merged-SSL_CERT_FILE.pem", "mitmproxy-ca-cert.pem"]


def test_values_that_are_already_ours_are_not_foreign(root, ca):
    prefix, system = ca
    (root / "etc" / "environment").write_text(f"SSL_CERT_FILE={system}\nNODE_EXTRA_CA_CERTS={prefix}/mitmproxy-ca-cert.pem\n")
    r = _run_ca(root, prefix, system)
    assert r.stderr == ""
    assert sorted(p.name for p in prefix.iterdir()) == ["mitmproxy-ca-cert.pem"]


def test_missing_or_non_pem_file_keeps_current_behavior_with_one_line(root, ca):
    prefix, system = ca
    junk = root / "junk.der"
    junk.write_bytes(b"\x30\x82binary")
    (root / "etc" / "environment").write_text(f"SSL_CERT_FILE={root}/nope.pem\nREQUESTS_CA_BUNDLE={junk}\n")
    r = _run_ca(root, prefix, system)
    assert r.returncode == 0, r.stderr
    got = _lines(r.stdout)
    assert got["SSL_CERT_FILE"] == got["REQUESTS_CA_BUNDLE"] == str(system)
    assert r.stderr.count("not a readable PEM file") == 2 and len(r.stderr.splitlines()) == 2
    assert sorted(p.name for p in prefix.iterdir()) == ["mitmproxy-ca-cert.pem"]


def test_stale_merged_bundle_is_removed_when_the_foreign_value_is_gone(root, ca):
    prefix, system = ca
    (prefix / "ca-merged-SSL_CERT_FILE.pem").write_text("old")
    r = _run_ca(root, prefix, system)
    assert r.returncode == 0, r.stderr
    assert not (prefix / "ca-merged-SSL_CERT_FILE.pem").exists()


def test_ca_merge_runs_after_the_prefix_exists_and_feeds_the_dropin_lines():
    src = INSTALL.read_text()
    assert src.index('mkdir -p "$PREFIX"') < src.index("\nmerge_user_ca\n") < src.index('> "$R/etc/profile.d/$OWN_PROFILE"')
    assert "ENV_LINES=$(ca_env_lines)" in src and 'done <<<"$ENV_LINES"' in src
    assert "ca-merged-" in (INSTALL.parent / "uninstall.sh").read_text()


# --- /etc/environment block (every shell) -------------------------------------

UNINSTALL = INSTALL.parent / "uninstall.sh"
USER_ENV = 'PATH="/usr/bin:/bin"\nLANG=en_US.UTF-8\n# keep me\nEDITOR=vi\n'
PROXY_LINES = (
    "SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt\n"
    "NODE_EXTRA_CA_CERTS=/opt/monitok/mitmproxy-ca-cert.pem\n"
    "HTTPS_PROXY=http://127.0.0.1:9090\nhttps_proxy=http://127.0.0.1:9090\n"
    "NO_PROXY=localhost,127.0.0.1,::1,*.corp,[::1]\nno_proxy=localhost,127.0.0.1,::1,*.corp,[::1]\n"
    "NODE_USE_ENV_PROXY=1\n"
)
CA_ONLY_LINES = "".join(l + "\n" for l in PROXY_LINES.splitlines() if "PROXY" not in l.upper())


def _cut(path, start, end):
    src = path.read_text().splitlines()
    a = next(i for i, l in enumerate(src) if l.startswith(start))
    b = next(i for i, l in enumerate(src) if l.startswith(end))
    return "\n".join(src[a:b + 1])


def _write_block(root, lines):
    """Run write_etc_environment as step 3 does (lines on stdin)."""
    script = f"""set -euo pipefail
{_block()}
{_cut(INSTALL, "# --- etc/environment block", "# --- end etc/environment block")}
write_etc_environment
"""
    env = {"PATH": "/usr/bin:/bin", "MONITOK_ROOT": str(root)}
    return subprocess.run(["bash", "-c", script], input=lines, capture_output=True, text=True, env=env)


def _remove_block(root):
    script = f"""set -euo pipefail
R=$MONITOK_ROOT
say() {{ echo "==> $*"; }}
{_cut(UNINSTALL, "# --- etc/environment block", "# --- end etc/environment block")}
remove_etc_environment_block && echo removed || echo nothing
"""
    env = {"PATH": "/usr/bin:/bin", "MONITOK_ROOT": str(root)}
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)


def _expected_block(lines):
    return ("# monitok begin\n# Written by monitok install.sh; replaced at each install, removed by uninstall.sh.\n"
            + lines + "# monitok end\n")


def test_block_is_written_and_user_lines_are_untouched(root):
    f = root / "etc" / "environment"
    f.write_text(USER_ENV)
    f.chmod(0o640)
    r = _write_block(root, PROXY_LINES.rstrip("\n"))
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""
    assert f.read_text() == USER_ENV + _expected_block(PROXY_LINES)
    assert f.stat().st_mode & 0o777 == 0o640                      # mode kept
    assert "export" not in f.read_text() and '"' not in f.read_text().split("# monitok begin")[1]
    assert sorted(p.name for p in f.parent.iterdir() if p.name.startswith("environment")) == ["environment", "environment.d"]  # no tmp left


def test_file_without_final_newline_and_missing_file(root):
    f = root / "etc" / "environment"
    f.write_text("LANG=C")                                        # no trailing newline
    assert _write_block(root, PROXY_LINES).returncode == 0
    assert f.read_text() == "LANG=C\n" + _expected_block(PROXY_LINES)
    f.unlink()
    assert _write_block(root, PROXY_LINES).returncode == 0
    assert f.read_text() == _expected_block(PROXY_LINES)
    assert f.stat().st_mode & 0o777 == 0o644


def test_reinstall_replaces_the_block_without_duplicating_it(root):
    f = root / "etc" / "environment"
    f.write_text(USER_ENV)
    _write_block(root, PROXY_LINES)
    second = PROXY_LINES.replace("9090", "9191")
    assert _write_block(root, second).returncode == 0
    text = f.read_text()
    assert text == USER_ENV + _expected_block(second)
    assert text.count("# monitok begin") == text.count("# monitok end") == 1
    assert "9090" not in text


def test_user_lines_around_the_block_stay_where_they_are(root):
    f = root / "etc" / "environment"
    f.write_text("A=1\n" + _expected_block("HTTPS_PROXY=http://old:1\n") + "B=2\n")
    assert _write_block(root, PROXY_LINES).returncode == 0
    assert f.read_text() == "A=1\nB=2\n" + _expected_block(PROXY_LINES)


def test_switch_to_transparent_drops_the_proxy_variables_from_the_block(root):
    f = root / "etc" / "environment"
    f.write_text(USER_ENV)
    _write_block(root, PROXY_LINES)
    assert "HTTPS_PROXY=" in f.read_text()
    assert _write_block(root, CA_ONLY_LINES).returncode == 0
    assert f.read_text() == USER_ENV + _expected_block(CA_ONLY_LINES)
    assert "PROXY" not in f.read_text().upper().split("# MONITOK BEGIN")[1]


def test_unterminated_begin_marker_is_dropped_and_other_lines_kept(root):
    f = root / "etc" / "environment"
    f.write_text("A=1\n# monitok begin\nB=2\n")
    assert _write_block(root, PROXY_LINES).returncode == 0
    assert f.read_text() == "A=1\nB=2\n" + _expected_block(PROXY_LINES)


def test_a_value_unsafe_for_pam_env_is_left_out_with_a_warning(root):
    r = _write_block(root, "HTTPS_PROXY=http://127.0.0.1:9090\nNO_PROXY=a b\nX=$(id)\nY=\"q\"")
    assert r.returncode == 0
    assert r.stderr.count("not safe in /etc/environment") == 3
    assert (root / "etc" / "environment").read_text() == 'PATH="/usr/bin:/bin"\n' + _expected_block("HTTPS_PROXY=http://127.0.0.1:9090\n")


def test_our_own_block_does_not_trigger_the_foreign_proxy_refusal(root):
    f = root / "etc" / "environment"
    f.write_text(USER_ENV)
    _write_block(root, PROXY_LINES)
    assert "HTTPS_PROXY=http://127.0.0.1:9090" in f.read_text()
    r = _run(root, port=9191)                   # another port than the block's: still not foreign
    assert r.returncode == 0, r.stderr
    assert r.stdout == "localhost,127.0.0.1,::1"   # our NO_PROXY is not the user's list either


def test_a_foreign_proxy_next_to_our_block_is_still_refused(root):
    f = root / "etc" / "environment"
    f.write_text("HTTPS_PROXY=http://proxy.corp:3128\n")
    _write_block(root, PROXY_LINES)
    r = _run(root, port=9191)
    assert r.returncode == 1
    assert "HTTPS_PROXY=http://proxy.corp:3128" in r.stderr
    assert "127.0.0.1:9090" not in r.stderr


def test_uninstall_removes_the_block_and_keeps_the_rest(root):
    f = root / "etc" / "environment"
    f.write_text(USER_ENV)
    f.chmod(0o600)
    _write_block(root, PROXY_LINES)
    r = _remove_block(root)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "removed"
    assert f.read_text() == USER_ENV
    assert f.stat().st_mode & 0o777 == 0o600


def test_uninstall_without_a_block_leaves_the_file_alone(root):
    f = root / "etc" / "environment"
    f.write_text(USER_ENV)
    ino, before = f.stat().st_ino, f.read_bytes()
    assert _remove_block(root).stdout.strip() == "nothing"
    assert (f.stat().st_ino, f.read_bytes()) == (ino, before)
    f.unlink()
    assert _remove_block(root).stdout.strip() == "nothing"       # no file: no error
    assert not f.exists()


def test_install_and_uninstall_strip_the_block_with_the_same_awk():
    def prog(path):
        m = re.search(r"awk '(.*?)'", path.read_text(), re.S)
        return " ".join(m.group(1).split())
    assert prog(INSTALL) == prog(UNINSTALL)


def test_install_wires_the_block_and_drops_the_zsh_workaround():
    src = INSTALL.read_text()
    # built in step 3, published in step 7 once the proxy answers
    assert src.index("\nmerge_user_ca\n") < src.index("# --- 4. scripts") < src.index("# --- 6. verify") < src.index("write_etc_environment <<<\"$ENV_LINES\"")
    assert "zprofile" not in src and "YOUR SHELL IS ZSH" not in src
    assert src.count("NEXT:") == 2                               # one per mode, never both
    assert "remove_etc_environment_block &&" in UNINSTALL.read_text()
    assert "zprofile" not in (INSTALL.parent.parent / "README.md").read_text()
