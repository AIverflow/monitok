#!/usr/bin/env bash
# Install the LLM traffic capture on a Linux host. Two modes, one at a time:
#
#   proxy (default)  mitmdump as an explicit proxy on 127.0.0.1, runs as the user;
#                    apps reach it through machine-wide HTTPS_PROXY. Light: no nft,
#                    no root at runtime. Misses apps that ignore HTTPS_PROXY
#                    (aiohttp default, closed apps). Fail-closed → guarded by
#                    monitok-guard.timer (probe every 30 s, restart, notify).
#   transparent      mitmdump as root + nft redirect of provider IPs. Captures
#                    everything on TCP/443 to known providers. Fail-open.
#
#   sudo ./capture/install.sh                               # proxy mode
#   sudo MONITOK_MODE=transparent ./capture/install.sh     # transparent mode
#
# Re-runnable; switching mode removes the other mode's units and env vars.
# Proxy mode never overwrites a proxy of yours: it refuses when HTTPS_PROXY/ALL_PROXY (any
# case, HTTP_PROXY too) is already defined elsewhere, and keeps your NO_PROXY list (loopback added).
# A CA you already declare (SSL_CERT_FILE, REQUESTS_CA_BUNDLE, CURL_CA_BUNDLE, NODE_EXTRA_CA_CERTS)
# is merged: a bundle in PREFIX = your file + the capture CA, the variable points at it (also in the
# service drop-in). Your file is not modified; it is copied at install time, so re-run after changing it.
#
# Overrides (env, all optional):
#   MONITOK_MODE     proxy | transparent                 (default: proxy)
#   MONITOK_USER     user whose traffic/logs/CA it is   (default: $SUDO_USER)
#   MONITOK_LOG_DIR  JSONL output dir                    (default: ~user/.local/share/monitok/logs)
#   MONITOK_PREFIX   where scripts are installed         (default: /opt/monitok)
#   MONITOK_CONFDIR  mitmproxy confdir (CA lives here)   (default: ~user/.local/share/monitok/mitmproxy)
#   MONITOK_PROXY_PORT     proxy port                          (default: 9090)
#   MONITOK_PORT     dashboard port (only written to the settings file, shown at the end) (default: 8487)
#   MONITOK_CONFIG   the user's settings file                    (default: ~user/.config/monitok/monitok.env)
#   MONITOK_MITMPROXY_VERSION  mitmproxy version pinned at install; allow_hosts
#                     targeting is verified on 12.2.3 only. An existing install
#                     with another version is kept, with a warning (default: 12.2.3)
#   MONITOK_OTLP_ENDPOINT  also export each call as an OTel GenAI span (OTLP/JSON,
#                     e.g. http://localhost:4318)          (default: off)
#   MONITOK_YES=1    don't prompt before restarting a running capture
#   MONITOK_FORCE=1  proxy mode: install even though another HTTPS_PROXY / ALL_PROXY is already
#                     defined on the machine (the install refuses by default, nothing changed)
#   MONITOK_ROOT, MONITOK_LOGIN_ENV  tests only: prefix for the /etc files the proxy check
#                     reads, and a file holding `env` output used instead of a login shell run
#   MONITOK_SERVICES system units given a proxy + CA env drop-in in proxy mode
#                     (every such drop-in is removed in transparent mode, and in
#                     proxy mode when its unit is no longer listed) (default: hermes-gateway)
#
# Settings (proxy port, dashboard port, log dir), first one that has a value wins: a variable passed to
# this command, the settings file, the value of the unit already installed, a question (terminal, and
# MONITOK_YES not 1), the default. The file is read as text (never sourced), and written once the proxy
# answers; the lines you added to it are kept. The services never read it: only this script does.
#
# The CA is Monitok's own: its own confdir, `monitok-ca.crt` in the system store, nickname `monitok`
# in NSS. ~/.mitmproxy (a mitmproxy of yours) is never read for trust, changed or removed; a one-time
# migration copies its CA only when that CA is the one an earlier Monitok install put in the system
# store (same SHA-256 fingerprint), so nothing changes for apps that already trust it.
#
# Steps: port check → mitmproxy (pipx) → CA → system trust store + NSS DBs → scripts to PREFIX →
# units (started and verified) → ONLY THEN the env vars for Python/Node (+ HTTPS_PROXY in proxy
# mode) and the service drop-ins, so no app is ever pointed at a proxy that does not answer:
#   proxy:       monitok-proxy.service + monitok-guard.timer
#   transparent: monitok-capture.service + monitok-refresh.timer
# A port held by another process stops the install before any write. If the start or the probe
# fails, the files this run touched (variables, units, drop-ins, PREFIX scripts) are put back as
# they were, the previous units are restarted, and the last 20 journal lines are printed.
# Afterwards: $PREFIX/monitok-ctl.sh status | sudo ... on | sudo ... off.
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
HERE=$(dirname "$(readlink -f "$0")")

USER_NAME=${MONITOK_USER:-${SUDO_USER:-}}
[ -n "$USER_NAME" ] && [ "$USER_NAME" != root ] || { echo "set MONITOK_USER=<user> (or run via sudo)" >&2; exit 1; }
USER_HOME=$(getent passwd "$USER_NAME" | cut -d: -f6)
PREFIX=${MONITOK_PREFIX:-/opt/monitok}
CONFDIR=${MONITOK_CONFDIR:-$USER_HOME/.local/share/monitok/mitmproxy}
LEGACY_CONFDIR=$USER_HOME/.mitmproxy              # earlier default: only read by the one-time CA migration
MITMPROXY_VERSION=${MONITOK_MITMPROXY_VERSION:-12.2.3}
MODE=${MONITOK_MODE:-proxy}
SERVICES=${MONITOK_SERVICES-hermes-gateway}
# Optional OTLP export (GenAI semconv spans) — empty = off.
OTLP_ENV=""
[ -n "${MONITOK_OTLP_ENDPOINT:-}" ] && OTLP_ENV="Environment=MONITOK_OTLP_ENDPOINT=$MONITOK_OTLP_ENDPOINT"
case $MODE in proxy|transparent) ;; *) echo "MONITOK_MODE must be proxy or transparent" >&2; exit 1 ;; esac
if [ "$MODE" = proxy ]; then MAIN=monitok-proxy.service; AUX=monitok-guard.timer
else MAIN=monitok-capture.service; AUX=monitok-refresh.timer; fi
# `sudo VAR=~/x` passes a literal "~" (no shell expansion) → expand it, then insist on absolute
# paths: a relative LOG_DIR made the root unit write to /~/... instead of the user's logs.
CONFDIR=${CONFDIR/#\~/$USER_HOME}
for d in "$PREFIX" "$CONFDIR"; do
    case $d in /*) ;; *) echo "path must be absolute: $d" >&2; exit 1 ;; esac
done
as_user() { sudo -u "$USER_NAME" -H "$@"; }
say() { echo "==> $*"; }

# --- user environment readers -------------------------------------------------
# Read-only. They report what the user already defines, outside our own two env files, so an
# install can keep it. Each takes the variable names as an ERE ("A|B") and prints one line per
# definition: NAME<TAB>VALUE<TAB>SOURCE. Kept apart from the proxy logic: other variables
# (the CA ones) can reuse them. MONITOK_ROOT prefixes the /etc paths and MONITOK_LOGIN_ENV
# replaces the login shell run (a file with `env` output); both are for tests.
R=${MONITOK_ROOT:-}
OWN_PROFILE=monitok.sh
OWN_ENVD=90-monitok.conf
# Our block in /etc/environment (see "etc/environment block" below) is not the user's: the reader
# drops it. Same awk as the writer; an unterminated "# monitok begin" loses only its marker line.
strip_own_block() {
    awk '
        /^# monitok begin$/ { if (inb) printf "%s", buf; inb = 1; buf = ""; next }
        /^# monitok end$/ && inb { inb = 0; buf = ""; next }
        inb { buf = buf $0 "\n"; next }
        { print }
        END { if (inb) printf "%s", buf }'
}
# NAME=value lines of one file (/etc/environment, environment.d, profile.d `export NAME=value`).
env_file_defs() {
    local names=$1 f=$2 var val
    [ -f "$f" ] || return 0
    while IFS=$'\t' read -r var val; do
        case $val in
            \"*) val=${val#\"}; val=${val%%\"*} ;;
            \'*) val=${val#\'}; val=${val%%\'*} ;;
            *) val=${val%%[[:space:]]\#*}; val=${val%"${val##*[![:space:]]}"} ;;
        esac
        [ -z "$val" ] || printf '%s\t%s\t%s\n' "$var" "$val" "$f"
    done < <(strip_own_block < "$f" | sed -nE "s/^[[:space:]]*(export[[:space:]]+)?($names)=(.*)\$/\\2\\t\\3/p")
}
login_env() {
    if [ -n "${MONITOK_LOGIN_ENV:-}" ]; then cat "$MONITOK_LOGIN_ENV" 2>/dev/null || true; return 0; fi
    # env -i: the sudo caller's own variables must not look like the user's login ones.
    local out
    out=$(as_user env -i HOME="$USER_HOME" USER="$USER_NAME" LOGNAME="$USER_NAME" \
        PATH=/usr/local/bin:/usr/bin:/bin bash -lc env 2>/dev/null) || out=""
    # A login shell always prints something: nothing means it could not run, so say the check is partial.
    [ -n "$out" ] || echo "warning: could not read the login shell environment of $USER_NAME; only the /etc files were checked" >&2
    printf '%s\n' "$out"
}
# Definitions outside our files: /etc/environment, profile.d, environment.d, login shell.
user_env_defs() {
    local names=$1 f
    env_file_defs "$names" "$R/etc/environment"
    for f in "$R"/etc/profile.d/*.sh; do
        [ "${f##*/}" = "$OWN_PROFILE" ] || env_file_defs "$names" "$f"
    done
    for f in "$R"/etc/environment.d/*.conf; do
        [ "${f##*/}" = "$OWN_ENVD" ] || env_file_defs "$names" "$f"
    done
    login_env | sed -nE "s/^($names)=(.+)\$/\\1\\t\\2\\tlogin shell environment (bash -lc env)/p"
}
# What our own two files define (a reinstall must not see its own values as foreign).
own_env_defs() {
    env_file_defs "$1" "$R/etc/profile.d/$OWN_PROFILE"
    env_file_defs "$1" "$R/etc/environment.d/$OWN_ENVD"
}

