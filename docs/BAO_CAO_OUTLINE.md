# Khung báo cáo (10-15 trang)

**Tên đề tài:** Xây dựng đám mây riêng OpenStack tự co giãn cho dịch vụ xác thực người dùng chịu tải đột biến giờ cao điểm

> Lưu ý của đề: **không copy mã nguồn vào báo cáo**. Dùng sơ đồ, bảng, ảnh chụp màn hình, và mô tả
> chức năng bằng lời. Mọi mã nguồn hay thư viện tham khảo phải được liệt kê ở mục 5.

## 1. Mô tả bài toán (≈1-1.5 trang)
- Bối cảnh: đợt đăng nhập ồ ạt giờ cao điểm (mở cổng đăng ký học phần, flash sale, công bố điểm).
  Đăng nhập phải băm mật khẩu bằng Argon2id, một việc cố ý tốn CPU và RAM, nên dịch vụ xác thực là điểm nghẽn.
- Vấn đề: cấp cố định nhiều máy thì lãng phí ngoài giờ cao điểm, cấp ít thì quá tải. Cần co giãn tự động.
- Ánh xạ sang yêu cầu đề bài: 3 công việc và các yêu cầu 1a-1c, 2a-2b, 3a-3b.
- Môi trường: cấu hình laptop, hệ điều hành, giới hạn (ví dụ: Apple Silicon không có nested virtualization nên phải dùng QEMU/TCG).

## 2. Giải pháp (≈6-8 trang)
### 2.1 Kiến trúc tổng thể
- Sơ đồ kiến trúc (vẽ lại từ README), luồng mạng, luồng dữ liệu giám sát, luồng điều khiển autoscale.
- Bảng lựa chọn công nghệ và lý do (OpenStack so với CloudStack/OpenNebula; Prometheus so với Zabbix; mô hình pull + service discovery).

### 2.2 Công việc 1 — IaaS OpenStack
- Các thành phần: Keystone, Nova, Neutron (OVN), Glance, Placement, Horizon. Vai trò của từng thành phần.
- 1a: luồng tạo VM (Horizon/API → Nova → Placement → nova-compute → libvirt/QEMU).
- 1b: mạng private 10.0.0.0/24 → router1 (SNAT) → public 172.24.4.0/24 → br-ex → NAT của host → Internet. Floating IP. DNS.
- 1c: GUI Horizon; REST API (Keystone token, service catalog, Nova/Glance/Neutron endpoint); CLI; SDK.

### 2.3 Công việc 2 — Giám sát
- 2a: cơ chế Nova **vendordata** (StaticJSON) → metadata service → cloud-init chạy vendor script → cài node_exporter.
  Áp dụng cho **mọi** VM, kể cả khi người dùng không truyền user-data, và không xung đột với user-data của người dùng.
- 2b: Prometheus `openstack_sd_configs` gọi Nova API định kỳ để tự phát hiện VM; relabel lấy floating IP và metadata `autoscale_group`.
  Autoscaler tự gắn floating IP cho VM mới. Không cần cấu hình tay.
- Grafana: các panel chính, recording rules và alert rules.

### 2.4 Công việc 3 — Tải và autoscaling
- Auth API v2 trong VM: `POST /login` (Argon2id), `POST /token/refresh`, `POST /logout`, `GET /profile`,
  `GET /.well-known/jwks.json`. Bảng so sánh bản cũ (PBKDF2 + token HMAC tự chế) với bản mới (xem README, mục
  *Thiết kế xác thực*), sơ đồ trình tự đăng nhập / refresh / logout.
  * Argon2id (RFC 9106) memory-hard, chuỗi PHC, băm lại khi đăng nhập để chuyển dần từ PBKDF2.
  * JWT ký Ed25519 (RFC 7519/8037/9068), `kid` + JWKS, xoay khoá; access 15 phút, refresh token xoay vòng
    và phát hiện dùng lại (RFC 9700).
  * Khoá tạm sau 5 lần sai, kiểm tra trước khi băm; user không tồn tại xử lý như user thật.
  * VM không giữ trạng thái; Redis dùng chung (ACL quyền tối thiểu) lưu user, phiên, bộ đếm, khoá ký.
  * Tham số Argon2id: OWASP trên phần cứng thật; hồ sơ lab m=7 MiB, t=1 dưới QEMU-TCG (giải thích bằng số đo
    `--benchmark`). Giới hạn số lượt băm đồng thời và trả 503 khi quá tải.
- Load balancer nginx với danh sách backend động (autoscaler cập nhật).
- Kịch bản JMeter: ngoài giờ cao điểm → giờ cao điểm → ngoài giờ cao điểm. Mỗi người dùng ảo đăng nhập rồi xem profile,
  5% sai mật khẩu (bảng tham số).
- Thuật toán autoscaler (vẽ flowchart): thu thập → so ngưỡng → đếm số lần liên tiếp → cooldown → min/max → chờ VM boot → gọi API.
  Giải thích các tham số chống dao động (flapping) và các cơ chế bổ sung rút ra từ thực nghiệm:
  * **Health check:** chỉ đưa VM vào LB khi app trả `GET /health` = 200, không chỉ dựa vào việc agent giám sát đã chạy.
  * **Instance warmup (120s):** VM mới chưa được tính vào CPU nhóm, tương tự AWS Auto Scaling.
  * **Golden image:** tắt snapd/apt tự cập nhật trong image để VM mới không bị CPU cao giả do tác vụ nền.
  * Hoãn scale in khi metrics bị thiếu; giữ VM trong LB khi một lần scrape lỗi.
