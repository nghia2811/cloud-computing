#!/usr/bin/env bash
# DevStack không được thiết kế để reboot. Nếu lỡ restart VM, chạy script này để khôi phục.
# Khuyến nghị: dùng `multipass suspend devstack` thay vì stop/restart.
set -euo pipefail
PROJECT_DIR=$(cd "$(dirname "$0")/.." && pwd)
source "$PROJECT_DIR/infra/lib-network.sh"

sudo systemctl restart openvswitch-switch ovn-central ovn-host 2>/dev/null || true
ensure_external_network
sudo systemctl restart 'devstack@*'
sudo systemctl restart docker-user-accept 2>/dev/null || true
(cd "$PROJECT_DIR/monitoring" && sudo docker compose up -d)
sudo systemctl restart autoscaler 2>/dev/null || true
echo "[✓] Đã khôi phục. Kiểm tra: openstack --os-cloud devstack server list"
