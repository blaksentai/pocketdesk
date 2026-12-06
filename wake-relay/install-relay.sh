#!/usr/bin/env bash
# Sets up the PocketDesk wake relay on an always-on Linux device (Raspberry Pi etc.):
# configures it, runs it as a service, and gives it a private https address via Tailscale.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
USER_NAME="$(id -un)"

echo "==> Configure the relay"
python3 "$DIR/wake_relay.py" --setup

echo "==> Install as a service (starts at boot)"
sudo tee /etc/systemd/system/pocketdesk-relay.service >/dev/null <<UNIT
[Unit]
Description=PocketDesk wake relay
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$DIR
ExecStart=/usr/bin/python3 $DIR/wake_relay.py --bind 127.0.0.1 --port 8766
Restart=always

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now pocketdesk-relay

echo "==> Tailscale"
command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale serve --bg 8766
NAME="$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
echo
echo "Done. Relay address: https://$NAME"
echo "In the PocketDesk app: More > Wake-on-LAN relay > enter that address > Link relay."
