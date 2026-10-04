#!/usr/bin/env bash
# Remove what install.sh set up. Keeps the JSONL logs, the Monitok mitmproxy confdir (CA keys,
# ~/.local/share/monitok/mitmproxy) and the pipx mitmproxy. Never touches ~/.mitmproxy.
# Trust entries: removes `monitok-ca.crt` and the NSS `monitok`, plus an old `mitmproxy` entry only
# when its certificate is the Monitok one (same SHA-256 fingerprint); any other is yours and stays.
#
#   sudo ./capture/uninstall.sh
#
# Same overrides as install.sh: MONITOK_USER, MONITOK_PREFIX, MONITOK_CONFDIR (MONITOK_ROOT: tests only,
# prefix for the /etc, /usr and /opt paths).
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
USER_NAME=${MONITOK_USER:-${SUDO_USER:-}}
USER_HOME=$( [ -n "$USER_NAME" ] && getent passwd "$USER_NAME" | cut -d: -f6 || true)
PREFIX=${MONITOK_PREFIX:-/opt/monitok}
R=${MONITOK_ROOT:-}                              # tests only: prefix for /etc/environment
say() { echo "==> $*"; }

# --- etc/environment block ----------------------------------------------------
# install.sh keeps its variables in /etc/environment between "# monitok begin" and "# monitok end".
# Removing the block leaves every other line byte for byte; the file is replaced atomically with its
# mode and owner, and not touched at all when there is no block. An unterminated "begin" loses only
# its marker line. (Same awk as install.sh strip_own_block.)
remove_etc_environment_block() {
    local f=$R/etc/environment tmp
    [ -f "$f" ] && grep -qxE '# monitok (begin|end)' "$f" || return 1
    [ ! -L "$f" ] || f=$(readlink -f "$f")
    tmp=$(mktemp "$f.monitok.XXXXXX")
    awk '
        /^# monitok begin$/ { if (inb) printf "%s", buf; inb = 1; buf = ""; next }
        /^# monitok end$/ && inb { inb = 0; buf = ""; next }
        inb { buf = buf $0 "\n"; next }
        { print }
        END { if (inb) printf "%s", buf }' "$f" > "$tmp"
    chmod --reference="$f" "$tmp"
    chown --reference="$f" "$tmp" 2>/dev/null || true
    mv -f "$tmp" "$f"
}
# --- end etc/environment block ------------------------------------------------

# Timers first, so the guard can't restart the proxy while we tear it down.
# One unit per call: `disable` aborts the whole call if any listed unit file is missing.
for u in monitok-refresh.timer monitok-guard.timer monitok-capture.service monitok-proxy.service; do
    systemctl disable --now "$u" >/dev/null 2>&1 || systemctl stop "$u" >/dev/null 2>&1 || true
done
nft delete table inet monitok 2>/dev/null || true      # in case ExecStopPost never ran
U=$R/etc/systemd/system
rm -f $U/monitok-capture.service $U/monitok-refresh.service $U/monitok-refresh.timer \
      $U/monitok-proxy.service $U/monitok-guard.service $U/monitok-guard.timer
# Proxy drop-ins of system services: left behind, they point at a dead :9090 (no network).
# Found by glob (the file name is ours), whatever MONITOK_SERVICES was at install time.
WIRED=""
for f in $U/*.service.d/monitok-proxy.conf; do
    [ -f "$f" ] || continue                       # unmatched glob stays literal
    d=${f%/monitok-proxy.conf}; s=${d##*/}; s=${s%.service.d}
    rm -f "$f"
    rmdir "$d" 2>/dev/null || true                # only if empty
    WIRED="$WIRED $s"
    say "removed proxy drop-in of $s"
done
# --- migration from mitm-llm (names used before the rename to monitok) ---------------------
# Removes what an install under the old names left. Never touches the logs or the CA keys.
for u in mitm-llm-refresh.timer mitm-llm-guard.timer mitm-llm.service mitm-llm-proxy.service; do
    systemctl disable --now "$u" >/dev/null 2>&1 || systemctl stop "$u" >/dev/null 2>&1 || true
