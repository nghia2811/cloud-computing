# BTL Điện toán đám mây — IaaS OpenStack + Giám sát Prometheus + Autoscaling

Hệ thống gồm 3 phần, tương ứng 3 công việc của đề bài:

| Công việc | Thành phần | Thư mục |
|---|---|---|
| **1. IaaS** (1a VM, 1b mạng ảo ra Internet, 1c GUI + API) | OpenStack DevStack: Nova, Neutron/OVN, Glance, Keystone, Horizon | `infra/`, `scripts/api-demo.sh` |
| **2. Giám sát** (2a tự cài agent, 2b tự gửi dữ liệu) | Nova vendordata + cloud-init → node_exporter; Prometheus `openstack_sd` + Grafana | `cloud-init/`, `monitoring/` |
| **3. Tải + Autoscale** (3a theo dõi tải, 3b scale out/in theo ngưỡng) | JMeter → nginx LB → nhóm VM; Autoscaler Python gọi OpenStack API | `loadtest/`, `autoscaler/` |

## Kiến trúc

```
 Laptop (macOS / Windows / Linux)
 ├── JMeter ──HTTP──► :8088 ─────────────────────────────────────────┐
 ├── Trình duyệt ──► Horizon :80/dashboard · Grafana :3000 · Prom :9090
 │                                                                   │
 └── VM Multipass "devstack" (Ubuntu 24.04, 6 vCPU, 10GB RAM)         │
     ├── OpenStack (DevStack): Keystone · Nova · Neutron(OVN) · Glance · Horizon
     │      └── Nova metadata ──vendordata──► cloud-init trong MỌI VM ──► cài node_exporter
     ├── Docker: Prometheus · Grafana · node-exporter · nginx LB ◄─────┘
     │      Prometheus ──openstack_sd (Nova API, 30s)──► tự tìm VM mới ──scrape :9100──►
     ├── autoscaler (systemd): đọc CPU từ Prometheus ──► Nova/Neutron API (tạo/xoá VM, FIP)
     │                         và cập nhật danh sách backend cho nginx
     └── br-ex 172.24.4.1 ── router1 (SNAT) ── private 10.0.0.0/24
            ├── web-xxxx (Ubuntu, webapp :80, node_exporter :9100)
            ├── web-yyyy  ...  (1..3 VM, do autoscaler quản lý)
            └── VM bất kỳ tạo từ Horizon cũng được giám sát tự động
```

## Yêu cầu

- Laptop có RAM ≥ 12GB (khuyến nghị 16GB) và ≥ 100GB ổ trống
- [Multipass](https://multipass.run) (`brew install --cask multipass`), JMeter (`brew install jmeter`)
- Có Internet (DevStack tải khoảng 2-3GB)

> **Apple Silicon (M1/M2):** không có nested virtualization nên VM bên trong OpenStack chạy bằng QEMU giả lập (TCG).
> Hệ thống vẫn chạy đúng, nhưng mỗi VM boot mất **khoảng 3-6 phút**. Script tự nhận diện điều này.
> Trên laptop Intel/AMD có bật nested VT-x, Nova sẽ dùng KVM và nhanh hơn nhiều.

## Cài đặt (theo thứ tự)

```bash
# --- Trên laptop ---
./infra/00-create-vm.sh                # tạo VM + copy mã nguồn vào ~/cloud-project
multipass shell devstack

# --- Trong VM ---
cd ~/cloud-project
./infra/01-install-devstack.sh         # Công việc 1 (30-60 phút)
./infra/02-post-install.sh             # NAT, DNS, image, flavor, SG, keypair, vendordata
./monitoring/setup.sh                  # Công việc 2: Prometheus, Grafana, LB
newgrp docker                          # hoặc thoát rồi vào lại shell
./autoscaler/install.sh                # Công việc 3b: autoscaler tự tạo VM đầu tiên (min=1)
journalctl -u autoscaler -f            # theo dõi quyết định scale

# --- Trên laptop: bắn tải ---
./loadtest/run-jmeter.sh <IP_VM>       # IP: multipass info devstack
```

Biến môi trường tuỳ chỉnh: `ADMIN_PASSWORD` (mặc định `secret`), `DEVSTACK_BRANCH` (mặc định `stable/2025.2`), `MEM`, `CPUS`.

## Địa chỉ truy cập

| Dịch vụ | URL | Tài khoản |
|---|---|---|
| Horizon (GUI) | `http://<IP_VM>/dashboard` | `admin`/`secret`, `demo`/`secret` |
| Keystone API | `http://<IP_VM>/identity/v3` | như trên |
| Prometheus | `http://<IP_VM>:9090` | — |
| Grafana | `http://<IP_VM>:3000` | `admin`/`admin` |
| Load balancer | `http://<IP_VM>:8088` | — |
| Metrics của autoscaler | `http://<IP_VM>:9300/metrics` | — |

## Cấu hình ngưỡng autoscale

Sửa trong `autoscaler/config.yaml` rồi chạy `sudo systemctl restart autoscaler`:

```yaml
min_instances: 1
max_instances: 3
scale_out: {threshold: 80, consecutive: 2, cooldown: 120}   # CPU ≥ 80% trong 2 lần kiểm tra (15s/lần)
scale_in:  {threshold: 20, consecutive: 4, cooldown: 180}   # CPU ≤ 20% trong 4 lần kiểm tra
```

Chạy thử mà không tạo hay xoá VM thật: `sudo /opt/autoscaler/venv/bin/python autoscaler/autoscaler.py --dry-run`

## Xử lý sự cố

| Triệu chứng | Cách xử lý |
|---|---|
| VM lỗi `No valid host` | Thiếu RAM: giảm `max_instances` hoặc tăng `MEM` khi tạo VM DevStack |
| VM không ra được Internet | `source infra/lib-network.sh && ensure_external_network`; kiểm tra `sudo iptables -L DOCKER-USER` |
| Prometheus không thấy VM | VM phải ACTIVE và có floating IP; xem `Status > Service Discovery`; trong VM: `cat /var/log/monitoring-agent-install.log` |
| VM boot lỗi trên M1 (CPU model) | Sửa `cpu_models` trong `/etc/nova/nova-cpu.conf` (ví dụ `cortex-a57` hoặc `max`), rồi `sudo systemctl restart devstack@n-cpu` |
| Đã reboot VM DevStack | `./infra/restore-after-reboot.sh` (lần sau nên dùng `multipass suspend devstack`) |
| Log DevStack | `/opt/stack/logs/stack.sh.log`, `sudo journalctl -u 'devstack@n-*'` |

Xem thêm: [`docs/DEMO.md`](docs/DEMO.md) (kịch bản demo từng yêu cầu) và [`docs/BAO_CAO_OUTLINE.md`](docs/BAO_CAO_OUTLINE.md) (khung báo cáo và tài liệu tham khảo).
