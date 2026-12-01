#!/usr/bin/env python3
"""Auth API v2 - dịch vụ xác thực chạy trong mỗi VM của nhóm autoscale.

Endpoint:
  POST /login            {"username", "password"}
                         -> 200 access_token (JWT EdDSA, 15') + refresh_token
                         -> 401 sai thông tin | 429 tài khoản tạm khoá
                         -> 503 quá tải (hàng đợi băm mật khẩu đầy)
  POST /token/refresh    {"refresh_token"} -> cặp token mới (xoay vòng)
  POST /logout           Bearer access token -> thu hồi phiên (204)
  GET  /profile          Bearer access token -> thông tin người dùng
  GET  /.well-known/jwks.json   khoá công khai để dịch vụ khác tự kiểm tra JWT
  GET  /health           readiness: Redis + khoá ký sẵn sàng (autoscaler dùng)
  GET  /livez            liveness: tiến trình còn chạy
  GET  /                 hostname của VM (quan sát cân bằng tải)

Thiết kế:
  * Mật khẩu: Argon2id (RFC 9106, lựa chọn số 1 của OWASP), chuỗi PHC
    "$argon2id$v=19$m=..,t=..,p=..$salt$hash" tự mô tả tham số. Gọi thẳng
    libargon2 (bản cài đặt tham chiếu, có sẵn trong Ubuntu cloud image) qua
    ctypes: không cần pip/apt khi VM boot, và ctypes nhả GIL khi băm.
  * Băm lại khi đăng nhập (rehash-on-login): hash cũ PBKDF2 hoặc Argon2 với
    tham số yếu hơn cấu hình hiện tại được nâng cấp ngay khi người dùng đăng
    nhập đúng -> đổi thuật toán/tham số mà không bắt ai đổi mật khẩu.
  * Token: JWT (RFC 7519) ký bất đối xứng Ed25519 (RFC 8037), header có
    "kid" và typ "at+jwt" (RFC 9068). Chỉ chấp nhận alg EdDSA (không tin
    "alg" do client gửi), kiểm tra iss/aud/exp/nbf.
  * Refresh token: chuỗi ngẫu nhiên 256 bit, chỉ lưu SHA-256 trong Redis,
    dùng một lần và xoay vòng; dùng lại token cũ = dấu hiệu bị đánh cắp ->
    thu hồi cả phiên.
  * Chống dò mật khẩu: khoá tạm tài khoản sau MAX_FAILED lần sai; kiểm tra
    khoá TRƯỚC khi băm nên tấn công không tốn CPU của hệ thống. User không
    tồn tại vẫn băm với hash giả và vẫn bị đếm -> không lộ user tồn tại.
  * Stateless ở tầng VM: mọi trạng thái (user, phiên, bộ đếm, khoá ký) nằm
    trong Redis dùng chung -> VM nào cũng phục vụ được, scale in không làm
    mất phiên.
  * Giới hạn số lượt băm đồng thời (Argon2 tốn RAM): yêu cầu chờ quá
    HASH_QUEUE_TIMEOUT giây thì trả 503 + Retry-After thay vì làm sập VM.
Chỉ dùng thư viện chuẩn Python + python3-jwt + python3-cryptography
(đều có sẵn trong Ubuntu 24.04 minimal cloud image).
"""
import base64
import ctypes
import ctypes.util
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)

HOST = socket.gethostname()
log = logging.getLogger("auth-api")


def env_int(name, default):
    return int(os.environ.get(name, default))