# --- existing proxy (proxy mode) ----------------------------------------------
# The capture proxy has no upstream: pointing every app at it on a network that imposes
# its own proxy breaks their HTTPS. A foreign proxy variable therefore stops the install.
PROXY_VARS='HTTPS_PROXY|https_proxy|HTTP_PROXY|http_proxy|ALL_PROXY|all_proxy'
NO_PROXY_VARS='NO_PROXY|no_proxy'
USER_DEFS=""
NO_PROXY_LIST="localhost,127.0.0.1,::1"
# A proxy value as printed back to the user: scheme://host:port only, the userinfo part
# (user:password@) dropped. A proxy URL can carry credentials, so the raw value never reaches
# stderr. Values without '@' (and our own http://127.0.0.1:<port>) come back unchanged.
redact_proxy() {
    printf '%s\n' "$1" | sed -E 's#^([A-Za-z][A-Za-z0-9+.-]*://)?[^/]*@#\1#'
}
check_foreign_proxy() {
    local var val src own found=""
    own=$(own_env_defs "$PROXY_VARS" | cut -f2)
    while IFS=$'\t' read -r var val src; do
        [ -n "$var" ] || continue
        case $val in                                 # our own proxy (reinstall)
            http://127.0.0.1:"$PORT"|http://127.0.0.1:"$PORT"/|127.0.0.1:"$PORT"|127.0.0.1:"$PORT"/) continue ;;
        esac
        ! grep -qxF -- "$val" <<<"$own" || continue  # same value our files already carry
        found="$found  $var=$(redact_proxy "$val")   ($src)"$'\n'
    done < <(grep -E "^($PROXY_VARS)"$'\t' <<<"$USER_DEFS" || true)
    [ -n "$found" ] || return 0
    if [ "${MONITOK_FORCE:-}" = 1 ]; then
        printf 'warning: MONITOK_FORCE=1, installing although a proxy is already defined:\n%s' "$found" >&2
        echo "  it is overridden by http://127.0.0.1:$PORT wherever the capture variables are read." >&2
        return 0
    fi
    {
        echo "error: a proxy is already defined on this machine:"
        printf '%s' "$found"
        echo "The capture proxy has no upstream proxy: with its address in HTTPS_PROXY, every app's HTTPS"
        echo "would go to 127.0.0.1:$PORT and fail where your proxy is mandatory. Nothing was changed."
        echo "Install anyway with MONITOK_FORCE=1, or use MONITOK_MODE=transparent (no proxy variable)."
    } >&2
    return 1
}
# User's NO_PROXY entries first (kept in order, no duplicates), then the loopback ones.
merge_no_proxy() {
    local var val item list=""
    local -a items
    while IFS=$'\t' read -r var val _; do
        [ -n "$var" ] || continue
        IFS=, read -ra items <<<"$val"
        for item in "${items[@]}"; do
            item=${item#"${item%%[![:space:]]*}"}; item=${item%"${item##*[![:space:]]}"}
            [ -n "$item" ] || continue
            # The list goes unquoted into /etc/profile.d/monitok.sh (sourced by every login shell):
            # an entry with a space, ; $ ` < > ( ) quote or backslash would break or run in it.
            case $item in
                *[!]A-Za-z0-9._:/*+@%[-]*) echo "warning: NO_PROXY entry '$item' has characters not safe in a shell file: left out of the merged list" >&2; continue ;;
            esac
            case ",$list," in *",$item,"*) ;; *) list=${list:+$list,}$item ;; esac
        done
    done < <(grep -E "^($NO_PROXY_VARS)"$'\t' <<<"$USER_DEFS" || true)
    for item in localhost 127.0.0.1 ::1; do
        case ",$list," in *",$item,"*) ;; *) list=${list:+$list,}$item ;; esac
    done
    NO_PROXY_LIST=$list
}
# --- end existing proxy -------------------------------------------------------

# --- existing CA variables ----------------------------------------------------
# SSL_CERT_FILE and the others name ONE file, so writing ours would replace a CA the user already
# declared (corporate or personal). When one of them has a foreign value, we build a bundle in
# $PREFIX = the user's file + our CA and point the variable at it. The user's file is never
# modified and nothing is refused. The bundle is a copy taken now: if the user changes their CA
# file, install.sh must be re-run. Our CA also goes to the system store (step 3), untouched here.
CA_VARS='SSL_CERT_FILE|REQUESTS_CA_BUNDLE|CURL_CA_BUNDLE|NODE_EXTRA_CA_CERTS'
CA_MERGED_PREFIX=ca-merged-
declare -A CA_MERGED=()                          # variable -> merged bundle written by merge_user_ca
merge_user_ca() {
    local var val src own tmp out
    local -A pick_val=() pick_src=()
    own=$(own_env_defs "$CA_VARS" | cut -f2)
    rm -f "$PREFIX/$CA_MERGED_PREFIX"*.pem       # bundles of an earlier run: rebuilt below if still needed
    while IFS=$'\t' read -r var val src; do
        [ -n "$var" ] || continue
        # Ours already: a merged bundle, the system bundle (holds our CA), our CA, or a value our files carry.
        case $val in "$PREFIX"/*|"$BUNDLE"|"$CA_PEM") continue ;; esac
        ! grep -qxF -- "$val" <<<"$own" || continue
        pick_val[$var]=$val; pick_src[$var]=$src  # last wins: the login shell is read last
    done < <(user_env_defs "$CA_VARS")
    for var in SSL_CERT_FILE REQUESTS_CA_BUNDLE CURL_CA_BUNDLE NODE_EXTRA_CA_CERTS; do
        val=${pick_val[$var]:-}
        [ -n "$val" ] || continue
        src=${pick_src[$var]}
        case $val in /*) ;; *) val="" ;; esac
        if [ -z "$val" ] || [ ! -f "$val" ] || ! grep -qs -- '-----BEGIN CERTIFICATE-----' "$val"; then
            echo "warning: $var=${pick_val[$var]} ($src) is not a readable PEM file: not merged, the capture value replaces it" >&2
            continue
        fi
        out=$PREFIX/$CA_MERGED_PREFIX$var.pem
        tmp=$out.tmp
        { sed -e '$a\' "$val"; cat "$CA_PEM"; } > "$tmp"
        chmod 644 "$tmp"
        mv -f "$tmp" "$out"
        CA_MERGED[$var]=$out
        say "CA: $var=$val ($src) merged with the capture CA in $out"
    done
}
# The CA lines of ENV_LINES: the merged bundle where there is one, else the system bundle
# (SSL_CERT_FILE, REQUESTS_CA_BUNDLE, CURL_CA_BUNDLE; none without a system bundle) and our CA alone.
ca_env_lines() {
    local var val lines=""
    for var in SSL_CERT_FILE REQUESTS_CA_BUNDLE CURL_CA_BUNDLE NODE_EXTRA_CA_CERTS; do
        if [ -n "${CA_MERGED[$var]:-}" ]; then val=${CA_MERGED[$var]}
        elif [ "$var" = NODE_EXTRA_CA_CERTS ]; then val=$PREFIX/mitmproxy-ca-cert.pem
        elif [ -n "$BUNDLE" ]; then val=$BUNDLE
        else continue
        fi
        lines=${lines:+$lines$'\n'}$var=$val
    done
    printf '%s' "$lines"
}
# --- end existing CA ----------------------------------------------------------

# --- etc/environment block ----------------------------------------------------
# /etc/environment is read by pam_env at every login (SSH, console, desktop), whatever the shell:
# zsh and fish never read /etc/profile.d. Our variables go in one block there, between two marker
# lines; every other line is the user's and is kept byte for byte. Format is plain KEY=value
# (no export, no quotes; pam_env does not expand $), so a value with a character outside the safe
# set is left out with a warning. The file is replaced atomically (tmp + rename) with its mode and
# owner. Input: the block's KEY=value lines on stdin; empty input removes the block.
write_etc_environment() {
    local f=$R/etc/environment tmp line val body=""
    while IFS= read -r line || [ -n "$line" ]; do
        [ -n "$line" ] || continue
        val=${line#*=}
        if [[ $val == *[!]A-Za-z0-9._:/*+@%,[-]* ]]; then
            echo "warning: ${line%%=*} has characters not safe in /etc/environment: left out of it" >&2; continue
        fi
        body=$body$line$'\n'
    done
    mkdir -p "$(dirname "$f")"
    [ ! -L "$f" ] || f=$(readlink -f "$f")
    tmp=$(mktemp "$f.monitok.XXXXXX")
    {
        if [ -f "$f" ]; then strip_own_block < "$f" | sed -e '$a\'; fi
        [ -z "$body" ] || printf '# monitok begin\n# Written by monitok install.sh; replaced at each install, removed by uninstall.sh.\n%s# monitok end\n' "$body"
    } > "$tmp"
    if [ -f "$f" ]; then
        chmod --reference="$f" "$tmp"
        chown --reference="$f" "$tmp" 2>/dev/null || true
    else
        chmod 644 "$tmp"
    fi
    mv -f "$tmp" "$f"
}
# --- end etc/environment block ------------------------------------------------

# --- port check ---------------------------------------------------------------
# The proxy cannot start when something else listens on $PORT. Held by our own unit (a re-run) is
# fine: that unit is replaced. MONITOK_ROOT prefixes /proc for the unit lookup (tests only).
port_listeners() { ss -Hltnp "sport = :$PORT" 2>/dev/null || true; }
pid_is_ours() { grep -qE '/monitok-(proxy|capture)\.service$' "$R/proc/$1/cgroup" 2>/dev/null; }
check_port_free() {
    local out pid pids foreign=0
    out=$(port_listeners)
    [ -n "$out" ] || return 0
    pids=$(grep -o 'pid=[0-9]*' <<<"$out" | cut -d= -f2 | sort -u || true)
    for pid in $pids; do pid_is_ours "$pid" || foreign=1; done
    if [ -n "$pids" ] && [ "$foreign" = 0 ]; then return 0; fi
    {
        echo "error: port $PORT is already in use by something that is not the monitok capture:"
        printf '  %s\n' "$out"
        echo "Nothing was changed. Stop that process, or choose another port: MONITOK_PROXY_PORT=<port>."
    } >&2
    return 1
}
# --- end port check -----------------------------------------------------------

# --- settings: variable > settings file > installed unit > question > default ---
# CONFIG_FILE is the user's, found through USER_HOME ($HOME is root's under sudo, and the user's
# XDG_CONFIG_HOME is not visible here: use MONITOK_CONFIG for another place). Read as text only.
CONFIG_FILE=${MONITOK_CONFIG:-$USER_HOME/.config/monitok/monitok.env}
CONFIG_FILE=${CONFIG_FILE/#\~/$USER_HOME}
case $CONFIG_FILE in /*) ;; *) echo "path must be absolute: $CONFIG_FILE" >&2; exit 1 ;; esac
conf_get() {                                     # last KEY=value line: end-of-line comment and blanks stripped; nothing if absent
    [ -r "$CONFIG_FILE" ] || return 0
    sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" "$CONFIG_FILE" \
        | sed 's/[[:blank:]]#.*//; s/^[[:space:]]*//; s/[[:space:]]*$//' | tail -1
}
src_note() {                                     # src_note SRC KEY: "(from KEY in FILE)" when the settings file set the value
    if [ "$1" = file ]; then printf ' (from %s in %s)' "$2" "$CONFIG_FILE"; fi
}
unit_get() {                                     # value Environment=KEY=... of the units already installed
    local f v
    for f in monitok-proxy.service monitok-capture.service monitok-guard.service monitok-refresh.service; do
        [ -f "$U/$f" ] || continue
        v=$(sed -n "s/^Environment=$1=//p" "$U/$f" | head -1)
        [ -z "$v" ] || { printf '%s' "$v"; return 0; }
    done
}
resolve() {                                      # resolve VAR KEY DEFAULT: sets VAR and VAR_SRC (env|file|unit|default)
    local var=$1 key=$2 def=$3 v
    if [ -n "${!key:-}" ]; then v=${!key}; printf -v "$var" %s "$v"; printf -v "${var}_SRC" env; return 0; fi
    v=$(conf_get "$key"); if [ -n "$v" ]; then printf -v "$var" %s "$v"; printf -v "${var}_SRC" file; return 0; fi
    v=$(unit_get "$key"); if [ -n "$v" ]; then printf -v "$var" %s "$v"; printf -v "${var}_SRC" unit; return 0; fi
    printf -v "$var" %s "$def"; printf -v "${var}_SRC" default
}
INTERACTIVE=0
if [ -t 0 ] && [ "${MONITOK_YES:-}" != 1 ]; then INTERACTIVE=1; fi
ask() {                                          # ask VAR LABEL: one line, the default in brackets, Enter accepts
    local var=$1 a
    read -rp "$2 [${!var}]: " a || { echo >&2; echo "no answer: nothing was changed" >&2; exit 1; }
    if [ -n "$a" ]; then printf -v "$var" %s "$a"; fi
    printf -v "${var}_SRC" asked
}
valid_port() { case $1 in ''|*[!0-9]*) return 1 ;; esac; [ "$1" -ge 1 ] && [ "$1" -le 65535 ]; }
settle_settings() {
    local first=1
    resolve PORT MONITOK_PROXY_PORT 9090
    resolve DASH_PORT MONITOK_PORT 8487
    resolve LOG_DIR MONITOK_LOG_DIR "$USER_HOME/.local/share/monitok/logs"
    # proxy port: asked when nothing set it; a taken or invalid port is asked again in a terminal
    while :; do
        if [ "$INTERACTIVE" = 1 ] && { [ "$PORT_SRC" = asked ] || { [ "$first" = 1 ] && [ "$PORT_SRC" = default ]; }; }; then ask PORT "Proxy port"; fi
        first=0
        if ! valid_port "$PORT"; then
            echo "error: the proxy port must be a number from 1 to 65535 (got: $PORT)$(src_note "$PORT_SRC" MONITOK_PROXY_PORT)" >&2
            [ "$INTERACTIVE" = 1 ] || exit 1
            PORT_SRC=asked; continue
        fi
        if [ "$INTERACTIVE" = 1 ] && ! check_port_free; then PORT_SRC=asked; continue; fi
        break
    done
    # dashboard port: a number, and not the proxy's. It may be busy: the dashboard probably runs on it.
    first=1
    while :; do
        if [ "$INTERACTIVE" = 1 ] && { [ "$DASH_PORT_SRC" = asked ] || { [ "$first" = 1 ] && [ "$DASH_PORT_SRC" = default ]; }; }; then ask DASH_PORT "Dashboard port"; fi
        first=0
        if valid_port "$DASH_PORT" && [ "$DASH_PORT" != "$PORT" ]; then break; fi
        echo "error: the dashboard port must be a number from 1 to 65535 and not the proxy port $PORT (got: $DASH_PORT)$(src_note "$DASH_PORT_SRC" MONITOK_PORT)" >&2
        [ "$INTERACTIVE" = 1 ] || exit 1
        DASH_PORT_SRC=asked
    done
    # log dir: absolute (a "~" is the user's home)
    first=1
    while :; do
        if [ "$INTERACTIVE" = 1 ] && { [ "$LOG_DIR_SRC" = asked ] || { [ "$first" = 1 ] && [ "$LOG_DIR_SRC" = default ]; }; }; then ask LOG_DIR "Log folder"; fi
        first=0
        LOG_DIR=${LOG_DIR/#\~/$USER_HOME}
        case $LOG_DIR in /*) break ;; esac
        echo "error: the log folder must be an absolute path (got: $LOG_DIR)" >&2
        [ "$INTERACTIVE" = 1 ] || exit 1
        LOG_DIR_SRC=asked
    done
}
# Zone and date format of the machine, for the target user (not root): same rules as monitok/config.py.
# Zone: the user's TZ, /etc/localtime, /etc/timezone, else UTC. Format: LC_ALL, LC_TIME, LANG (the user's login
# environment, then /etc/default/locale and /etc/locale.conf); month-first locales (en_US en_PH es_US fil_PH tl_PH)
# -> us, C/POSIX/unset -> iso, else eu. Sets DET_TZ and DET_DATEFMT.
detect_zone_and_format() {
    local env_out z f v name base zre='^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$'
    env_out=$(login_env)
    DET_TZ=UTC
    z=$(printf '%s\n' "$env_out" | sed -nE 's/^TZ=:?(.+)$/\1/p' | head -n1 || true)
    [[ $z =~ $zre ]] || z=$(readlink -f "$R/etc/localtime" 2>/dev/null | sed -nE 's#^.*/zoneinfo/(.+)$#\1#p' || true)
    [[ $z =~ $zre ]] || z=$(tr -d '[:space:]' < "$R/etc/timezone" 2>/dev/null || true)
    if [[ $z =~ $zre ]]; then DET_TZ=$z; fi
    name=""
    for v in LC_ALL LC_TIME LANG; do
        f=$(printf '%s\n' "$env_out" | sed -nE "s/^$v=(.+)\$/\1/p" | head -n1 || true)
        [ -n "$f" ] || f=$(sed -nE "s/^[[:space:]]*(export[[:space:]]+)?$v=[\"']?([^\"'[:space:]]*).*\$/\2/p" "$R/etc/default/locale" "$R/etc/locale.conf" 2>/dev/null | head -n1 || true)
        if [ -n "$f" ]; then name=$f; break; fi
    done
    base=${name%%.*}; base=${base%%@*}
    case $base in
        ""|C|POSIX) DET_DATEFMT=iso ;;
        en_US|en_PH|es_US|fil_PH|tl_PH) DET_DATEFMT=us ;;
        *) DET_DATEFMT=eu ;;
    esac
}
# Write the three managed values into the user's file; every other line is kept, the file stays the
# user's (written by the user, so no root write follows a link they control). Called once the proxy answers.
write_config_file() {
    local target=$CONFIG_FILE new
    detect_zone_and_format
    [ ! -L "$target" ] || target=$(readlink -f "$target")
    new=$(mktemp)
    {
        if [ -f "$target" ]; then
            PP=$PORT DP=$DASH_PORT LD=$LOG_DIR awk '
                BEGIN { split("MONITOK_PROXY_PORT MONITOK_PORT MONITOK_LOG_DIR", order, " ")
                        v["MONITOK_PROXY_PORT"] = ENVIRON["PP"]; v["MONITOK_PORT"] = ENVIRON["DP"]; v["MONITOK_LOG_DIR"] = ENVIRON["LD"] }
                { k = $0
                  if (match(k, /^[ \t]*MONITOK_[A-Z_]+[ \t]*=/)) {
                      sub(/^[ \t]*/, "", k); sub(/[ \t]*=.*/, "", k)
                      if (k in v) { if (!(k in seen)) print k "=" v[k]; seen[k] = 1; next }
                  }
                  print }
                END { for (i = 1; i <= 3; i++) if (!(order[i] in seen)) print order[i] "=" v[order[i]] }' "$target"
        else
            echo "# Monitok settings: one NAME=value per line, # starts a comment, no quotes."
            echo "# An environment variable of the same name wins over this file. capture/install.sh rewrites the first three values;"
            echo "# every other line is kept."
            printf 'MONITOK_PROXY_PORT=%s\nMONITOK_PORT=%s\nMONITOK_LOG_DIR=%s\n' "$PORT" "$DASH_PORT" "$LOG_DIR"
        fi
        if ! grep -qE '^[[:space:]]*#?[[:space:]]*MONITOK_TIMEZONE=' "$target" 2>/dev/null; then
            echo "# Zone for days and clocks, detected at install. Change it to any IANA name (America/New_York) and restart the dashboard."
            echo "MONITOK_TIMEZONE=$DET_TZ"
        fi
        if ! grep -qE '^[[:space:]]*#?[[:space:]]*MONITOK_DATE_FORMAT=' "$target" 2>/dev/null; then
            echo "# Date format, from this machine's locale at install: eu (17/11/2026), us (11/17/2026) or iso (2026-11-17)."
            echo "MONITOK_DATE_FORMAT=$DET_DATEFMT"
        fi
    } > "$new"
    as_user mkdir -p "$(dirname "$target")"
    as_user tee "$target.new" < "$new" >/dev/null
    as_user chmod 644 "$target.new"
    as_user mv -f "$target.new" "$target"
    rm -f "$new"
}
# --- end settings -------------------------------------------------------------

