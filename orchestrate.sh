#!/usr/bin/env bash
# Orchestrator: runs the display server locally and drives a kiosk (chromeless,
# fullscreen) Firefox on the laptop connected to the projector.
#
#   ./orchestrate.sh up [--hard]   start server (if needed) + open kiosk Firefox
#                               --hard: kill ALL firefox on lappy first
#   ./orchestrate.sh down          close the kiosk window (other firefox stays)
#   ./orchestrate.sh restart       down + up
#   ./orchestrate.sh status        show server / kiosk / connected browsers
#
# Env overrides: PORT (default 8787), LAPPY (default lappy.local),
#                LAPPY_DISPLAY (default 99)
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${PORT:-8787}"
LAPPY="${LAPPY:-lappy.local}"
DISP="${LAPPY_DISPLAY:-99}"
# [s] keeps pkill/pgrep from matching their own shell's command line
KIOSK_RE='firefox.*--kio[s]k'

lan_ip() {
  python3 -c '
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.connect(("10.255.255.255", 1))
    print(s.getsockname()[0])
except OSError:
    print("127.0.0.1")
finally:
    s.close()
'
}

server_running() { curl -s --max-time 1 "http://127.0.0.1:$PORT/status" >/dev/null 2>&1; }

start_server() {
  setsid nohup python3 "$DIR/server.py" >>/tmp/agent-display.log 2>&1 &
  sleep 0.6
}

kiosk_pid_on_lappy() {
  ssh -o BatchMode=yes -o ConnectTimeout=5 "$LAPPY" "pgrep -f '$KIOSK_RE' | head -1" 2>/dev/null || true
}

cmd_up() {
  local hard=0
  [ "${1:-}" = "--hard" ] && hard=1

  if ! server_running; then
    start_server
    echo "server: started"
  else
    echo "server: already running"
  fi

  local ip url
  ip="$(lan_ip)"
  url="http://$ip:$PORT/"
  echo "display url: $url"

  ssh -o BatchMode=yes -o ConnectTimeout=5 "$LAPPY" "
    if [ $hard -eq 1 ]; then pkill -x firefox 2>/dev/null; pkill -x plugin-container 2>/dev/null; sleep 1; fi
    pkill -f '$KIOSK_RE' 2>/dev/null
    if ! pgrep -x openbox >/dev/null; then
      # window manager so kiosk/fullscreen hints are honored on this bare X
      DISPLAY=:$DISP nohup openbox >/dev/null 2>&1 &
      sleep 1
    fi
    true
  "
  # separate ssh call: the launcher line contains literal "--kiosk", which would
  # match the kill regex above if both lived in one remote command line
  ssh -o BatchMode=yes -o ConnectTimeout=5 "$LAPPY" "DISPLAY=:$DISP nohup firefox --kiosk \"$url\" >/dev/null 2>&1 & disown"
  # force full-screen geometry (covers the no-WM case)
  ssh -o BatchMode=yes -o ConnectTimeout=5 "$LAPPY" "
    for i in 1 2 3 4 5 6 7 8 9 10; do
      WID=\$(DISPLAY=:$DISP xdotool search --name 'Agent Display' 2>/dev/null | head -1)
      [ -n \"\$WID\" ] && break
      sleep 0.5
    done
    if [ -n \"\$WID\" ]; then
      DISPLAY=:$DISP xdotool windowactivate \"\$WID\" 2>/dev/null
      DISPLAY=:$DISP xdotool windowsize \"\$WID\" 1920 1080
      DISPLAY=:$DISP xdotool windowmove \"\$WID\" 0 0
    fi
  "
  local pid
  pid="$(kiosk_pid_on_lappy)"
  if [ -n "$pid" ]; then
    echo "kiosk: up (pid $pid on $LAPPY, display :$DISP)"
  else
    echo "kiosk: FAILED to start — check $LAPPY" >&2
    exit 1
  fi
}

cmd_down() {
  if ssh -o BatchMode=yes -o ConnectTimeout=5 "$LAPPY" "pkill -f '$KIOSK_RE' 2>/dev/null"; then
    echo "kiosk: stopped"
  else
    echo "kiosk: was not running"
  fi
}

cmd_status() {
  if server_running; then
    echo "server: up — $(curl -s --max-time 1 "http://127.0.0.1:$PORT/status")"
  else
    echo "server: down"
  fi
  local pid
  pid="$(kiosk_pid_on_lappy)"
  if [ -n "$pid" ]; then
    echo "kiosk: up (pid $pid on $LAPPY, display :$DISP)"
  else
    echo "kiosk: down"
  fi
}

case "${1:-}" in
  up)      cmd_up "${2:-}" ;;
  down)    cmd_down ;;
  restart) cmd_down; sleep 1; cmd_up "${2:-}" ;;
  status)  cmd_status ;;
  *) echo "usage: $0 {up [--hard]|down|restart|status}" >&2; exit 2 ;;
esac
