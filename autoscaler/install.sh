#!/usr/bin/env bash
# [CHẠY BÊN TRONG VM] — Cài autoscaler thành systemd service
set -euo pipefail
DIR=$(cd "$(dirname "$0")" && pwd)

sudo apt-get install -y python3-venv
sudo python3 -m venv /opt/autoscaler/venv
sudo /opt/autoscaler/venv/bin/pip install -q -r "$DIR/requirements.txt"

sudo tee /etc/systemd/system/autoscaler.service >/dev/null <<EOF
[Unit]
Description=OpenStack threshold autoscaler (Prometheus CPU -> Nova API)
After=network-online.target docker.service

[Service]
ExecStart=/opt/autoscaler/venv/bin/python -u $DIR/autoscaler.py --config $DIR/config.yaml
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now autoscaler
sudo systemctl restart autoscaler
echo "[✓] autoscaler đang chạy. Xem log: journalctl -u autoscaler -f"
