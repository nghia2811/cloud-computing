# Khung báo cáo (10-15 trang)

> Lưu ý của đề: **không copy mã nguồn vào báo cáo**. Dùng sơ đồ, bảng, ảnh chụp màn hình, và mô tả
> chức năng bằng lời. Mọi mã nguồn hay thư viện tham khảo phải được liệt kê ở mục 5.

## 1. Mô tả bài toán (≈1 trang)
- Tóm tắt 3 công việc và các yêu cầu 1a-1c, 2a-2b, 3a-3b.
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
- Web app CPU-bound trong VM (`/work?ms=N`), load balancer nginx với danh sách backend động.
- Kịch bản JMeter: tải nền → tải đỉnh → tải nền (bảng tham số).
- Thuật toán autoscaler (vẽ flowchart): thu thập → so ngưỡng → đếm số lần liên tiếp → cooldown → min/max → chờ VM boot → gọi API.
  Giải thích các tham số chống dao động (flapping).
- Kết quả thực nghiệm: biểu đồ Grafana CPU theo số VM, bảng thời điểm scale, thời gian boot, kết quả JMeter.

### 2.5 Đánh giá và hạn chế
- Thời gian boot VM dưới TCG; một node duy nhất; chỉ scale theo CPU.
- Hướng phát triển: Heat AutoScalingGroup + Aodh, Octavia LBaaS, scale theo nhiều chỉ số, Prometheus Alertmanager webhook.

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
Mã nguồn **do nhóm tự viết**: `infra/*.sh`, `cloud-init/*`, `monitoring/*` (cấu hình), `autoscaler/autoscaler.py`, `loadtest/webapp-load.jmx`, `scripts/api-demo.sh`.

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
12. nginx — load balancer, `stub_status`. https://nginx.org/en/docs/http/ngx_http_upstream_module.html
13. Multipass — tạo VM Ubuntu trên laptop. https://multipass.run/docs
14. Docker và Docker Compose. https://docs.docker.com/
15. Ubuntu Cloud Images (minimal). https://cloud-images.ubuntu.com/minimal/
16. OpenStack Compute API / Identity API reference. https://docs.openstack.org/api-ref/compute/ · https://docs.openstack.org/api-ref/identity/v3/
