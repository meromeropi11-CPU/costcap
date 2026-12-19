#!/usr/bin/env python3
"""CostCap - a local budget cap for AI API spending.

Point your tools at http://127.0.0.1:20130/v1 instead of the provider.
CostCap forwards requests with your real API key (from an environment
variable), meters token usage, and hard-stops requests once your daily or
monthly USD cap is reached. One file, zero dependencies, loopback only,
no telemetry, prompt content is never stored.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "0.1.0"
HOST = "127.0.0.1"  # hard-coded: never exposed to LAN/internet
DEFAULT_PORT = 20130

# Same Pro signing key family as Safe Router: one license unlocks the pack.
LICENSE_PUBLIC_MODULUS_HEX = "8804DF9D4F57AC972F6CA7E3C27B7261D38178B6B99BB73E221114583E983D5C56855CA87E02B1C511A83E016D941DA458214BE95EE043400019EE4C7EEB0A4C931C966ADF8216CA81CC6B9015303AC6E75BF81E5F6FB7C723C8747C04748F2985C0A3878C132CE0BE3CA5244160EE626A9F0E967D4BC3931251D1BA8C35A0F2661390A236FCF5358D55E4DDE255DE84DEC654D330BBEB2FBB47D80A39DAA8EAC549FF890F31FBC07E1C2CF70C349C9630598C32E265E91B799C32B2713167590430093F665402C361FB1A309073F5DEE57EE2454BBDA490F2AFD03D5904F2136331C830F08747F3BED0D2F60581F2EF733845EC9C382ECD00104053E506E727"
LICENSE_PUBLIC_EXPONENT = 65537
SUPPORT_URL = "https://github.com/meromeropi11-CPU/costcap"

DEFAULT_CONFIG = {
    "port": DEFAULT_PORT,
    "upstream": {
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
    },
    "caps": {"daily_usd": 5.00, "monthly_usd": 50.00, "warn_at_percent": 80},
    # USD per 1M tokens [input, output]. Edit to match your provider.
    "prices": {
        "gpt-4o-mini": [0.15, 0.60],
        "gpt-4o": [2.50, 10.00],
        "gemini-2.5-flash": [0.30, 2.50],
        "default": [1.00, 3.00],
    },
}


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify_license(key: str) -> dict | None:
    try:
        payload_b64, signature_b64 = key.strip().split(".", 1)
        payload = _b64url_decode(payload_b64)
        signature = int.from_bytes(_b64url_decode(signature_b64), "big")
        modulus = int(LICENSE_PUBLIC_MODULUS_HEX, 16)
        if signature >= modulus:
            return None
        encoded = pow(signature, LICENSE_PUBLIC_EXPONENT, modulus).to_bytes(
            (modulus.bit_length() + 7) // 8, "big")
        digest_info = bytes.fromhex("3031300d060960864801650304020105000420")
        expected_tail = digest_info + hashlib.sha256(payload).digest()
        if not encoded.startswith(b"\x00\x01") or not encoded.endswith(expected_tail):
            return None
        padding = encoded[2:-len(expected_tail)]
        if not padding.endswith(b"\x00") or set(padding[:-1]) != {0xFF}:
            return None
        data = json.loads(payload)
        if data.get("plan") != "pro":
            return None
        if data.get("exp") is not None and data["exp"] < time.time():
            return None
        return data
    except Exception:
        return None


class SpendLedger:
    """Persistent spend totals by day/month plus a metadata-only log."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "spend.json"
        self.log_path = data_dir / "usage.jsonl"
        self.lock = threading.Lock()
        self.state = {"days": {}, "months": {}}
        if self.path.exists():
            try:
                self.state = json.loads(self.path.read_text())
            except Exception:
                pass

    @staticmethod
    def _keys(now: datetime) -> tuple[str, str]:
        return now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")

    def totals(self, now: datetime | None = None) -> tuple[float, float]:
        day, month = self._keys(now or datetime.now(timezone.utc))
        with self.lock:
            return (self.state["days"].get(day, 0.0),
                    self.state["months"].get(month, 0.0))

    def record(self, model: str, input_tokens: int, output_tokens: int,
               cost_usd: float, estimated: bool) -> None:
        now = datetime.now(timezone.utc)
        day, month = self._keys(now)
        with self.lock:
            self.state["days"][day] = self.state["days"].get(day, 0.0) + cost_usd
            self.state["months"][month] = self.state["months"].get(month, 0.0) + cost_usd
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state))
            tmp.replace(self.path)
            with self.log_path.open("a") as fh:
                fh.write(json.dumps({
                    "ts": now.isoformat(), "model": model,
                    "input_tokens": input_tokens, "output_tokens": output_tokens,
                    "cost_usd": round(cost_usd, 6), "estimated": estimated,
                }) + "\n")

    def export_csv(self) -> str:
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["ts", "model", "input_tokens", "output_tokens",
                         "cost_usd", "estimated"])
        if self.log_path.exists():
            for line in self.log_path.read_text().splitlines():
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                writer.writerow([row.get(k, "") for k in
                                 ("ts", "model", "input_tokens",
                                  "output_tokens", "cost_usd", "estimated")])
        return out.getvalue()


