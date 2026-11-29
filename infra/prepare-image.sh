#!/usr/bin/env bash
# =============================================================================
# Chuẩn bị Ubuntu cloud image trước khi upload lên Glance:
#   thêm tham số kernel net.ifnames=0 để card mạng luôn tên "eth0".
#
# Lý do: khi VM chạy bằng QEMU giả lập (không KVM), boot rất chậm và udev đổi tên
# eth0 -> enp3s0 SAU KHI cloud-init đã sinh cấu hình netplan cho "eth0"
# => systemd-networkd không bật card nào, VM không có mạng ở lần boot đầu.
#
# Cách dùng: prepare-image.sh <image-gốc> <image-đầu-ra>
# =============================================================================
set -euo pipefail
IN=${1:?thiếu image gốc}
OUT=${2:?thiếu image đầu ra}
DEV=/dev/nbd1
MNT=/mnt/prep-image

cp "$IN" "$OUT"
sudo modprobe nbd max_part=8
sudo qemu-nbd --connect="$DEV" "$OUT"
trap 'sudo umount "$MNT" 2>/dev/null || true; sudo qemu-nbd --disconnect "$DEV" >/dev/null' EXIT
sudo partprobe "$DEV" 2>/dev/null || true
sudo udevadm settle
for _ in $(seq 1 15); do [ -e "${DEV}p1" ] && break; sleep 1; done   # chờ udev tạo node phân vùng
sudo mkdir -p "$MNT"

patched=0
for p in "${DEV}"p*; do
  sudo mount "$p" "$MNT" 2>/dev/null || continue
  for cfg in "$MNT/grub/grub.cfg" "$MNT/boot/grub/grub.cfg"; do
    if sudo test -f "$cfg"; then
      sudo sed -i -E '/^\s*linux\s/ {/net\.ifnames=0/! s/$/ net.ifnames=0/}' "$cfg"
      echo "[✓] Đã thêm net.ifnames=0 vào $(basename "$p"):${cfg#"$MNT"}"
      patched=1
    fi
  done
  # giữ tham số khi gói grub được cập nhật và grub.cfg bị sinh lại
  if sudo test -d "$MNT/etc/default"; then
    sudo mkdir -p "$MNT/etc/default/grub.d"
    echo 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT net.ifnames=0"' \
      | sudo tee "$MNT/etc/default/grub.d/99-net-ifnames.cfg" >/dev/null
  fi
  # "Golden image" cho autoscaling: tắt các tác vụ nền tốn CPU ở lần boot đầu / chạy ngẫu nhiên
  # (snapd seeding, apt tự cập nhật). Dưới CPU giả lập chúng đẩy CPU VM mới lên ~100% vài phút
  # -> autoscaler tưởng là tải thật và scale out sai. (mask = symlink unit tới /dev/null)
  if sudo test -d "$MNT/etc/systemd/system"; then
    for unit in snapd.service snapd.socket snapd.seeded.service snapd.apparmor.service \
                unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer \
                motd-news.timer man-db.timer fwupd-refresh.timer; do
      sudo ln -sfn /dev/null "$MNT/etc/systemd/system/$unit"
    done
    echo "[✓] Đã tắt snapd, unattended-upgrades, apt timers trong image"
  fi
  sudo umount "$MNT"
done

[ "$patched" = 1 ] || { echo "[x] Không tìm thấy grub.cfg trong image"; exit 1; }
echo "[✓] Image đã sẵn sàng: $OUT"