done
nft delete table inet mitm_llm 2>/dev/null || true
rm -f $U/mitm-llm.service $U/mitm-llm-refresh.service $U/mitm-llm-refresh.timer \
      $U/mitm-llm-proxy.service $U/mitm-llm-guard.service $U/mitm-llm-guard.timer
for f in $U/*.service.d/mitm-llm-proxy.conf; do
    [ -f "$f" ] || continue
    d=${f%/mitm-llm-proxy.conf}; s=${d##*/}; s=${s%.service.d}
    rm -f "$f"
    rmdir "$d" 2>/dev/null || true
    WIRED="$WIRED $s"
    say "removed old proxy drop-in of $s"
done
rm -f $R/etc/profile.d/mitm-llm.sh $R/etc/environment.d/90-mitm-llm.conf
rm -rf $R/opt/mitm-llm
# --- end of migration from mitm-llm ----------------------------------------------------------

systemctl daemon-reload
say "services stopped, nft table removed${WIRED:+, proxy drop-in removed for:$WIRED}"

# --- dashboard autostart (./start.sh enable): a systemd USER unit of the target user ------------
# Stopped through the user's manager when it runs (/run/user/<uid>/bus), then the unit file and its
# default.target.wants link are removed in every case. Nothing printed when there is no unit.
if [ -n "$USER_HOME" ]; then
    DU_DIR=$USER_HOME/.config/systemd/user
    DU=monitok-dashboard.service
    if [ -e "$DU_DIR/$DU" ] || [ -L "$DU_DIR/default.target.wants/$DU" ]; then
        DU_UID=$(id -u "$USER_NAME" 2>/dev/null || true)
        if [ -n "$DU_UID" ] && [ -S "$R/run/user/$DU_UID/bus" -o -e "$R/run/user/$DU_UID/bus" ]; then
            sudo -u "$USER_NAME" XDG_RUNTIME_DIR=/run/user/$DU_UID systemctl --user disable --now "$DU" >/dev/null 2>&1 || true
        fi
        rm -f "$DU_DIR/$DU" "$DU_DIR/default.target.wants/$DU"
        say "removed the dashboard autostart unit $DU"
    fi
fi
# --- end dashboard autostart ----------------------------------------------------------------------

rm -f $R/etc/profile.d/monitok.sh $R/etc/environment.d/90-monitok.conf
remove_etc_environment_block && say "removed the monitok block from /etc/environment (your other lines kept)"
# CA bundles merged by install.sh (the user's CA file + ours): copies, so removing them is enough.
# No backup of the original value: install.sh never touched it, and it was never rewritten here.
# The user's own SSL_CERT_FILE & co, set in their own files, apply again by themselves.
MERGED=0
for f in "$PREFIX"/ca-merged-*.pem; do
    [ -f "$f" ] || continue                       # unmatched glob stays literal
    rm -f "$f"; MERGED=$((MERGED + 1))
done
[ "$MERGED" -eq 0 ] || say "removed $MERGED merged CA bundle(s); your own CA variables apply again (their files were never changed)"
# --- trust entries -------------------------------------------------------------
# Ours = the certificate Monitok installed: the system copy, the copy in PREFIX, the CA of the
# Monitok confdir. An entry with another certificate (a mitmproxy of yours) is never removed.
cert_fp() { openssl x509 -in "$1" -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2 || true; }
CONFDIR=${MONITOK_CONFDIR:-${USER_HOME:+$USER_HOME/.local/share/monitok/mitmproxy}}
SYS_DEB=$R/usr/local/share/ca-certificates
SYS_RPM=$R/etc/pki/ca-trust/source/anchors
OUR_FPS=""
if command -v openssl >/dev/null; then
    for f in "$SYS_DEB/monitok-ca.crt" "$SYS_RPM/monitok-ca.crt" "$PREFIX/mitmproxy-ca-cert.pem" ${CONFDIR:+"$CONFDIR/mitmproxy-ca-cert.pem"}; do
        [ -f "$f" ] && OUR_FPS="$OUR_FPS $(cert_fp "$f")"
    done