class CostCap:
    def __init__(self, config: dict, data_dir: Path):
        self.config = config
        self.data_dir = data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        self.ledger = SpendLedger(data_dir)
        self.token = self._load_token()
        self.license_payload = self._load_license()

    def _load_token(self) -> str:
        path = self.data_dir / "token.txt"
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        token = "cc-" + secrets.token_urlsafe(24)
        path.write_text(token)
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return token

    def _load_license(self) -> dict | None:
        path = self.data_dir / "license.txt"
        if path.exists():
            return verify_license(path.read_text())
        return None

    @property
    def is_pro(self) -> bool:
        return self.license_payload is not None

    def activate(self, key: str) -> bool:
        payload = verify_license(key)
        if payload is None:
            return False
        path = self.data_dir / "license.txt"
        path.write_text(key.strip())
        try:
            path.chmod(0o600)
        except OSError:
            pass
        self.license_payload = payload
        return True

    def price_for(self, model: str) -> tuple[float, float]:
        prices = self.config.get("prices", {})
        pair = prices.get(model) or prices.get("default") or [1.0, 3.0]
        return float(pair[0]), float(pair[1])

    def cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        price_in, price_out = self.price_for(model)
        return (input_tokens * price_in + output_tokens * price_out) / 1_000_000

    def cap_status(self) -> dict:
        caps = self.config.get("caps", {})
        daily_cap = float(caps.get("daily_usd") or 0)
        monthly_cap = float(caps.get("monthly_usd") or 0)
        spent_day, spent_month = self.ledger.totals()
        blocked = ((daily_cap and spent_day >= daily_cap)
                   or (monthly_cap and spent_month >= monthly_cap))
        return {
            "spent_today_usd": round(spent_day, 6),
            "spent_month_usd": round(spent_month, 6),
            "daily_cap_usd": daily_cap or None,
            "monthly_cap_usd": monthly_cap or None,
            "remaining_today_usd": (round(max(daily_cap - spent_day, 0), 6)
                                    if daily_cap else None),
            "remaining_month_usd": (round(max(monthly_cap - spent_month, 0), 6)
                                    if monthly_cap else None),
            "blocked": bool(blocked),
            "plan": "pro" if self.is_pro else "free",
        }

    def upstream_key(self) -> str | None:
        env = self.config.get("upstream", {}).get("api_key_env", "")
        return os.environ.get(env) if env else None