# --- rollback of a failed install ---------------------------------------------
# From begin_rollback_scope on, every file this run can change is copied to a temp dir and a trap
# puts it back if the script exits non-zero before the end (units not starting, probe failing, any
# error). Files that did not exist are removed. Services are touched only once the run began
# replacing them (SVC_TOUCHED), and those that ran before are started again. The system trust
# store, NSS DBs, the CA files in the Monitok confdir and the pipx install are not rolled back:
# harmless without a proxy variable.
# Not for runtime failures later on: proxy mode is fail-closed by design (guard restarts it).
U=$R/etc/systemd/system
UNITS="monitok-refresh.timer monitok-guard.timer monitok-capture.service monitok-proxy.service"
UNIT_FILES="monitok-capture.service monitok-refresh.service monitok-refresh.timer monitok-proxy.service monitok-guard.service monitok-guard.timer"
PREFIX_FILES="monitok-nft.sh monitok-guard.sh monitok-ctl.sh monitok_capture.py hosts.txt capture.env mitmproxy-ca-cert.pem"
BK=""; ROLLBACK_ON=0; COMMITTED=0; SVC_TOUCHED=0; FAIL_REASON=""
declare -A WAS_ACTIVE=() WAS_ENABLED=()
bk_save() {                                      # copy $1 aside, or note that it does not exist
    local f=$1
    [ ! -L "$f" ] || f=$(readlink -f "$f")       # /etc/environment may be a link: the target is written
    if [ -e "$f" ]; then
        mkdir -p "$BK/files$(dirname "$f")"
        cp -a "$f" "$BK/files$f"
    else
        printf '%s\n' "$f" >> "$BK/absent"
    fi
}
begin_rollback_scope() {
    local u f s
    BK=$(mktemp -d); : > "$BK/absent"
    bk_save "$R/etc/profile.d/$OWN_PROFILE"
    bk_save "$R/etc/environment.d/$OWN_ENVD"
    bk_save "$R/etc/environment"
    bk_save "$(readlink -f "$CONFIG_FILE" 2>/dev/null || echo "$CONFIG_FILE")"
    for f in $UNIT_FILES; do bk_save "$U/$f"; done
    for f in "$U"/*.service.d/monitok-proxy.conf; do [ -f "$f" ] && bk_save "$f"; done
    for s in $SERVICES; do bk_save "$U/$s.service.d/monitok-proxy.conf"; done
    for f in $PREFIX_FILES; do bk_save "$PREFIX/$f"; done
    for f in "$PREFIX"/ca-merged-*.pem; do [ -e "$f" ] && bk_save "$f"; done
    for u in $UNITS; do
        WAS_ACTIVE[$u]=0; WAS_ENABLED[$u]=0
        if systemctl is-active --quiet "$u" 2>/dev/null; then WAS_ACTIVE[$u]=1; fi
        if systemctl is-enabled --quiet "$u" 2>/dev/null; then WAS_ENABLED[$u]=1; fi
    done
    ROLLBACK_ON=1
    trap on_exit EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP                           # ssh dropped: still rolled back
}
rollback() {
    local f u journal=""
    [ "$SVC_TOUCHED" = 0 ] || journal=$(journalctl -u "$MAIN" -n 20 --no-pager 2>&1 || true)   # before the old unit logs over it
    {
        echo
        echo "error: install failed${FAIL_REASON:+: $FAIL_REASON}. Putting back the state from before this run:"
        if [ "$SVC_TOUCHED" = 1 ]; then
            for u in $UNITS; do
                systemctl disable --now "$u" >/dev/null 2>&1 || systemctl stop "$u" >/dev/null 2>&1 || true
            done
            if command -v nft >/dev/null; then nft delete table inet monitok 2>/dev/null || true; fi   # no redirect toward a dead proxy
        fi
        rm -f "$PREFIX"/ca-merged-*.pem
        while IFS= read -r f; do
            [ -n "$f" ] || continue
            if [ -e "$f" ] || [ -L "$f" ]; then
                rm -f "$f" && echo "  removed   $f (did not exist before)"
                case $f in */monitok-proxy.conf) rmdir "$(dirname "$f")" 2>/dev/null || true ;; esac
            fi
        done < "$BK/absent"
        while IFS= read -r f; do
            mkdir -p "$(dirname "$f")"
            if cp -a "$BK/files$f" "$f.monitok-rb" && mv -f "$f.monitok-rb" "$f"; then
                echo "  restored  $f"
            else
                echo "  WARNING: could not restore $f (copy kept in $BK/files$f)" >&2; KEEP_BK=1
            fi
        done < <(find "$BK/files" -mindepth 1 \( -type f -o -type l \) -printf '/%P\n' 2>/dev/null | sort)
        if [ "$SVC_TOUCHED" = 1 ]; then
            systemctl daemon-reload || true
            for u in $UNITS; do
                if [ "${WAS_ENABLED[$u]}" = 1 ] && [ "${WAS_ACTIVE[$u]}" = 1 ]; then systemctl enable --now "$u" >/dev/null 2>&1 || true
                elif [ "${WAS_ENABLED[$u]}" = 1 ]; then systemctl enable "$u" >/dev/null 2>&1 || true
                elif [ "${WAS_ACTIVE[$u]}" = 1 ]; then systemctl start "$u" >/dev/null 2>&1 || true
                else continue
                fi
                if [ "${WAS_ACTIVE[$u]}" = 0 ]; then echo "  service   $u enabled again (was not running)"
                elif systemctl is-active --quiet "$u"; then echo "  service   $u running again"
                else echo "  WARNING: $u was running before and could not be started again" >&2
                fi
            done
        fi
        echo "Not rolled back (harmless without a proxy variable): system trust store, NSS databases, CA files in $CONFDIR, mitmproxy install."
        if [ -n "$journal" ]; then
            echo "Last 20 lines of the journal of $MAIN:"
            printf '%s\n' "$journal"
        fi
    } >&2
}
KEEP_BK=0
on_exit() {
    local rc=$?
    trap - EXIT
    trap '' INT TERM HUP                          # a second Ctrl-C must not stop the rollback halfway
    set +e
    if [ "$rc" -ne 0 ] && [ "$COMMITTED" = 0 ] && [ "$ROLLBACK_ON" = 1 ]; then rollback; fi
    if [ -n "$BK" ] && [ "$KEEP_BK" = 0 ]; then rm -rf "$BK"; fi
    exit "$rc"
}
# --- end rollback -------------------------------------------------------------

