"""VkusVill OAuth 2.0 (authorization code + PKCE) for a chat account.

Secrets (client_id/secret, tokens) live **in Telegram**: in the chat profile
file (pinned profile.yaml), never in server-side files. The bot sets them via
/accounts set ..., exchanges the code in the callback server and writes the
tokens back into the chat profile.
"""
from __future__ import annotations
import base64, hashlib, json, os, secrets, threading, time
import urllib.parse, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Optional

AUTH_URL = "https://oauth.vkusvill.ru/oauth2/auth"
TOKEN_URL = "https://oauth.vkusvill.ru/oauth2/token"
DEFAULT_SCOPE = "catalog.search purchase_history.read discounts.view recommendations.personalized offline_access"
DEFAULT_REDIRECT_URI = "https://157-228-141-19.nip.io/callback"
DEFAULT_CALLBACK_PORT = 8080


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_pkce() -> Dict[str, str]:
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return {"verifier": verifier, "challenge": challenge, "method": "S256"}


class OAuthConfig:
    def __init__(self, client_id: Optional[str] = None, client_secret: Optional[str] = None,
                 redirect_uri: Optional[str] = None, scope: str = DEFAULT_SCOPE):
        self.client_id = client_id or os.environ.get("VKUSVILL_CLIENT_ID", "")
        self.client_secret = client_secret or os.environ.get("VKUSVILL_CLIENT_SECRET", "")
        self.redirect_uri = redirect_uri or os.environ.get("VKUSVILL_REDIRECT_URI", "") or DEFAULT_REDIRECT_URI
        self.scope = scope

    @classmethod
    def from_state(cls, state: dict, default_redirect: str = "") -> "OAuthConfig":
        """Build config from the chat-stored oauth state dict (Telegram profile)."""
        state = state or {}
        return cls(client_id=(state.get("client_id") or "").strip(),
                   client_secret=(state.get("client_secret") or "").strip(),
                   redirect_uri=((state.get("redirect_uri") or default_redirect or "").strip().replace("http://157.228.141.19:8080/callback", DEFAULT_REDIRECT_URI)),
                   scope=(state.get("scope") or DEFAULT_SCOPE))

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)


