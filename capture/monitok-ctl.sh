#!/usr/bin/env bash
# monitok-ctl: show or switch the state of the LLM capture.
#
#   monitok-ctl.sh status      read-only, no root: the state + every item install.sh leaves behind
#   sudo monitok-ctl.sh off    stop intercepting and logging; apps keep their network
#   sudo monitok-ctl.sh on     intercept again
#
# States: running (calls captured) | off (nothing intercepted, nothing logged) | uninstalled |
#         broken (proxy env or a service drop-in points at the proxy port and nothing answers).
# Proxy mode: off keeps monitok-proxy up as a plain tunnel (allow_hosts matches no host), so
#   HTTPS_PROXY, the drop-ins and the guard stay valid: no re-login, survives a reboot. The
#   switch is $PREFIX/capture.env (EnvironmentFile of the unit). Switching restarts the proxy
#   and drops in-flight calls: it asks first (MONITOK_YES=1 skips).
# on/off never touch the environment files (profile.d, environment.d, the /etc/environment block):
#   the proxy stays up in both states, so the variables stay valid.
# Transparent mode: off = disable --now the refresh timer, then monitok-capture.service (nft flushed).
# Overrides: MONITOK_PREFIX (/opt/monitok), MONITOK_PROXY_PORT (else the settings file ~user/.config/monitok/monitok.env, MONITOK_CONFIG, else profile.d, else 9090),
#   MONITOK_CONFDIR, MONITOK_ROOT (prefix for /etc, /usr and /proc paths; for tests).
set -euo pipefail

R=${MONITOK_ROOT:-}
PREFIX=${MONITOK_PREFIX:-/opt/monitok}
ENVF=$PREFIX/capture.env
U=$R/etc/systemd/system
PROFILE=$R/etc/profile.d/monitok.sh
ENVD=$R/etc/environment.d/90-monitok.conf
ENVIRON=$R/etc/environment                     # holds our block between "# monitok begin" / "# monitok end"
OFF_RE='(?!)'                                  # empty negative lookahead: matches no host
H=$(getent passwd "${SUDO_USER:-${USER:-}}" 2>/dev/null | cut -d: -f6 || true); H=${H:-$HOME}
# Proxy port: the variable, else the user's settings file (written by install.sh), else the profile.d line, else 9090.
CONFIG_FILE=${MONITOK_CONFIG:-$H/.config/monitok/monitok.env}
PORT=${MONITOK_PROXY_PORT:-$(sed -n 's/^[[:space:]]*MONITOK_PROXY_PORT[[:space:]]*=[[:space:]]*//p' "$CONFIG_FILE" 2>/dev/null | sed 's/[[:space:]]*$//' | tail -1 || true)}
PORT=${PORT:-$(grep -o '127\.0\.0\.1:[0-9]*' "$PROFILE" 2>/dev/null | head -1 | cut -d: -f2 || true)}
PORT=${PORT:-9090}

mode() { if [ -f "$U/monitok-proxy.service" ]; then echo proxy
         elif [ -f "$U/monitok-capture.service" ]; then echo transparent; else echo none; fi; }