# --- 0. dependencies + existing proxy + confirm restart ----------------------------------------
DEPS="getent ss systemctl curl"
[ "$MODE" = transparent ] && DEPS="$DEPS nft"
for c in $DEPS; do
    command -v "$c" >/dev/null || { echo "missing: $c (install nftables / iproute2 / curl)" >&2; exit 1; }
done
settle_settings                                   # ports and log folder (questions in a terminal)
# Proxy mode only (transparent writes no proxy variable). Refuses before anything is changed.
if [ "$MODE" = proxy ]; then
    USER_DEFS=$(user_env_defs "$PROXY_VARS|$NO_PROXY_VARS")
    check_foreign_proxy || exit 1
    merge_no_proxy
fi
check_port_free || exit 1                         # nothing written yet
# Ask BEFORE changing anything (an abort after step 3 left a half-installed state).
if systemctl is-active --quiet monitok-capture monitok-proxy && [ "${MONITOK_YES:-}" != 1 ]; then
    read -rp "A capture is running; reinstalling drops in-flight LLM calls. Continue? [y/o/N] " a
    case $a in y|Y|yes|o|O|oui) ;; *) echo "aborted, nothing changed"; exit 1 ;; esac
fi

# --- 1. mitmproxy -------------------------------------------------------------
# pipx knows where its venvs are (PIPX_HOME, XDG, --global differ); ask it, as the user, never guess.
command -v pipx >/dev/null || { echo "missing: pipx (apt install pipx / dnf install pipx)" >&2; exit 1; }
PIPX_VENVS=$(as_user pipx environment --value PIPX_LOCAL_VENVS 2>/dev/null || true)
case $PIPX_VENVS in /*) ;; *) echo "could not read the pipx venvs folder from: pipx environment --value PIPX_LOCAL_VENVS (run as $USER_NAME)" >&2; exit 1 ;; esac
MITMDUMP=$PIPX_VENVS/mitmproxy/bin/mitmdump
if [ ! -x "$MITMDUMP" ]; then
    say "installing mitmproxy via pipx for $USER_NAME"
    as_user pipx install "mitmproxy==$MITMPROXY_VERSION"
else
    # Existing install is kept as is; only warn when it differs from the tested version.
    # Run as the user: the pipx environment is theirs, root must not execute code from it.
    FOUND=$(as_user "$MITMDUMP" --version 2>/dev/null | sed -n 's/^Mitmproxy: *\([0-9.]*\).*/\1/p' | head -1 || true)
    [ "${FOUND:-}" = "$MITMPROXY_VERSION" ] || echo "warning: mitmproxy ${FOUND:-unknown} installed, tested version is $MITMPROXY_VERSION (not reinstalled)" >&2
