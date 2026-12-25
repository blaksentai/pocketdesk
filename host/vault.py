"""Encrypted storage for the computer's own sign-in (OS account) password.

The secret never leaves this computer: the phone can ask PocketDesk to *type*
it, but it can't read it back.

Encryption: a random 256-bit data key encrypts the vault (SHA-256 counter-mode
keystream + HMAC-SHA256, stdlib only). The data key itself is protected by the OS:
  Windows  DPAPI (machine scope, so both the normal agent and the unlock service can read it)
  macOS    login Keychain (`security`)
  Linux    Secret Service (`secret-tool`, GNOME Keyring / KWallet) when available,
           otherwise kept in config.json (file mode 600) — that's obfuscation, not real protection.
"""
import base64
import hashlib
import hmac
import json
import platform
import secrets
import shutil
import subprocess

import auth

SYSTEM = platform.system()
KEY_LABEL = "PocketDesk vault key"


# ------------------------------------------------------------------ data-key protection
if SYSTEM == "Windows":
    import ctypes
    from ctypes import wintypes

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32, _kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    _LOCAL_MACHINE, _UI_FORBIDDEN = 0x4, 0x1

    def _dpapi(data, protect):
        buf = ctypes.create_string_buffer(data, len(data))
        src, dst = _BLOB(len(data), buf), _BLOB()
        fn = _crypt32.CryptProtectData if protect else _crypt32.CryptUnprotectData
        args = (ctypes.byref(src), "PocketDesk", None, None, None, _LOCAL_MACHINE | _UI_FORBIDDEN, ctypes.byref(dst)) \
            if protect else (ctypes.byref(src), None, None, None, None, _UI_FORBIDDEN, ctypes.byref(dst))
        if not fn(*args):
            raise OSError("DPAPI failed: %d" % ctypes.GetLastError())
        try:
            return ctypes.string_at(dst.pbData, dst.cbData)
        finally:
            _kernel32.LocalFree(dst.pbData)


def _store_key(cfg, key):
    if SYSTEM == "Windows":
        cfg["vault_key"] = {"dpapi": base64.b64encode(_dpapi(key, True)).decode()}
        return "Windows DPAPI"
    if SYSTEM == "Darwin":
        subprocess.run(["security", "add-generic-password", "-U", "-a", "pocketdesk", "-s", KEY_LABEL,
                        "-w", key.hex()], check=True, capture_output=True)
        cfg["vault_key"] = {"keychain": True}
        return "macOS Keychain"
    if shutil.which("secret-tool"):
        r = subprocess.run(["secret-tool", "store", "--label", KEY_LABEL, "app", "pocketdesk"],
                           input=key.hex().encode(), capture_output=True)
        if r.returncode == 0:
            cfg["vault_key"] = {"secret_tool": True}
            return "Secret Service keyring"
    cfg["vault_key"] = {"plain": key.hex()}
    return "config file (no system keyring found)"


def _load_key(cfg):
    k = cfg.get("vault_key") or {}
    if "dpapi" in k:
        return _dpapi(base64.b64decode(k["dpapi"]), False)
    if k.get("keychain"):
        r = subprocess.run(["security", "find-generic-password", "-a", "pocketdesk", "-s", KEY_LABEL, "-w"],
                           capture_output=True, text=True, check=True)
        return bytes.fromhex(r.stdout.strip())
    if k.get("secret_tool"):
        r = subprocess.run(["secret-tool", "lookup", "app", "pocketdesk"], capture_output=True, text=True, check=True)
        return bytes.fromhex(r.stdout.strip())
    if "plain" in k:
        return bytes.fromhex(k["plain"])
    raise KeyError("no vault key")


# ------------------------------------------------------------------ cipher (stdlib)
def _stream(key, nonce, n):
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hashlib.sha256(key + nonce + i.to_bytes(8, "big")).digest()
        i += 1
    return bytes(out[:n])


def _encrypt(key, plain):
    nonce = secrets.token_bytes(16)
    ct = bytes(a ^ b for a, b in zip(plain, _stream(key, nonce, len(plain))))
    tag = hmac.new(key, b"pd1" + nonce + ct, hashlib.sha256).digest()
    return base64.b64encode(nonce + tag + ct).decode()


def _decrypt(key, blob):
    raw = base64.b64decode(blob)
    nonce, tag, ct = raw[:16], raw[16:48], raw[48:]
    if not hmac.compare_digest(tag, hmac.new(key, b"pd1" + nonce + ct, hashlib.sha256).digest()):
        raise ValueError("vault is corrupted or the key changed")
    return bytes(a ^ b for a, b in zip(ct, _stream(key, nonce, len(ct))))


# ------------------------------------------------------------------ public API
def save(username, password):
    cfg = auth.load_config()
    key = secrets.token_bytes(32)
    where = _store_key(cfg, key)
    cfg["vault"] = _encrypt(key, json.dumps({"username": username, "password": password}).encode())
    cfg["vault_where"] = where
    auth.save_config(cfg)
    return where


def load():
    """-> {'username', 'password'} or None"""
    cfg = auth.load_config()
    if "vault" not in cfg:
        return None
    try:
        return json.loads(_decrypt(_load_key(cfg), cfg["vault"]))
    except Exception:
        return None


def summary():
    cfg = auth.load_config()
    creds = load()
    return {"saved": bool(creds), "username": creds["username"] if creds else "",
            "protected_by": cfg.get("vault_where", ""), "unreadable": "vault" in cfg and not creds}


def clear():
    cfg = auth.load_config()
    k = cfg.pop("vault_key", {}) or {}
    cfg.pop("vault", None)
    cfg.pop("vault_where", None)
    auth.save_config(cfg)
    try:
        if k.get("keychain"):
            subprocess.run(["security", "delete-generic-password", "-a", "pocketdesk", "-s", KEY_LABEL], capture_output=True)
        elif k.get("secret_tool"):
            subprocess.run(["secret-tool", "clear", "app", "pocketdesk"], capture_output=True)
    except OSError:
        pass


# ------------------------------------------------------------------ sealing other private data
def seal(data: bytes) -> str:
    """Encrypt data that must stay on this computer (e.g. recent clipboard copies)."""
    if SYSTEM == "Windows":
        return "dpapi:" + base64.b64encode(_dpapi(data, True)).decode()
    cfg = auth.load_config()
    if "seal_key" not in cfg:
        cfg["seal_key"] = secrets.token_bytes(32).hex()
        auth.save_config(cfg)
    return "k:" + _encrypt(bytes.fromhex(cfg["seal_key"]), data)


def unseal(blob: str) -> bytes:
    if blob.startswith("dpapi:"):
        return _dpapi(base64.b64decode(blob[6:]), False)
    if blob.startswith("k:"):
        return _decrypt(bytes.fromhex(auth.load_config()["seal_key"]), blob[2:])
    raise ValueError("unknown sealed format")
