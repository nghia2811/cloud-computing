# Xây dựng đám mây riêng OpenStack tự co giãn cho dịch vụ xác thực người dùng chịu tải đột biến giờ cao điểm

*Bài tập lớn môn Điện toán đám mây*

## Bài toán

Nhiều hệ thống có lượng đăng nhập tăng đột biến trong thời gian ngắn: mở cổng đăng ký học phần,
flash sale, công bố điểm thi... Dịch vụ xác thực phải **băm mật khẩu** bằng hàm cố ý tốn CPU và RAM
(Argon2id) cho mỗi lượt đăng nhập để chống dò mật khẩu, nên chính dịch vụ xác thực là điểm nghẽn
khi hàng nghìn người cùng đăng nhập. Cấp sẵn nhiều máy chủ thì lãng phí ngoài giờ cao điểm; cấp ít thì sập khi có tải đột biến.

**Giải pháp:** dựng đám mây riêng IaaS (OpenStack), giám sát tự động mọi máy ảo (Prometheus),
và **tự động tăng/giảm số máy ảo chạy Auth API** theo ngưỡng CPU thông qua OpenStack API.

**Auth API v2** (mã nguồn `auth/app.py`, cài vào VM qua `cloud-init/webapp.yaml`) chạy trong mỗi VM.
VM không giữ trạng thái; dữ liệu dùng chung (user, phiên, bộ đếm đăng nhập sai, khoá ký) nằm trong
Redis trên máy DevStack, nên co giãn ngang được:

| Endpoint | Mô tả |
|---|---|
| `POST /login` `{"username","password"}` | Kiểm tra mật khẩu **Argon2id** → 200 `access_token` (JWT ký **EdDSA/Ed25519**, 15 phút) + `refresh_token`; 401 sai thông tin; 429 tài khoản tạm khoá; 503 quá tải |
| `POST /token/refresh` `{"refresh_token"}` | Cấp cặp token mới; refresh token **dùng một lần** (xoay vòng, dùng lại thì thu hồi cả phiên) |
| `POST /logout` (Bearer) | Thu hồi phiên: access và refresh token của phiên hết hiệu lực ngay |
| `GET /profile` (header `Authorization: Bearer <token>`) | Thông tin người dùng. Token hợp lệ trên **mọi** VM |
| `GET /.well-known/jwks.json` | Khoá công khai (JWKS) để dịch vụ khác tự kiểm tra JWT, không cần gọi Auth API |
| `GET /` · `GET /health` | Hostname của VM (để thấy cân bằng tải) · readiness (Redis và khoá ký sẵn sàng) |

Tài khoản demo: `sv00001` … `sv05000`, mật khẩu `P@ss-<username>` (ví dụ `sv00001` / `P@ss-sv00001`).

```bash
curl -X POST http://<IP_VM>:8088/login -H 'Content-Type: application/json' \
     -d '{"username":"sv00001","password":"P@ss-sv00001"}'
curl http://<IP_VM>:8088/profile -H "Authorization: Bearer <access_token>"
```

### Thiết kế xác thực

| Hạng mục | Bản cũ | Bản hiện tại | Căn cứ |
|---|---|---|---|
| Lưu mật khẩu | PBKDF2-SHA256 10k vòng, tính lại trong RAM của VM | **Argon2id** (memory-hard), chuỗi PHC tự mô tả tham số, lưu trong Redis | RFC 9106, OWASP Password Storage |
| Đổi thuật toán/tham số | Không làm được | **Băm lại khi đăng nhập**: hash PBKDF2 cũ hoặc Argon2 yếu hơn cấu hình được nâng cấp khi người dùng đăng nhập đúng | OWASP |
| Token | Chuỗi tự chế `payload.HMAC`, 1 giờ, khoá chung `demo-shared-secret` ghi trong git | **JWT** ký **Ed25519** (`kid`, `typ=at+jwt`), 15 phút, chỉ nhận `alg=EdDSA`, kiểm `iss/aud/exp/nbf`; khoá công khai qua **JWKS**; xoay khoá không làm hỏng token đã cấp | RFC 7519, 8037, 9068, 7517 |
| Phiên | Không có, không đăng xuất được | Refresh token 256 bit (chỉ lưu SHA-256), xoay vòng, phát hiện dùng lại; đăng xuất thu hồi phiên; phiên tối đa 8 giờ | OAuth 2.0 Security BCP (RFC 9700) |
| Dò mật khẩu | Không giới hạn | Khoá tạm 15 phút sau 5 lần sai; kiểm tra khoá **trước** khi băm; user không tồn tại được xử lý giống hệt user thật | OWASP Authentication |
| Quá tải | Mọi yêu cầu cùng băm, dễ hết RAM | Giới hạn số lượt băm đồng thời, chờ quá 20 giây thì trả 503 + `Retry-After` | — |
| Bí mật | Ghi trong user-data và git | Sinh ngẫu nhiên khi cài, nằm ở `/etc/auth-api/` (chỉ root đọc); autoscaler bơm vào user-data lúc tạo VM; Redis dùng ACL, VM chỉ có quyền tối thiểu | — |
| HTTP | Header `Server` lộ phiên bản | Bỏ `Server`, thêm `Cache-Control: no-store`, `X-Content-Type-Options`, CSP; log đăng nhập kèm IP thật qua `X-Real-IP` | OWASP |

