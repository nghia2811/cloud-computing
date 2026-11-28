#!/usr/bin/env bash
# =============================================================================
# [CHẠY TRÊN MÁY HOST: macOS / Linux / Windows]
# Tạo VM Ubuntu 24.04 bằng Multipass để cài DevStack (OpenStack all-in-one)
# và copy toàn bộ mã nguồn dự án vào VM (~/cloud-project).
# =============================================================================
set -euo pipefail

VM_NAME=${VM_NAME:-devstack}
CPUS=${CPUS:-6}
MEM=${MEM:-10G}       # host 16GB -> cấp 10GB cho VM; host 8GB -> MEM=6G
DISK=${DISK:-80G}
UBUNTU=${UBUNTU:-24.04}
PROJECT_DIR=$(cd "$(dirname "$0")/.." && pwd)

if ! command -v multipass >/dev/null 2>&1; then
  echo "Chưa có multipass. Cài đặt: brew install --cask multipass  (hoặc https://multipass.run)"
  exit 1
fi

if multipass info "$VM_NAME" >/dev/null 2>&1; then
  echo "[i] VM '$VM_NAME' đã tồn tại, bỏ qua bước tạo."
else
  echo "[+] Tạo VM $VM_NAME (cpus=$CPUS mem=$MEM disk=$DISK, Ubuntu $UBUNTU)..."
  multipass launch "$UBUNTU" --name "$VM_NAME" --cpus "$CPUS" --memory "$MEM" --disk "$DISK" --timeout 900
fi

echo "[+] Copy mã nguồn dự án vào VM: ~/cloud-project"
COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -C "$PROJECT_DIR" --exclude='./loadtest/results' --exclude='./.git' -czf - . \
  | multipass exec "$VM_NAME" -- bash -c 'mkdir -p ~/cloud-project && tar -xzf - -C ~/cloud-project'
# (không xoá thư mục cũ: container Docker đang bind-mount các thư mục con, xoá đi sẽ làm hỏng mount)

VM_IP=$(multipass info "$VM_NAME" --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["info"][sys.argv[1]]["ipv4"][0])' "$VM_NAME")
cat <<EOF

=====================================================================
 VM '$VM_NAME' sẵn sàng. IP: $VM_IP
 Bước tiếp theo:
   multipass shell $VM_NAME
   cd ~/cloud-project
   ./infra/01-install-devstack.sh      # ~30-60 phút
=====================================================================
EOF
