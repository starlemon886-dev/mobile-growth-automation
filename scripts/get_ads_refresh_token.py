#!/usr/bin/env python3
"""
One-shot helper to exchange a Google Desktop OAuth client_secret_*.json for a Google Ads refresh_token.
Usage:
    python3 scripts/get_ads_refresh_token.py ~/Downloads/client_secret_xxx.json
"""
from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

SCOPE = "https://www.googleapis.com/auth/adwords"


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python3 scripts/get_ads_refresh_token.py /path/to/client_secret.json")
        sys.exit(1)

    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    cfg = raw.get("installed") or raw.get("web")
    if not cfg:
        raise SystemExit("Invalid OAuth client JSON (missing 'installed' or 'web').")

    client_id = cfg["client_id"]
    client_secret = cfg["client_secret"]
    token_uri = cfg.get("token_uri", "https://oauth2.googleapis.com/token")

    code_box = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if "code" in qs:
                code_box["code"] = qs["code"][0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<h2>Google Ads OAuth succeeded. You may close this tab.</h2>")
            else:
                self.send_response(400)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}"

    auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "access_type": "offline",
            "prompt": "consent",
        }
    )
    print("Open this URL in your browser and approve with your Google Ads account:\n")
    print(auth_url)
    print("\nWaiting for OAuth callback...")
    while "code" not in code_box:
        server.handle_request()

    payload = urllib.parse.urlencode(
        {
            "code": code_box["code"],
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")
    req = urllib.request.Request(token_uri, data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        token_data = json.loads(resp.read().decode("utf-8"))

    refresh_token = token_data.get("refresh_token")
    if not refresh_token:
        raise SystemExit(f"No refresh_token returned: {token_data}")
    print("\nSUCCESS! Add these to server .env (do NOT commit to Git):")
    print(f"GOOGLE_ADS_CLIENT_ID={client_id}")
    print(f"GOOGLE_ADS_CLIENT_SECRET={client_secret}")
    print(f"GOOGLE_ADS_REFRESH_TOKEN={refresh_token}")


if __name__ == "__main__":
    main()
