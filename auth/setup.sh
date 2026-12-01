#!/usr/bin/env bash
# =============================================================================
# [CHẠY BÊN TRONG VM DEVSTACK, sau monitoring/setup.sh]
# Kho xác thực dùng chung cho nhóm VM Auth API: Redis 7 (Docker, ACL).
#   - Sinh mật khẩu Redis ngẫu nhiên (không nằm trong git) vào /etc/auth-api/
#   - Tài khoản Redis "authapi" cho VM: chỉ được đọc/ghi các key cần thiết,
#     chỉ đọc khoá ký; tài khoản "admin" chỉ dùng trên máy DevStack.
#   - Tạo khoá ký JWT Ed25519 (nếu chưa có) và sinh tài khoản demo (Argon2id)
# Idempotent: chạy lại không đổi mật khẩu, không băm lại user đã có.
#
# Tuỳ chỉnh: SEED_USERS=5000 LEGACY_PCT=20 ARGON2_TIME_COST=2 ARGON2_MEMORY_KIB=19456
#            ARGON2_PARALLELISM=1 FORCE_RESEED=1 ./auth/setup.sh
# Tham số Argon2id mặc định:
#   - Có KVM: theo OWASP (m=19 MiB, t=2, p=1) ~20-30 ms/lượt trên CPU thật.
#   - Không KVM (QEMU-TCG, ví dụ Apple Silicon): CPU giả lập chậm ~60 lần, nên dùng "hồ sơ lab"
#     m=7 MiB, t=1 (~3-5 ms trên CPU thật, ~150-300 ms trong VM giả lập), giữ thời gian xử lý
#     mỗi lượt đăng nhập tương đương hệ thống thật. Đo lại trong VM:
#     ssh ubuntu@<FIP> 'python3 /opt/webapp/app.py --benchmark'
#   Đổi tham số: chạy lại với FORCE_RESEED=1 (băm lại toàn bộ), rồi restart autoscaler.
# =============================================================================
set -euo pipefail
DIR=$(cd "$(dirname "$0")" && pwd)
ETC=/etc/auth-api
VENV=/opt/auth-tools/venv
HOST_IP=${HOST_IP:-$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')}
STORE_IP=${STORE_IP:-172.24.4.1}   # br-ex: VM trong OpenStack tới máy DevStack qua địa chỉ này
SEED_USERS=${SEED_USERS:-5000}
LEGACY_PCT=${LEGACY_PCT:-0}
if [ -e /dev/kvm ]; then DEF_T=2; DEF_M=19456; else DEF_T=1; DEF_M=7168; fi
ARGON2_TIME_COST=${ARGON2_TIME_COST:-$DEF_T}
ARGON2_MEMORY_KIB=${ARGON2_MEMORY_KIB:-$DEF_M}
ARGON2_PARALLELISM=${ARGON2_PARALLELISM:-1}

echo "== Bí mật (/etc/auth-api, chỉ root đọc được) =="
sudo install -d -m 700 "$ETC"
if ! sudo test -s "$ETC/secrets.env"; then
  printf 'ADMIN_PASS=%s\nAPP_PASS=%s\n' "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" \
    | sudo tee "$ETC/secrets.env" >/dev/null
  sudo chmod 600 "$ETC/secrets.env"
  echo "[✓] Đã sinh mật khẩu Redis mới"
fi
eval "$(sudo cat "$ETC/secrets.env")"
sha() { printf '%s' "$1" | sha256sum | cut -d' ' -f1; }

# File cấu hình chỉ chứa SHA-256 của mật khẩu (cú pháp "#<hash>" của Redis ACL)
sudo tee "$ETC/redis.conf" >/dev/null <<EOF
# Sinh tự động bởi auth/setup.sh - không sửa tay
bind 0.0.0.0
port 6379
protected-mode yes
appendonly yes
appendfsync everysec
maxmemory 256mb
maxmemory-policy noeviction
user default off
user admin on #$(sha "$ADMIN_PASS") ~* &* +@all
user authapi on #$(sha "$APP_PASS") resetkeys ~user:* ~fail:* ~lock:* ~rt:* ~sess:* %R~auth:keys -@all +ping +get +set +getdel +del +incr +exists +ttl
EOF
sudo chmod 644 "$ETC/redis.conf"

sudo tee "$ETC/admin.env" >/dev/null <<EOF
AUTH_REDIS_ADMIN_URL=redis://admin:$ADMIN_PASS@127.0.0.1:6379/0
EOF
# Cấu hình bơm vào user-data của VM Auth API (autoscaler đọc file này)
sudo tee "$ETC/vm.env" >/dev/null <<EOF
AUTH_REDIS_URL=redis://authapi:$APP_PASS@$STORE_IP:6379/0
AUTH_ISSUER=http://$HOST_IP:8088
ARGON2_TIME_COST=$ARGON2_TIME_COST
ARGON2_MEMORY_KIB=$ARGON2_MEMORY_KIB
ARGON2_PARALLELISM=$ARGON2_PARALLELISM
EOF
sudo chmod 600 "$ETC/admin.env" "$ETC/vm.env"

echo "== Redis (container auth-store) =="
sudo docker compose -f "$DIR/docker-compose.yml" up -d
sudo docker restart auth-store >/dev/null   # nạp lại redis.conf nếu đã chạy từ trước
for _ in $(seq 1 30); do
  sudo docker exec -e REDISCLI_AUTH="$ADMIN_PASS" auth-store redis-cli --user admin ping 2>/dev/null \
    | grep -q PONG && break
  sleep 1
done

echo "== Công cụ quản trị (venv: argon2-cffi, redis, cryptography) =="
if [ ! -x "$VENV/bin/python" ]; then
  sudo apt-get install -y python3-venv >/dev/null
  sudo python3 -m venv "$VENV"
fi
sudo "$VENV/bin/pip" install -q -r "$DIR/requirements.txt"
sudo install -m 755 /dev/stdin /usr/local/bin/authctl <<EOF
#!/bin/sh
set -a; . $ETC/admin.env; set +a
exec $VENV/bin/python $DIR/authctl.py "\$@"
EOF

if ! sudo authctl status 2>/dev/null | grep -q 'active=[0-9]'; then
  sudo authctl rotate-key
fi
sudo authctl seed --users "$SEED_USERS" --legacy-pct "$LEGACY_PCT" \
  --time-cost "$ARGON2_TIME_COST" --memory-kib "$ARGON2_MEMORY_KIB" --parallelism "$ARGON2_PARALLELISM"
sudo authctl status

cat <<EOF

=====================================================================
 Kho xác thực: redis://$STORE_IP:6379 (ACL user "authapi" cho VM)
 Quản trị   : sudo authctl status | unlock <user> | rotate-key | seed
 Bước tiếp theo: ./autoscaler/install.sh
 (nếu autoscaler đã chạy: sudo systemctl restart autoscaler để VM mới nhận cấu hình)
=====================================================================
EOF
