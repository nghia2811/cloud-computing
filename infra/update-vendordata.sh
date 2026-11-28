#!/usr/bin/env bash
# Đóng gói cloud-init/vendor-monitoring-agent.sh thành /etc/nova/vendor_data.json.
# Nova (StaticJSON vendordata provider) phục vụ file này qua metadata service cho MỌI máy ảo;
# cloud-init trong VM đọc khóa "cloud-init" và chạy script -> tự cài node_exporter (Công việc 2a).
#   --no-restart : chỉ ghi file (dùng trước khi chạy stack.sh)
set -euo pipefail
PROJECT_DIR=$(cd "$(dirname "$0")/.." && pwd)
SRC="$PROJECT_DIR/cloud-init/vendor-monitoring-agent.sh"
DEST=/etc/nova/vendor_data.json

sudo mkdir -p /etc/nova
python3 -c 'import json,sys; print(json.dumps({"cloud-init": open(sys.argv[1]).read()}, indent=2))' "$SRC" \
  | sudo tee "$DEST" >/dev/null
sudo chmod 644 "$DEST"
echo "[✓] Đã ghi $DEST"

if [ "${1:-}" != "--no-restart" ]; then
  for f in /etc/nova/nova.conf /etc/nova/nova-cpu.conf; do
    [ -f "$f" ] || continue
    sudo crudini --set "$f" api vendordata_providers StaticJSON
    sudo crudini --set "$f" api vendordata_jsonfile_path "$DEST"
  done
  # config drive: cloud-init trên arm64 cần nguồn metadata này (xem 01-install-devstack.sh)
  sudo crudini --set /etc/nova/nova-cpu.conf DEFAULT force_config_drive True
  sudo systemctl restart devstack@n-api-meta devstack@n-api devstack@n-cpu 2>/dev/null || true
  echo "[✓] Đã restart nova-api / nova-api-meta / nova-compute"
fi
