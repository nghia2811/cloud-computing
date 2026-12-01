#!/usr/bin/env python3
"""
Autoscaler theo ngưỡng cho OpenStack (Công việc 3b).

Vòng lặp mỗi `check_interval` giây:
  1. Lấy danh sách VM của nhóm (metadata autoscale_group=<group>) qua Nova API.
  2. Đảm bảo mỗi VM ACTIVE có floating IP (Neutron API) để Prometheus thu thập metrics.
  3. Truy vấn Prometheus: CPU trung bình của nhóm, VM nào đã gửi metrics.
  4. So với ngưỡng:  CPU >= scale_out.threshold liên tiếp N lần -> tạo thêm 1 VM
                     CPU <= scale_in.threshold  liên tiếp M lần -> xoá bớt 1 VM
     có cooldown, giới hạn min/max, và chờ VM mới boot xong trước khi quyết định tiếp.
  5. Cập nhật danh sách backend của load balancer nginx.
  6. Xuất metrics của chính autoscaler cho Prometheus/Grafana (:9300).

Thư viện sử dụng: openstacksdk (Apache-2.0), requests, PyYAML, prometheus_client.
"""
import argparse
import base64
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

import openstack
import requests
import yaml
from prometheus_client import Counter, Gauge, start_http_server

GROUP_KEY = "autoscale_group"
INCLUDE_RE = re.compile(r"^([ \t]*)@@INCLUDE (\S+)@@[ \t]*$", re.M)
NOVA_USER_DATA_LIMIT = 65535   # byte, sau khi base64
log = logging.getLogger("autoscaler")

# ---- Metrics của autoscaler -------------------------------------------------
M_INSTANCES = Gauge("autoscaler_instances", "Số VM trong nhóm (theo Nova)", ["group"])
M_READY = Gauge("autoscaler_ready_instances", "Số VM đã gửi metrics", ["group"])
M_CPU = Gauge("autoscaler_group_cpu_percent", "CPU trung bình nhóm (%)", ["group"])
M_EVENTS = Counter("autoscaler_scale_events_total", "Số lần scale", ["group", "direction"])
M_THRESH = Gauge("autoscaler_threshold_percent", "Ngưỡng scale", ["group", "kind"])
M_LB_REQ = Gauge("autoscaler_lb_requests", "Tổng số request qua nginx LB (stub_status)")


