#!/bin/bash
# Monitok — start script (root-level wrapper)
# Delegates to monitok/start.sh
set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# Inside tmux (e.g. a tmux Run button) the window must stay attached: run in foreground.
[ -n "$TMUX" ] && [ $# -eq 0 ] && set -- fg
exec "$SCRIPT_DIR/monitok/start.sh" "$@"