class Config:
    """Đọc cấu hình một chỗ, từ biến môi trường (systemd EnvironmentFile)."""
    REDIS_URL = os.environ.get("AUTH_REDIS_URL", "")
    ISSUER = os.environ.get("AUTH_ISSUER", "http://auth.cloud.local")
    AUDIENCE = os.environ.get("AUTH_AUDIENCE", "student-portal")
    ACCESS_TTL = env_int("ACCESS_TOKEN_TTL", 900)        # 15 phút
    REFRESH_TTL = env_int("REFRESH_TOKEN_TTL", 1800)     # nghỉ 30' là hết
    SESSION_MAX_AGE = env_int("SESSION_MAX_AGE", 28800)  # tối đa 8 giờ
    MAX_FAILED = env_int("MAX_FAILED_LOGINS", 5)
    FAIL_WINDOW = env_int("FAILED_LOGIN_WINDOW", 900)
    LOCK_SECONDS = env_int("LOCK_SECONDS", 900)
    # Tham số Argon2id mục tiêu (OWASP: m=19 MiB, t=2, p=1)
    ARGON2_T = env_int("ARGON2_TIME_COST", 2)
    ARGON2_M = env_int("ARGON2_MEMORY_KIB", 19456)
    ARGON2_P = env_int("ARGON2_PARALLELISM", 1)
    HASH_CONCURRENCY = env_int("HASH_CONCURRENCY", 2)
    HASH_QUEUE_TIMEOUT = env_int("HASH_QUEUE_TIMEOUT", 20)
    TRUSTED_PROXIES = set(
        os.environ.get("TRUSTED_PROXIES", "172.24.4.1").split(","))
    LISTEN_PORT = env_int("LISTEN_PORT", 80)
    DEBUG_ENDPOINTS = os.environ.get("ENABLE_DEBUG_ENDPOINTS") == "1"
    JWT_LEEWAY = 30


USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,64}$")
MAX_PASSWORD_LEN = 256     # chặn mật khẩu cực dài làm tốn CPU
MAX_BODY = 4096


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


# ---------------------------------------------------------------------------
# Argon2id qua libargon2 (ctypes)
# ---------------------------------------------------------------------------
class Argon2id:
    ARGON2_OK = 0
    ARGON2_VERIFY_MISMATCH = -35
    ARGON2_ID = 2
    SALT_LEN = 16
    HASH_LEN = 32
    PHC_RE = re.compile(r"^\$argon2id\$v=19\$m=(\d+),t=(\d+),p=(\d+)\$")

    def __init__(self, time_cost, memory_kib, parallelism):
        self.params = (time_cost, memory_kib, parallelism)
        name = ctypes.util.find_library("argon2") or "libargon2.so.1"
        lib = ctypes.CDLL(name)
        u32, size = ctypes.c_uint32, ctypes.c_size_t
        self._hash = lib.argon2id_hash_encoded
        self._hash.argtypes = [u32, u32, u32, ctypes.c_char_p, size,
                               ctypes.c_char_p, size, size,
                               ctypes.c_char_p, size]
        self._hash.restype = ctypes.c_int
        self._verify = lib.argon2id_verify
        self._verify.argtypes = [ctypes.c_char_p, ctypes.c_char_p, size]
        self._verify.restype = ctypes.c_int
        self._enclen = lib.argon2_encodedlen
        self._enclen.argtypes = [u32, u32, u32, u32, u32, ctypes.c_int]
        self._enclen.restype = size
        self._errmsg = lib.argon2_error_message
        self._errmsg.argtypes = [ctypes.c_int]
        self._errmsg.restype = ctypes.c_char_p

    def hash(self, password):
        t, m, p = self.params
        salt = secrets.token_bytes(self.SALT_LEN)
        n = self._enclen(t, m, p, self.SALT_LEN, self.HASH_LEN,
                         self.ARGON2_ID)
        buf = ctypes.create_string_buffer(n)
        rc = self._hash(t, m, p, password, len(password), salt, len(salt),
                        self.HASH_LEN, buf, n)
        if rc != self.ARGON2_OK:
            raise RuntimeError(self._errmsg(rc).decode())
        return buf.value.decode()

    def verify(self, encoded, password):
        rc = self._verify(encoded.encode(), password, len(password))
        if rc == self.ARGON2_OK:
            return True
        if rc == self.ARGON2_VERIFY_MISMATCH:
            return False
        raise ValueError("hash Argon2 hỏng: " + self._errmsg(rc).decode())

    def needs_rehash(self, encoded):
        m = self.PHC_RE.match(encoded)
        if not m:
            return True
        mem, t, p = (int(x) for x in m.groups())
        return (t, mem, p) != self.params


