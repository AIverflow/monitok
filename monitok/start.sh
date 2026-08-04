#!/bin/bash
# Monitok - start script
#
# Usage:
#   ./start.sh [start|fg|stop|enable|disable]   # default: start (restarts if running)
#
# start: stops a running server (start.pid), then starts a fresh one in the
#        background and prints the URL once it answers on the dashboard port
#        (8487 unless configured otherwise).
# fg:    same, but runs the server in the FOREGROUND (exec, PID in start.pid)
#        for supervisors that keep the process attached, e.g. a tmux Run
#        button (the window closes when the command exits).
# stop:  stops the running server.
# restart is a silent alias of start.
# enable:  installs and starts a systemd USER unit (monitok-dashboard.service): the
#          dashboard comes back after a crash and at login (at boot with linger on:
#          loginctl enable-linger $USER). No sudo. Off by default.
# disable: stops the unit and removes it.
# With the unit enabled, start/restart/fg/stop go through systemctl --user (one server,
# never a second one); the log stays tmp/dashboard.log and the PID is the unit's MainPID.
# unit-run: internal, only the unit calls it (loads .env.local, execs the server).
#
# Refuses to touch a process on the dashboard port that start.pid does not know about.
set -e

ACTION="${1:-start}"

# Script lives in monitok/ - cd to the REPO ROOT so
# `python3 -m monitok` resolves the package.
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

# Optional local settings (git-ignored), exported to the server.
[ -f "$REPO_ROOT/.env.local" ] && { set -a; . "$REPO_ROOT/.env.local"; set +a; }

# Internal action of the systemd unit: never calls systemctl, never restarts the unit.
if [ "$ACTION" = unit-run ]; then
  mkdir -p "$REPO_ROOT/tmp"
  exec python3 -m monitok serve
fi

# Port from the config module, so it follows the same rule as the server
# (env > config file > default) and not just this script's environment. The
# module prints its own message and exits non-zero on a bad value: let both
# through (set -e aborts) so this script never picks a port the server refuses.
PORT="$(python3 -c 'from monitok import config; print(config.PORT)')"

PIDFILE="$REPO_ROOT/start.pid"
mkdir -p "$REPO_ROOT/tmp"
LOGFILE="$REPO_ROOT/tmp/dashboard.log"

pid_alive() {
  [ -n "$1" ] && kill -0 "$1" 2>/dev/null
}

# PID of whatever listens on the dashboard port, empty if none.
port_holder() {
  ss -H -ltnp "sport = :$PORT" 2>/dev/null | grep -o 'pid=[0-9]*' | head -n 1 | cut -d= -f2 || true
}

stop_server() {
  if [ -f "$PIDFILE" ]; then
    PID=$(cat "$PIDFILE")
    if pid_alive "$PID"; then
      echo "Stopping Monitok (PID $PID)..."
      kill "$PID" 2>/dev/null || true
      # Bounded wait (max ~5 s) for the old process to exit, then SIGKILL.
      for _ in $(seq 1 25); do
        pid_alive "$PID" || break
        sleep 0.2
      done
      if pid_alive "$PID"; then
        kill -9 "$PID" 2>/dev/null || true
        sleep 0.5
      fi
    fi
    rm -f "$PIDFILE"
  fi
}

# Stop the old server, then make sure the port is free.
clear_port() {
  stop_server
  HOLDER=$(port_holder)
  if [ -n "$HOLDER" ]; then
    echo "Port $PORT is held by PID $HOLDER (not in start.pid). Stop it first." >&2
    exit 1
  fi
}

UNIT=monitok-dashboard.service
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_FILE="$UNIT_DIR/$UNIT"
UNIT_TEMPLATE="$REPO_ROOT/monitok/monitok-dashboard.service.in"

# True when systemctl --user can talk to a user manager.
systemd_usable() {
  command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1
}

# True when the unit file exists and systemd says it is enabled.
unit_enabled() {
  [ -f "$UNIT_FILE" ] || return 1
  command -v systemctl >/dev/null 2>&1 || return 1
  [ "$(systemctl --user is-enabled "$UNIT" 2>/dev/null)" = enabled ]
}

# Automatic restarts of the unit so far (0 when unknown).
unit_restarts() {
  N=$(systemctl --user show -p NRestarts --value "$UNIT" 2>/dev/null || true)
  case "$N" in ''|*[!0-9]*) N=0 ;; esac
  echo "$N"
}

