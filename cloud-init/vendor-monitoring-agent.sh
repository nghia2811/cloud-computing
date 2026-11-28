#!/bin/bash
# =============================================================================
# Vendor-data script (Công việc 2a)
# Nova inject script này vào MỌI máy ảo qua metadata service (vendor_data.json).
# cloud-init chạy nó ở lần boot đầu -> cài Prometheus node_exporter (port 9100)
# mà người dùng không cần thao tác gì. Chạy độc lập với user-data của người dùng.
# Log: /var/log/monitoring-agent-install.log
# =============================================================================
set -u
NE_VERSION=1.8.2
LOG=/var/log/monitoring-agent-install.log
exec >>"$LOG" 2>&1
echo "[$(date -Is)] monitoring agent install start"

if systemctl is-active --quiet node_exporter || systemctl is-active --quiet prometheus-node-exporter; then
  echo "node_exporter already running"; exit 0
fi

case "$(uname -m)" in
  aarch64) ARCH=arm64 ;;
  x86_64)  ARCH=amd64 ;;
  armv7l)  ARCH=armv7 ;;
  *)       ARCH="" ;;
esac

download() {  # download <url> <file> — dùng curl / wget / python3 tuỳ cái nào có trong image
  if command -v curl >/dev/null; then curl -fsSL --connect-timeout 15 -o "$2" "$1"
  elif command -v wget >/dev/null; then wget -q -T 15 -O "$2" "$1"
  else python3 -c 'import sys,urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "$1" "$2"
  fi
}

install_binary() {
  [ -n "$ARCH" ] || return 1
  local name="node_exporter-${NE_VERSION}.linux-${ARCH}"
  local url="https://github.com/prometheus/node_exporter/releases/download/v${NE_VERSION}/${name}.tar.gz"
  for i in 1 2 3 4 5 6; do
    download "$url" /tmp/ne.tgz && break
    echo "download attempt $i failed, retry in 10s"; sleep 10
  done
  [ -s /tmp/ne.tgz ] || return 1
  tar -xzf /tmp/ne.tgz -C /tmp || return 1
  install -m 0755 "/tmp/${name}/node_exporter" /usr/local/bin/node_exporter || return 1
  id node_exporter >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin node_exporter
  cat >/etc/systemd/system/node_exporter.service <<'EOF'
[Unit]
Description=Prometheus Node Exporter (auto-installed by OpenStack vendordata)
After=network-online.target
Wants=network-online.target

[Service]
User=node_exporter
ExecStart=/usr/local/bin/node_exporter --web.listen-address=:9100
Restart=always

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload && systemctl enable --now node_exporter
}

install_apt() {
  command -v apt-get >/dev/null || return 1
  apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y prometheus-node-exporter \
    && systemctl enable --now prometheus-node-exporter
}

if install_binary || install_apt; then
  echo "[$(date -Is)] node_exporter installed OK"
else
  echo "[$(date -Is)] node_exporter install FAILED"; exit 1
fi
