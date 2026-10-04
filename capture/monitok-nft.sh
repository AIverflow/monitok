#!/usr/bin/env bash
# monitok nftables rules (transparent capture mode)
#
# One `inet` table covers IPv4 + IPv6. Provider IPs live in two timeout sets
# (llm4/llm6) instead of one rule per IP, so `refresh` can re-resolve the
# hosts and update the sets in place — no chain rebuild, no service restart,
# no dropped in-flight generations. Each IP expires SET_TIMEOUT after it was
# last seen in DNS, so round-robin IPs accumulate and rotated-away ones age out.
#
# Usage: monitok-nft.sh {apply|refresh|flush}
#   apply   — (re)create the table, then refresh (idempotent; ExecStartPre)
#   refresh — re-resolve hosts.txt into the sets; no-op if the table is absent
#             (service stopped → stay fail-open). Run by monitok-refresh.timer
#   flush   — delete the table (ExecStopPost)
#
# Only TCP/443 to provider IPs from processes NOT owned by PROXY_UID is
# redirected; the proxy's own upstream connections (uid PROXY_UID) bypass it,
# so it never loops into itself. Loopback and all other traffic is untouched.
set -euo pipefail

HERE=$(dirname "$(readlink -f "$0")")
HOSTS_FILE=${MONITOK_HOSTS:-$HERE/hosts.txt}
PROXY_PORT=${MONITOK_PROXY_PORT:-9090}
PROXY_UID=${MONITOK_PROXY_UID:-0}
SET_TIMEOUT=${MONITOK_SET_TIMEOUT:-1h}
TABLE=monitok

hosts() { grep -vE '^[[:space:]]*(#|$)' "$HOSTS_FILE" | awk '{print $1}'; }
resolve_all() { for h in $(hosts); do getent ahosts "$h" 2>/dev/null || true; done | awk '{print $1}' | sort -u; }

# "add; delete; add" in ONE transaction: a plain `add` of an existing element
# does not reset its timeout; the leading add makes the delete never fail.
_set_cmds() {
    local set=$1 ip
    while IFS= read -r ip; do
        [ -n "$ip" ] || continue
        echo "add element inet $TABLE $set { $ip }"
        echo "delete element inet $TABLE $set { $ip }"
        echo "add element inet $TABLE $set { $ip }"
    done
}

refresh() {
    nft list table inet $TABLE >/dev/null 2>&1 || { echo "monitok nft: table absent, skip refresh"; return 0; }
    local ips n4 n6 v4 v6
    ips=$(resolve_all)
    v4=$(grep -v ':' <<<"$ips" || true)
    v6=$(grep ':' <<<"$ips" || true)
    n4=$(grep -c . <<<"$v4" || true)
    n6=$(grep -c . <<<"$v6" || true)
    { _set_cmds llm4 <<<"$v4"; _set_cmds llm6 <<<"$v6"; } | nft -f -
    echo "monitok nft: refreshed $n4 IPv4 + $n6 IPv6 provider IPs (port $PROXY_PORT)"
}

apply() {
    nft -f - <<EOF
table inet $TABLE
delete table inet $TABLE
table inet $TABLE {
    set llm4 { type ipv4_addr; flags timeout; timeout $SET_TIMEOUT; }
    set llm6 { type ipv6_addr; flags timeout; timeout $SET_TIMEOUT; }
    chain output {
        type nat hook output priority -100; policy accept;
        meta skuid $PROXY_UID return
        ip daddr @llm4 tcp dport 443 redirect to :$PROXY_PORT
        ip6 daddr @llm6 tcp dport 443 redirect to :$PROXY_PORT
    }
}
EOF
    refresh
}

flush() {
    nft delete table inet $TABLE 2>/dev/null || true
    echo "monitok nft: flushed"
}

case "${1:-}" in
    apply) apply ;;
    refresh) refresh ;;
    flush) flush ;;
    *) echo "usage: $0 {apply|refresh|flush}" >&2; exit 2 ;;
esac
