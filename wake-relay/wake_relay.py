#!/usr/bin/env python3
"""PocketDesk wake relay — run on an always-on device on your home network
(Raspberry Pi, NAS, old laptop). It sends Wake-on-LAN "magic packets" to power
your computer on, and reports whether it's up. Python 3.8+, no dependencies.

    python3 wake_relay.py --setup     # first run: password, MAC address, etc.
    python3 wake_relay.py             # serve on port 8766
"""
import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay_config.json")
CFG = {}
FAILS, LOCKED = {}, {}


# ---------------------------------------------------------------- auth
def hash_password(pw):
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$%s$%s" % (base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def verify_password(pw, stored):
    try:
        _, s, d = stored.split("$")
        dk = hashlib.scrypt(pw.encode(), salt=base64.b64decode(s), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(dk, base64.b64decode(d))
    except Exception:
        return False


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def make_token(ttl=180 * 24 * 3600):
    payload = _b64(json.dumps({"exp": int(time.time()) + ttl}).encode())
    return payload + "." + _b64(hmac.new(CFG["secret"].encode(), payload.encode(), hashlib.sha256).digest())


def check_token(tok):
    if not tok or "." not in tok:
        return False
    payload, sig = tok.rsplit(".", 1)
    good = _b64(hmac.new(CFG["secret"].encode(), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, good):
        return False
    try:
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"] > time.time()
    except Exception:
        return False


# ---------------------------------------------------------------- wake + status
def send_magic_packet(mac, broadcast="255.255.255.255", port=9):
    hexmac = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(hexmac) != 12:
        raise ValueError("Bad MAC address: %s" % mac)
    packet = b"\xff" * 6 + bytes.fromhex(hexmac) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(3):  # UDP is lossy; repeat
            s.sendto(packet, (broadcast, port))
            s.sendto(packet, (broadcast, 7))
            time.sleep(0.05)


def host_status():
    """online = machine answers on any port (a refused connection still proves it's up).
    agent = PocketDesk itself is accepting connections."""
    host = CFG.get("host_ip")
    if not host:
        return {"online": None, "agent": None}
    agent_port = int(CFG.get("agent_port", 8765))
    online = agent = False
    for port in (agent_port, 445, 22, 3389, 5900, 139):
        try:
            with socket.create_connection((host, port), timeout=0.8):
                online = True
                agent = agent or port == agent_port
        except ConnectionRefusedError:
            online = True
        except OSError:
            pass
        if online and port != agent_port:
            break
    return {"online": online, "agent": agent}


# ---------------------------------------------------------------- HTTP
PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>PocketDesk Wake</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0d12;color:#e8ebf2;
font:16px -apple-system,Segoe UI,Roboto,sans-serif}.c{width:min(340px,90vw);background:#151922;border:1px solid #2a3142;
border-radius:20px;padding:26px;display:flex;flex-direction:column;gap:12px;text-align:center}
input,button{font:inherit;padding:14px;border-radius:12px;border:1px solid #2a3142;background:#0b0d12;color:inherit}
button{background:#3ecf8e;border:0;color:#04210f;font-weight:700}#s{color:#8a93a6;font-size:14px}</style></head>
<body><div class="c"><h2 style="margin:0">Power on your computer</h2><p id="s">Checking…</p>
<input id="p" type="password" placeholder="Relay password"><button id="w">Power on</button>
<a id="o" style="color:#4c8dff;display:none">Open PocketDesk →</a></div>
<script>
let t=localStorage.getItem("relayToken")||"";const $=i=>document.getElementById(i);
if(t)$("p").style.display="none";
async function f(p,o={}){const r=await fetch(p,{...o,headers:{"Content-Type":"application/json",Authorization:"Bearer "+t}});
const d=await r.json().catch(()=>({}));if(r.status==401){t="";localStorage.removeItem("relayToken");$("p").style.display=""}
if(!r.ok)throw new Error(d.error||r.statusText);return d}
async function st(){try{if(!t){$("s").textContent="Sign in to see status";return}const d=await f("/api/status");
$("s").textContent=d.online==null?"Status unknown (no host IP configured)":d.agent?"Computer is on and PocketDesk is running":d.online?"Computer is on, PocketDesk not running yet…":"Computer is off";
if(d.agent&&d.url){$("o").href=d.url;$("o").style.display=""}}catch(e){$("s").textContent=e.message}}
$("w").onclick=async()=>{try{if(!t){const r=await fetch("/api/login",{method:"POST",headers:{"Content-Type":"application/json"},
body:JSON.stringify({password:$("p").value})});const d=await r.json();if(!r.ok)throw new Error(d.error);t=d.token;
localStorage.setItem("relayToken",t);$("p").style.display="none"}await f("/api/wake",{method:"POST",body:"{}"});
$("s").textContent="Wake signal sent — give it a minute…"}catch(e){$("s").textContent=e.message}};
st();setInterval(st,5000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "PocketDeskRelay"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _cors(self):
        origin = self.headers.get("Origin")
        allowed = CFG.get("allowed_origins") or []
        if origin and (not allowed or origin in allowed):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Max-Age", "600")

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        h = self.headers.get("Authorization", "")
        return check_token(h[7:] if h.startswith("Bearer ") else "")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/status":
            if not self._authed():
                return self._json(401, {"error": "unauthorized"})
            st = host_status()
            st["url"] = CFG.get("agent_url")
            self._json(200, st)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        ip = self.client_address[0]
        length = min(int(self.headers.get("Content-Length") or 0), 4096)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            body = {}
        if self.path == "/api/login":
            if LOCKED.get(ip, 0) > time.time():
                return self._json(429, {"error": "Too many attempts, try later"})
            if verify_password(str(body.get("password", "")), CFG["password_hash"]):
                FAILS.pop(ip, None)
                return self._json(200, {"token": make_token()})
            FAILS[ip] = [t for t in FAILS.get(ip, []) if time.time() - t < 300] + [time.time()]
            if len(FAILS[ip]) >= 5:
                LOCKED[ip] = time.time() + 900
            time.sleep(1)
            return self._json(401, {"error": "Wrong password"})
        if self.path == "/api/wake":
            if not self._authed():
                return self._json(401, {"error": "unauthorized"})
            try:
                send_magic_packet(CFG["mac"], CFG.get("broadcast", "255.255.255.255"))
            except Exception as e:
                return self._json(500, {"error": str(e)})
            self.log_message("wake packet sent to %s", CFG["mac"])
            return self._json(200, {"ok": True})
        self._json(404, {"error": "not found"})


# ---------------------------------------------------------------- setup / main
def load():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            return json.load(f)
    return {}


def setup():
    cfg = load()

    def ask(q, key, default=""):
        cur = cfg.get(key, default)
        v = input("%s%s: " % (q, " [%s]" % cur if cur else "")).strip()
        return v or cur

    cfg["mac"] = ask("Computer's MAC address (shown when PocketDesk starts)", "mac")
    cfg["broadcast"] = ask("Broadcast address", "broadcast", "255.255.255.255")
    cfg["host_ip"] = ask("Computer's LAN IP (for on/off status, optional)", "host_ip")
    cfg["agent_port"] = int(ask("PocketDesk port", "agent_port", "8765"))
    cfg["agent_url"] = ask("PocketDesk URL your phone uses (optional, for the 'Open' link)", "agent_url")
    origins = ask("Allowed web origins, comma separated (blank = any; e.g. https://mypc.tailnet.ts.net)",
                  "allowed_origins_str")
    cfg["allowed_origins_str"] = origins
    cfg["allowed_origins"] = [o.strip().rstrip("/") for o in origins.split(",") if o.strip()]
    pw = getpass.getpass("Relay password (blank = keep current): ")
    if pw or "password_hash" not in cfg:
        while len(pw) < 10:
            pw = getpass.getpass("Password must be at least 10 characters: ")
        cfg["password_hash"] = hash_password(pw)
        cfg["secret"] = secrets.token_hex(32)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
    print("Saved %s" % CONFIG_PATH)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--setup", action="store_true")
    ap.add_argument("--wake", action="store_true", help="send a wake packet now and exit")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--cert")
    ap.add_argument("--key")
    a = ap.parse_args()
    if a.setup:
        return setup()
    CFG.update(load())
    if "password_hash" not in CFG or "mac" not in CFG:
        sys.exit("Not configured. Run: python3 wake_relay.py --setup")
    if a.wake:
        send_magic_packet(CFG["mac"], CFG.get("broadcast", "255.255.255.255"))
        return print("Sent.")
    srv = ThreadingHTTPServer((a.bind, a.port), Handler)
    if a.cert and a.key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(a.cert, a.key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    print("PocketDesk wake relay on %s://%s:%d" % ("https" if a.cert else "http", a.bind, a.port))
    srv.serve_forever()


if __name__ == "__main__":
    main()