def make_handler(app: CostCap):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send(self, status, body, content_type="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            token = header[7:] if header.startswith("Bearer ") else ""
            return hmac.compare_digest(token, app.token)

        def do_GET(self):
            if self.path == "/healthz":
                return self._send(200, {"ok": True, "version": VERSION})
            if self.path in ("/", "/dashboard"):
                return self._send(200, DASHBOARD, "text/html; charset=utf-8")
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            if self.path == "/api/status":
                return self._send(200, app.cap_status())
            if self.path == "/api/pro/export.csv":
                if not app.is_pro:
                    return self._send(402, {"error": "pro_required",
                                            "support_url": SUPPORT_URL})
                return self._send(200, app.ledger.export_csv(), "text/csv")
            if self.path == "/v1/models":
                return self._proxy_get("/models")
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            if self.path == "/api/license":
                try:
                    key = json.loads(raw or b"{}").get("key", "")
                except Exception:
                    key = ""
                if app.activate(key):
                    return self._send(200, {"plan": "pro"})
                return self._send(400, {"error": "invalid license key"})
            if self.path == "/v1/chat/completions":
                return self._chat(raw)
            return self._send(404, {"error": "not found"})

        def _proxy_get(self, suffix):
            key = app.upstream_key()
            if not key:
                return self._send(503, {"error": "upstream API key env var not set"})
            base = app.config["upstream"]["base_url"].rstrip("/")
            req = urllib.request.Request(
                base + suffix, headers={"Authorization": f"Bearer {key}"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return self._send(resp.status, resp.read())
            except urllib.error.HTTPError as exc:
                return self._send(exc.code, exc.read())
            except Exception as exc:
                return self._send(502, {"error": f"upstream unreachable: {exc}"})

        def _chat(self, raw: bytes):
            status = app.cap_status()
            if status["blocked"]:
                return self._send(402, {
                    "error": {
                        "message": "CostCap budget cap reached; request blocked "
                                   "before spending. Raise the cap in config.json "
                                   "or wait for the next period.",
                        "type": "budget_cap_reached",
                        "spent_today_usd": status["spent_today_usd"],
                        "daily_cap_usd": status["daily_cap_usd"],
                        "spent_month_usd": status["spent_month_usd"],
                        "monthly_cap_usd": status["monthly_cap_usd"],
                    }})
            key = app.upstream_key()
            if not key:
                return self._send(503, {"error": "upstream API key env var not set"})
            try:
                payload = json.loads(raw or b"{}")
            except Exception:
                return self._send(400, {"error": "invalid JSON"})
            model = str(payload.get("model") or "default")
            streaming = bool(payload.get("stream"))
            if streaming:
                # Ask the provider to report usage in the final chunk.
                payload.setdefault("stream_options", {})["include_usage"] = True
                raw = json.dumps(payload).encode()
            base = app.config["upstream"]["base_url"].rstrip("/")
            req = urllib.request.Request(
                base + "/chat/completions", data=raw, method="POST",
                headers={"Authorization": f"Bearer {key}",
                         "Content-Type": "application/json"})
            try:
                resp = urllib.request.urlopen(req, timeout=300)
            except urllib.error.HTTPError as exc:
                return self._send(exc.code, exc.read())
            except Exception as exc:
                return self._send(502, {"error": f"upstream unreachable: {exc}"})
            if streaming:
                return self._stream(resp, model, payload)
            body = resp.read()
            self._meter(model, payload, body)
            return self._send(resp.status, body)

        def _stream(self, resp, model, payload):
            self.send_response(resp.status)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            usage = None
            output_chars = 0
            try:
                for line in resp:
                    self.wfile.write(line)
                    self.wfile.flush()
                    text = line.decode("utf-8", "replace").strip()
                    if text.startswith("data:") and "[DONE]" not in text:
                        try:
                            chunk = json.loads(text[5:])
                        except Exception:
                            continue
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        for choice in chunk.get("choices", []):
                            delta = choice.get("delta", {})
                            output_chars += len(delta.get("content") or "")
            except (BrokenPipeError, ConnectionResetError):
                pass
            if usage:
                app.ledger.record(model, usage.get("prompt_tokens", 0),
                                  usage.get("completion_tokens", 0),
                                  app.cost(model, usage.get("prompt_tokens", 0),
                                           usage.get("completion_tokens", 0)),
                                  estimated=False)
            else:
                input_tokens = _estimate_tokens(payload)
                output_tokens = max(output_chars // 4, 0)
                app.ledger.record(model, input_tokens, output_tokens,
                                  app.cost(model, input_tokens, output_tokens),
                                  estimated=True)

        def _meter(self, model, payload, body: bytes):
            usage = None
            try:
                usage = json.loads(body).get("usage")
            except Exception:
                pass
            if usage:
                app.ledger.record(model, usage.get("prompt_tokens", 0),
                                  usage.get("completion_tokens", 0),
                                  app.cost(model, usage.get("prompt_tokens", 0),
                                           usage.get("completion_tokens", 0)),
                                  estimated=False)
            else:
                input_tokens = _estimate_tokens(payload)
                output_tokens = max(len(body) // 16, 0)
                app.ledger.record(model, input_tokens, output_tokens,
                                  app.cost(model, input_tokens, output_tokens),
                                  estimated=True)

    return Handler


def _estimate_tokens(payload: dict) -> int:
    chars = 0
    for message in payload.get("messages", []):
        content = message.get("content")
        if isinstance(content, str):
            chars += len(content)
    return max(chars // 4, 1)


DASHBOARD = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>CostCap</title><style>
body{font-family:system-ui;background:#10131c;color:#e8ebf5;max-width:720px;margin:40px auto;padding:0 20px}
.card{background:#1a1f2e;border:1px solid #2c3350;border-radius:14px;padding:22px;margin:16px 0}
.big{font-size:34px;font-weight:800}.muted{color:#9aa3bf}
input{width:100%;box-sizing:border-box;padding:12px;margin:6px 0;border-radius:8px;border:1px solid #2c3350;background:#10131c;color:#e8ebf5}
button{background:#5b5bd6;color:#fff;border:0;padding:12px 22px;border-radius:10px;font-weight:700;cursor:pointer}
.bar{height:14px;background:#10131c;border-radius:7px;overflow:hidden}.fill{height:100%;background:#5b5bd6}
</style></head><body>
<h1>CostCap</h1>
<div class="card"><div class="muted">Spent today</div><div class="big" id="today">-</div>
<div class="bar"><div class="fill" id="todaybar" style="width:0%"></div></div>
<p class="muted" id="detail">Loading...</p></div>
<div class="card"><h3>Pro license</h3>
<p class="muted">Plan: <b id="plan">free</b>. Pro adds usage CSV export.
$19 launch / $29, one-time, PayPal. Same key family as Safe Router.</p>
<input id="license" placeholder="Paste Pro license key">
<button onclick="activate()">Activate</button></div>
<script>
const token=localStorage.getItem('costcap-token')||prompt('CostCap local token (python costcap.py token)');
localStorage.setItem('costcap-token',token);
async function refresh(){
  const r=await fetch('/api/status',{headers:{Authorization:'Bearer '+token}});
  const d=await r.json();
  document.getElementById('today').textContent='$'+d.spent_today_usd.toFixed(4);
  document.getElementById('plan').textContent=d.plan;
  document.getElementById('detail').textContent=
    'Daily cap $'+d.daily_cap_usd+' / Monthly $'+d.spent_month_usd.toFixed(4)+' of $'+d.monthly_cap_usd+
    (d.blocked?' — CAP REACHED, requests blocked':'');
  if(d.daily_cap_usd)document.getElementById('todaybar').style.width=
    Math.min(100,d.spent_today_usd/d.daily_cap_usd*100)+'%';
}
async function activate(){
  const r=await fetch('/api/license',{method:'POST',
    headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},
    body:JSON.stringify({key:document.getElementById('license').value})});
  alert(r.ok?'Pro activated':'Invalid license key'); refresh();
}
refresh(); setInterval(refresh,5000);
</script></body></html>"""


def load_config(path: Path) -> dict:
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    if path.exists():
        user = json.loads(path.read_text())
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key].update(value)
            else:
                config[key] = value
    return config


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="CostCap budget proxy")
    parser.add_argument("command", nargs="?", default="serve",
                        choices=["serve", "token", "check", "init"])
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args(argv)

    if args.command == "init":
        if args.config.exists():
            print(f"{args.config} already exists")
            return 1
        args.config.write_text(json.dumps(DEFAULT_CONFIG, indent=2))
        print(f"wrote {args.config}")
        return 0

    config = load_config(args.config)
    app = CostCap(config, args.data_dir)
    if args.command == "token":
        print(app.token)
        return 0
    if args.command == "check":
        env = config["upstream"]["api_key_env"]
        print(f"upstream: {config['upstream']['base_url']}")
        print(f"api key env {env}: {'set' if os.environ.get(env) else 'MISSING'}")
        print(json.dumps(app.cap_status(), indent=2))
        return 0

    port = int(config.get("port") or DEFAULT_PORT)
    server = ThreadingHTTPServer((HOST, port), make_handler(app))
    print(f"CostCap {VERSION} on http://{HOST}:{port} (dashboard: /dashboard)")
    print(f"local token: {app.token}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
