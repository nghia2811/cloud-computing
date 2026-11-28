#!/usr/bin/env bash
# =============================================================================
# Công việc 1c — Điều khiển IaaS qua REST API thuần (curl), không dùng CLI/SDK.
# Chạy được từ máy host hoặc trong VM.
#   ./scripts/api-demo.sh <HOST_IP> list
#   ./scripts/api-demo.sh <HOST_IP> create <tên-vm>
#   ./scripts/api-demo.sh <HOST_IP> delete <server-id>
# =============================================================================
set -euo pipefail
HOST=${1:?Cách dùng: $0 <HOST_IP> list|create <name>|delete <id>}
ACTION=${2:-list}
USER_NAME=${OS_USERNAME:-demo}
PROJECT=${OS_PROJECT_NAME:-demo}
PASSWORD=${OS_PASSWORD:-secret}
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT

echo "== 1. Keystone: POST /identity/v3/auth/tokens (user=$USER_NAME project=$PROJECT)"
curl -s -D "$TMP/h" -o "$TMP/token.json" -H "Content-Type: application/json" \
  "http://$HOST/identity/v3/auth/tokens" -d @- <<EOF
{"auth":{"identity":{"methods":["password"],"password":{"user":{"name":"$USER_NAME","domain":{"id":"default"},"password":"$PASSWORD"}}},
 "scope":{"project":{"name":"$PROJECT","domain":{"id":"default"}}}}}
EOF
TOKEN=$(awk 'tolower($1)=="x-subject-token:" {print $2}' "$TMP/h" | tr -d '\r')
[ -n "$TOKEN" ] || { echo "Xác thực thất bại"; cat "$TMP/token.json"; exit 1; }
echo "   token = ${TOKEN:0:20}..."

endpoint() {  # lấy URL public của service từ service catalog trong token
  python3 -c '
import json,sys
cat=json.load(open(sys.argv[1]))["token"]["catalog"]
print(next(e["url"] for s in cat if s["type"]==sys.argv[2] for e in s["endpoints"] if e["interface"]=="public"))' "$TMP/token.json" "$1"
}
NOVA=$(endpoint compute); GLANCE=$(endpoint image); NEUTRON=$(endpoint network)
echo "   compute=$NOVA  image=$GLANCE  network=$NEUTRON"
api() { curl -s -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" "$@"; }

case "$ACTION" in
  list)
    echo "== 2. Nova: GET /servers/detail"
    api "$NOVA/servers/detail" | python3 -c '
import json,sys
for s in json.load(sys.stdin)["servers"]:
    ips=[a["addr"] for n in s["addresses"].values() for a in n]
    print("  ", s["id"], s["name"].ljust(20), s["status"].ljust(8), ",".join(ips), "meta=%s" % s["metadata"])'
    echo "== 3. Glance: GET /v2/images"
    api "$GLANCE/v2/images" | python3 -c 'import json,sys; [print("  ",i["id"],i["name"]) for i in json.load(sys.stdin)["images"]]'
    echo "== 4. Neutron: GET /v2.0/networks"
    api "$NEUTRON/v2.0/networks" | python3 -c 'import json,sys; [print("  ",n["id"],n["name"],n["subnets"]) for n in json.load(sys.stdin)["networks"]]'
    ;;
  create)
    NAME=${3:?thiếu tên VM}
    IMG=$(api "$GLANCE/v2/images?name=ubuntu-24.04-minimal" | python3 -c 'import json,sys; print(json.load(sys.stdin)["images"][0]["id"])')
    FLV=$(api "$NOVA/flavors" | python3 -c 'import json,sys; print(next(f["id"] for f in json.load(sys.stdin)["flavors"] if f["name"]=="m1.autoscale"))')
    NET=$(api "$NEUTRON/v2.0/networks?name=private" | python3 -c 'import json,sys; print(json.load(sys.stdin)["networks"][0]["id"])')
    echo "== 2. Nova: POST /servers  name=$NAME image=$IMG flavor=$FLV net=$NET"
    api -X POST "$NOVA/servers" -d "{\"server\":{\"name\":\"$NAME\",\"imageRef\":\"$IMG\",\"flavorRef\":\"$FLV\",
      \"networks\":[{\"uuid\":\"$NET\"}],\"security_groups\":[{\"name\":\"autoscale-sg\"}],\"key_name\":\"demo-key\"}}" \
      | python3 -m json.tool
    ;;
  delete)
    ID=${3:?thiếu server id}
    echo "== 2. Nova: DELETE /servers/$ID"
    api -X DELETE -o /dev/null -w "   HTTP %{http_code}\n" "$NOVA/servers/$ID"
    ;;
  *) echo "Action không hợp lệ: $ACTION"; exit 1 ;;
esac
