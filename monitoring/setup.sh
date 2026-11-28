#!/usr/bin/env bash
# =============================================================================
# [CHẠY BÊN TRONG VM] — Công việc 2: dựng Prometheus + Grafana + nginx LB bằng Docker
# =============================================================================
set -euo pipefail
DIR=$(cd "$(dirname "$0")" && pwd)
export ADMIN_PASSWORD=${ADMIN_PASSWORD:-secret}
export HOST_IP=${HOST_IP:-$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')}

if ! command -v docker >/dev/null 2>&1; then
  sudo apt-get update
  sudo apt-get install -y docker.io docker-compose-v2 gettext-base
fi
sudo usermod -aG docker "$USER" || true

# Docker đặt FORWARD policy = DROP -> chặn traffic của VM OpenStack ra Internet.
# Thêm ACCEPT vào chain DOCKER-USER (và giữ sau mỗi lần docker restart).
sudo tee /etc/systemd/system/docker-user-accept.service >/dev/null <<'EOF'
[Unit]
Description=Allow forwarded traffic (OpenStack VMs) through Docker FORWARD chain
After=docker.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'iptables -C DOCKER-USER -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER -j ACCEPT'

[Install]
WantedBy=multi-user.target docker.service
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now docker docker-user-accept
sudo systemctl restart docker-user-accept

mkdir -p "$DIR/prometheus/generated" "$DIR/lb/dynamic"
envsubst '${HOST_IP} ${ADMIN_PASSWORD}' < "$DIR/prometheus/prometheus.yml.tmpl" > "$DIR/prometheus/generated/prometheus.yml"

if [ ! -f "$DIR/lb/dynamic/upstreams.conf" ]; then
  printf 'upstream webapp {\n    server 127.0.0.1:1; # placeholder - autoscaler sẽ ghi đè\n}\n' > "$DIR/lb/dynamic/upstreams.conf"
fi

sudo docker compose -f "$DIR/docker-compose.yml" up -d
sleep 3
curl -s -X POST http://127.0.0.1:9090/-/reload || true   # nạp lại cấu hình nếu Prometheus đã chạy từ trước
sudo docker compose -f "$DIR/docker-compose.yml" ps

cat <<EOF

=====================================================================
 Prometheus : http://$HOST_IP:9090   (Status > Targets: job openstack-vms)
 Grafana    : http://$HOST_IP:3000   (admin / admin) -> dashboard "OpenStack Autoscaling"
 Load bal.  : http://$HOST_IP:8088
 Bước tiếp theo: ./autoscaler/install.sh
=====================================================================
EOF