VM không phải cài thêm gói: `libargon2`, `python3-jwt`, `python3-cryptography` có sẵn trong Ubuntu 24.04 minimal
cloud image. Auth API gọi libargon2 qua `ctypes` và nói chuyện với Redis bằng một client RESP tối giản viết bằng
thư viện chuẩn.

**Chọn tham số Argon2id.** Có KVM: dùng mặc định của OWASP (`m=19 MiB, t=2, p=1`, khoảng 20-30 ms mỗi lượt trên
CPU thật). Không có KVM (QEMU-TCG, ví dụ Apple Silicon), CPU giả lập chậm khoảng 60 lần nên `auth/setup.sh` tự dùng
**hồ sơ lab** `m=7 MiB, t=1` để mỗi lượt đăng nhập trong VM vẫn tốn khoảng 150-300 ms, tương đương hệ thống thật.
Đo lại trong VM bằng `ssh ubuntu@<FIP> 'python3 /opt/webapp/app.py --benchmark'` (có thể đặt
`ARGON2_MEMORY_KIB=... ARGON2_TIME_COST=...` trước lệnh để thử), rồi chạy lại
`ARGON2_MEMORY_KIB=... ARGON2_TIME_COST=... FORCE_RESEED=1 ./auth/setup.sh` và `sudo systemctl restart autoscaler`.

## Thành phần

Hệ thống gồm 3 phần, tương ứng 3 công việc của đề bài:

| Công việc | Thành phần | Thư mục |
|---|---|---|
| **1. IaaS** (1a VM, 1b mạng ảo ra Internet, 1c GUI + API) | OpenStack DevStack: Nova, Neutron/OVN, Glance, Keystone, Horizon | `infra/`, `scripts/api-demo.sh` |
| **2. Giám sát** (2a tự cài agent, 2b tự gửi dữ liệu) | Nova vendordata + cloud-init → node_exporter; Prometheus `openstack_sd` + Grafana | `cloud-init/`, `monitoring/` |
| **3. Tải + Autoscale** (3a theo dõi tải, 3b scale out/in theo ngưỡng) | JMeter mô phỏng đợt đăng nhập → nginx LB → nhóm VM Auth API (Redis dùng chung); Autoscaler Python gọi OpenStack API | `loadtest/`, `auth/`, `autoscaler/` |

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
     │           Redis "auth-store": user Argon2id, phiên, khoá ký JWT ◄── VM Auth API (172.24.4.1:6379, ACL)
     │      Prometheus ──openstack_sd (Nova API, 30s)──► tự tìm VM mới ──scrape :9100──►
     ├── autoscaler (systemd): đọc CPU từ Prometheus ──► Nova/Neutron API (tạo/xoá VM, FIP)
     │                         và cập nhật danh sách backend cho nginx
     └── br-ex 172.24.4.1 ── router1 (SNAT) ── private 10.0.0.0/24
            ├── web-xxxx (Ubuntu, Auth API v2 :80, node_exporter :9100)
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
./auth/setup.sh                        # Redis dùng chung, khoá ký JWT, 5000 tài khoản Argon2id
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
| Kho xác thực (Redis) | `172.24.4.1:6379` (chỉ VM và máy DevStack) | ACL `authapi` cho VM; quản trị: `sudo authctl status`, `unlock <user>`, `rotate-key` |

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
| VM `web-*` ACTIVE nhưng không vào LB (`/health` trả 503) | VM không tới được Redis: `ssh ubuntu@<FIP> 'journalctl -u webapp -n 30'`; trên máy DevStack `docker ps \| grep auth-store`. Nếu vừa chạy lại `auth/setup.sh`: `sudo systemctl restart autoscaler` rồi xoá VM cũ |
| JMeter nhiều lỗi 503 `server_busy` | Băm mật khẩu quá chậm so với tải: giảm tham số Argon2id (xem *Chọn tham số Argon2id*) hoặc giảm `PEAK_THREADS` |
| Người dùng bị khoá (429) | `sudo authctl unlock <username>` |
| Log DevStack | `/opt/stack/logs/stack.sh.log`, `sudo journalctl -u 'devstack@n-*'` |

Xem thêm: [`docs/DEMO.md`](docs/DEMO.md) (kịch bản demo từng yêu cầu) và [`docs/BAO_CAO_OUTLINE.md`](docs/BAO_CAO_OUTLINE.md) (khung báo cáo và tài liệu tham khảo).