probe() { curl -sf --max-time 3 -x "http://127.0.0.1:$PORT" -o /dev/null http://mitm.it/; }
own_block() { sed -n '/^# monitok begin$/,/^# monitok end$/p' "$ENVIRON" 2>/dev/null || true; }
dropins() { local f; for f in "$U"/*.service.d/monitok-proxy.conf; do [ ! -f "$f" ] || echo "$f"; done; }
# Same string as install.sh (ALLOW): ^(h1|h2|...)(:[0-9]+)?$ . No host = empty output (callers refuse it).
on_regex() {
    local h; h=$(grep -vE '^[[:space:]]*(#|$)' "$PREFIX/hosts.txt" | awk '{print $1}' | sed 's/\./[.]/g' | paste -sd '|')
    [ -z "$h" ] || printf '^(%s)(:[0-9]+)?$' "$h"
}
running_allow() {  # allow_hosts of the running proxy, empty if unknown
    local pid; pid=$(systemctl show -p MainPID --value monitok-proxy.service 2>/dev/null || true)
    [ -n "$pid" ] && [ "$pid" != 0 ] && [ -r "$R/proc/$pid/cmdline" ] || return 0
    tr '\0' '\n' < "$R/proc/$pid/cmdline" | sed -n 's/^allow_hosts=//p'
}
item() { local p; for p; do if [ -e "$p" ]; then echo "  present  $p"; else echo "  absent   $p"; fi; done; }

status() {
    local m pts="" state why allow conf n=0 db u up=""
    m=$(mode); probe && up=1
    if grep -qs "HTTPS_PROXY=.*:$PORT" "$PROFILE" "$ENVD" || grep -q "^HTTPS_PROXY=.*:$PORT" <<<"$(own_block)"; then pts="$pts env-files"; fi
    if [ -n "$(dropins)" ]; then pts="$pts service-drop-ins"; fi
    case ${HTTPS_PROXY:-${https_proxy:-}} in *:"$PORT"*) pts="$pts this-shell" ;; esac
    conf=$(sed -n 's/^MONITOK_ALLOW=//p' "$ENVF" 2>/dev/null || true)
    if [ -n "$pts" ] && [ -z "$up" ]; then state=broken why="nothing answers on :$PORT, still pointing at it:$pts"
    elif [ "$m" = proxy ] && [ -n "$up" ]; then
        allow=$(running_allow); allow=${allow:-$conf}
        if [ "$allow" = "$OFF_RE" ]; then state=off why="proxy up as a plain tunnel, nothing decrypted"
        else state=running why="proxy on 127.0.0.1:$PORT decrypts the hosts.txt providers"; fi
    elif [ "$m" = proxy ]; then state=off why="proxy stopped, nothing points at it"
    elif [ "$m" = transparent ]; then
        if systemctl is-active --quiet monitok-capture.service; then state=running why="transparent mode, nft redirect live"
        else state=off why="transparent mode, monitok-capture.service stopped"; fi
    else state=uninstalled why="no capture unit"; fi
    echo "state: $state ($why)"
    echo "mode: $m, port: $PORT"
    if [ -f "$ENVF" ] && grep -q '^MONITOK_ALLOW=$' "$ENVF"; then
        echo "WARNING: $ENVF has an empty MONITOK_ALLOW: the proxy would decrypt every host"; fi
    if [ "$m" = proxy ] && [ -n "$up" ] && [ -n "$conf" ] && [ -n "$(running_allow)" ] && [ "$conf" != "$(running_allow)" ]; then
        echo "note: $ENVF differs from the running proxy (applied at its next restart)"; fi
    echo "Installed items (uninstall.sh removes them):"
    for u in monitok-proxy.service monitok-guard.service monitok-guard.timer \
             monitok-capture.service monitok-refresh.service monitok-refresh.timer; do item "$U/$u"; done
    if [ -n "$(dropins)" ]; then dropins | sed 's/^/  present  /'; else echo "  absent   $U/*.service.d/monitok-proxy.conf"; fi
    if [ -n "$(own_block)" ]; then echo "  present  monitok block in $ENVIRON"; else echo "  absent   monitok block in $ENVIRON"; fi
    item "$PROFILE" "$ENVD" "$R/usr/local/share/ca-certificates/monitok-ca.crt" \
         "$R/etc/pki/ca-trust/source/anchors/monitok-ca.crt" "$PREFIX"
    if command -v certutil >/dev/null; then
        while IFS= read -r db; do
            if certutil -d "sql:$(dirname "$db")" -L -n monitok >/dev/null 2>&1; then
                echo "  present  NSS $(dirname "$db") (monitok CA)"; n=$((n + 1)); fi
        done < <(find "$H/.pki" "$H/.mozilla" "$H/snap" -name cert9.db 2>/dev/null)
        [ "$n" -gt 0 ] || echo "  absent   monitok CA in NSS DBs under $H"
    else echo "  unknown  NSS DBs (certutil missing)"; fi
    if [ "$(id -u)" = 0 ]; then
        if nft list table inet monitok >/dev/null 2>&1; then echo "  present  nft table inet monitok"
        else echo "  absent   nft table inet monitok"; fi
    else echo "  unknown  nft table inet monitok (needs root: sudo nft list table inet monitok)"; fi
    echo "Kept on purpose by uninstall.sh:"
    item "${MONITOK_CONFDIR:-$H/.local/share/monitok/mitmproxy}"
    [ "$state" != broken ]
}

confirm() {
    [ "${MONITOK_YES:-}" = 1 ] && return 0
    local a=""; read -rp "$1 Continue? [y/N] " a || true
    case $a in y|Y|yes|o|O|oui) ;; *) echo "aborted, nothing changed"; exit 1 ;; esac
}
write_env() {  # atomic: tmp + mv
    local t; t=$(mktemp "$ENVF.XXXXXX")
    printf '# Written by monitok-ctl.sh %s; read by monitok-proxy.service. A re-install keeps "off".\nMONITOK_CAPTURE=%s\nMONITOK_ALLOW=%s\n' "$1" "$1" "$2" > "$t"
    chmod 644 "$t"; mv -f "$t" "$ENVF"
}

switch() {  # $1 = on | off
    [ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
    case $(mode) in
    proxy)
        local re; if [ "$1" = off ]; then re=$OFF_RE; else re=$(on_regex); fi
        [ -n "$re" ] || { echo "no host in $PREFIX/hosts.txt" >&2; exit 1; }
        # A unit written by an older install.sh ignores capture.env: "off" would change nothing.
        grep -qs "^EnvironmentFile=.*$ENVF" "$U/monitok-proxy.service" || {
            echo "monitok-proxy.service does not read $ENVF: re-run sudo capture/install.sh first" >&2; exit 1; }
        if [ "$(running_allow)" = "$re" ]; then write_env "$1" "$re"; echo "capture already $1"; return 0; fi
        confirm "Capture $1 restarts monitok-proxy: in-flight LLM calls drop."
        write_env "$1" "$re"
        systemctl restart monitok-proxy.service
        for _ in 1 2 3 4 5 6 7 8; do
            if probe; then
                [ "$(running_allow)" = "$re" ] || { echo "proxy answers but its allow_hosts is not the new one: check systemctl cat monitok-proxy" >&2; exit 1; }
                echo "==> capture $1; proxy answering on 127.0.0.1:$PORT"; return 0
            fi
            sleep 1
        done
        echo "proxy not answering after restart: journalctl -u monitok-proxy -n 20" >&2; exit 1 ;;
    transparent)
        local active=off; systemctl is-active --quiet monitok-capture.service && active=on
        [ "$active" != "$1" ] || { echo "capture already $1"; return 0; }
        confirm "Capture $1 starts or stops monitok-capture.service: in-flight LLM calls drop."
        if [ "$1" = off ]; then   # one unit per call: a missing unit aborts a multi-unit call
            systemctl disable --now monitok-refresh.timer; systemctl disable --now monitok-capture.service
        else systemctl enable --now monitok-capture.service; systemctl enable --now monitok-refresh.timer; fi
        echo "==> capture $1 (transparent mode)" ;;
    *) echo "capture not installed (sudo capture/install.sh)" >&2; exit 1 ;;
    esac
}

case ${1:-} in
    status) status ;;
    on|off) switch "$1" ;;
    *) echo "usage: $0 {status|on|off}" >&2; exit 2 ;;
esac
