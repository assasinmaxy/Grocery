import json, os, urllib.parse
import pytest
from grocery.oauth import OAuthConfig, OAuthManager, make_pkce, make_callback_server, AUTH_URL


def _mgr(tmp_path):
    cfg = OAuthConfig(client_id="cid", client_secret="sec",
                      redirect_uri="http://157.228.141.19:8080/callback")
    return OAuthManager(cfg, token_dir=str(tmp_path))


def test_pkce_pair():
    p = make_pkce()
    assert p["method"] == "S256" and len(p["verifier"]) > 40 and len(p["challenge"]) > 20


def test_not_configured_raises(tmp_path):
    m = OAuthManager(OAuthConfig(client_id="", client_secret="", redirect_uri=""), token_dir=str(tmp_path))
    with pytest.raises(RuntimeError):
        m.start_auth(1)


def test_start_auth_builds_url(tmp_path):
    m = _mgr(tmp_path)
    st = m.start_auth(12345)
    u = urllib.parse.urlparse(st["url"])
    q = urllib.parse.parse_qs(u.query)
    assert u.scheme + "://" + u.netloc + u.path == AUTH_URL.split("?")[0]
    assert q["client_id"] == ["cid"]
    assert q["response_type"] == ["code"]
    assert q["code_challenge_method"] == ["S256"]
    assert q["redirect_uri"] == ["http://157.228.141.19:8080/callback"]
    assert q["state"] == [st["state"]]
    assert st["state"] in m.pending


def test_callback_bad_state(tmp_path):
    m = _mgr(tmp_path)
    res = m.handle_callback({"code": "x", "state": "nope"})
    assert res["ok"] is False and res["error"] == "invalid_state"


def test_callback_error_param(tmp_path):
    m = _mgr(tmp_path)
    res = m.handle_callback({"error": "access_denied", "state": "s"})
    assert res["ok"] is False and res["error"] == "access_denied"


def test_callback_success_saves_tokens(tmp_path, monkeypatch):
    m = _mgr(tmp_path)
    st = m.start_auth(777)

    class R:
        def __init__(self): self.b = json.dumps({"access_token": "AT", "refresh_token": "RT"}).encode()
        def read(self): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr("grocery.oauth.urllib.request.urlopen", lambda req, timeout=30: R())
    res = m.handle_callback({"code": "abc", "state": st["state"]})
    assert res["ok"] is True and res["chat_id"] == "777"
    assert m.is_authorized(777) is True
    assert m.load_tokens(777)["access_token"] == "AT"
    mode = os.stat(os.path.join(m.token_dir, "777.json")).st_mode & 0o777
    assert mode == 0o600


def test_refresh(monkeypatch, tmp_path):
    m = _mgr(tmp_path)
    m.save_tokens(1, {"access_token": "old", "refresh_token": "r"})

    class R:
        def read(self): return json.dumps({"access_token": "new"}).encode()
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr("grocery.oauth.urllib.request.urlopen", lambda req, timeout=30: R())
    assert m.refresh(1) == "new"
    assert m.load_tokens(1)["access_token"] == "new"


def test_refresh_without_token(tmp_path):
    m = _mgr(tmp_path)
    assert m.refresh(999) is None


def test_callback_server_serves_html(tmp_path):
    import urllib.request
    m = _mgr(tmp_path)
    st = m.start_auth(5)
    srv = make_callback_server(m, port=0, host="127.0.0.1")
    port = srv.server_address[1]
    try:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/callback?code=x&state=bad", timeout=5)
            code = 200
        except urllib.error.HTTPError as e:
            code = e.code
        assert code == 400  # invalid state -> error page
        srv.result["last"]["ok"] is False if srv.result.get("last") else True
    finally:
        srv.shutdown()


def test_provider_set_token_sets_header():
    from grocery.stores.vkusvill import VkusVillProvider
    from grocery.mcp_client import MCPClient
    p = VkusVillProvider(client=MCPClient("http://x"))
    p.set_token("tok")
    assert p.client.headers["Authorization"] == "Bearer tok"
    assert p.check_auth()["authorized"] is True


def test_bot_connect_vkusvill_sends_oauth_link(monkeypatch, tmp_path):
    from tests.test_bot import FakeAPI, SeqProvider, _prod
    from grocery.bot import GroceryBot
    from tests.test_bot import FakeAPI as F
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    bot.oauth = OAuthManager(OAuthConfig(client_id="cid", client_secret="sec",
                                         redirect_uri="http://157.228.141.19:8080/callback"),
                             token_dir=str(tmp_path))
    bot.cmd(1, {}, "/accounts connect vkusvill")
    txt = api.sent[-1][1]
    assert "oauth2/auth" in txt and "code_challenge" in txt


def test_bot_oauth_code_command(monkeypatch, tmp_path):
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    bot.oauth = OAuthManager(OAuthConfig(client_id="cid", client_secret="sec",
                                         redirect_uri="http://157.228.141.19:8080/callback"),
                             token_dir=str(tmp_path))
    st = bot.oauth.start_auth(1)
    class R:
        def read(self): return json.dumps({"access_token": "AT"}).encode()
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr("grocery.oauth.urllib.request.urlopen", lambda req, timeout=30: R())
    bot.cmd(1, {}, f"/accounts code http://157.228.141.19:8080/callback?code=abc&state={st['state']}")
    assert "подключён" in api.sent[-1][1]
    assert bot.oauth.is_authorized(1)
    bot.cmd(1, {}, "/accounts")
    assert "авторизация да" in api.sent[-1][1]


def test_bot_oauth_code_empty_and_bad(tmp_path):
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    bot.oauth = OAuthManager(OAuthConfig(client_id="cid", client_secret="sec",
                                         redirect_uri="http://x/callback"),
                             token_dir=str(tmp_path))
    bot.cmd(1, {}, "/accounts code")
    assert "Пришлите ссылку" in api.sent[-1][1]
    bot.cmd(1, {}, "/accounts code badcode badstate")
    assert "Не удалось завершить вход" in api.sent[-1][1]


def test_apply_chat_token_used_in_run(tmp_path):
    from tests.test_bot import FakeAPI as F, SeqProvider, _prod
    from grocery.bot import GroceryBot
    api = F()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": vv, "lenta": SeqProvider("lenta", "Лента", {})})
    bot.oauth = OAuthManager(OAuthConfig(client_id="cid", client_secret="sec", redirect_uri="http://x/cb"),
                             token_dir=str(tmp_path))
    bot.oauth.save_tokens(1, {"access_token": "T1"})
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    assert vv.carts


def test_main_starts_callback_server(monkeypatch, tmp_path):
    import grocery.bot as gb
    started = {}
    def fake_make(manager, port=8080, host="0.0.0.0"):
        started["port"] = port
        class S: pass
        return S()
    class StopPolling(Exception): pass
    class Bot:
        def __init__(self, *a, **k):
            self.api = type("A", (), {"set_my_commands": lambda s, c: None})()
            self.oauth = type("O", (), {"config": type("C", (), {"configured": False})()})()
            self._oauth_server = None
        def poll_forever(self): raise StopPolling()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setattr(gb, "GroceryBot", Bot)
    monkeypatch.setattr(gb, "make_callback_server", fake_make)
    with pytest.raises(StopPolling):
        gb.main()
    assert started.get("port") == 8080