class OAuthManager:
    """OAuth flow with secrets kept in the chat profile (Telegram), not on disk.

    get_state(chat_id) -> dict with client_id/client_secret/redirect_uri/tokens
    set_state(chat_id, dict) -> persists it into the chat profile file
    """

    def __init__(self, config: Optional[OAuthConfig] = None,
                 get_state=None, set_state=None):
        self.config = config or OAuthConfig()
        self.get_state = get_state
        self.set_state = set_state
        self.pending: Dict[str, dict] = {}
        self._lock = threading.Lock()

    # ---- per-chat state (in chat profile) ----
    @staticmethod
    def _norm(chat_id):
        cid = str(chat_id).strip()
        return int(cid) if cid.lstrip("-").isdigit() else cid

    def _state(self, chat_id) -> dict:
        if self.get_state:
            return self.get_state(self._norm(chat_id)) or {}
        return {}

    def _update_state(self, chat_id, **kw):
        chat_id = self._norm(chat_id)
        st = dict(self._state(chat_id))
        st.update(kw)
        if self.set_state:
            self.set_state(chat_id, st)
        return st

    def chat_config(self, chat_id) -> OAuthConfig:
        """Chat's own OAuth client (set in chat); env config is only a fallback."""
        st = self._state(chat_id)
        if st.get("client_id") and st.get("client_secret"):
            return OAuthConfig.from_state(st, default_redirect=self.config.redirect_uri)
        return self.config

    def verify_client(self, client_id: str, client_secret: str) -> dict:
        """Check client credentials against the VkusVill OAuth server.

        A client_credentials grant may be disabled for a client, so we do what the
        real flow will do: an authorization_code exchange with a dummy code.
        The server authenticates the client first:
          * invalid_client / 401  -> credentials are wrong;
          * invalid_grant (or any other error) -> credentials were accepted.
        """
        data = urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "code": "dummy-probe-code",
            "redirect_uri": self.config.redirect_uri or DEFAULT_REDIRECT_URI,
            "client_id": client_id,
            "client_secret": client_secret,
        }).encode()
        req = urllib.request.Request(TOKEN_URL, data=data,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = json.loads(r.read().decode())
                return {"ok": bool(body.get("access_token")), "status": r.status, "error": None}
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode())
            except Exception:
                body = {}
            err = body.get("error") or f"http_{e.code}"
            if err in ("invalid_client", "unauthorized_client") or e.code == 401:
                return {"ok": False, "status": e.code, "error": err}
            # client authenticated; only the dummy code was rejected
            return {"ok": True, "status": e.code, "error": err}
        except Exception as e:
            return {"ok": False, "status": 0, "error": str(e)}

    def set_client(self, chat_id, client_id: str, client_secret: str, redirect_uri: str = "",
                   scope: str = ""):
        self._update_state(chat_id, client_id=client_id, client_secret=client_secret,
                           redirect_uri=redirect_uri or self.config.redirect_uri,
                           **({"scope": scope} if scope else {}))
        return self.chat_config(chat_id)

    def start_auth(self, chat_id: int) -> Dict[str, str]:
        cfg = self.chat_config(chat_id)
        if not cfg.configured:
            raise RuntimeError("OAuth-клиент не настроен: пришлите боту client_id и client_secret "
                               "командой /accounts set vkusvill <client_id> <client_secret> [redirect_uri]")
        pkce = make_pkce()
        state = secrets.token_urlsafe(24)
        with self._lock:
            self.pending[state] = {"chat_id": self._norm(chat_id), "verifier": pkce["verifier"],
                                   "ts": time.time(), "redirect_uri": cfg.redirect_uri,
                                   "client_id": cfg.client_id, "client_secret": cfg.client_secret,
                                   "scope": cfg.scope}
        params = {
            "response_type": "code",
            "client_id": cfg.client_id,
            "redirect_uri": cfg.redirect_uri,
            "scope": cfg.scope,
            "state": state,
            "code_challenge": pkce["challenge"],
            "code_challenge_method": "S256",
        }
        return {"url": AUTH_URL + "?" + urllib.parse.urlencode(params), "state": state}

    def handle_callback(self, params: Dict[str, str]) -> Optional[Dict]:
        code = params.get("code")
        state = params.get("state")
        err = params.get("error")
        if err:
            return {"ok": False, "error": err, "error_description": params.get("error_description", "")}
        with self._lock:
            pend = self.pending.pop(state, None) if state else None
        if not code or not pend:
            return {"ok": False, "error": "invalid_state"}
        data = urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pend.get("redirect_uri") or getattr(self.config, "redirect_uri", ""),
            "client_id": pend.get("client_id") or getattr(self.config, "client_id", ""),
            "client_secret": pend.get("client_secret") or getattr(self.config, "client_secret", ""),
            "code_verifier": pend["verifier"],
        }).encode()
        req = urllib.request.Request(TOKEN_URL, data=data,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                token = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return {"ok": False, "error": f"http_{e.code}", "chat_id": pend["chat_id"]}
        except Exception as e:
            return {"ok": False, "error": str(e), "chat_id": pend["chat_id"]}
        self.save_tokens(pend["chat_id"], token)
        return {"ok": True, "chat_id": pend["chat_id"], "token": token}

    # ---- token storage: in the chat profile (Telegram), not on server disk ----
    def save_tokens(self, chat_id, token: dict):
        token = dict(token)
        token["saved_at"] = time.time()
        self._update_state(chat_id, tokens=token)

    def load_tokens(self, chat_id) -> Optional[dict]:
        return (self._state(chat_id) or {}).get("tokens")

    def is_authorized(self, chat_id) -> bool:
        t = self.load_tokens(chat_id)
        return bool(t and t.get("access_token"))

    def refresh(self, chat_id) -> Optional[str]:
        t = self.load_tokens(chat_id)
        if not t or not t.get("refresh_token"):
            return None
        cfg = self.chat_config(chat_id)
        data = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": t["refresh_token"],
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
        }).encode()
        req = urllib.request.Request(TOKEN_URL, data=data,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                token = json.loads(r.read().decode())
        except Exception:
            return None
        self.save_tokens(chat_id, token)
        return token.get("access_token")


def make_callback_server(manager: OAuthManager, port: int = DEFAULT_CALLBACK_PORT, host: str = "0.0.0.0"):
    """Small HTTP server that accepts GET /callback?code=...&state=... and returns HTML.

    Also serves GET /go?store=<id>&u=<url> — smart link that opens the store app
    when installed, else opens the original website URL.
    """
    result: Dict[str, Optional[dict]] = {"last": None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send_html(self, status: int, body: str):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            if parsed.path in ("/go", "/open"):
                from .app_links import extract_go_target, render_go_page
                target = extract_go_target(qs.get("store", ""), qs.get("u", ""))
                if not target:
                    self._send_html(400, "<h2>Некорректная ссылка</h2>")
                    return
                self._send_html(200, render_go_page(qs.get("store", ""), target))
                return
            if parsed.path not in ("/callback", "/", "/oauth/callback"):
                self.send_response(404)
                self.end_headers()
                return
            res = manager.handle_callback(qs)
            result["last"] = res
            ok = bool(res and res.get("ok"))
            body = ("<html><head><meta charset='utf-8'><title>Grocery</title></head><body style='font-family:sans-serif'>"
                    + ("<h2>Готово ✅</h2><p>Аккаунт ВкусВилл подключён. Можно закрыть эту страницу и вернуться в чат.</p>"
                       if ok else
                       f"<h2>Ошибка ❌</h2><p>Не удалось завершить вход: {res}</p>")
                    + "</body></html>")
            self._send_html(200 if ok else 400, body)

    server = ThreadingHTTPServer((host, port), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    server.result = result
    return server
