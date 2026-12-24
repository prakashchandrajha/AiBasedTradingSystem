#!/usr/bin/env python3
"""DhanHQ Authentication & Session Manager for AiBasedTradingSystem.

Daily login / verification flow:
    python3 scripts/dhan_login.py --check          # Verify saved .dhan_session & /v2/profile
    python3 scripts/dhan_login.py --profile        # Print Dhan /v2/profile segments & Data API plan
    python3 scripts/dhan_login.py --totp           # Headless login (writes local .dhan_session only)
    python3 scripts/dhan_login.py --token-id <id>  # Exchange a Dhan OAuth tokenId directly

Credentials are read from local `.env` (or `--env-file` / environment):
`DHAN_CLIENT_ID`, `DHAN_API_KEY`, `DHAN_API_SECRET`, `DHAN_TOTP_SECRET`, `DHAN_PIN`.
Access tokens are written ONLY to `<repo>/.dhan_session` (gitignored, 24h TTL) and never
modify any external project's files.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"
SESSION_PATH = PROJECT_ROOT / ".dhan_session"
READONLY_FALLBACK_SESSION = PROJECT_ROOT.parent / "SmartTrading" / "desk" / ".dhan_session"

AUTH_BASE = "https://auth.dhan.co"
API_BASE = "https://api.dhan.co/v2"


def load_env_file(path: Path) -> None:
    """Loads key=value pairs from an env file into os.environ without overwriting set vars."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            val = v.strip().strip('"').strip("'")
            os.environ.setdefault(k.strip(), val)


