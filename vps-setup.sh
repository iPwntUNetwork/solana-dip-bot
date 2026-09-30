#!/bin/bash
# Dip-Bot VPS setup (Ubuntu/Debian) — run INSIDE the project folder on your VPS:
#   bash vps-setup.sh
# Creates an isolated Python venv (.venv), installs deps into it, and registers
# a systemd service pointing at the venv python (runs 24/7, survives reboot).
# Re-run anytime after uploading new code to refresh + restart.
set -e
cd "$(dirname "$0")"
echo "==> Installing system packages..."
sudo apt update && sudo apt install -y python3 python3-venv python3-pip
echo "==> Creating virtualenv (.venv)..."
if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
echo "==> Installing python deps into venv..."
.venv/bin/pip install -q -r requirements.txt
echo "==> Installing systemd service (runs 24/7, survives reboot)..."
sudo cp dipbot.service /etc/systemd/system/dipbot.service
sudo sed -i "s|__WORKDIR__|$(pwd)|g; s|__USER__|$(whoami)|g" /etc/systemd/system/dipbot.service
sudo systemctl daemon-reload
sudo systemctl enable --now dipbot
sleep 3
echo ""
echo "=================== DONE ==================="
sudo systemctl status dipbot --no-pager | head -12
echo ""
echo "Dashboard:  http://YOUR-VPS-IP:62500"
echo " important: allow port 62500 in your cloud firewall"
echo "   (AWS security group / Hetzner firewall / ufw allow 62500/tcp ...)"
echo "Diag page:  http://YOUR-VPS-IP:62500/api/diag   (shows which price feeds work)"
echo "Live logs:  sudo journalctl -u dipbot -f"
echo "Restart:    sudo systemctl restart dipbot"
echo "Manual run: .venv/bin/python app.py   (from this folder)"