fi
say "mitmproxy: $(as_user "$MITMDUMP" --version 2>/dev/null | head -1)"

# --- 2. CA (Monitok's own confdir; generated by mitmproxy on first start) -----
# cert_fp FILE: SHA-256 fingerprint of the first certificate of FILE (a mitmproxy-ca.pem holds the
# key too: openssl skips the key block). Empty output = no certificate or no openssl.
cert_fp() { openssl x509 -in "$1" -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2 || true; }
CA_PEM=$CONFDIR/mitmproxy-ca-cert.pem
# One-time migration: an earlier install used ~/.mitmproxy and put its certificate in the system
# store as mitmproxy.crt. When that CA is still the one in ~/.mitmproxy, copy it, so the trust
# already given to it stays valid. A CA that is not that one (a mitmproxy of yours) is never copied.
# ~/.mitmproxy is only read.
migrate_legacy_ca() {
    local old=$LEGACY_CONFDIR/mitmproxy-ca.pem sys fp="" sfp f
    [ ! -f "$CONFDIR/mitmproxy-ca.pem" ] && [ "$LEGACY_CONFDIR" != "$CONFDIR" ] && [ -f "$old" ] || return 0
    command -v openssl >/dev/null || { echo "warning: openssl missing: the CA of $LEGACY_CONFDIR is not migrated, a new one is generated" >&2; return 0; }
    fp=$(cert_fp "$old")
    [ -n "$fp" ] || return 0
    for sys in "$R/usr/local/share/ca-certificates/mitmproxy.crt" "$R/etc/pki/ca-trust/source/anchors/mitmproxy.crt"; do
        [ -f "$sys" ] || continue
        sfp=$(cert_fp "$sys")
        [ "$sfp" = "$fp" ] || continue
        as_user test -r "$old" || return 0
        [ -d "$CONFDIR" ] || as_user mkdir -p -m 700 "$CONFDIR"
        for f in "$LEGACY_CONFDIR"/mitmproxy-ca*; do
            [ -f "$f" ] && as_user cp -p "$f" "$CONFDIR/"
        done
        if [ "$(cert_fp "$CONFDIR/mitmproxy-ca.pem")" = "$fp" ]; then
            say "CA: copied from $LEGACY_CONFDIR (same certificate $fp); $LEGACY_CONFDIR left as it is"
        else
            echo "warning: the CA copy from $LEGACY_CONFDIR does not match its fingerprint: removed, a new CA is generated" >&2
            rm -f "$CONFDIR"/mitmproxy-ca*
        fi
        return 0
    done
}
migrate_legacy_ca
if [ ! -f "$CA_PEM" ]; then
    say "generating the capture CA in $CONFDIR"
    as_user timeout 6 "$MITMDUMP" -n --set confdir="$CONFDIR" >/dev/null 2>&1 || true
    [ -f "$CA_PEM" ] || { echo "CA generation failed" >&2; exit 1; }
