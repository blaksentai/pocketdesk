"""Password hashing, signed session tokens and login rate limiting (stdlib only)."""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
TOKEN_TTL = 30 * 24 * 3600  # 30 days


def load_config():
    if not os.path.exists(CONFIG_PATH):
        return {}
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_b64, dk_b64 = stored.split("$")
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
    except ValueError:
        return False
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(dk, expected)


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def make_token(secret: str, ttl: int = TOKEN_TTL) -> str:
    payload = _b64(json.dumps({"exp": int(time.time()) + ttl, "n": secrets.token_hex(4)}).encode())
    sig = _b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())
    return payload + "." + sig


def check_token(secret: str, token: str) -> bool:
    if not token or "." not in token:
        return False
    payload, sig = token.rsplit(".", 1)
    good = _b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, good):
        return False
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return data["exp"] > time.time()
    except Exception:
        return False


class RateLimiter:
    """Locks an IP out after too many failed logins."""

    def __init__(self, max_failures=5, window=300, lockout=900):
        self.max_failures, self.window, self.lockout = max_failures, window, lockout
        self.failures = {}  # ip -> [timestamps]
        self.locked = {}  # ip -> until

    def is_locked(self, ip):
        until = self.locked.get(ip)
        if until and until > time.time():
            return int(until - time.time())
        self.locked.pop(ip, None)
        return 0

    def fail(self, ip):
        now = time.time()
        hist = [t for t in self.failures.get(ip, []) if now - t < self.window] + [now]
        self.failures[ip] = hist
        if len(hist) >= self.max_failures:
            self.locked[ip] = now + self.lockout
            self.failures.pop(ip, None)

    def success(self, ip):
        self.failures.pop(ip, None)


def make_signed(secret: str, data: dict, ttl: int) -> str:
    """Short-lived signed link token carrying data (e.g. which file a download link is for)."""
    payload = _b64(json.dumps({**data, "exp": int(time.time()) + ttl}).encode())
    return payload + "." + _b64(hmac.new(secret.encode(), b"link:" + payload.encode(), hashlib.sha256).digest())


def check_signed(secret: str, token: str):
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    good = _b64(hmac.new(secret.encode(), b"link:" + payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, good):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return data if data.get("exp", 0) > time.time() else None
    except Exception:
        return None
