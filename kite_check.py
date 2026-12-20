"""Interactive Kite profile check. No token persistence or trading calls."""
import hashlib
import json
import time
import webbrowser
from getpass import getpass
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError


class Callback(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Keep callback parameters out of logs.

    def do_GET(self):
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        if url.path != "/" or self.headers.get("Host") != "127.0.0.1:8000":
            self.send_error(404)
            return
        if "status" not in params and "request_token" not in params:
            self.send_error(400)
            return
        self.server.token = (params.get("request_token", [""])[0]
                             if params.get("status") == ["success"] else "")
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Return to your terminal to check the result.")


def login(key):
    with HTTPServer(("127.0.0.1", 8000), Callback) as server:
        server.token = None
        server.timeout = 1
        url = "https://kite.zerodha.com/connect/login?" + urlencode(dict(v=3, api_key=key))
        print("Complete Kite login in your browser within three minutes.")
        if not webbrowser.open(url):
            print("Open locally:", url)
        deadline = time.monotonic() + 180
        while server.token is None and time.monotonic() < deadline:
            server.handle_request()
        if not server.token:
            raise ValueError("Login failed or timed out")
        return server.token


def profile(key, secret, token):
    checksum = hashlib.sha256((key + token + secret).encode()).hexdigest()
    body = urlencode(dict(api_key=key, request_token=token, checksum=checksum)).encode()
    headers = {"X-Kite-Version": "3"}
    req = Request("https://api.kite.trade/session/token", data=body, headers=headers)
    with urlopen(req, timeout=15) as response:
        access = json.load(response)["data"]["access_token"]
    headers["Authorization"] = f"token {key}:{access}"
    req = Request("https://api.kite.trade/user/profile", headers=headers)
    with urlopen(req, timeout=15) as response:
        return json.load(response)["data"]["user_id"]


if __name__ == "__main__":
    try:
        key = getpass("Kite app API key: ").strip()
        secret = getpass("Kite app API secret: ").strip()
        if not key or not secret:
            raise ValueError("Missing app details")
        user = profile(key, secret, login(key))
        print("Profile verified for Kite ID ending in", user[-2:])
    except HTTPError as error:
        raise SystemExit(f"Kite HTTP {error.code}. Check app credentials and retry login.") from None
    except (OSError, KeyError, ValueError, TypeError):
        raise SystemExit("Check network, local port 8000, redirect URL and login, then retry.") from None