fi

# --- 3. trust: system store, NSS DBs, env vars --------------------------------
# Our names: monitok-ca.crt (system store) and `monitok` (NSS). A `mitmproxy` entry left by an
# earlier install is removed ONLY when its fingerprint is our certificate's; any other one is a
# mitmproxy of yours and stays.
OUR_FP=$(cert_fp "$CA_PEM")
drop_legacy_system_entry() {                      # $1 = path of an old mitmproxy.crt
    [ -f "$1" ] || return 0
    if [ -n "$OUR_FP" ] && [ "$(cert_fp "$1")" = "$OUR_FP" ]; then
        rm -f "$1"; say "removed the old system trust entry $1 (it was our certificate)"
    else
        echo "kept $1: not identified as the Monitok certificate (a mitmproxy of yours, or no openssl)" >&2
    fi
}
if command -v update-ca-certificates >/dev/null; then        # Debian/Ubuntu
    install -m 644 "$CA_PEM" "$R/usr/local/share/ca-certificates/monitok-ca.crt"
    drop_legacy_system_entry "$R/usr/local/share/ca-certificates/mitmproxy.crt"
    update-ca-certificates >/dev/null
elif command -v update-ca-trust >/dev/null; then              # Fedora/RHEL/Arch
    install -m 644 "$CA_PEM" "$R/etc/pki/ca-trust/source/anchors/monitok-ca.crt"
    drop_legacy_system_entry "$R/etc/pki/ca-trust/source/anchors/mitmproxy.crt"
    update-ca-trust extract
else
    echo "no update-ca-certificates/update-ca-trust: add $CA_PEM to the system store by hand" >&2
fi
BUNDLE=""
for b in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt; do
    [ -f "$b" ] && { BUNDLE=$b; break; }
done
say "system trust store updated (bundle: ${BUNDLE:-?})"

# Browsers (Firefox profiles, Chrome ~/.pki/nssdb, snap variants) read NSS DBs, not the system store.
if command -v certutil >/dev/null; then
    while IFS= read -r db; do
        dir=sql:$(dirname "$db")
        # old `mitmproxy` nickname: ours only if the certificate is ours
        if [ -n "$OUR_FP" ] && [ "$(as_user certutil -d "$dir" -L -a -n mitmproxy 2>/dev/null | cert_fp /dev/stdin)" = "$OUR_FP" ]; then
            as_user certutil -d "$dir" -D -n mitmproxy 2>/dev/null && say "NSS: $(dirname "$db"): old entry mitmproxy (our certificate) removed"
        fi
        as_user certutil -d "$dir" -D -n monitok 2>/dev/null || true      # ours by name: replaced below
        as_user certutil -d "$dir" -A -t "C,," -n monitok -i "$CA_PEM" \
            && say "NSS: $(dirname "$db")"
    done < <(find "$USER_HOME/.pki" "$USER_HOME/.mozilla" "$USER_HOME/snap" -name cert9.db 2>/dev/null)
else
    echo "certutil missing (libnss3-tools / nss-tools): browsers won't trust the CA" >&2
fi