- So sánh 2 lần chạy thử (trước và sau khi sửa): tỉ lệ lỗi, thời điểm scale, nguyên nhân sai lệch (bảng).
- Kết quả thực nghiệm: biểu đồ Grafana CPU theo số VM, bảng thời điểm scale, thời gian boot, kết quả JMeter.

### 2.5 Đánh giá và hạn chế
- Thời gian boot VM dưới TCG (~4 phút) dài hơn thời gian bắt đầu của một đợt tải đột biến, nên cần scale sớm hoặc giữ VM dự phòng.
- Một node duy nhất; chỉ scale theo CPU; Redis một bản (điểm lỗi đơn, chưa có Sentinel/Cluster); chưa có MFA và TLS ở LB.
- Các vấn đề thực tế đã gặp và cách xử lý: cloud-init trên arm64 (config drive), đổi tên card mạng (net.ifnames=0),
  QEMU-TCG tốn RAM (giới hạn tb-size), máy host ngủ khi test (caffeinate).
- Hướng phát triển: Heat AutoScalingGroup + Aodh, Octavia LBaaS, scale theo nhiều chỉ số, Prometheus Alertmanager webhook;
  MFA (TOTP/WebAuthn passkey), TLS + HSTS ở LB, khoá ký trong Barbican/Vault, Redis Sentinel.

## 3. Phân chia công việc (≈0.5 trang)

| Thành viên | MSSV | Nhiệm vụ | Tỉ lệ đóng góp |
|---|---|---|---|
| ... | ... | Cài DevStack, mạng (Công việc 1) | ..% |
| ... | ... | Prometheus, vendordata, Grafana (Công việc 2) | ..% |
| ... | ... | Autoscaler, JMeter, LB (Công việc 3) | ..% |
| ... | ... | Báo cáo, demo, kiểm thử | ..% |

## 4. Hướng dẫn cài đặt và chạy (≈2 trang)
- Yêu cầu phần cứng/phần mềm; các bước theo README (mô tả lệnh, không dán code); bảng URL/tài khoản; xử lý sự cố.

## 5. Tài liệu và mã nguồn tham khảo
Mã nguồn **do nhóm tự viết**: `infra/*.sh`, `cloud-init/*`, `monitoring/*` (cấu hình), `autoscaler/autoscaler.py`, `loadtest/auth-peak-load.jmx`, `auth/app.py` (Auth API), `auth/authctl.py`, `auth/setup.sh`, `scripts/api-demo.sh`.

Phần mềm và thư viện **sử dụng lại** (ghi rõ chức năng trong hệ thống):
1. OpenStack DevStack — script cài OpenStack all-in-one. https://opendev.org/openstack/devstack · https://docs.openstack.org/devstack/latest/
2. OpenStack (Nova, Neutron, Keystone, Glance, Horizon). https://docs.openstack.org/
3. Nova vendordata (StaticJSON). https://docs.openstack.org/nova/latest/admin/vendordata.html
4. cloud-init: vendor data, OpenStack datasource. https://cloudinit.readthedocs.io/en/latest/explanation/vendordata.html
5. Prometheus và `openstack_sd_config`. https://prometheus.io/docs/prometheus/latest/configuration/configuration/#openstack_sd_config
6. Prometheus node_exporter. https://github.com/prometheus/node_exporter
7. Grafana (provisioning datasource/dashboard). https://grafana.com/docs/grafana/latest/administration/provisioning/
8. openstacksdk — thư viện Python gọi OpenStack API trong autoscaler. https://docs.openstack.org/openstacksdk/latest/
9. prometheus_client (Python) — xuất metrics của autoscaler. https://github.com/prometheus/client_python
10. requests, PyYAML — gọi HTTP API của Prometheus và đọc cấu hình.
11. Apache JMeter — mô phỏng tải. https://jmeter.apache.org/usermanual/
12. libargon2 (cài đặt tham chiếu Argon2) và RFC 9106 — băm mật khẩu Argon2id trong Auth API. https://github.com/P-H-C/phc-winner-argon2 · https://www.rfc-editor.org/rfc/rfc9106
    argon2-cffi — băm mật khẩu khi sinh dữ liệu (authctl). https://argon2-cffi.readthedocs.io/
    OWASP Password Storage Cheat Sheet — căn cứ chọn Argon2id và tham số. https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html
    OWASP Authentication Cheat Sheet — khoá tài khoản, thông báo lỗi chung. https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html
    PyJWT và cryptography — ký/kiểm tra JWT EdDSA (Ed25519). https://pyjwt.readthedocs.io/ · https://cryptography.io/
    RFC 7519 (JWT), RFC 8037 (EdDSA trong JOSE), RFC 7517 (JWK), RFC 9068 (JWT access token), RFC 9700 (OAuth 2.0 Security BCP).
    Redis (ACL, GETDEL) — kho dữ liệu xác thực dùng chung. https://redis.io/docs/latest/operate/oss_and_stack/management/security/acl/
13. nginx — load balancer, `stub_status`. https://nginx.org/en/docs/http/ngx_http_upstream_module.html
14. Multipass — tạo VM Ubuntu trên laptop. https://multipass.run/docs
15. Docker và Docker Compose. https://docs.docker.com/
16. Ubuntu Cloud Images (minimal). https://cloud-images.ubuntu.com/minimal/
17. OpenStack Compute API / Identity API reference. https://docs.openstack.org/api-ref/compute/ · https://docs.openstack.org/api-ref/identity/v3/
