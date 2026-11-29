#!/usr/bin/env bash
# =============================================================================
# Giới hạn bộ nhớ đệm dịch lệnh (translation cache) của QEMU khi giả lập CPU (TCG).
#
# Lý do: không có KVM (VD Apple M1), QEMU cấp ~1GB translation cache cho MỖI VM.
# Đo thực tế: VM 1GB RAM -> tiến trình QEMU chiếm ~1.8GB. 3 VM làm cạn RAM của
# VM DevStack -> nginx/Prometheus/Nova chậm hẳn, autoscaler đọc dữ liệu cũ.
#
# Nova không cho cấu hình tham số này, nên ta thay /usr/bin/qemu-system-<arch> bằng
# một wrapper đổi "-accel tcg" thành "-accel tcg,tb-size=<MB>" (dpkg-divert giữ
# wrapper qua các lần apt upgrade). Chỉ cần khi không có /dev/kvm.
# =============================================================================
set -euo pipefail
TB_SIZE=${TB_SIZE:-256}

if [ -e /dev/kvm ]; then
  echo "[i] Có KVM, không cần giới hạn TCG translation cache"; exit 0
fi

case "$(uname -m)" in
  aarch64) BIN=/usr/bin/qemu-system-aarch64 ;;
  x86_64)  BIN=/usr/bin/qemu-system-x86_64 ;;
  *) echo "[x] Kiến trúc không hỗ trợ"; exit 1 ;;
esac
REAL=$BIN.real

if [ ! -e "$REAL" ]; then
  sudo dpkg-divert --add --rename --divert "$REAL" "$BIN"
fi

sudo tee "$BIN" >/dev/null <<EOF
#!/bin/sh
# Wrapper do infra/tune-qemu-tcg.sh tạo: giới hạn TCG translation cache = ${TB_SIZE}MB
prev=
for a; do
  shift
  if [ "\$prev" = "-accel" ] && [ "\$a" = "tcg" ]; then a="tcg,tb-size=${TB_SIZE}"; fi
  set -- "\$@" "\$a"
  prev=\$a
done
exec $REAL "\$@"
EOF
sudo chmod 755 "$BIN"

# AppArmor: profile của từng VM (libvirt-<uuid>) phải được phép chạy shell và binary thật
LOCAL=/etc/apparmor.d/local/abstractions/libvirt-qemu
sudo mkdir -p "$(dirname "$LOCAL")"
sudo touch "$LOCAL"
for rule in "/usr/bin/dash rmix," "$REAL rmix,"; do
  sudo grep -qxF "  $rule" "$LOCAL" || echo "  $rule" | sudo tee -a "$LOCAL" >/dev/null
done
sudo systemctl reload apparmor 2>/dev/null || true
sudo systemctl restart libvirtd
echo "[✓] QEMU TCG tb-size=${TB_SIZE}MB (áp dụng cho VM tạo mới)"
