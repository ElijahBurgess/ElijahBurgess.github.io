#!/usr/bin/env python3
"""
One-time Google Calendar OAuth setup for eliburgessconsulting.com self-hosted booking.
Authorizes elijahpb@gmail.com for calendar.events + calendar.readonly, verifies live
Google Calendar API access, and deploys calendar_token.json (0600) to CT 104.
"""

import argparse
import http.server
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Optional, Tuple

DEFAULT_CREDS_CANDIDATES = [
    Path.home() / ".config/rclone/gmail_token.json",
    Path.home() / ".config/website-api/calendar_token.json",
]
LOCAL_TOKEN_PATH = Path.home() / ".config/website-api/calendar_token.json"
CT104_HOST = "root@192.168.0.108"
CT104_TOKEN_PATH = "/opt/apps/website-api/calendar_token.json"
SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.readonly",
]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _load_client_creds(creds_path: Optional[Path]) -> Tuple[str, str]:
    candidates = [creds_path] if creds_path else DEFAULT_CREDS_CANDIDATES
    for p in candidates:
        if not p or not p.is_file():
            continue
        data = json.loads(p.read_text(encoding="utf-8"))
        if "installed" in data:
            data = data["installed"]
        elif "web" in data:
            data = data["web"]
        cid = data.get("client_id")
        csec = data.get("client_secret")
        if cid and csec:
            print(f"Using OAuth client from {p} (client_id prefix: {cid[:12]}...)")
            return cid, csec
    raise SystemExit(
        "Could not find client_id/client_secret. Pass --creds /path/to/credentials.json"
    )


def _run_oauth_flow(client_id: str, client_secret: str, login_hint: str) -> dict:
    port = _pick_free_port()
    redirect_uri = f"http://127.0.0.1:{port}/"
    state = secrets.token_urlsafe(24)

    result: dict = {}

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("state", [""])[0] != state:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Invalid OAuth state. Please close this tab and retry.")
                return
            if "error" in qs:
                result["error"] = qs["error"][0]
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Authorization denied. You may close this tab.")
                return
            result["code"] = qs.get("code", [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"<html><body style='font-family:sans-serif;background:#080b10;color:#f3f6fa;padding:40px;'>"
                b"<h2>Calendar Authorized!</h2>"
                b"<p>You can close this tab and return to your terminal.</p>"
                b"</body></html>"
            )

    auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "login_hint": login_hint,
            "state": state,
        }
    )

    server = http.server.HTTPServer(("127.0.0.1", port), _CallbackHandler)
    print(f"\nOpening Google OAuth consent screen for {login_hint}...", flush=True)
    print(f"If your browser does not open automatically, visit:\n{auth_url}\n", flush=True)
    try:
        webbrowser.open(auth_url)
    except Exception:
        pass

    while "code" not in result and "error" not in result:
        server.handle_request()
    server.server_close()

    if "error" in result:
        raise SystemExit(f"OAuth authorization failed: {result['error']}")

    token_req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=urllib.parse.urlencode(
            {
                "code": result["code"],
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            }
        ).encode(),
        method="POST",
    )
    with urllib.request.urlopen(token_req, timeout=15) as resp:
        tok = json.loads(resp.read().decode("utf-8"))

    if not tok.get("refresh_token"):
        raise SystemExit(
            "Google did not return a refresh_token. Revoke prior app access or retry with prompt=consent."
        )

    tok["client_id"] = client_id
    tok["client_secret"] = client_secret
    tok["account"] = login_hint
    return tok


def _verify_calendar_api(access_token: str) -> bool:
    req = urllib.request.Request(
        "https://www.googleapis.com/calendar/v3/users/me/calendarList?maxResults=25",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        print(f"\n⚠️  Google Calendar API returned HTTP {exc.code}.")
        if "accessNotConfigured" in body or "SERVICE_DISABLED" in body:
            print("The Google Calendar API needs to be enabled once in Google Cloud Console:")
            try:
                err = json.loads(body)
                msg = err.get("error", {}).get("message", "")
                print(f"  {msg}")
            except Exception:
                print(body[:400])
            print(
                "\nAfter clicking 'Enable' in Google Cloud Console, wait ~30 seconds and run:\n"
                "  python3 scripts/auth-calendar.py --deploy-only"
            )
            return False
        print(body[:400])
        return False

    print("\n✅ Google Calendar API connected! Visible calendars:")
    for item in data.get("items", []):
        primary_tag = " [PRIMARY]" if item.get("primary") else ""
        print(f"  - {item.get('summary')} ({item.get('id')}){primary_tag}")
    return True


def _refresh_access_token(tok: dict) -> str:
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=urllib.parse.urlencode(
            {
                "client_id": tok["client_id"],
                "client_secret": tok["client_secret"],
                "refresh_token": tok["refresh_token"],
                "grant_type": "refresh_token",
            }
        ).encode(),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        refreshed = json.loads(resp.read().decode("utf-8"))
    return refreshed["access_token"]


def _save_local_token(tok: dict) -> None:
    LOCAL_TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = LOCAL_TOKEN_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(tok, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, LOCAL_TOKEN_PATH)
    print(f"Saved local token (0600) to {LOCAL_TOKEN_PATH}")


def _deploy_to_ct104() -> None:
    print(f"\nDeploying token to {CT104_HOST}:{CT104_TOKEN_PATH} (0600)...")
    subprocess.run(
        ["scp", "-q", str(LOCAL_TOKEN_PATH), f"{CT104_HOST}:{CT104_TOKEN_PATH}"],
        check=True,
    )
    subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            CT104_HOST,
            f"chmod 600 {CT104_TOKEN_PATH} && systemctl restart website-api.service",
        ],
        check=True,
    )
    print("Restarted website-api.service on CT 104.", flush=True)

    slots_data = None
    last_err = None
    for _ in range(8):
        time.sleep(1.0)
        try:
            with urllib.request.urlopen("https://api.eliburgessconsulting.com/api/booking/slots", timeout=10) as resp:
                slots_data = json.loads(resp.read().decode("utf-8"))
                break
        except Exception as exc:
            last_err = exc
    if slots_data is None:
        raise SystemExit(f"CT 104 API did not respond after restart: {last_err}")
    days = slots_data.get("days", [])
    total_slots = sum(len(d.get("slots", [])) for d in days)
    print(
        f"✅ Live endpoint verified! configured={slots_data.get('configured')}, "
        f"available={slots_data.get('available')}, open_days={len(days)}, open_slots={total_slots}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Authorize Google Calendar for Website Booking API")
    parser.add_argument("--creds", type=Path, default=None, help="Path to Google OAuth credentials/token JSON")
    parser.add_argument("--email", default="elijahpb@gmail.com", help="Google account email hint")
    parser.add_argument("--deploy-only", action="store_true", help="Verify existing local token and deploy to CT 104")
    args = parser.parse_args()

    if args.deploy_only:
        if not LOCAL_TOKEN_PATH.is_file():
            raise SystemExit(f"No local token found at {LOCAL_TOKEN_PATH}. Run without --deploy-only first.")
        tok = json.loads(LOCAL_TOKEN_PATH.read_text(encoding="utf-8"))
        access_token = _refresh_access_token(tok)
        if _verify_calendar_api(access_token):
            _deploy_to_ct104()
        return

    client_id, client_secret = _load_client_creds(args.creds)
    tok = _run_oauth_flow(client_id, client_secret, args.email)
    _save_local_token(tok)

    if _verify_calendar_api(tok["access_token"]):
        _deploy_to_ct104()


if __name__ == "__main__":
    main()
