#!/usr/bin/env bash
# =============================================================================
# [CHẠY BÊN TRONG VM, user ubuntu]  — Công việc 1: cài IaaS OpenStack bằng DevStack
#   1a. Nova (cung cấp máy ảo)
#   1b. Neutron + OVN (mạng ảo, router, floating IP, SNAT ra Internet)
#   1c. Horizon (GUI) + Keystone/Nova/Neutron/Glance REST API
# Tự nhận diện kiến trúc CPU (arm64 trên Apple Silicon / x86_64) và KVM.
# =============================================================================
set -euo pipefail

PROJECT_DIR=$(cd "$(dirname "$0")/.." && pwd)
DEVSTACK_BRANCH=${DEVSTACK_BRANCH:-stable/2025.2}
ADMIN_PASSWORD=${ADMIN_PASSWORD:-secret}
HOST_IP=${HOST_IP:-$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')}
ARCH=$(uname -m)

# --- Chọn chế độ ảo hóa cho Nova -------------------------------------------
if [ -e /dev/kvm ]; then
  LIBVIRT_TYPE=kvm
  CPU_BLOCK=""
else
  # Không có nested virtualization (VD: Apple M1/M2) -> QEMU giả lập (TCG), chậm hơn nhưng chạy được
  LIBVIRT_TYPE=qemu
  if [ "$ARCH" = "aarch64" ]; then
    CPU_BLOCK=$'cpu_mode = custom\ncpu_models = cortex-a72'
  else
    CPU_BLOCK='cpu_mode = none'
  fi
fi
echo "[i] HOST_IP=$HOST_IP ARCH=$ARCH LIBVIRT_TYPE=$LIBVIRT_TYPE BRANCH=$DEVSTACK_BRANCH"

# --- Gói phụ thuộc -----------------------------------------------------------
sudo apt-get update
sudo apt-get install -y git crudini python3-venv curl
[ "$ARCH" = "aarch64" ] && sudo apt-get install -y qemu-efi-aarch64   # firmware UEFI cho VM arm64

# --- User 'stack' theo khuyến nghị của DevStack -----------------------------
if ! id stack >/dev/null 2>&1; then
  sudo useradd -s /bin/bash -d /opt/stack -m stack
  sudo chmod +x /opt/stack
  echo "stack ALL=(ALL) NOPASSWD: ALL" | sudo tee /etc/sudoers.d/stack >/dev/null
fi

if [ ! -d /opt/stack/devstack ]; then
  sudo -u stack -H git clone -b "$DEVSTACK_BRANCH" https://opendev.org/openstack/devstack /opt/stack/devstack
fi

# --- Nova vendordata: file JSON chứa script cài agent giám sát (Công việc 2a) ---
bash "$PROJECT_DIR/infra/update-vendordata.sh" --no-restart

# --- local.conf --------------------------------------------------------------
sudo -u stack tee /opt/stack/devstack/local.conf >/dev/null <<EOF
[[local|localrc]]
ADMIN_PASSWORD=$ADMIN_PASSWORD
DATABASE_PASSWORD=\$ADMIN_PASSWORD
RABBIT_PASSWORD=\$ADMIN_PASSWORD
SERVICE_PASSWORD=\$ADMIN_PASSWORD
HOST_IP=$HOST_IP
LIBVIRT_TYPE=$LIBVIRT_TYPE

# Mạng: private 10.0.0.0/24 (tenant) -> router1 -> public 172.24.4.0/24 (floating IP)
FIXED_RANGE=10.0.0.0/24
FLOATING_RANGE=172.24.4.0/24
PUBLIC_NETWORK_GATEWAY=172.24.4.1

# Tiết kiệm tài nguyên laptop: tắt Cinder (block storage) và Tempest
disable_service c-api c-sch c-vol c-bak tempest

LOGFILE=\$DEST/logs/stack.sh.log
LOG_COLOR=False

[[post-config|\$NOVA_CONF]]
[api]
vendordata_providers = StaticJSON
vendordata_jsonfile_path = /etc/nova/vendor_data.json

[[post-config|\$NOVA_CPU_CONF]]
[api]
vendordata_providers = StaticJSON
vendordata_jsonfile_path = /etc/nova/vendor_data.json
[DEFAULT]
# Luôn gắn config drive (ổ nhãn config-2 chứa metadata + vendordata). Trên arm64, cloud-init
# không nhận diện được OpenStack qua DMI nên sẽ tự tắt nếu chỉ dựa vào metadata service.
force_config_drive = True
[libvirt]
$CPU_BLOCK
EOF

echo "[+] Chạy stack.sh (30-60 phút). Log: /opt/stack/logs/stack.sh.log"
sudo -u stack -H bash -c 'cd /opt/stack/devstack && ./stack.sh'

cat <<EOF

=====================================================================
 DevStack đã cài xong.
   Horizon : http://$HOST_IP/dashboard   (admin / $ADMIN_PASSWORD hoặc demo / $ADMIN_PASSWORD)
   Keystone: http://$HOST_IP/identity/v3
 Bước tiếp theo: ./infra/02-post-install.sh
=====================================================================
EOF
