"""Creator OAuth for live mode (Google installed-app loopback flow + PKCE).

Scope requested: https://www.googleapis.com/auth/youtube.force-ssl, the scope
the comments.insert reference lists. It lets the app read comments and post
replies as the creator's channel (Google describes it as "See, edit, and
permanently delete your YouTube videos, ratings, comments and captions").

The token file lives OUTSIDE the project (default ~/.replydesk/) and is never
printed or logged.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
REVOKE_URI = "https://oauth2.googleapis.com/revoke"
DEFAULT_TOKEN_PATH = os.path.join(os.path.expanduser("~"), ".replydesk", "live-token.json")


class AuthError(Exception):
    pass


def load_client(secrets_path: str) -> dict:
    with open(secrets_path, encoding="utf-8") as f:
        data = json.load(f)
    c = data.get("installed") or data.get("web")
    if not c:
        raise AuthError("Client secrets file must be a Google OAuth 'Desktop app' JSON download.")
    return {"client_id": c["client_id"], "client_secret": c.get("client_secret", "")}


def build_auth_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    q = {
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent",
        "include_granted_scopes": "true", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    return f"{AUTH_URI}?{urllib.parse.urlencode(q)}"


def _post(url, fields) -> dict:
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        if url == REVOKE_URI and e.code == 400:
            try:
                if json.loads(body).get("error") == "invalid_token":
                    return {}  # A previous attempt or the account owner already revoked it.
            except (ValueError, AttributeError):
                pass
        raise AuthError(f"Token endpoint HTTP {e.code}: {body}") from None


def _save(token_path, tok):
    os.makedirs(os.path.dirname(token_path), exist_ok=True)
    tmp = token_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(tok, f)
    os.replace(tmp, token_path)
    try:
        os.chmod(token_path, 0o600)
    except OSError:
        pass


def authorize(secrets_path: str, token_path: str = DEFAULT_TOKEN_PATH, open_browser=True) -> None:
    client = load_client(secrets_path)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<p>ReplyDesk received the authorisation. You can close this tab.</p>")

        def log_message(self, *a):   # keep the code out of logs
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{srv.server_address[1]}"
    url = build_auth_url(client["client_id"], redirect, state, challenge)
    print("Open this URL to authorise ReplyDesk (it will open automatically if possible):\n" + url)
    if open_browser:
        webbrowser.open(url)
    srv.timeout = 300
    while "code" not in result and "error" not in result:
        srv.handle_request()
    srv.server_close()
    if result.get("error"):
        raise AuthError(f"Authorisation denied: {result['error']}")
    if result.get("state") != state:
        raise AuthError("State mismatch; aborting.")
    tok = _post(TOKEN_URI, {"code": result["code"], "client_id": client["client_id"],
                            "client_secret": client["client_secret"], "redirect_uri": redirect,
                            "grant_type": "authorization_code", "code_verifier": verifier})
    granted = set(tok.get("scope", "").split())
    if not set(SCOPES) <= granted:
        raise AuthError("The YouTube scope was not granted; replies cannot be posted.")
    tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
    tok["client_id"], tok["client_secret"] = client["client_id"], client["client_secret"]
    _save(token_path, tok)
    print(f"Saved credentials to {token_path} (keep this file private).")


class TokenProvider:
    """Callable returning a valid access token, refreshing when needed."""

    def __init__(self, token_path: str = DEFAULT_TOKEN_PATH):
        self.path = token_path
        if not os.path.exists(token_path):
            raise AuthError("Not authorised. Run: python -m replydesk auth --client-secrets <file>")

    def __call__(self) -> str:
        with open(self.path, encoding="utf-8") as f:
            tok = json.load(f)
        if tok.get("expires_at", 0) > time.time():
            return tok["access_token"]
        if not tok.get("refresh_token"):
            raise AuthError("No refresh token; run the auth command again.")
        new = _post(TOKEN_URI, {"client_id": tok["client_id"], "client_secret": tok["client_secret"],
                                "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
        tok["access_token"] = new["access_token"]
        tok["expires_at"] = time.time() + int(new.get("expires_in", 3600)) - 60
        _save(self.path, tok)
        return tok["access_token"]


def revoke(token_path: str = DEFAULT_TOKEN_PATH) -> None:
    """Revoke at Google and delete the local token (policy III.D.2)."""
    if not os.path.exists(token_path):
        return
    with open(token_path, encoding="utf-8") as f:
        tok = json.load(f)
    t = tok.get("refresh_token") or tok.get("access_token")
    if t:
        _post(REVOKE_URI, {"token": t})
    os.remove(token_path)
