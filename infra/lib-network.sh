#!/usr/bin/env bash
# Hàm dùng chung: đảm bảo máy ảo trong OpenStack đi được ra Internet (Công việc 1b).
# Luồng: VM (10.0.0.x) --SNAT router1 (OVN)--> 172.24.4.x --br-ex--> host --MASQUERADE--> Internet

FLOATING_RANGE=${FLOATING_RANGE:-172.24.4.0/24}
PUBLIC_GW_CIDR=${PUBLIC_GW_CIDR:-172.24.4.1/24}

ensure_external_network() {
  local ext_if
  ext_if=$(ip -4 route show default | awk '{print $5; exit}')

  # br-ex phải có IP gateway của public network (mất sau khi reboot)
  if ip link show br-ex >/dev/null 2>&1; then
    sudo ip link set br-ex up
    ip -4 addr show br-ex | grep -q "${PUBLIC_GW_CIDR%/*}/" || sudo ip addr add "$PUBLIC_GW_CIDR" dev br-ex
  fi

  sudo sysctl -qw net.ipv4.ip_forward=1
  sudo iptables -t nat -C POSTROUTING -s "$FLOATING_RANGE" -o "$ext_if" -j MASQUERADE 2>/dev/null \
    || sudo iptables -t nat -A POSTROUTING -s "$FLOATING_RANGE" -o "$ext_if" -j MASQUERADE
  sudo iptables -C FORWARD -s "$FLOATING_RANGE" -j ACCEPT 2>/dev/null || sudo iptables -I FORWARD -s "$FLOATING_RANGE" -j ACCEPT
  sudo iptables -C FORWARD -d "$FLOATING_RANGE" -j ACCEPT 2>/dev/null || sudo iptables -I FORWARD -d "$FLOATING_RANGE" -j ACCEPT
  echo "[✓] NAT $FLOATING_RANGE -> $ext_if đã sẵn sàng"
}
