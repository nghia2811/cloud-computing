# Xây dựng đám mây riêng OpenStack tự co giãn cho dịch vụ xác thực người dùng chịu tải đột biến giờ cao điểm

*Bài tập lớn môn Điện toán đám mây*

## Bài toán

Nhiều hệ thống có lượng đăng nhập tăng đột biến trong thời gian ngắn: mở cổng đăng ký học phần,
flash sale, công bố điểm thi... Dịch vụ xác thực phải **băm mật khẩu** (PBKDF2/bcrypt) cho mỗi lượt
đăng nhập. Việc này cố ý tốn CPU để chống dò mật khẩu, nên chính dịch vụ xác thực là điểm nghẽn
khi hàng nghìn người cùng đăng nhập. Cấp sẵn nhiều máy chủ thì lãng phí ngoài giờ cao điểm; cấp ít thì sập khi có tải đột biến.

**Giải pháp:** dựng đám mây riêng IaaS (OpenStack), giám sát tự động mọi máy ảo (Prometheus),
và **tự động tăng/giảm số máy ảo chạy Auth API** theo ngưỡng CPU thông qua OpenStack API.

**Auth API** (`cloud-init/webapp.yaml`) chạy trong mỗi VM, không lưu trạng thái (stateless), nên co giãn ngang được:

| Endpoint | Mô tả |
|---|---|
| `POST /login` `{"username","password"}` | Băm mật khẩu PBKDF2-SHA256, trả về token ký HMAC (200) hoặc 401 |
| `GET /profile` (header `Authorization: Bearer <token>`) | Thông tin người dùng. Token hợp lệ trên **mọi** VM (khoá ký dùng chung) |
| `GET /` · `GET /health` | Hostname của VM (để thấy cân bằng tải) · health check |

Tài khoản demo: `sv00001` … `sv05000`, mật khẩu `P@ss-<username>` (ví dụ `sv00001` / `P@ss-sv00001`).

```bash
curl -X POST http://<IP_VM>:8088/login -H 'Content-Type: application/json' \
     -d '{"username":"sv00001","password":"P@ss-sv00001"}'
```

## Thành phần

Hệ thống gồm 3 phần, tương ứng 3 công việc của đề bài:

| Công việc | Thành phần | Thư mục |
|---|---|---|
| **1. IaaS** (1a VM, 1b mạng ảo ra Internet, 1c GUI + API) | OpenStack DevStack: Nova, Neutron/OVN, Glance, Keystone, Horizon | `infra/`, `scripts/api-demo.sh` |
| **2. Giám sát** (2a tự cài agent, 2b tự gửi dữ liệu) | Nova vendordata + cloud-init → node_exporter; Prometheus `openstack_sd` + Grafana | `cloud-init/`, `monitoring/` |
| **3. Tải + Autoscale** (3a theo dõi tải, 3b scale out/in theo ngưỡng) | JMeter mô phỏng đợt đăng nhập → nginx LB → nhóm VM Auth API; Autoscaler Python gọi OpenStack API | `loadtest/`, `autoscaler/` |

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
            ├── web-xxxx (Ubuntu, Auth API :80, node_exporter :9100)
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
| RAM VM DevStack lên ~99% khi có 3 VM, LB trả về 502 | Mỗi VM QEMU-TCG mặc định chiếm ~1.8GB do translation cache. `infra/tune-qemu-tcg.sh` (đã chạy trong post-install) giới hạn còn ~0.6GB/VM; chỉ áp dụng cho VM tạo **sau** khi chạy script |
| Kết quả JMeter có khoảng trống vài phút | Máy host đã ngủ (`pmset -g log \| grep Sleep`). `run-jmeter.sh` dùng `caffeinate`; nhớ cắm sạc và không gập máy |
| VM không có mạng ở lần boot đầu (arm64) | Image phải được chuẩn bị bằng `infra/prepare-image.sh` (`net.ifnames=0`) và Nova bật `force_config_drive` |
| Log DevStack | `/opt/stack/logs/stack.sh.log`, `sudo journalctl -u 'devstack@n-*'` |

Xem thêm: [`docs/DEMO.md`](docs/DEMO.md) (kịch bản demo từng yêu cầu) và [`docs/BAO_CAO_OUTLINE.md`](docs/BAO_CAO_OUTLINE.md) (khung báo cáo và tài liệu tham khảo).