def _http_json(url: str, *, method: str = "GET", headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Perform an HTTP request and parse the JSON response."""
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        url,
        method=method,
        headers=req_headers,
        data=b"" if method == "POST" else None,
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from {url}: {body}") from exc


def generate_totp(secret: str, for_time: Optional[int] = None) -> str:
    """Generate a 6-digit RFC 6238 TOTP code from a base32 secret."""
    cleaned = secret.strip().replace(" ", "").upper()
    pad = (-len(cleaned)) % 8
    key = base64.b32decode(cleaned + ("=" * pad), casefold=True)
    counter = int((for_time if for_time is not None else time.time()) // 30)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


def save_session(client_id: str, access_token: str, client_name: str = "", expiry_time: str = "") -> Path:
    """Save the 24h Dhan access token ONLY to `<repo>/.dhan_session`."""
    session = {
        "client_id": client_id,
        "access_token": access_token,
        "client_name": client_name,
        "expiry_time": expiry_time,
        "timestamp": datetime.now().isoformat(),
        "date": datetime.now().strftime("%Y-%m-%d"),
    }
    tmp = SESSION_PATH.with_name(f"{SESSION_PATH.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(session, indent=2), encoding="utf-8")
    os.replace(tmp, SESSION_PATH)
    print(f"Dhan session saved to {SESSION_PATH}")
    return SESSION_PATH


def load_session(*, allow_readonly_fallback: bool = True) -> Optional[Dict[str, Any]]:
    """Load today's saved Dhan session (local first, optional read-only SmartTrading fallback)."""
    candidates = [SESSION_PATH]
    if allow_readonly_fallback and READONLY_FALLBACK_SESSION.exists():
        candidates.append(READONLY_FALLBACK_SESSION)

    today = datetime.now().strftime("%Y-%m-%d")
    for path in candidates:
        if not path.exists():
            continue
        try:
            session = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if session.get("date") != today:
            continue
        if not session.get("access_token") or not session.get("client_id"):
            continue
        return {**session, "_source_path": str(path)}
    return None


def verify_token(client_id: str, access_token: str) -> Dict[str, Any]:
    """Verify token against Dhan /v2/fundlimit."""
    return _http_json(
        f"{API_BASE}/fundlimit",
        headers={"access-token": access_token, "dhanClientId": client_id},
    )


def fetch_profile(client_id: str, access_token: str) -> Dict[str, Any]:
    """Query Dhan /v2/profile and parse segment + Pro Data Plan capabilities."""
    raw = _http_json(
        f"{API_BASE}/profile",
        headers={"access-token": access_token, "dhanClientId": client_id},
    )
    seg_raw = str(raw.get("activeSegment") or "")
    segments = sorted({s.strip().upper() for s in seg_raw.split(",") if s.strip()})
    return {
        "active_segment_raw": seg_raw,
        "segments": segments,
        "equity_active": "E" in segments or "EQ" in segments,
        "fno_active": "D" in segments or "FNO" in segments,
        "data_plan": raw.get("dataPlan"),
        "data_validity": raw.get("dataValidity"),
        "token_validity": raw.get("tokenValidity"),
        "ddpi": raw.get("ddpi"),
        "mtf": raw.get("mtf"),
    }


def check_session() -> bool:
    """Verify saved .dhan_session against /v2/fundlimit and /v2/profile."""
    session = load_session()
    if not session:
        print("No valid today Dhan session found. Run: python3 scripts/dhan_login.py --totp")
        return False
    cid = str(session["client_id"])
    tok = str(session["access_token"])
    try:
        funds = verify_token(cid, tok)
        prof = fetch_profile(cid, tok)
        avail = funds.get("availabelBalance", funds.get("availableBalance", "N/A"))
        print(
            f"Dhan session valid ({session.get('_source_path')}) | "
            f"Client={session.get('client_name') or cid} | "
            f"Segments={prof['segments']} (fno_active={prof['fno_active']}) | "
            f"DataPlan={prof['data_plan']} (until {prof['data_validity']}) | "
            f"Available=₹{avail}"
        )
        return True
    except Exception as exc:
        print(f"Dhan session invalid or expired: {exc}")
        return False


def consume_token_id(token_id: str) -> None:
    """Exchange a Dhan OAuth tokenId for a 24h accessToken and save local session."""
    client_id = os.getenv("DHAN_CLIENT_ID", "").strip()
    api_key = os.getenv("DHAN_API_KEY", "").strip()
    api_secret = os.getenv("DHAN_API_SECRET", "").strip()
    if not api_key or not api_secret:
        raise RuntimeError("DHAN_API_KEY and DHAN_API_SECRET must be set.")
    data = _http_json(
        f"{AUTH_BASE}/app/consume-consent?tokenId={token_id.strip()}",
        method="POST",
        headers={"app_id": api_key, "app_secret": api_secret},
    )
    access_token = data.get("accessToken")
    if not access_token:
        raise RuntimeError(f"Unexpected consume-consent response: {data}")
    resolved_cid = client_id or str(data.get("dhanClientId") or "").strip()
    client_name = str(data.get("dhanClientName") or "")
    expiry_time = str(data.get("expiryTime") or "")
    save_session(resolved_cid, access_token, client_name=client_name, expiry_time=expiry_time)
    verify_token(resolved_cid, access_token)


def totp_login_flow(pin: Optional[str] = None, totp_secret: Optional[str] = None) -> None:
    """Headless Dhan login using Client ID + PIN + TOTP secret."""
    client_id = os.getenv("DHAN_CLIENT_ID", "").strip()
    use_pin = (pin or os.getenv("DHAN_PIN", "")).strip()
    use_secret = (totp_secret or os.getenv("DHAN_TOTP_SECRET", "")).strip()
    if not client_id or not use_pin or not use_secret:
        raise RuntimeError("DHAN_CLIENT_ID, DHAN_PIN, and DHAN_TOTP_SECRET are required for TOTP login.")

    otp = generate_totp(use_secret)
    qs = urllib.parse.urlencode({"dhanClientId": client_id, "pin": use_pin, "totp": otp})
    data = _http_json(f"{AUTH_BASE}/app/generateAccessToken?{qs}", method="POST")
    access_token = data.get("accessToken")
    if not access_token:
        raise RuntimeError(f"Unexpected TOTP generateAccessToken response: {data}")
    client_name = str(data.get("dhanClientName") or "")
    expiry_time = str(data.get("expiryTime") or "")
    save_session(client_id, access_token, client_name=client_name, expiry_time=expiry_time)
    verify_token(client_id, access_token)
    prof = fetch_profile(client_id, access_token)
    print(
        f"Dhan TOTP login verified | Client={client_name or client_id} | "
        f"Segments={prof['segments']} (fno_active={prof['fno_active']}) | DataPlan={prof['data_plan']}"
    )


def login_flow() -> None:
    """Generate Dhan token via TOTP (if configured) or browser OAuth."""
    if os.getenv("DHAN_PIN", "").strip() and os.getenv("DHAN_TOTP_SECRET", "").strip():
        totp_login_flow()
        return

    client_id = os.getenv("DHAN_CLIENT_ID", "").strip()
    api_key = os.getenv("DHAN_API_KEY", "").strip()
    api_secret = os.getenv("DHAN_API_SECRET", "").strip()
    if not client_id or not api_key or not api_secret:
        print("DHAN_CLIENT_ID, DHAN_API_KEY, and DHAN_API_SECRET must be set.")
        sys.exit(1)

    consent = _http_json(
        f"{AUTH_BASE}/app/generate-consent?client_id={client_id}",
        method="POST",
        headers={"app_id": api_key, "app_secret": api_secret},
    )
    consent_app_id = consent.get("consentAppId")
    if not consent_app_id:
        print(f"Failed to generate Dhan consent: {consent}")
        sys.exit(1)

    login_url = f"{AUTH_BASE}/login/consentApp-login?consentAppId={consent_app_id}"
    captured: Dict[str, str] = {}
    done_event = threading.Event()
    try:
        import logging
        from flask import Flask, request as flask_request

        app = Flask(__name__)
        app.logger.disabled = True
        logging.getLogger("werkzeug").setLevel(logging.ERROR)

        @app.route("/callback")
        def callback():
            token_id = flask_request.args.get("tokenId") or flask_request.args.get("token_id")
            if token_id:
                captured["token_id"] = token_id
                done_event.set()
                return "<h3>Dhan login captured. You can close this tab.</h3>"
            return "<h3>Missing tokenId in callback.</h3>", 400

        threading.Thread(
            target=lambda: app.run(host="127.0.0.1", port=5001, use_reloader=False),
            daemon=True,
        ).start()
    except Exception:
        pass

    webbrowser.open(login_url)
    token_id = ""
    if not done_event.wait(timeout=2):
        token_id = input("tokenId: ").strip()
    else:
        token_id = captured.get("token_id", "")
    if not token_id:
        print("No tokenId provided.")
        sys.exit(1)
    consume_token_id(token_id)


def main() -> int:
    parser = argparse.ArgumentParser(description="DhanHQ daily login & session manager")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_PATH, help="Optional .env path")
    parser.add_argument("--check", action="store_true", help="Verify saved .dhan_session & profile")
    parser.add_argument("--profile", action="store_true", help="Show /v2/profile activeSegment & dataPlan JSON")
    parser.add_argument("--totp", action="store_true", help="Headless TOTP login (DHAN_PIN + DHAN_TOTP_SECRET)")
    parser.add_argument("--token-id", default="", help="Exchange Dhan OAuth tokenId directly")
    args = parser.parse_args()

    load_env_file(args.env_file)

    if args.profile:
        sess = load_session()
        if not sess:
            print(json.dumps({"status": "NO_SESSION"}))
            return 1
        prof = fetch_profile(str(sess["client_id"]), str(sess["access_token"]))
        print(json.dumps(prof, indent=2))
        return 0
    if args.check:
        return 0 if check_session() else 1
    if args.totp:
        totp_login_flow()
        return 0
    if args.token_id:
        consume_token_id(args.token_id)
        return 0
    login_flow()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
