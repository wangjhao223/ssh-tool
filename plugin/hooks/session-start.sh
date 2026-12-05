#!/usr/bin/env bash
# Antigravity SessionStart hook wrapper for remote-ws keepalive.
# Always drains stdin, emits valid empty JSON {}, and never blocks session startup.
set -u
cat >/dev/null 2>&1 || true

DIR=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)
CFG_DIR="${REMOTE_WS_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/remote-ws}"

if [ -f "$CFG_DIR/remote-ws.conf" ] && [ -f "$DIR/keepalive.sh" ]; then
  nohup bash "$DIR/keepalive.sh" --quiet >/dev/null 2>&1 </dev/null &
fi

printf '{}\n'
exit 0
