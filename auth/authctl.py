#!/usr/bin/env python3
"""Công cụ quản trị kho xác thực (Redis) - chạy trên máy DevStack.

  authctl.py seed [--users 5000] [--legacy-pct 0] [--time-cost 2]
                  [--memory-kib 19456] [--parallelism 1] [--force]
      Sinh tài khoản demo sv00001.. với mật khẩu "P@ss-<username>", băm
      Argon2id (hoặc PBKDF2 cho --legacy-pct % tài khoản, mô phỏng dữ liệu
      của hệ thống cũ; Auth API sẽ tự nâng cấp lên Argon2id khi đăng nhập).
  authctl.py rotate-key   Tạo khoá ký Ed25519 mới, giữ khoá trước đó để
                          token đã cấp vẫn kiểm tra được đến khi hết hạn.
  authctl.py unlock <username>   Mở khoá tài khoản bị khoá do sai nhiều lần.
  authctl.py status       Thống kê nhanh: số user, thuật toán hash, phiên.

Kết nối Redis bằng tài khoản admin trong biến AUTH_REDIS_ADMIN_URL
(setup.sh ghi vào /etc/auth-api/admin.env).
Thư viện: argon2-cffi, redis, cryptography (cài trong venv bởi setup.sh).
"""
import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import redis
from argon2 import PasswordHasher
from argon2.low_level import Type
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)

KEYS = "auth:keys"
KEEP_KEYS = 2              # khoá đang dùng + khoá ngay trước đó
LEGACY_ITERATIONS = 10000  # mô phỏng hệ thống cũ (PBKDF2-SHA256)


def connect():
    url = os.environ.get("AUTH_REDIS_ADMIN_URL")
    if not url:
        sys.exit("Thiếu AUTH_REDIS_ADMIN_URL (source /etc/auth-api/admin.env)")
    return redis.Redis.from_url(url, decode_responses=True)


def legacy_pbkdf2(password):
    salt = secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(),
                                 LEGACY_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        LEGACY_ITERATIONS, salt, base64.b64encode(digest).decode())


def cmd_seed(r, args):
    ph = PasswordHasher(time_cost=args.time_cost,
                        memory_cost=args.memory_kib,
                        parallelism=args.parallelism, type=Type.ID)
    n_legacy = args.users * args.legacy_pct // 100

    def make(i):
        username = f"sv{i:05d}"
        key = f"user:{username}"
        if not args.force and r.exists(key):
            return 0
        password = f"P@ss-{username}"
        pwd = legacy_pbkdf2(password) if i <= n_legacy else ph.hash(password)
        r.set(key, json.dumps({"pwd": pwd,
                               "full_name": f"Sinh viên {i:05d}",
                               "student_id": f"2026{i:05d}"},
                              ensure_ascii=False))
        return 1

    t0 = time.time()
    # argon2-cffi nhả GIL khi băm -> dùng nhiều luồng tận dụng mọi vCPU
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        created = sum(pool.map(make, range(1, args.users + 1)))
    print(f"[✓] Đã tạo {created}/{args.users} tài khoản "
          f"(Argon2id t={args.time_cost} m={args.memory_kib}KiB "
          f"p={args.parallelism}; {n_legacy} tài khoản PBKDF2 cũ) "
          f"trong {time.time() - t0:.1f}s")


def cmd_rotate_key(r, _args):
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM,
                            serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    kid = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
    doc = json.loads(r.get(KEYS) or '{"keys": []}')
    doc["keys"] = ([{"kid": kid, "alg": "EdDSA", "private_pem": pem,
                     "created": int(time.time())}] + doc["keys"])[:KEEP_KEYS]
    doc["active"] = kid
    r.set(KEYS, json.dumps(doc))
    print(f"[✓] Khoá ký mới kid={kid}; các khoá đang giữ: "
          f"{[k['kid'] for k in doc['keys']]}")


def cmd_unlock(r, args):
    u = args.username.strip().lower()
    n = r.delete(f"lock:{u}", f"fail:{u}")
    print(f"[✓] Đã mở khoá {u}" if n else f"[i] {u} không bị khoá")


def cmd_status(r, _args):
    algos, users = {}, 0
    for key in r.scan_iter("user:*", count=1000):
        users += 1
        pwd = json.loads(r.get(key) or "{}").get("pwd", "")
        algo = pwd.split("$")[1] if pwd.startswith("$") else pwd.split("$")[0]
        algos[algo] = algos.get(algo, 0) + 1
    def count(pattern):
        return sum(1 for _ in r.scan_iter(pattern, count=1000))

    doc = json.loads(r.get(KEYS) or "{}")
    print(f"Tài khoản: {users} {algos}")
    print(f"Phiên đang mở: {count('sess:*')} | đang khoá: {count('lock:*')}")
    print(f"Khoá ký: active={doc.get('active')} "
          f"giữ={[k['kid'] for k in doc.get('keys', [])]}")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed")
    s.add_argument("--users", type=int, default=5000)
    s.add_argument("--legacy-pct", type=int, default=0)
    s.add_argument("--time-cost", type=int, default=2)
    s.add_argument("--memory-kib", type=int, default=19456)
    s.add_argument("--parallelism", type=int, default=1)
    s.add_argument("--force", action="store_true",
                   help="ghi đè tài khoản đã có (băm lại toàn bộ)")
    sub.add_parser("rotate-key")
    u = sub.add_parser("unlock")
    u.add_argument("username")
    sub.add_parser("status")
    args = p.parse_args()
    r = connect()
    {"seed": cmd_seed, "rotate-key": cmd_rotate_key, "unlock": cmd_unlock,
     "status": cmd_status}[args.cmd](r, args)


if __name__ == "__main__":
    main()