class PasswordHasher:
    """Kiểm tra mật khẩu theo định dạng hash lưu trong CSDL.

    Hỗ trợ "$argon2id$..." (hiện hành) và "pbkdf2_sha256$..." (hệ thống cũ,
    định dạng của Django) để chuyển đổi dần sang Argon2id.
    """

    def __init__(self, argon2):
        self.argon2 = argon2
        # Hash giả cho user không tồn tại: thời gian xử lý như user thật
        self.dummy = argon2.hash(secrets.token_bytes(16))

    def verify(self, encoded, password):
        if encoded.startswith("$argon2id$"):
            return self.argon2.verify(encoded, password)
        if encoded.startswith("pbkdf2_sha256$"):
            _, iters, salt, digest = encoded.split("$", 3)
            calc = hashlib.pbkdf2_hmac("sha256", password, salt.encode(),
                                       int(iters))
            return hmac.compare_digest(base64.b64encode(calc).decode(),
                                       digest)
        raise ValueError("định dạng hash không hỗ trợ")

    def needs_rehash(self, encoded):
        return self.argon2.needs_rehash(encoded)


# ---------------------------------------------------------------------------
# Redis client tối giản (giao thức RESP2) - tránh phải cài thêm gói vào VM
# ---------------------------------------------------------------------------
class RedisError(Exception):
    """Lỗi do Redis trả về (ví dụ NOPERM, WRONGTYPE)."""