mkdir -p "$PREFIX"
begin_rollback_scope                              # from here a failed run is undone (see "rollback")
install -m 644 "$CA_PEM" "$PREFIX/mitmproxy-ca-cert.pem"
# Python SDKs use certifi (not the system store); Node uses its own bundle.
# The lines are only BUILT here; step 7 publishes them (profile.d → bash/sh login shells;
# environment.d → systemd --user services + GNOME/Wayland apps; /etc/environment → every login
# via PAM, any shell) once the proxy answers.
# A CA the user already declares in one of these variables is merged, not replaced.
merge_user_ca
ENV_LINES=$(ca_env_lines)
if [ "$MODE" = proxy ]; then
    # Both cases: curl reads only lowercase https_proxy, most others the uppercase one.
    # NO_PROXY: the user's own list (read in step 0) plus loopback.
    # NODE_USE_ENV_PROXY: Node's fetch ignores HTTPS_PROXY without it (Node >= 22.21).
    ENV_LINES="$ENV_LINES
HTTPS_PROXY=http://127.0.0.1:$PORT
https_proxy=http://127.0.0.1:$PORT
NO_PROXY=$NO_PROXY_LIST
no_proxy=$NO_PROXY_LIST
NODE_USE_ENV_PROXY=1"
fi

# --- 4. scripts + log dir -----------------------------------------------------
install -m 755 "$HERE/monitok-nft.sh" "$HERE/monitok-guard.sh" "$HERE/monitok-ctl.sh" "$PREFIX/"
install -m 644 "$HERE/monitok_capture.py" "$HERE/hosts.txt" "$PREFIX/"
as_user mkdir -p "$LOG_DIR"
# hosts.txt → allow_hosts regex: ^(h1|h2|...)(:[0-9]+)?$ with dots escaped as [.]. mitmproxy
# re.search()es it in "host:port", SNI:port and Host:port, so the anchors keep ab.chatgpt.com or
# chatgpt.com.example.net out. monitok-ctl.sh (on_regex) builds the same string: keep both equal.
ALLOW_HOSTS=$(grep -vE '^[[:space:]]*(#|$)' "$HERE/hosts.txt" | awk '{print $1}' | sed 's/\./[.]/g' | paste -sd '|')
# An empty allow_hosts value is a regex that matches every host: everything would be decrypted.
# Test the list before the anchors go on: "^()(:[0-9]+)?$" is not empty but would match no host.
[ -n "$ALLOW_HOSTS" ] || { echo "no host in $HERE/hosts.txt" >&2; exit 1; }
ALLOW="^($ALLOW_HOSTS)(:[0-9]+)?\$"
# ExecStart expands $: a literal dollar is written $$ (systemd.service, "Command lines").
# Environment= and EnvironmentFile= keep $ as is, so only the transparent unit needs this.
ALLOW_EXEC=${ALLOW//\$/\$\$}
# Capture on/off switch (monitok-ctl.sh), proxy mode only: $PREFIX/capture.env is the unit's
# EnvironmentFile. A re-install keeps "off"; otherwise it rewrites "on" with the current hosts.txt.
CAPTURE=on
if [ "$MODE" = proxy ]; then
    if grep -qx 'MONITOK_CAPTURE=off' "$PREFIX/capture.env" 2>/dev/null; then
        CAPTURE=off
    else
        printf '# Written by install.sh; read by monitok-proxy.service. Switch with monitok-ctl.sh on|off.\nMONITOK_CAPTURE=on\nMONITOK_ALLOW=%s\n' "$ALLOW" > "$PREFIX/capture.env"
        chmod 644 "$PREFIX/capture.env"
    fi
else
    rm -f "$PREFIX/capture.env"                   # transparent on/off is the units themselves
fi

# --- 5. systemd units (remove the other mode's first) --------------------------
# $U is defined with the rollback code. From the first stop below, the previous units are replaced:
# a failure restores them (SVC_TOUCHED).
mkdir -p "$U"
SVC_TOUCHED=1
# Stopping monitok runs its ExecStopPost: nft rules flushed.
# One unit per call: `disable` aborts the WHOLE call (nothing stopped) if any listed
# unit file is missing, which left the old mode's mitmdump running and holding :9090.
for u in monitok-refresh.timer monitok-guard.timer monitok-capture.service monitok-proxy.service; do
    systemctl disable --now "$u" >/dev/null 2>&1 || systemctl stop "$u" >/dev/null 2>&1 || true
done
# In case ExecStopPost never ran: a leftover redirect would feed :9090 in proxy mode.
command -v nft >/dev/null && { nft delete table inet monitok 2>/dev/null || true; }
rm -f $U/monitok-capture.service $U/monitok-refresh.service $U/monitok-refresh.timer \
      $U/monitok-proxy.service $U/monitok-guard.service $U/monitok-guard.timer

if [ "$MODE" = transparent ]; then
cat > $U/monitok-capture.service <<EOF
[Unit]
Description=mitmproxy LLM traffic capture (transparent + nftables)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# Generated by capture/install.sh — edit hosts.txt and re-run, don't edit here.
# nft redirects only TCP/443 to provider IPs from non-root processes; the proxy
# runs as root so its own upstream connections bypass the redirect. Rules exist
# only while the service runs (fail-open).
Environment=MONITOK_LOG_DIR=$LOG_DIR
$OTLP_ENV
Environment=MONITOK_PROXY_PORT=$PORT
ExecStartPre=$PREFIX/monitok-nft.sh apply
ExecStart=$MITMDUMP --mode transparent --listen-port $PORT --scripts $PREFIX/monitok_capture.py --set block_global=false --set flow_detail=0 --set termlog_verbosity=warn --set confdir=$CONFDIR --set allow_hosts=$ALLOW_EXEC
ExecStopPost=$PREFIX/monitok-nft.sh flush
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > $U/monitok-refresh.service <<EOF
[Unit]
Description=Re-resolve LLM provider IPs into the monitok nft sets

[Service]
Type=oneshot
Environment=MONITOK_PROXY_PORT=$PORT
ExecStart=$PREFIX/monitok-nft.sh refresh
EOF

cat > $U/monitok-refresh.timer <<EOF
[Unit]
Description=Refresh monitok provider IPs every 2 min (CDN/DNS rotation)

[Timer]
OnBootSec=2min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
EOF

else
cat > $U/monitok-proxy.service <<EOF
[Unit]
Description=mitmproxy LLM traffic capture (explicit proxy for HTTPS_PROXY)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# Generated by capture/install.sh — edit hosts.txt and re-run, don't edit here.
# Runs as the user (no root at runtime). Only allow_hosts (LLM providers) are
# decrypted; every other CONNECT is tunneled untouched. Apps depend on it via
# HTTPS_PROXY (fail-closed): Restart=always + monitok-guard.timer.
# Capture off (monitok-ctl.sh off): capture.env sets an allow_hosts that matches no host,
# so the proxy stays up as a plain tunnel. Its values override Environment=; no file = on.
User=$USER_NAME
Environment=MONITOK_LOG_DIR=$LOG_DIR
$OTLP_ENV
Environment=MONITOK_ALLOW=$ALLOW
EnvironmentFile=-$PREFIX/capture.env
ExecStart=$MITMDUMP --mode regular --listen-host 127.0.0.1 --listen-port $PORT --scripts $PREFIX/monitok_capture.py --set flow_detail=0 --set termlog_verbosity=warn --set confdir=$CONFDIR --set allow_hosts=\${MONITOK_ALLOW}
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
EOF

cat > $U/monitok-guard.service <<EOF
[Unit]
Description=Probe the monitok proxy; restart + notify if it does not answer

[Service]
Type=oneshot
Environment=MONITOK_PROXY_PORT=$PORT
Environment=MONITOK_USER=$USER_NAME
ExecStart=$PREFIX/monitok-guard.sh
# Runs every 30 s: drop PID 1's info-level Starting/Deactivated/Finished lines (~360/h
# in syslog). The script's own output is tagged warning, so restarts/failures stay visible.
SyslogLevel=warning
LogLevelMax=warning
EOF

cat > $U/monitok-guard.timer <<EOF
[Unit]
Description=Probe the monitok proxy every 30 s

[Timer]
OnBootSec=30s
OnUnitActiveSec=30s
AccuracySec=1s

[Install]
WantedBy=timers.target
EOF
fi

FAIL_REASON="could not enable or start $MAIN"
systemctl daemon-reload
systemctl enable --now "$MAIN" "$AUX" >/dev/null 2>&1
sleep 2

# --- 6. verify ----------------------------------------------------------------
# Nothing points the apps at the proxy yet: a failure here leaves no variable behind (see "rollback").
FAIL_REASON="$MAIN is not active"
systemctl is-active --quiet "$MAIN" || exit 1
if [ "$MODE" = transparent ]; then
    FAIL_REASON="nothing listens on port $PORT"
    ok=""
    for _ in 1 2 3 4 5 6 7 8; do
        [ -z "$(port_listeners)" ] || { ok=1; break; }
        sleep 1
    done
    [ -n "$ok" ] || exit 1
    say "$MAIN active; $(nft list set inet monitok llm4 | grep -o expires | wc -l) IPv4 + $(nft list set inet monitok llm6 | grep -o expires | wc -l) IPv6 provider IPs redirected"
else
    FAIL_REASON="$MAIN does not answer on 127.0.0.1:$PORT"
    ok=""
    for _ in 1 2 3 4 5 6 7 8; do
        curl -sf --max-time 5 -x "http://127.0.0.1:$PORT" -o /dev/null http://mitm.it/ && { ok=1; break; }
        sleep 1
    done
    [ -n "$ok" ] || exit 1
    say "$MAIN answering on 127.0.0.1:$PORT (guard probes every 30 s)"
fi

# --- 7. publish: the proxy answers, now the apps are pointed at it ------------
FAIL_REASON="could not write the proxy variables"
# System services ignore /etc/environment.d: give each one its own drop-in in proxy mode.
# It carries ALL of $ENV_LINES: the proxy vars AND the CA vars (Python SDKs use certifi and
# fail TLS without SSL_CERT_FILE). Removal is by glob, not by $SERVICES, so a drop-in is
# found even if MONITOK_SERVICES differs from the earlier run; a stale one points at a
# dead :9090 and cuts the service off.
# systemd Environment="K=V": escape \ and " (quoting) and % (specifiers).
sd_escape() { sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/%/%%/g'; }
LIST=" "
for s in $SERVICES; do LIST="$LIST$s "; done
WIRED=""; REMOVED=""
for f in $U/*.service.d/monitok-proxy.conf; do
    [ -f "$f" ] || continue                       # unmatched glob stays literal
    d=${f%/monitok-proxy.conf}; s=${d##*/}; s=${s%.service.d}
    if [ "$MODE" = proxy ]; then
        case $LIST in *" $s "*) continue ;; esac   # still listed: rewritten below
    fi
    rm -f "$f"
    rmdir "$d" 2>/dev/null || true                # only if empty
    REMOVED="$REMOVED $s"
    say "removed proxy drop-in of $s"