else
    echo "warning: openssl missing: old 'mitmproxy' trust entries are kept (cannot tell whether they are ours)" >&2
fi
is_ours() { local fp; fp=$(cert_fp "$1"); [ -n "$fp" ] && case " $OUR_FPS " in *" $fp "*) return 0 ;; esac; return 1; }
REFRESH_DEB=0; REFRESH_RPM=0
for f in "$SYS_DEB/monitok-ca.crt" "$SYS_DEB/mitmproxy.crt"; do
    [ -f "$f" ] || continue
    if [ "${f##*/}" = monitok-ca.crt ] || is_ours "$f"; then rm -f "$f"; REFRESH_DEB=1
    else echo "kept $f: not the Monitok certificate"; fi
done
for f in "$SYS_RPM/monitok-ca.crt" "$SYS_RPM/mitmproxy.crt"; do
    [ -f "$f" ] || continue
    if [ "${f##*/}" = monitok-ca.crt ] || is_ours "$f"; then rm -f "$f"; REFRESH_RPM=1
    else echo "kept $f: not the Monitok certificate"; fi
done
if [ "$REFRESH_DEB" = 1 ]; then update-ca-certificates --fresh >/dev/null; fi
if [ "$REFRESH_RPM" = 1 ]; then update-ca-trust extract; fi
if [ -n "$USER_HOME" ] && command -v certutil >/dev/null; then
    while IFS= read -r db; do
        dir=sql:$(dirname "$db")
        sudo -u "$USER_NAME" -H certutil -d "$dir" -D -n monitok 2>/dev/null || true
        # old nickname: only when the certificate in it is ours
        if [ -n "$OUR_FPS" ] && sudo -u "$USER_NAME" -H certutil -d "$dir" -L -a -n mitmproxy 2>/dev/null | is_ours /dev/stdin; then
            sudo -u "$USER_NAME" -H certutil -d "$dir" -D -n mitmproxy 2>/dev/null || true
        fi
    done < <(find "$USER_HOME/.pki" "$USER_HOME/.mozilla" "$USER_HOME/snap" -name cert9.db 2>/dev/null)
fi
say "Monitok CA removed from system store and NSS DBs; env (incl. HTTPS_PROXY) removed (other trust entries, e.g. your own mitmproxy, kept)"

# Scripts (incl. monitok-ctl.sh), capture.env (the on/off switch), the CA copy.
rm -rf "$PREFIX"
say "removed $PREFIX (logs, Monitok mitmproxy confdir and pipx mitmproxy kept)"
say "kept your settings file ${MONITOK_CONFIG:-${USER_HOME:+$USER_HOME/.config/monitok/monitok.env}} (a re-install reads it again)"
echo
echo "Next steps (no data lost: logs + CA keys kept in ${CONFDIR:-the Monitok confdir}, re-install reuses them):"
echo "  - Log out and in (or reboot). Apps started before now still hold"
echo "    HTTPS_PROXY=127.0.0.1:9090, which no longer answers: they lose LLM access until restarted"
echo "    (terminals, Claude Code, browsers, VS Code)."
echo "  - Check: open a terminal from the desktop menu (not SSH, not a tmux kept from before) and run"
echo '    echo $HTTPS_PROXY'
echo "    Empty = done. Still http://127.0.0.1:<port> = reboot the machine (a re-login is not always enough), then check again."
for s in $WIRED; do
    echo "  - $s: still runs with the old proxy env; when no chat is running: sudo systemctl restart $s"
done
echo "  - Check nothing is left: $(dirname "$(readlink -f "$0")")/monitok-ctl.sh status (in a new login shell: state: uninstalled)"