def parse_time(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        return time.time()


def render_user_data(path):
    """Đọc user-data, thay mỗi dòng "@@INCLUDE <file>@@" bằng nội dung file đó
    (giữ nguyên thụt lề để nằm trong block YAML). Nhờ vậy mã nguồn app (auth/app.py)
    chỉ có một bản, và bí mật (/etc/auth-api/vm.env) không phải ghi vào git."""
    base = os.path.dirname(os.path.abspath(path))

    def include(m):
        indent, name = m.groups()
        target = name if os.path.isabs(name) else os.path.join(base, name)
        try:
            with open(target, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError as e:
            sys.exit(f"Không đọc được {target} (được include trong {path}): {e}. "
                     "Đã chạy auth/setup.sh chưa?")
        return "\n".join(indent + line if line.strip() else "" for line in lines)

    with open(path, encoding="utf-8") as f:
        text = INCLUDE_RE.sub(include, f.read())
    yaml.safe_load(text)   # báo lỗi ngay nếu file ghép ra không còn là YAML hợp lệ
    size = len(base64.b64encode(text.encode()))
    if size > NOVA_USER_DATA_LIMIT:
        sys.exit(f"user-data {size} byte (base64) vượt giới hạn {NOVA_USER_DATA_LIMIT} của Nova")
    return text


class Autoscaler:
    def __init__(self, cfg, cfg_dir, dry_run=False):
        self.cfg = cfg
        self.cfg_dir = cfg_dir
        self.dry_run = dry_run
        self.group = cfg["group"]
        self.prom = cfg["prometheus_url"].rstrip("/")
        self.out_cfg = cfg["scale_out"]
        self.in_cfg = cfg["scale_in"]
        self.out_streak = 0
        self.in_streak = 0
        self.last_scale_out = 0.0
        self.last_scale_in = 0.0
        self.last_upstreams = None
        self.seen_ready = set()   # VM đã từng gửi metrics
        self.healthy = {}         # instance_id -> thời điểm app trả lời health check lần đầu

        self.conn = openstack.connect(cloud=cfg["cloud"])
        srv = cfg["server"]
        self.flavor = self.conn.compute.find_flavor(srv["flavor"], ignore_missing=False)
        self.image = self.conn.image.find_image(srv["image"], ignore_missing=False)
        self.network = self.conn.network.find_network(srv["network"], ignore_missing=False)
        self.ext_net = self.conn.network.find_network(srv["floating_network"], ignore_missing=False)
        self.user_data = render_user_data(self.path(srv["user_data_file"]))

        M_THRESH.labels(self.group, "scale_out").set(self.out_cfg["threshold"])
        M_THRESH.labels(self.group, "scale_in").set(self.in_cfg["threshold"])
        log.info("Khởi động: group=%s flavor=%s image=%s min=%d max=%d out>=%s%% in<=%s%%",
                 self.group, self.flavor.name, self.image.name, cfg["min_instances"],
                 cfg["max_instances"], self.out_cfg["threshold"], self.in_cfg["threshold"])

    def path(self, p):
        return p if os.path.isabs(p) else os.path.normpath(os.path.join(self.cfg_dir, p))

    # ---- Prometheus ----------------------------------------------------------
    def prom_query(self, expr):
        r = requests.get(f"{self.prom}/api/v1/query", params={"query": expr}, timeout=10)
        r.raise_for_status()
        return r.json()["data"]["result"]

    def instance_cpu(self):
        """CPU (%) của từng VM trong nhóm: {instance_id: cpu}."""
        w = self.cfg.get("cpu_window", "1m")
        res = self.prom_query(
            f'100 * (1 - avg by (instance_id) (rate(node_cpu_seconds_total'
            f'{{job="openstack-vms",mode="idle",group="{self.group}"}}[{w}])))')
        return {r["metric"].get("instance_id"): float(r["value"][1]) for r in res}

    def is_healthy(self, ip):
        """Health check ứng dụng: chỉ đưa VM vào LB khi app thật sự phục vụ được."""
        path = (self.cfg.get("lb") or {}).get("health_check_path")
        if not path:
            return True
        try:
            return requests.get(f"http://{ip}{path}", timeout=3).status_code == 200
        except requests.RequestException:
            return False

    def ready_ids(self):
        res = self.prom_query(f'up{{job="openstack-vms",group="{self.group}"}} == 1')
        return {r["metric"].get("instance_id") for r in res}

    # ---- OpenStack -----------------------------------------------------------
    def group_servers(self):
        servers = [s for s in self.conn.compute.servers(details=True)
                   if (s.metadata or {}).get(GROUP_KEY) == self.group]
        return sorted(servers, key=lambda s: s.created_at or "")

    def floating_ip(self, server, create=True):
        """Trả về floating IP của VM; tạo mới & gắn vào port nếu chưa có."""
        ports = list(self.conn.network.ports(device_id=server.id))
        if not ports:
            return None
        fips = list(self.conn.network.ips(port_id=ports[0].id))
        if fips:
            return fips[0].floating_ip_address
        if not create or self.dry_run:
            return None
        fip = self.conn.network.create_ip(floating_network_id=self.ext_net.id, port_id=ports[0].id)
        log.info("Gắn floating IP %s cho VM %s", fip.floating_ip_address, server.name)
        return fip.floating_ip_address

    def ensure_fip_all_servers(self):
        """Tuỳ chọn: gắn FIP cho mọi VM ACTIVE trong project (kể cả VM tạo tay từ Horizon)
        để Prometheus tự giám sát được — người dùng không phải cấu hình gì."""
        for s in self.conn.compute.servers(details=True, status="ACTIVE"):
            try:
                self.floating_ip(s)
            except Exception as e:  # noqa: BLE001
                log.warning("Không gắn được FIP cho %s: %s", s.name, e)

    def scale_out(self, reason):
        name = f'{self.cfg["server"]["name_prefix"]}-{datetime.now().strftime("%H%M%S")}'
        log.warning("▲ SCALE OUT: tạo VM %s (%s)", name, reason)
        M_EVENTS.labels(self.group, "out").inc()
        self.last_scale_out = time.time()
        if self.dry_run:
            return
        srv = self.cfg["server"]
        self.conn.create_server(
            name=name, image=self.image.id, flavor=self.flavor.id, network=self.network.id,
            security_groups=srv.get("security_groups", ["default"]), key_name=srv.get("key_name"),
            userdata=self.user_data, meta={GROUP_KEY: self.group}, auto_ip=False, wait=False)

    def scale_in(self, server, reason):
        log.warning("▼ SCALE IN: xoá VM %s (%s)", server.name, reason)
        M_EVENTS.labels(self.group, "in").inc()
        self.last_scale_in = time.time()
        if self.dry_run:
            return
        for port in self.conn.network.ports(device_id=server.id):
            for fip in self.conn.network.ips(port_id=port.id):
                self.conn.network.delete_ip(fip)
        self.conn.compute.delete_server(server)

    # ---- Load balancer -------------------------------------------------------
    def update_lb(self, backends):
        lb = self.cfg.get("lb")
        if not lb:
            return
        backends = sorted(backends)
        if backends == self.last_upstreams:
            return
        lines = [f"    server {ip}:80 max_fails=3 fail_timeout=5s;" for ip in backends] \
            or ["    server 127.0.0.1:1; # chưa có backend nào sẵn sàng"]
        content = "# Sinh tự động bởi autoscaler - không sửa tay\nupstream webapp {\n    least_conn;\n" \
                  + "\n".join(lines) + "\n}\n"
        target = self.path(lb["upstream_file"])
        os.makedirs(os.path.dirname(target), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target))
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
        rc = subprocess.run(lb["reload_cmd"], shell=True, capture_output=True, text=True)
        if rc.returncode == 0:
            log.info("LB backends -> %s", backends or "(trống)")
            self.last_upstreams = backends
        else:
            log.error("Reload LB lỗi: %s", rc.stderr.strip())

    def scrape_lb(self):
        url = (self.cfg.get("lb") or {}).get("status_url")
        if not url:
            return
        try:
            text = requests.get(url, timeout=3).text.splitlines()
            # dòng 3 của stub_status: " accepts handled requests"
            M_LB_REQ.set(int(text[2].split()[2]))
        except Exception:  # noqa: BLE001
            pass

    # ---- Vòng điều khiển -----------------------------------------------------
    def step(self):
        now = time.time()
        cfg = self.cfg
        mn, mx = cfg["min_instances"], cfg["max_instances"]

        servers = self.group_servers()
        for s in [s for s in servers if s.status == "ERROR"]:
            self.scale_in(s, "VM ở trạng thái ERROR")
        servers = [s for s in servers if s.status != "ERROR"]

        fip = {}
        for s in servers:
            if s.status == "ACTIVE":
                fip[s.id] = self.floating_ip(s)
        if cfg.get("auto_floating_ip_all_servers"):
            self.ensure_fip_all_servers()

        ids = {s.id for s in servers}
        ready = self.ready_ids()                       # node_exporter đang gửi metrics
        self.seen_ready = (self.seen_ready | ready) & ids
        # VM "healthy" = đã gửi metrics VÀ app trả lời health check (giữ nguyên trạng thái đến khi bị xoá)
        self.healthy = {k: v for k, v in self.healthy.items() if k in ids}
        for s in servers:
            if s.id in self.seen_ready and s.id not in self.healthy and fip.get(s.id) and self.is_healthy(fip[s.id]):
                self.healthy[s.id] = now
                log.info("VM %s healthy (app trả lời health check) -> đưa vào LB", s.name)
        boot_timeout = cfg.get("boot_timeout", 900)
        booting = [s for s in servers
                   if s.id not in self.healthy and now - parse_time(s.created_at) < boot_timeout]
        # VM đã boot xong nhưng lần scrape này lỗi (thường do quá tải) -> metrics không tin cậy
        missing = [s for s in servers if s.id in self.seen_ready and s.id not in ready]

        # Instance warmup: VM vừa vào LB chưa được tính vào CPU nhóm trong `warmup` giây
        # (tránh dao động do VM mới chưa nhận đủ tải / còn tác vụ khởi động)
        per_vm = self.instance_cpu()
        warmup = cfg.get("warmup", 120)
        # Chỉ tính VM đã qua warmup. VM đang boot luôn ~100% CPU (do khởi động, không phải tải) nên
        # tuyệt đối không tính; chưa có VM nào qua warmup -> chưa ra quyết định (trừ giữ min).
        considered = [c for i, c in per_vm.items() if i in self.healthy and now - self.healthy[i] >= warmup]
        cpu = sum(considered) / len(considered) if considered else None
        n = len(servers)

        M_INSTANCES.labels(self.group).set(n)
        M_READY.labels(self.group).set(len(self.healthy))
        if cpu is not None:
            M_CPU.labels(self.group).set(cpu)
        self.scrape_lb()
        # Giữ VM trong LB kể cả khi 1 lần scrape lỗi: rút VM ra sẽ dồn tải vào VM còn lại
        self.update_lb([fip[s.id] for s in servers if s.id in self.healthy and fip.get(s.id)])

        # Tự phục hồi: luôn giữ số VM trong [min, max]
        if n < mn:
            return self.scale_out(f"số VM {n} < min {mn}")
        if n > mx:
            return self.scale_in(servers[-1], f"số VM {n} > max {mx}")

        if cpu is None:
            log.info("VM=%d healthy=%d booting=%d — chưa có VM nào qua warmup %ds, chưa ra quyết định",
                     n, len(self.healthy), len(booting), warmup)
            self.out_streak = self.in_streak = 0
            return

        if cpu >= self.out_cfg["threshold"]:
            self.out_streak, self.in_streak = self.out_streak + 1, 0
        elif cpu <= self.in_cfg["threshold"]:
            self.in_streak, self.out_streak = self.in_streak + 1, 0
        else:
            self.out_streak = self.in_streak = 0

        log.info("CPU nhóm=%5.1f%% (%d VM tính) | VM=%d healthy=%d booting=%d missing=%d | streak out=%d/%d in=%d/%d",
                 cpu, len(considered), n, len(self.healthy), len(booting), len(missing), self.out_streak,
                 self.out_cfg["consecutive"], self.in_streak, self.in_cfg["consecutive"])

        since_last = now - max(self.last_scale_out, self.last_scale_in)
        if self.out_streak >= self.out_cfg["consecutive"]:
            if n >= mx:
                log.info("  -> đã đạt max %d VM, không scale out", mx)
            elif booting:
                log.info("  -> chờ %d VM mới boot xong", len(booting))
            elif now - self.last_scale_out < self.out_cfg["cooldown"]:
                log.info("  -> cooldown scale out (%ds)", self.out_cfg["cooldown"])
            else:
                self.scale_out(f"CPU {cpu:.1f}% >= {self.out_cfg['threshold']}%")
                self.out_streak = 0
        elif self.in_streak >= self.in_cfg["consecutive"]:
            if n <= mn:
                log.info("  -> đã ở min %d VM, không scale in", mn)
            elif missing:
                log.info("  -> %d VM không gửi được metrics (quá tải?), hoãn scale in", len(missing))
            elif booting:
                log.info("  -> chờ %d VM mới boot xong", len(booting))
            elif since_last < self.in_cfg["cooldown"]:
                log.info("  -> cooldown scale in (%ds)", self.in_cfg["cooldown"])
            else:
                self.scale_in(servers[-1], f"CPU {cpu:.1f}% <= {self.in_cfg['threshold']}%")
                self.in_streak = 0

    def run(self, once=False):
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                log.exception("Lỗi trong vòng điều khiển: %s", e)
            if once:
                return
            time.sleep(self.cfg.get("check_interval", 15))


def main():
    ap = argparse.ArgumentParser(description="OpenStack threshold autoscaler")
    ap.add_argument("-c", "--config", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml"))
    ap.add_argument("--once", action="store_true", help="chạy 1 vòng rồi thoát")
    ap.add_argument("--dry-run", action="store_true", help="chỉ log quyết định, không gọi API tạo/xoá")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("openstack").setLevel(logging.WARNING)

    with open(args.config, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    start_http_server(cfg.get("metrics_port", 9300))
    Autoscaler(cfg, os.path.dirname(os.path.abspath(args.config)), args.dry_run).run(args.once)


if __name__ == "__main__":
    main()
