"""allow_hosts regex built from hosts.txt: anchored on exact hosts, same string in install.sh and monitok-ctl.sh.

mitmproxy re.search()es each pattern in "host:port", "SNI:port" and "Host:port" (next_layer.py,
_ignore_connection), always with a port, case-insensitively. The shell snippets are cut out of the
real scripts and run, so the test follows the code that ships.
"""
import re
import subprocess
from pathlib import Path

import pytest

CAPTURE = Path(__file__).resolve().parent.parent / "capture"
HOSTS = ["api.openai.com", "chatgpt.com", "openrouter.ai", "opencode.ai", "api.anthropic.com"]


def _hosts_file(tmp_path, hosts):
    d = tmp_path / "prefix"
    d.mkdir(exist_ok=True)
    (d / "hosts.txt").write_text("# comment\n\n" + "".join(f"{h}  # note\n" for h in hosts))
    return d


def _bash(script):
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True)


def _install_pattern(d):
    """Run install.sh's ALLOW construction (the lines from ALLOW_HOSTS= to ALLOW_EXEC=)."""
    src = (CAPTURE / "install.sh").read_text().splitlines()
    start = next(i for i, l in enumerate(src) if l.startswith("ALLOW_HOSTS="))
    end = next(i for i, l in enumerate(src) if l.startswith("ALLOW_EXEC="))
    snippet = "\n".join(src[start:end + 1])
    r = _bash(f'HERE={d}\n{snippet}\nprintf "%s\\n%s" "$ALLOW" "$ALLOW_EXEC"')
    return r, r.stdout.split("\n") if r.returncode == 0 else None


def _ctl_pattern(d):
    """Run monitok-ctl.sh's on_regex() function."""
    src = (CAPTURE / "monitok-ctl.sh").read_text()
    func = re.search(r"^on_regex\(\) \{.*?^\}", src, re.S | re.M).group(0)
    return _bash(f'PREFIX={d}\n{func}\non_regex')


@pytest.fixture
def pattern(tmp_path):
    r, out = _install_pattern(_hosts_file(tmp_path, HOSTS))
    assert r.returncode == 0, r.stderr
    return out[0]


def test_install_and_ctl_build_the_same_string(tmp_path):
    d = _hosts_file(tmp_path, HOSTS)
    _, out = _install_pattern(d)
    ctl = _ctl_pattern(d)
    assert ctl.returncode == 0
    assert out[0] == ctl.stdout
    assert out[0] == "^(api[.]openai[.]com|chatgpt[.]com|openrouter[.]ai|opencode[.]ai|api[.]anthropic[.]com)(:[0-9]+)?$"


def test_real_hosts_file_same_string():
    d = CAPTURE
    _, out = _install_pattern(d)
    assert out[0] == _ctl_pattern(d).stdout
    assert out[0].startswith("^(") and out[0].endswith(")(:[0-9]+)?$")


@pytest.mark.parametrize("name", [
    "api.openai.com", "api.openai.com:443", "chatgpt.com:443", "API.OpenAI.com:443",
    "openrouter.ai:443", "opencode.ai:8443",
])
def test_accepts_listed_hosts(pattern, name):
    assert re.search(pattern, name, re.IGNORECASE)


@pytest.mark.parametrize("name", [
    "ab.chatgpt.com", "ab.chatgpt.com:443", "clerk.openrouter.ai:443", "models.opencode.ai:443",
    "xchatgpt.com", "chatgpt.com.example.net", "chatgpt.com.example.net:443", "apixopenai.com",
    "api.openai.com:", "api.openai.com:44a", "api.openai.com:443:80", "evil.com/api.openai.com:443",
    "chatgpt.com:443\nevil.com",
])
def test_rejects_other_hosts(pattern, name):
    assert not re.search(pattern, name, re.IGNORECASE)


def test_empty_host_list_is_refused(tmp_path):
    d = _hosts_file(tmp_path, [])
    r, _ = _install_pattern(d)
    assert r.returncode == 1 and "no host" in r.stderr
    ctl = _ctl_pattern(d)
    assert ctl.returncode == 0 and ctl.stdout == ""     # empty: switch() refuses it


def test_exec_start_form_escapes_the_dollar(tmp_path):
    _, out = _install_pattern(_hosts_file(tmp_path, HOSTS))
    allow, exec_form = out
    assert allow.endswith("?$") and exec_form.endswith("?$$")
    assert exec_form.replace("$$", "$") == allow


def test_scripts_use_each_form_in_the_right_unit():
    src = (CAPTURE / "install.sh").read_text()
    assert "--set allow_hosts=$ALLOW_EXEC" in src            # transparent: ExecStart expands $
    assert "Environment=MONITOK_ALLOW=$ALLOW\n" in src      # Environment=: $ is literal
    assert 'MONITOK_ALLOW=%s\\n\' "$ALLOW"' in src          # capture.env: $ is literal
    assert "--set allow_hosts=\\${MONITOK_ALLOW}" in src    # proxy: value substituted verbatim