class Redis:
    def __init__(self, url, pool_size=32, timeout=3.0):
        u = urlparse(url)
        if u.scheme != "redis" or not u.hostname:
            raise ValueError("AUTH_REDIS_URL phải dạng redis://user:pass@host"
                             ":port/db")
        self.addr = (u.hostname, u.port or 6379)
        self.user = unquote(u.username) if u.username else None
        self.password = unquote(u.password) if u.password else None
        self.db = int(u.path.lstrip("/") or 0)
        self.timeout = timeout
        self.pool = queue.LifoQueue(maxsize=pool_size)

    def _connect(self):
        sock = socket.create_connection(self.addr, self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn = (sock, sock.makefile("rb"))
        if self.password is not None:
            creds = [self.password]
            if self.user:
                creds.insert(0, self.user)
            self._call(conn, "AUTH", *creds)
        if self.db:
            self._call(conn, "SELECT", self.db)
        return conn

    def _call(self, conn, *args):
        sock, rfile = conn
        parts = [b"*%d\r\n" % len(args)]
        for a in args:
            b = a if isinstance(a, bytes) else str(a).encode()
            parts.append(b"$%d\r\n%s\r\n" % (len(b), b))
        sock.sendall(b"".join(parts))
        return self._read(rfile)

    def _read(self, rfile):
        line = rfile.readline()
        if not line.endswith(b"\r\n"):
            raise ConnectionError("Redis đóng kết nối")
        kind, rest = line[:1], line[1:-2]
        if kind == b"+":
            return rest.decode()
        if kind == b"-":
            raise RedisError(rest.decode())
        if kind == b":":
            return int(rest)
        if kind == b"$":
            n = int(rest)
            return None if n < 0 else rfile.read(n + 2)[:-2].decode()
        if kind == b"*":
            n = int(rest)
            return None if n < 0 else [self._read(rfile) for _ in range(n)]
        raise ConnectionError("phản hồi Redis không hợp lệ")

    @staticmethod
    def _close(conn):
        try:
            conn[1].close()
            conn[0].close()
        except OSError:
            pass

    def execute(self, *args):
        # Thử lại 1 lần nếu kết nối lấy từ pool đã chết (Redis vừa restart)
        for attempt in (0, 1):
            pooled = True
            try:
                conn = self.pool.get_nowait()
            except queue.Empty:
                conn, pooled = self._connect(), False
            try:
                result = self._call(conn, *args)
            except RedisError:
                self._release(conn)
                raise
            except (OSError, ConnectionError):
                self._close(conn)
                if pooled and attempt == 0:
                    continue
                raise
            self._release(conn)
            return result

    def _release(self, conn):
        try:
            self.pool.put_nowait(conn)
        except queue.Full:
            self._close(conn)

    def get_json(self, key):
        raw = self.execute("GET", key)
        return json.loads(raw) if raw else None

    def set_json(self, key, obj, ttl=None):
        args = ["SET", key, json.dumps(obj, separators=(",", ":"))]
        if ttl:
            args += ["EX", max(1, int(ttl))]
        return self.execute(*args)


# ---------------------------------------------------------------------------
# Khoá ký JWT (Ed25519) - lưu trong Redis như Keycloak lưu khoá realm trong DB
# ---------------------------------------------------------------------------
class KeyRing:
    KEY = "auth:keys"
    RELOAD_EVERY = 60

    def __init__(self, redis):
        self.redis = redis
        self.lock = threading.Lock()
        self.loaded_at = 0.0
        self.active_kid = None
        self.private = {}
        self.public = {}

    def _load(self):
        doc = self.redis.get_json(self.KEY)
        if not doc or not doc.get("keys"):
            raise LookupError("chưa có khoá ký trong Redis (auth:keys)")
        private, public = {}, {}
        for k in doc["keys"]:
            key = serialization.load_pem_private_key(
                k["private_pem"].encode(), password=None)
            if not isinstance(key, Ed25519PrivateKey):
                continue
            private[k["kid"]] = key
            public[k["kid"]] = key.public_key()
        with self.lock:
            self.private, self.public = private, public
            self.active_kid = doc["active"]
            self.loaded_at = time.monotonic()

    def ensure(self, force=False):
        age = time.monotonic() - self.loaded_at
        if force and age < 5:          # chống bị ép tải lại liên tục
            return
        if force or age > self.RELOAD_EVERY or not self.active_kid:
            self._load()

    def signing_key(self):
        self.ensure()
        return self.active_kid, self.private[self.active_kid]

    def verify_key(self, kid):
        self.ensure()
        if kid not in self.public:
            self.ensure(force=True)    # có thể vừa xoay khoá
        return self.public.get(kid)

    def jwks(self):
        self.ensure()
        keys = []
        for kid, pub in self.public.items():
            raw = pub.public_bytes(serialization.Encoding.Raw,
                                   serialization.PublicFormat.Raw)
            keys.append({"kty": "OKP", "crv": "Ed25519", "x": b64url(raw),
                         "kid": kid, "alg": "EdDSA", "use": "sig"})
        return {"keys": keys}


# ---------------------------------------------------------------------------
# Nghiệp vụ xác thực
# ---------------------------------------------------------------------------
class AuthError(Exception):
    def __init__(self, status, code, message, headers=None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.headers = headers or {}


INVALID_CREDENTIALS = AuthError(
    401, "invalid_credentials", "Tên đăng nhập hoặc mật khẩu không chính xác.")


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


class AuthService:
    def __init__(self, cfg, redis, hasher, keyring):
        self.cfg = cfg
        self.redis = redis
        self.hasher = hasher
        self.keyring = keyring
        self.hash_slots = threading.BoundedSemaphore(cfg.HASH_CONCURRENCY)

    # ---- đăng nhập ---------------------------------------------------------
    def login(self, username, password, ip):
        r = self.redis
        ttl = r.execute("TTL", f"lock:{username}")
        if ttl and ttl > 0:
            log.warning("login.locked user=%s ip=%s", username, ip)
            minutes = (ttl + 59) // 60
            raise AuthError(
                429, "account_locked",
                "Tài khoản tạm thời bị khoá do đăng nhập sai nhiều lần. "
                f"Vui lòng thử lại sau {minutes} phút.",
                {"Retry-After": str(ttl)})

        user = r.get_json(f"user:{username}")
        stored = user["pwd"] if user else self.hasher.dummy
        t0 = time.perf_counter()
        if not self.hash_slots.acquire(timeout=self.cfg.HASH_QUEUE_TIMEOUT):
            raise AuthError(503, "server_busy",
                            "Hệ thống đang quá tải, vui lòng thử lại sau "
                            "ít giây.", {"Retry-After": "5"})
        try:
            ok = self.hasher.verify(stored, password) and user is not None
            new_hash = None
            if ok and self.hasher.needs_rehash(stored):
                new_hash = self.hasher.argon2.hash(password)
        finally:
            self.hash_slots.release()
        hash_ms = round((time.perf_counter() - t0) * 1000)

        if not ok:
            self._record_failure(username, ip)
            raise INVALID_CREDENTIALS

        r.execute("DEL", f"fail:{username}")
        if new_hash:
            user["pwd"] = new_hash
            r.set_json(f"user:{username}", user)
            log.info("password.rehashed user=%s", username)
        tokens = self._new_session(username)
        log.info("login.success user=%s ip=%s", username, ip)
        return dict(tokens, hash_ms=hash_ms)

    def _record_failure(self, username, ip):
        key = f"fail:{username}"
        # SET NX EX trước rồi INCR: bộ đếm luôn có TTL kể cả khi lỗi giữa chừng
        self.redis.execute("SET", key, 0, "EX", self.cfg.FAIL_WINDOW, "NX")
        fails = self.redis.execute("INCR", key)
        log.warning("login.failure user=%s ip=%s count=%d", username, ip,
                    fails)
        if fails >= self.cfg.MAX_FAILED:
            self.redis.execute("SET", f"lock:{username}", 1,
                               "EX", self.cfg.LOCK_SECONDS)
            self.redis.execute("DEL", key)
            log.warning("account.locked user=%s ip=%s seconds=%d", username,
                        ip, self.cfg.LOCK_SECONDS)

    # ---- phiên và token ----------------------------------------------------
    def _new_session(self, username):
        sid = secrets.token_urlsafe(16)
        now = int(time.time())
        self.redis.set_json(f"sess:{sid}", {"sub": username, "iat": now},
                            self.cfg.SESSION_MAX_AGE)
        return self._issue(username, sid, now + self.cfg.SESSION_MAX_AGE)

    def _issue(self, username, sid, session_exp):
        now = int(time.time())
        kid, key = self.keyring.signing_key()
        claims = {
            "iss": self.cfg.ISSUER, "aud": self.cfg.AUDIENCE,
            "sub": username, "sid": sid, "jti": secrets.token_urlsafe(16),
            "iat": now, "nbf": now,
            "exp": min(now + self.cfg.ACCESS_TTL, session_exp),
        }
        access = jwt.encode(claims, key, algorithm="EdDSA",
                            headers={"kid": kid, "typ": "at+jwt"})
        refresh = secrets.token_urlsafe(32)
        refresh_ttl = min(self.cfg.REFRESH_TTL, session_exp - now)
        self.redis.set_json(f"rt:{token_hash(refresh)}",
                            {"sub": username, "sid": sid,
                             "sexp": session_exp}, refresh_ttl)
        return {"access_token": access, "token_type": "Bearer",
                "expires_in": claims["exp"] - now,
                "refresh_token": refresh, "refresh_expires_in": refresh_ttl}

    def refresh(self, refresh_token, ip):
        h = token_hash(refresh_token)
        # GETDEL: nguyên tử -> hai yêu cầu đồng thời không cùng dùng được 1 token
        data = self.redis.execute("GETDEL", f"rt:{h}")
        invalid = AuthError(401, "invalid_grant",
                            "Phiên đăng nhập đã hết hạn, vui lòng đăng nhập "
                            "lại.")
        if not data:
            sid = self.redis.execute("GET", f"rt:used:{h}")
            if sid:
                # Token đã dùng rồi mà vẫn bị gửi lại -> có thể đã bị đánh cắp
                self.redis.execute("DEL", f"sess:{sid}")
                log.warning("refresh.reuse_detected sid=%s ip=%s "
                            "-> thu hồi phiên", sid, ip)
            raise invalid
        data = json.loads(data)
        now = int(time.time())
        self.redis.execute("SET", f"rt:used:{h}", data["sid"],
                           "EX", max(1, data["sexp"] - now))
        if not self.redis.execute("EXISTS", f"sess:{data['sid']}"):
            raise invalid
        return self._issue(data["sub"], data["sid"], data["sexp"])

    def verify_access(self, token):
        invalid = AuthError(401, "invalid_token",
                            "Token không hợp lệ hoặc đã hết hạn.",
                            {"WWW-Authenticate":
                             'Bearer error="invalid_token"'})
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            key = self.keyring.verify_key(kid) if isinstance(kid, str) \
                else None
            if key is None or header.get("typ") != "at+jwt":
                raise invalid
            claims = jwt.decode(
                token, key, algorithms=["EdDSA"],
                audience=self.cfg.AUDIENCE, issuer=self.cfg.ISSUER,
                leeway=self.cfg.JWT_LEEWAY,
                options={"require": ["exp", "iat", "nbf", "sub", "jti",
                                     "iss", "aud", "sid"]})
        except jwt.InvalidTokenError:
            raise invalid from None
        # Phiên đã bị đăng xuất / thu hồi thì token cũng hết hiệu lực
        if not self.redis.execute("EXISTS", f"sess:{claims['sid']}"):
            raise invalid
        return claims

    def logout(self, claims, ip):
        self.redis.execute("DEL", f"sess:{claims['sid']}")
        log.info("logout user=%s ip=%s", claims["sub"], ip)

    def profile(self, claims):
        user = self.redis.get_json(f"user:{claims['sub']}") or {}
        return {"username": claims["sub"],
                "full_name": user.get("full_name"),
                "student_id": user.get("student_id"), "host": HOST}

    def ready(self):
        self.redis.execute("PING")
        self.keyring.ensure()


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    service = None   # AuthService, gán khi khởi động

    def send_response(self, code, message=None):
        # Không gửi header "Server: BaseHTTP/x Python/y" (lộ phiên bản)
        self.log_request(code)
        self.send_response_only(code, message)
        self.send_header("Date", self.date_time_string())

    def log_message(self, *args):
        pass

    def client_ip(self):
        ip = self.client_address[0]
        real = self.headers.get("X-Real-IP")
        if real and ip in Config.TRUSTED_PROXIES:
            return real[:45]
        return ip

    def _send(self, code, obj=None, ctype="application/json; charset=utf-8",
              headers=None):
        if obj is None:
            data = b""
        elif isinstance(obj, str):
            data = obj.encode()
        else:
            data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if data:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Served-By", HOST)
        self.end_headers()
        self.wfile.write(data)

    def _error(self, err):
        self._send(err.status, {"error": err.code, "message": err.message,
                                "host": HOST}, headers=err.headers)

    def _json_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            raise AuthError(413, "invalid_request", "Dữ liệu gửi lên quá lớn.")
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise AuthError(400, "invalid_request",
                            "Dữ liệu gửi lên phải là JSON object.")
        return body

    def _bearer_claims(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or len(auth) > 4096:
            raise AuthError(401, "invalid_token", "Thiếu access token.",
                            {"WWW-Authenticate": "Bearer"})
        return self.service.verify_access(auth[7:].strip())

    def _dispatch(self, routes):
        path = urlparse(self.path).path
        handler = routes.get(path)
        if handler is None:
            self.close_connection = True   # body (nếu có) chưa được đọc
            return self._send(404, {"error": "not_found",
                                    "message": "Không tìm thấy tài nguyên."})
        try:
            handler()
        except AuthError as e:
            self._error(e)
        except (OSError, ConnectionError, RedisError, LookupError) as e:
            log.error("backend lỗi ở %s: %s", path, e)
            self._send(503, {"error": "service_unavailable",
                             "message": "Dịch vụ tạm thời gián đoạn, vui "
                                        "lòng thử lại sau.", "host": HOST},
                       headers={"Retry-After": "5"})
        except Exception:   # noqa: BLE001 - không lộ stack trace ra ngoài
            log.exception("lỗi không mong đợi ở %s", path)
            self._send(500, {"error": "internal_error",
                             "message": "Đã có lỗi xảy ra, vui lòng thử lại "
                                        "sau."})

    # ---- POST -------------------------------------------------------------
    def do_POST(self):
        self._dispatch({"/login": self.post_login,
                        "/token/refresh": self.post_refresh,
                        "/logout": self.post_logout})

    def post_login(self):
        body = self._json_body()
        username = body.get("username")
        password = body.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            raise AuthError(400, "invalid_request",
                            "Vui lòng nhập tên đăng nhập và mật khẩu.")
        username = username.strip().lower()
        if not USERNAME_RE.match(username) or not password \
                or len(password) > MAX_PASSWORD_LEN:
            # Không tiết lộ lý do cụ thể, cũng không băm vô ích
            raise INVALID_CREDENTIALS
        result = self.service.login(username, password.encode(),
                                    self.client_ip())
        self._send(200, dict(result, host=HOST))

    def post_refresh(self):
        token = self._json_body().get("refresh_token")
        if not isinstance(token, str) or not 20 <= len(token) <= 128:
            raise AuthError(400, "invalid_request", "Thiếu refresh_token.")
        self._send(200, dict(self.service.refresh(token, self.client_ip()),
                             host=HOST))

    def post_logout(self):
        claims = self._bearer_claims()
        self.service.logout(claims, self.client_ip())
        self._send(204)

    # ---- GET --------------------------------------------------------------
    def do_GET(self):
        self._dispatch({"/": self.get_root, "/health": self.get_health,
                        "/livez": self.get_livez,
                        "/profile": self.get_profile,
                        "/.well-known/jwks.json": self.get_jwks,
                        "/work": self.get_work})

    def get_root(self):
        self._send(200, {"host": HOST, "service": "auth-api", "endpoints": [
            "POST /login", "POST /token/refresh", "POST /logout",
            "GET /profile", "GET /.well-known/jwks.json", "GET /health"]})

    def get_livez(self):
        self._send(200, "ok", "text/plain")

    def get_health(self):
        try:
            self.service.ready()
        except (OSError, ConnectionError, RedisError, LookupError) as e:
            log.warning("chưa sẵn sàng: %s", e)
            return self._send(503, "not ready", "text/plain")
        self._send(200, "ok", "text/plain")

    def get_profile(self):
        self._send(200, self.service.profile(self._bearer_claims()))

    def get_jwks(self):
        self._send(200, self.service.keyring.jwks(),
                   ctype="application/jwk-set+json",
                   headers={"Cache-Control": "public, max-age=300"})

    def get_work(self):
        # Chỉ để thử tải thủ công; tắt mặc định (không để endpoint debug)
        if not Config.DEBUG_ENDPOINTS:
            return self._send(404, {"error": "not_found"})
        try:
            q = parse_qs(urlparse(self.path).query)
            ms = max(1, min(int(q.get("ms", ["100"])[0]), 5000))
        except ValueError:
            ms = 100
        end = time.perf_counter() + ms / 1000.0
        while time.perf_counter() < end:
            pass
        self._send(200, {"host": HOST, "work_ms": ms})


class Server(ThreadingHTTPServer):
    request_queue_size = 128   # mặc định chỉ 5 -> từ chối kết nối khi tải đột biến
    daemon_threads = True


def benchmark(argon2, rounds=5):
    """Đo thời gian băm với tham số hiện tại để chọn tham số cho môi trường."""
    times = []
    for _ in range(rounds):
        t0 = time.perf_counter()
        argon2.hash(b"benchmark-password")
        times.append((time.perf_counter() - t0) * 1000)
    t, m, p = argon2.params
    print(f"Argon2id t={t} m={m}KiB p={p}: "
          f"trung bình {sum(times) / len(times):.0f} ms, "
          f"min {min(times):.0f} ms, max {max(times):.0f} ms")


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    argon2 = Argon2id(Config.ARGON2_T, Config.ARGON2_M, Config.ARGON2_P)
    if "--benchmark" in sys.argv:
        return benchmark(argon2)
    if not Config.REDIS_URL:
        sys.exit("Thiếu AUTH_REDIS_URL (xem /etc/auth-api/auth.env)")
    redis = Redis(Config.REDIS_URL)
    Handler.service = AuthService(Config, redis, PasswordHasher(argon2),
                                  KeyRing(redis))
    log.info("Auth API lắng nghe :%d (Argon2id t=%d m=%dKiB p=%d, "
             "băm đồng thời tối đa %d)", Config.LISTEN_PORT, *argon2.params,
             Config.HASH_CONCURRENCY)
    Server(("0.0.0.0", Config.LISTEN_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
