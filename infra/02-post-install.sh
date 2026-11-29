#!/usr/bin/env bash
# =============================================================================
# [CHẠY BÊN TRONG VM, sau 01-install-devstack.sh]
# Chuẩn bị tài nguyên OpenStack cho demo:
#   - NAT/forward để VM ra Internet + DNS cho private subnet (1b)
#   - Image Ubuntu cloud (có cloud-init), flavor nhỏ, security group, keypair
#   - Bật Nova vendordata (2a)
# Script idempotent: chạy lại nhiều lần không sao.
# =============================================================================
set -euo pipefail
PROJECT_DIR=$(cd "$(dirname "$0")/.." && pwd)
export PATH=/opt/stack/data/venv/bin:$PATH
source "$PROJECT_DIR/infra/lib-network.sh"

ARCH=$(uname -m); [ "$ARCH" = "aarch64" ] && IMG_ARCH=arm64 || IMG_ARCH=amd64
IMG_NAME=${IMG_NAME:-ubuntu-24.04-minimal}
IMG_URL=${IMG_URL:-https://cloud-images.ubuntu.com/minimal/releases/noble/release/ubuntu-24.04-minimal-cloudimg-${IMG_ARCH}.img}
FLAVOR=${FLAVOR:-m1.autoscale}
SG=${SG:-autoscale-sg}
KEY=${KEY:-demo-key}

sudo chmod 644 /etc/openstack/clouds.yaml   # cho phép user ubuntu/root dùng clouds.yaml (môi trường lab)
OSA="openstack --os-cloud devstack-admin"
OSD="openstack --os-cloud devstack"          # user demo / project demo
try() { "$@" >/dev/null 2>&1 || true; }

echo "== 1b. Mạng ra Internet =="
ensure_external_network
$OSA subnet set --no-dns-nameservers --dns-nameserver 8.8.8.8 --dns-nameserver 1.1.1.1 private-subnet
echo "[✓] DNS cho private-subnet: 8.8.8.8, 1.1.1.1"

echo "== Flavor =="
$OSA flavor show "$FLAVOR" >/dev/null 2>&1 || $OSA flavor create --public --vcpus 1 --ram 1024 --disk 6 "$FLAVOR"

echo "== Image $IMG_NAME ($IMG_ARCH) =="
if ! $OSA image show "$IMG_NAME" >/dev/null 2>&1; then
  mkdir -p ~/images
  [ -s ~/images/"$IMG_NAME".orig.img ] || curl -fL -o ~/images/"$IMG_NAME".orig.img "$IMG_URL"
  bash "$PROJECT_DIR/infra/prepare-image.sh" ~/images/"$IMG_NAME".orig.img ~/images/"$IMG_NAME".img
  EXTRA=()
  if [ "$IMG_ARCH" = arm64 ]; then
    EXTRA=(--property hw_firmware_type=uefi --property hw_machine_type=virt
           --property hw_video_model=virtio --property architecture=aarch64)
  fi
  $OSA image create "$IMG_NAME" --public --disk-format qcow2 --container-format bare \
    --file ~/images/"$IMG_NAME".img --property os_distro=ubuntu --property os_version=24.04 "${EXTRA[@]}"
fi

echo "== Security group =="
$OSD security group show "$SG" >/dev/null 2>&1 || $OSD security group create "$SG" --description "SSH, HTTP, node_exporter, ICMP"
for grp in "$SG" default; do
  try $OSD security group rule create --proto icmp "$grp"
  for p in 22 9100; do try $OSD security group rule create --proto tcp --dst-port $p "$grp"; done
done
try $OSD security group rule create --proto tcp --dst-port 80 "$SG"

echo "== Keypair =="
[ -f ~/.ssh/id_ed25519 ] || ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519 -q
$OSD keypair show "$KEY" >/dev/null 2>&1 || $OSD keypair create --public-key ~/.ssh/id_ed25519.pub "$KEY"
sudo mkdir -p /root/.ssh && sudo cp ~/.ssh/id_ed25519* /root/.ssh/   # để autoscaler (root) cũng SSH được khi cần debug

echo "== 2a. Nova vendordata =="
bash "$PROJECT_DIR/infra/update-vendordata.sh"

echo "== QEMU TCG (chỉ khi không có KVM) =="
bash "$PROJECT_DIR/infra/tune-qemu-tcg.sh"

HOST_IP=$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')
cat <<EOF

=====================================================================
 Hoàn tất. Kiểm tra nhanh (1a + 1b):
   openstack --os-cloud devstack server create --image $IMG_NAME --flavor $FLAVOR \\
     --network private --security-group $SG --key-name $KEY test-vm
   openstack --os-cloud devstack floating ip create public
   openstack --os-cloud devstack server add floating ip test-vm <FIP>
   ssh ubuntu@<FIP> 'curl -sI https://google.com | head -1'
 Bước tiếp theo: ./monitoring/setup.sh
 Horizon: http://$HOST_IP/dashboard
=====================================================================
EOF