# Boot re-parses all logs (~1 min): probe every 2 s, up to ~120 s. $1 = PID to watch (optional).
wait_for_url() {
  RESTARTS0=0
  [ -n "$1" ] || RESTARTS0=$(unit_restarts)
  for _ in $(seq 1 60); do
    # Restart=always: a server that dies at boot never "fails", it loops. Any automatic restart
    # during the wait, or a failed state, is a crash.
    if [ -z "$1" ] && { [ "$(unit_restarts)" -gt "$RESTARTS0" ] || systemctl --user is-failed -q "$UNIT" 2>/dev/null; }; then
      echo >&2
      echo "Monitok crashed at start ($UNIT keeps restarting it) - last log lines:" >&2
      tail -5 "$LOGFILE" >&2 || true
      exit 1
    fi
    if [ -n "$1" ] && ! pid_alive "$1"; then
      echo "Monitok failed to start - last log lines:" >&2
      tail -5 "$LOGFILE" >&2 || true
      rm -f "$PIDFILE"
      exit 1
    fi
    if curl --noproxy '*' -s --max-time 3 -o /dev/null http://127.0.0.1:$PORT/; then
      PID_SHOWN="$1"
      [ -n "$PID_SHOWN" ] || PID_SHOWN=$(systemctl --user show -p MainPID --value "$UNIT" 2>/dev/null || true)
      echo "Monitok at http://localhost:$PORT (PID $PID_SHOWN)"
      return 0
    fi
    printf '.'
    sleep 2
  done
  echo
  echo "Still starting, log: tmp/dashboard.log"
  exit 0
}

unit_restart() {
  echo "Restarting $UNIT..."
  systemctl --user restart "$UNIT"
  wait_for_url ""
}

enable_unit() {
  if ! systemd_usable; then
    echo "systemctl --user is not usable here (no systemd user manager): nothing changed." >&2
    exit 1
  fi
  # systemd reads %, quotes, $ and spaces in unit values: only plain path characters are accepted.
  case "$REPO_ROOT" in
    *[!A-Za-z0-9._/+@:,=~-]*)
      echo "The clone path \"$REPO_ROOT\" has characters a systemd unit cannot hold safely (spaces, quotes, %, \$, \\ ...): move the clone to a plain path. Nothing changed." >&2
      exit 1 ;;
  esac
  [ -f "$UNIT_TEMPLATE" ] || { echo "Missing $UNIT_TEMPLATE" >&2; exit 1; }
  # An already running unit holds the port: stop it first, then the usual port check.
  systemctl --user stop "$UNIT" 2>/dev/null || true
  clear_port
  mkdir -p "$UNIT_DIR"
  sed "s|@REPO@|$REPO_ROOT|g" "$UNIT_TEMPLATE" > "$UNIT_FILE.tmp"
  mv -f "$UNIT_FILE.tmp" "$UNIT_FILE"
  systemctl --user daemon-reload
  systemctl --user enable --now "$UNIT"
  echo "Starting Monitok..."
  wait_for_url ""
  if ! loginctl show-user "${USER:-$(id -un)}" -p Linger 2>/dev/null | grep -q '=yes'; then
    echo "Linger is off: the dashboard starts at login only. For a start at boot run: loginctl enable-linger ${USER:-$(id -un)}"
  fi
}

disable_unit() {
  if [ ! -f "$UNIT_FILE" ]; then
    echo "Autostart is not enabled (no $UNIT_FILE)."
    return 0
  fi
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now "$UNIT" 2>/dev/null || true
  fi
  rm -f "$UNIT_FILE"
  command -v systemctl >/dev/null 2>&1 && { systemctl --user daemon-reload 2>/dev/null || true; }
  echo "Autostart disabled, $UNIT removed."
}

start_server() {
  clear_port
  echo "Starting Monitok..."
  python3 -m monitok serve >"$LOGFILE" 2>&1 &
  SERVER_PID=$!
  echo "$SERVER_PID" > "$PIDFILE"
  # Boot re-parses all logs (~1 min): probe every 2 s, up to ~120 s.
  for _ in $(seq 1 60); do
    if ! pid_alive "$SERVER_PID"; then
      echo "Monitok failed to start - last log lines:" >&2
      tail -5 "$LOGFILE" >&2 || true
      rm -f "$PIDFILE"
      exit 1
    fi
    if curl --noproxy '*' -s --max-time 3 -o /dev/null http://127.0.0.1:$PORT/; then
      echo "Monitok at http://localhost:$PORT (PID $SERVER_PID)"
      return 0
    fi
    printf '.'
    sleep 2
  done
  echo
  echo "Still starting, log: tmp/dashboard.log"
  exit 0
}

start_fg() {
  if unit_enabled; then
    echo "Autostart is on: the server runs as $UNIT. Ctrl-C closes this log view only, the server keeps running."
    unit_restart
    exec tail -n 20 -F "$LOGFILE"
  fi
  clear_port
  echo "Starting Monitok (foreground)..."
  echo $$ > "$PIDFILE"   # exec keeps this PID: it becomes the python server
  exec python3 -m monitok serve
}

case "$ACTION" in
  start|restart)
    if unit_enabled; then unit_restart; else start_server; fi
    ;;
  enable)
    enable_unit
    ;;
  disable)
    disable_unit
    ;;
  fg)
    start_fg
    ;;
  stop)
    if unit_enabled; then
      systemctl --user stop "$UNIT"
      echo "Stopped Monitok ($UNIT; ./start.sh brings it back)"
    else
      stop_server
      echo "Stopped Monitok"
    fi
    ;;
  *)
    echo "Usage: ./start.sh [start|fg|stop|enable|disable]"
    exit 1
    ;;
esac
