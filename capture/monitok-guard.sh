#!/usr/bin/env bash
# monitok guard (proxy mode) — run every 30 s by monitok-guard.timer, as root.
#
# In proxy mode every app honoring HTTPS_PROXY depends on the proxy: if it is
# down or hung, their HTTPS fails (fail-closed). systemd's Restart=always only
# covers crashes; this probe also catches a proxy that is alive but stuck.
#
# Probe: GET http://mitm.it/ THROUGH the proxy — mitmproxy serves that page
# itself (onboarding addon), so the check needs no external traffic.
# Fail (5 tries, 1 s apart) → restart the unit → re-probe → still failing: desktop notification.
set -uo pipefail

PORT=${MONITOK_PROXY_PORT:-9090}
UNIT=monitok-proxy.service
NOTIFY_USER=${MONITOK_USER:-}

probe() { curl -sf --max-time 5 -x "http://127.0.0.1:$PORT" -o /dev/null http://mitm.it/; }

notify() {
    [ -n "$NOTIFY_USER" ] || return 0
    local uid
    uid=$(id -u "$NOTIFY_USER" 2>/dev/null) || return 0
    sudo -u "$NOTIFY_USER" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
        notify-send -u critical "monitok proxy down" "$1" 2>/dev/null || true
}

# Retry for ~5 s before acting: install.sh enables the timer and the proxy in the same
# second, so the first probe can land before mitmdump listens (false "restarting").
for _ in 1 2 3 4 5; do
    probe && exit 0
    sleep 1
done
echo "monitok guard: proxy :$PORT not answering — restarting $UNIT"
systemctl restart "$UNIT"
for _ in 1 2 3 4 5; do
    sleep 1
    probe && { echo "monitok guard: recovered"; exit 0; }
done
echo "monitok guard: still down after restart" >&2
notify "HTTPS of proxied apps is failing. Check: systemctl status $UNIT"
exit 1
