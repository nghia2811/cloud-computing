# Kịch bản demo (≈ 30-40 phút)

Chuẩn bị trước buổi demo: hệ thống đã cài xong và autoscaler đang chạy với 1 VM `web-*` đã ACTIVE.
Mở sẵn các tab: Horizon, Grafana (dashboard *OpenStack Autoscaling*), Prometheus Targets, và một terminal
chạy `journalctl -u autoscaler -f`.

> Trên M1, mỗi VM boot mất 3-6 phút. Bước 2 nên tạo VM trước rồi trình bày trong lúc chờ.

## Công việc 1 — IaaS

| # | Thao tác | Bằng chứng |
|---|---|---|
| 1a | Horizon → Project → Compute → Instances → **Launch Instance** (image `ubuntu-24.04-minimal`, flavor `m1.autoscale`, network `private`, SG `autoscale-sg`, key `demo-key`) | VM chuyển sang ACTIVE, xem console |
| 1b | Network → Network Topology: `private` – `router1` – `public`. SSH vào VM: `ssh ubuntu@<FIP> 'curl -sI https://www.google.com \| head -1; getent hosts ubuntu.com'` | HTTP ra Internet thành công (image minimal không có ping) |
| 1c-GUI | Horizon (các bước ở trên) | — |
| 1c-API | `./scripts/api-demo.sh <IP> list`, rồi `create api-vm`, rồi `delete <id>` | Gọi REST Keystone/Nova/Glance/Neutron bằng curl |
| 1c-CLI/SDK | `openstack --os-cloud devstack server list`; autoscaler dùng openstacksdk | — |

## Công việc 2 — Giám sát

| # | Thao tác | Bằng chứng |
|---|---|---|
| 2a | Giải thích: người dùng **không** truyền user-data nào ở bước 1a. Vào VM: `systemctl status node_exporter`, `cat /var/log/monitoring-agent-install.log`, `curl -s http://169.254.169.254/openstack/latest/vendor_data.json \| head` | node_exporter được cài tự động nhờ Nova vendordata |
| 2b | Prometheus → Status → **Targets**: VM vừa tạo tự xuất hiện trong job `openstack-vms` (≤ 30s sau khi có FIP). Grafana → panel "CPU từng VM" có thêm series mới | Không sửa cấu hình Prometheus. Có thể mở `monitoring/prometheus/prometheus.yml.tmpl` để chỉ ra rằng không có IP nào được khai báo cứng |

Mẹo: xoá VM ở bước 1a và chỉ ra target biến mất khỏi Prometheus.

## Công việc 3 — Đợt đăng nhập giờ cao điểm + Autoscale

0. Giới thiệu bài toán: Auth API băm mật khẩu bằng Argon2id (cố ý tốn CPU và RAM), nên mỗi lượt đăng nhập tốn tài nguyên. Gọi thử:
   ```bash
   curl -X POST http://<IP>:8088/login -H 'Content-Type: application/json' \
        -d '{"username":"sv00001","password":"P@ss-sv00001"}'   # -> access_token, refresh_token, hash_ms
   curl http://<IP>:8088/profile -H "Authorization: Bearer <access_token>"   # -> thông tin sinh viên
   curl http://<IP>:8088/.well-known/jwks.json                            # -> khoá công khai Ed25519
   ```
   Dán `access_token` vào https://jwt.io để chỉ ra header `alg=EdDSA`, `kid`, `typ=at+jwt` và các claim `iss/aud/exp/sid`.
   Chống dò mật khẩu: gọi `/login` sai mật khẩu 5 lần cho `sv00002`, lần thứ 6 nhận **429**; mở khoá bằng `sudo authctl unlock sv00002`.
   Xoay vòng refresh token: gọi `POST /token/refresh` hai lần với **cùng** `refresh_token`; lần 2 bị 401 và cả phiên bị thu hồi.
1. Trình bày `autoscaler/config.yaml`: min=1, max=3, ngưỡng 80% / 20%.
2. Trên laptop (**cắm sạc, không gập máy**): `GUI=1 ./loadtest/run-jmeter.sh <IP>` (GUI để thấy rõ) hoặc chạy chế độ CLI.
   Mỗi người dùng ảo: chọn user ngẫu nhiên → `POST /login` → `GET /profile`; 5% nhập sai mật khẩu (401, hợp lệ).
3. **Phút 0-3** (ngoài giờ cao điểm, 2 người dùng): CPU nhóm thấp.
4. **Phút 3+** (giờ cao điểm, 20 người dùng đăng nhập liên tục): CPU nhóm vượt 80%. Log autoscaler hiện `▲ SCALE OUT: tạo VM web-...`.
   Horizon hiện thêm VM; Grafana: "Số VM" tăng lên 2, rồi 3 nếu CPU vẫn cao.
5. VM mới boot xong → tự cài node_exporter → Prometheus tự phát hiện → autoscaler đưa VM đó vào LB.
   Gọi `/login` nhiều lần sẽ thấy `host` đổi giữa các VM. Token lấy từ VM này dùng được với `/profile` trên VM khác (VM không giữ trạng thái, phiên nằm trong Redis dùng chung).
6. **Hết giờ cao điểm**: CPU ≤ 20% → `▼ SCALE IN: xoá VM ...`, số VM giảm dần về 1 (min). Người đã đăng nhập không bị mất phiên.
7. Kết thúc: mở báo cáo HTML của JMeter (`loadtest/results/<time>/report/index.html`) và chụp màn hình Grafana cho cả quá trình.

## Ảnh chụp cần có trong báo cáo

- [ ] Horizon: danh sách Instances, Network Topology
- [ ] Terminal: curl ra Internet từ trong VM
- [ ] Gọi `/login` và `/profile` thành công qua load balancer; JWT giải mã trên jwt.io (header EdDSA)
- [ ] Khoá tài khoản sau 5 lần sai (429) và kết quả `sudo authctl status`
- [ ] Kết quả `api-demo.sh`
- [ ] Prometheus Targets (job openstack-vms) và Service Discovery
- [ ] Log cài agent trong VM
- [ ] Grafana: CPU nhóm có đường ngưỡng 80/20 và số VM thay đổi theo thời gian
- [ ] Log autoscaler có các dòng SCALE OUT / SCALE IN
- [ ] Báo cáo JMeter (throughput, response time)