done
if [ "$MODE" = proxy ]; then
    for s in $SERVICES; do
        systemctl cat "$s.service" >/dev/null 2>&1 || continue
        d=$U/$s.service.d
        mkdir -p "$d"
        {
            echo "# Generated by capture/install.sh (proxy mode); removed by transparent mode / uninstall.sh."
            echo "[Service]"
            while IFS= read -r line; do
                if [ -n "$line" ]; then printf 'Environment="%s"\n' "$(sd_escape <<<"$line")"; fi
            done <<<"$ENV_LINES"
        } > "$d/monitok-proxy.conf"
        WIRED="$WIRED $s"
    done
fi

systemctl daemon-reload
sed 's/^/export /' <<<"$ENV_LINES" > "$R/etc/profile.d/$OWN_PROFILE"
mkdir -p "$R/etc/environment.d"
echo "$ENV_LINES" > "$R/etc/environment.d/$OWN_ENVD"
# /etc/environment: every login of every shell (SSH too). Same lines; transparent mode carries only
# the CA ones, so a switch from proxy drops the proxy variables from the block.
write_etc_environment <<<"$ENV_LINES"
say "env vars: /etc/profile.d/monitok.sh, /etc/environment.d/90-monitok.conf, /etc/environment (monitok block)"
FAIL_REASON="could not write $CONFIG_FILE"
write_config_file
say "settings: $CONFIG_FILE"
tz_now=$(sed -nE 's/^[[:space:]]*MONITOK_TIMEZONE[[:space:]]*=[[:space:]]*([^#[:space:]]+).*$/\1/p' "$CONFIG_FILE" | tail -n1 || true)
fmt_now=$(sed -nE 's/^[[:space:]]*MONITOK_DATE_FORMAT[[:space:]]*=[[:space:]]*([^#[:space:]]+).*$/\1/p' "$CONFIG_FILE" | tail -n1 || true)
echo "Timezone: ${tz_now:-$DET_TZ}, date format: ${fmt_now:-$DET_DATEFMT} (change in $CONFIG_FILE)"
COMMITTED=1                                       # installed: the trap no longer rolls back

say "logs: $LOG_DIR  (the dashboard reads the same folder from $CONFIG_FILE)"
echo
echo "Also:"
echo "  - Apps started before now are NOT captured: after the new login, restart terminals,"
echo "    Claude Code, browsers, VS Code so they get the CA (and HTTPS_PROXY in proxy mode)."
echo "  - Switched proxy -> transparent? Restart those apps too: their old HTTPS_PROXY points"
echo "    at a proxy that no longer runs, so they lose LLM access (not just capture)."
for s in $WIRED; do
    echo "  - $s: proxy drop-in written; no logout needed, when no chat is running: sudo systemctl restart $s"
done
for s in $REMOVED; do
    echo "  - $s: proxy drop-in removed; no logout needed, when no chat is running: sudo systemctl restart $s"
done
echo "  - Other system services that call LLMs: add them to MONITOK_SERVICES and re-run."
echo "  - on/off restart the capture: in-flight LLM calls drop."
echo "  - Nothing connects any more? See \"Recovery\" in $(dirname "$HERE")/docs/capture.md"
echo
[ "$CAPTURE" = off ] && echo "Capture is OFF (kept from before this install): nothing is decrypted or logged."
echo "===== Monitok capture installed ($MODE mode) ====="
if [ "$MODE" = proxy ]; then
    echo "NEXT: LOG OUT AND LOG BACK IN (or reboot). Until then no app is captured and echo \$HTTPS_PROXY is empty."
    echo "Check now without logging out: grep HTTPS_PROXY /etc/environment   (HTTPS_PROXY=http://127.0.0.1:$PORT)"
    echo "After the new login, any shell (bash, zsh, fish; SSH too): echo \$HTTPS_PROXY"
    echo "Port $PORT is the proxy, not a web page. Dashboard: ./start.sh, then http://localhost:$DASH_PORT"
else
    echo "NEXT: LOG OUT AND LOG BACK IN (or reboot), then restart terminals, editors and browsers."
    echo "Redirection is already on, but the CA variables (Python, Node) are only read by new sessions."
    echo "Port $PORT is the capture proxy, not a web page. Dashboard: ./start.sh, then http://localhost:$DASH_PORT"
fi
echo "Capture state: $PREFIX/monitok-ctl.sh status   (on/off: sudo $PREFIX/monitok-ctl.sh on|off)"
