#!/usr/bin/env bash
# Install (or remove) denon_remote.py as a systemd service that starts at boot.
#
#   systemd/install.sh                 # localhost only
#   systemd/install.sh --lan           # also reachable from phones on your network
#   systemd/install.sh --lan --port /dev/ttyS5 --http 8023
#   systemd/install.sh --uninstall
#
# Run it as yourself (not with sudo); it asks for sudo when it needs it.
# The service runs as you, from this checkout, so `git pull` and
# `sudo systemctl restart denon-remote` is all an update takes.
set -euo pipefail

NAME=denon-remote
UNIT=/etc/systemd/system/$NAME.service
REPO=$(cd "$(dirname "$0")/.." && pwd)
ARGS=()
UNINSTALL=0

while [ $# -gt 0 ]; do
    case "$1" in
        --lan) ARGS+=(--lan) ;;
        --port) ARGS+=(--port "$2"); shift ;;
        --http) ARGS+=(--http "$2"); shift ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown option: $1 (try --help)" >&2; exit 2 ;;
    esac
    shift
done

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as your own user, not root; it uses sudo where needed." >&2
    exit 1
fi

if [ "$UNINSTALL" -eq 1 ]; then
    sudo systemctl disable --now "$NAME" 2>/dev/null || true
    sudo rm -f "$UNIT"
    sudo systemctl daemon-reload
    echo "Removed the $NAME service."
    exit 0
fi

PY=$(command -v python3)
if ! "$PY" -c "import serial" 2>/dev/null; then
    echo "pyserial is missing for $PY. Install it with: sudo apt install python3-serial" >&2
    exit 1
fi
if ! id -nG | tr ' ' '\n' | grep -qx dialout; then
    echo "Note: you're not in the dialout group; the service adds it for itself anyway."
fi

# A copy started by hand would hold the serial port and the web port.
if pgrep -u "$(id -u)" -f "denon_remote.py" >/dev/null &&
   ! systemctl is-active --quiet "$NAME"; then
    echo "denon_remote.py is already running (started by hand?). Stop it first:" >&2
    pgrep -u "$(id -u)" -af "denon_remote.py" >&2
    exit 1
fi

# systemd wants ExecStart arguments quoted if they have spaces
q() { printf '"%s"' "${1//\"/\\\"}"; }
EXEC="$(q "$PY") $(q "$REPO/denon_remote.py")"
for a in "${ARGS[@]+"${ARGS[@]}"}"; do EXEC+=" $(q "$a")"; done

TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
cat > "$TMP" <<EOF
[Unit]
Description=Denon AVR-2307CI web remote
After=network.target

[Service]
Type=simple
User=$(id -un)
Group=$(id -gn)
SupplementaryGroups=dialout
WorkingDirectory=$REPO
Environment=PYTHONUNBUFFERED=1
ExecStart=$EXEC
Restart=on-failure
RestartSec=5
# give a running preset job time to stop and put the volume back
TimeoutStopSec=40
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF

echo "Installing $UNIT:"
echo "----"
cat "$TMP"
echo "----"
sudo install -m 644 "$TMP" "$UNIT"
sudo systemctl daemon-reload
sudo systemctl enable "$NAME"
sudo systemctl restart "$NAME"
sleep 2
systemctl --no-pager status "$NAME" | head -n 12 || true
echo
echo "Manage it with: sudo systemctl start|stop|restart|status $NAME"
echo "Its output:     journalctl -u $NAME -f"
