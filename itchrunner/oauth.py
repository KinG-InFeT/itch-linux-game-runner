"""Log in with itch.io through OAuth 2.0: authorization code with PKCE and a loopback redirect.

The access token itch.io returns is an API key (it never expires), so the rest of the app uses it as such.
"""

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

from .api import TIMEOUT, USER_AGENT, ItchError

AUTHORIZE_URL = "https://itch.io/user/oauth"
TOKEN_URL = "https://api.itch.io/oauth/token"
# Profile, purchases and downloads: everything the library needs, nothing more.
SCOPES = "profile:me profile:owned game:view:uploads"
CALLBACK_PATH = "/callback"
LOGIN_TIMEOUT = 300
PAGE = (b"<!doctype html><meta charset='utf-8'><title>itch Linux Game Runner</title>"
        b"<body style='font-family:sans-serif;text-align:center;padding:3em'><h1>%s</h1>"
        b"<p>You can close this tab and go back to the app.</p>")


class _Callback(BaseHTTPRequestHandler):
    """Receives the redirect from itch.io on the loopback address."""

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path != CALLBACK_PATH:
            self.send_error(404)
            return
        params = dict(urllib.parse.parse_qsl(url.query))
        self.server.result = params
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(PAGE % (b"Login completed" if "code" in params else b"Login refused"))

    def log_message(self, *args):
        pass


def login(client_id: str, open_url, cancel: threading.Event | None = None) -> str:
    """Open the itch.io authorization page with open_url(url), wait for the redirect and return the access token."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    server = HTTPServer(("127.0.0.1", 0), _Callback)
    server.timeout = 1
    server.result = None
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}{CALLBACK_PATH}"
    query = {
        "client_id": client_id,
        "scope": SCOPES,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    open_url(AUTHORIZE_URL + "?" + urllib.parse.urlencode(query))
    deadline = time.monotonic() + LOGIN_TIMEOUT
    try:
        while server.result is None:
            if cancel is not None and cancel.is_set():
                raise ItchError("login cancelled")
            if time.monotonic() > deadline:
                raise ItchError("no answer from the browser within 5 minutes")
            server.handle_request()
    finally:
        server.server_close()
    result = server.result
    if result.get("state") != state:
        raise ItchError("the answer does not match this login request")
    if "code" not in result:
        raise ItchError(result.get("error_description") or result.get("error") or "login refused")
    return _exchange_code(client_id, result["code"], verifier, redirect_uri)


def _exchange_code(client_id: str, code: str, verifier: str, redirect_uri: str) -> str:
    data = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
    }).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json", "User-Agent": USER_AGENT}
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=data, headers=headers), timeout=TIMEOUT) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            payload = json.load(exc)
        except ValueError:
            payload = {}
        raise ItchError(payload.get("error_description") or payload.get("error") or f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ItchError(str(exc)) from exc
    token = payload.get("access_token")
    if not token:
        raise ItchError("itch.io did not return an access token")
    return token
