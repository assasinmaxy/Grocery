import json, os, urllib.parse
import pytest
from grocery.oauth import OAuthConfig, OAuthManager, make_pkce, make_callback_server, AUTH_URL


class _Store:
    """In-memory stand-in for the chat profile (secrets live in Telegram)."""
    def __init__(self):
        self.data = {}
    def get_state(self, chat_id):
        return self.data.get(str(chat_id), {})
    def set_state(self, chat_id, st):
        self.data[str(chat_id)] = st


def _mgr(tmp_path):
    cfg = OAuthConfig(client_id="cid", client_secret="sec",
                      redirect_uri="http://157.228.141.19:8080/callback")
    return OAuthManager(cfg, get_state=_store.get_state, set_state=_store.set_state)


_store = _Store()


def test_pkce_pair():
    p = make_pkce()
    assert p["method"] == "S256" and len(p["verifier"]) > 40 and len(p["challenge"]) > 20


def test_not_configured_raises(tmp_path):
    m = OAuthManager(OAuthConfig(client_id="", client_secret="", redirect_uri=""))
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
    assert res["ok"] is True and str(res["chat_id"]) == "777"
    assert m.is_authorized(777) is True
    assert m.load_tokens(777)["access_token"] == "AT"
    # tokens live in the chat state, not in a server-side file
    assert "AT" in json.dumps(_store.get_state(777))
    assert not tmp_path.exists() or not list(tmp_path.iterdir())


def test_refresh(monkeypatch, tmp_path):
    global _store
    _store = _Store()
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
                                         redirect_uri="http://157.228.141.19:8080/callback"))
    bot.oauth.get_state = lambda cid: (bot.profile(cid).get("oauth") or {})
    bot.oauth.set_state = lambda cid, st: bot.profile(cid).__setitem__("oauth", st)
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
                                         redirect_uri="http://157.228.141.19:8080/callback"))
    bot.oauth.get_state = lambda cid: (bot.profile(cid).get("oauth") or {})
    bot.oauth.set_state = lambda cid, st: bot.profile(cid).__setitem__("oauth", st)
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
    assert "вход выполнен" in api.sent[-1][1] or "ключи сохранены" in api.sent[-1][1] or "ключи не заданы" in api.sent[-1][1]


def test_bot_oauth_code_empty_and_bad(tmp_path):
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    bot.oauth = OAuthManager(OAuthConfig(client_id="cid", client_secret="sec",
                                         redirect_uri="http://x/callback"))
    bot.oauth.get_state = lambda cid: (bot.profile(cid).get("oauth") or {})
    bot.oauth.set_state = lambda cid, st: bot.profile(cid).__setitem__("oauth", st)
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
    bot.oauth = OAuthManager(OAuthConfig(client_id="cid", client_secret="sec", redirect_uri="http://x/cb"))
    bot.oauth.get_state = lambda cid: (bot.profile(cid).get("oauth") or {})
    bot.oauth.set_state = lambda cid, st: bot.profile(cid).__setitem__("oauth", st)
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


def test_bot_accounts_set_stores_secrets_in_chat_profile(tmp_path):
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    saved = []
    bot.api.send_document = lambda chat_id, fn, content, caption=None: (
        saved.append(content.decode()), {"ok": True, "result": {"message_id": 9, "document": {"file_id": "f"}}})[1]
    bot.cmd(1, {}, "/accounts set vkusvill CID CSECRET http://157.228.141.19:8080/callback")
    p = bot.profile(1)
    assert p["oauth"]["client_id"] == "CID"
    assert p["oauth"]["client_secret"] == "CSECRET"
    assert "CID" in saved[-1] and "CSECRET" in saved[-1]   # secrets go into the chat profile file
    assert "сохранены" in api.sent[-1][1].lower()
    # now connect works without env config
    bot.cmd(1, {}, "/accounts connect vkusvill")
    assert "oauth2/auth" in api.sent[-1][1]


def test_bot_accounts_set_bad_args():
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    bot.cmd(1, {}, "/accounts set vkusvill onlyid")
    assert "client_id" in api.sent[-1][1]
    bot.cmd(1, {}, "/accounts set unknown a b")
    assert "Укажите магазин" in api.sent[-1][1]


def test_bot_accounts_status_shows_secrets_line():
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    bot.cmd(1, {}, "/accounts")
    assert "ключи не заданы" in api.sent[-1][1]
    bot.cmd(1, {}, "/accounts set vkusvill CID CS")
    bot.cmd(1, {}, "/accounts")
    assert "ключи сохранены" in api.sent[-1][1]


def test_secrets_survive_restart_via_chat_profile():
    """After a bot restart secrets come from the chat profile file, not server disk."""
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    import json as _json
    api = F()
    stored = {}
    api.send_document = lambda chat_id, fn, content, caption=None: (
        stored.__setitem__(chat_id, content.decode()),
        {"ok": True, "result": {"message_id": 9, "document": {"file_id": "f"}}})[1]
    bot1 = GroceryBot(token="x", db_path=":memory:", api=api,
                      providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                 "lenta": SeqProvider("lenta", "Лента", {})})
    bot1.cmd(1, {}, "/accounts set vkusvill CID CSECRET")
    assert "client_secret: CSECRET" in stored[1]

    # "restart": new bot reads profile from the pinned document in the chat
    api.get_chat = lambda cid: {"pinned_message": {"message_id": 9, "document": {"file_id": "f"}}}
    api.get_file = lambda fid: {"file_path": "p"}
    api.download_file = lambda fp, timeout=60: stored[1].encode()
    bot2 = GroceryBot(token="x", db_path=":memory:", api=api,
                      providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                 "lenta": SeqProvider("lenta", "Лента", {})})
    assert bot2.oauth.chat_config(1).client_id == "CID"
    bot2.cmd(1, {}, "/accounts connect vkusvill")
    assert "oauth2/auth" in api.sent[-1][1]


def test_no_token_files_on_disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    m = _mgr(tmp_path)
    m.save_tokens(42, {"access_token": "AT", "refresh_token": "RT"})
    assert not list(tmp_path.rglob("*.json"))


def test_main_survives_set_commands_failure(monkeypatch):
    import grocery.bot as gb
    class StopPolling(Exception): pass
    class Api:
        def set_my_commands(self, c):
            raise OSError("Connection reset by peer")
    class Bot:
        def __init__(self, *a, **k):
            self.api = Api()
            self.oauth = type("O", (), {"config": type("C", (), {"configured": False})()})()
            self._oauth_server = None
        def poll_forever(self): raise StopPolling()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("VKUSVILL_CALLBACK_DISABLE", "1")
    monkeypatch.setattr(gb, "GroceryBot", Bot)
    with pytest.raises(StopPolling):
        gb.main()


def test_setup_dialog_success_checks_and_saves(monkeypatch):
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    deleted = []
    api.call_json = lambda method, payload: (deleted.append((method, payload)) if method == "deleteMessage" else None) or {"ok": True}
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    calls = {}
    def fake_verify(cid, csec):
        calls["cid"], calls["csec"] = cid, csec
        return {"ok": True, "status": 200, "error": None}
    monkeypatch.setattr(bot.oauth, "verify_client", fake_verify)

    bot.handle_update({"update_id": 1, "message": {"message_id": 10, "chat": {"id": 1, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "/accounts_vkusvill_set"}})
    assert "client_id" in api.sent[-1][1]
    bot.handle_update({"update_id": 2, "message": {"message_id": 11, "chat": {"id": 1, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "MYCID"}})
    assert "client_secret" in api.sent[-1][1]
    bot.handle_update({"update_id": 3, "message": {"message_id": 12, "chat": {"id": 1, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "MYSECRET"}})
    assert calls == {"cid": "MYCID", "csec": "MYSECRET"}
    assert "подошли" in api.sent[-1][1]
    assert bot.profile(1)["oauth"]["client_id"] == "MYCID"
    assert bot.profile(1)["oauth"]["client_secret"] == "MYSECRET"
    # message with the secret is deleted
    assert any(m == "deleteMessage" and p.get("message_id") == 12 for m, p in deleted)
    # dialog state is cleared, next plain message is not treated as a secret
    assert not bot.setup_state.get(1)


def test_setup_dialog_bad_creds(monkeypatch):
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    monkeypatch.setattr(bot.oauth, "verify_client",
                        lambda cid, csec: {"ok": False, "status": 401, "error": "invalid_client"})
    bot.handle_update({"update_id": 1, "message": {"message_id": 1, "chat": {"id": 2, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "/accounts_vkusvill_set"}})
    bot.handle_update({"update_id": 2, "message": {"message_id": 2, "chat": {"id": 2, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "CID"}})
    bot.handle_update({"update_id": 3, "message": {"message_id": 3, "chat": {"id": 2, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "BAD"}})
    assert "не подошли" in api.sent[-1][1] and "invalid_client" in api.sent[-1][1]
    assert "oauth" not in bot.profile(2) or not bot.profile(2)["oauth"].get("client_secret")


def test_slash_command_aborts_dialog():
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    bot.handle_update({"update_id": 1, "message": {"message_id": 1, "chat": {"id": 3, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "/accounts_vkusvill_set"}})
    assert bot.setup_state.get(3)
    bot.handle_update({"update_id": 2, "message": {"message_id": 2, "chat": {"id": 3, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "/help"}})
    assert not bot.setup_state.get(3)


def test_verify_client_ok_and_bad(monkeypatch):
    class R:
        def __init__(self, b, status=200): self.b = b; self.status = status
        def read(self): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr("grocery.oauth.urllib.request.urlopen",
                        lambda req, timeout=20: R(json.dumps({"access_token": "x"}).encode()))
    m = _mgr(None)
    assert m.verify_client("cid", "sec")["ok"] is True
    import urllib.error
    def boom(req, timeout=20):
        raise urllib.error.HTTPError(req.full_url, 401, "no", {}, __import__("io").BytesIO(b'{"error":"invalid_client"}'))
    monkeypatch.setattr("grocery.oauth.urllib.request.urlopen", boom)
    res = m.verify_client("cid", "bad")
    assert res["ok"] is False and res["error"] == "invalid_client"


def test_setup_dialog_messages_not_saved_as_products(monkeypatch):
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    monkeypatch.setattr(bot.oauth, "verify_client", lambda c, s: {"ok": True, "error": None})
    bot.handle_update({"update_id": 1, "message": {"message_id": 1, "chat": {"id": 7, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "/accounts_vkusvill_set"}})
    bot.handle_update({"update_id": 2, "message": {"message_id": 2, "chat": {"id": 7, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "CID"}})
    bot.handle_update({"update_id": 3, "message": {"message_id": 3, "chat": {"id": 7, "type": "group"},
                                                   "from": {"id": 5, "username": "u"}, "text": "SEC"}})
    assert bot.state.get_messages(7) == []


def test_accounts_buttons_flow():
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    labels = [b["text"] for row in bot.accounts_keyboard(1)["inline_keyboard"] for b in row]
    assert any("Ввести ключи" in l for l in labels)
    assert not any("Отключить" in l for l in labels)

    # pressing "enter keys" starts the 2-step dialog
    bot.handle_callback({"id": "c", "data": "acc:vk_keys", "message": {"chat": {"id": 1}, "message_id": 5}})
    assert bot.setup_state[1]["step"] == "client_id"

    # with keys but not logged in -> login + replace buttons
    bot.profile(1)["oauth"] = {"client_id": "CID", "client_secret": "SEC"}
    labels2 = [b["text"] for row in bot.accounts_keyboard(1)["inline_keyboard"] for b in row]
    assert any("Войти" in l for l in labels2) and any("Заменить ключи" in l for l in labels2)

    # logged in -> logout button
    bot.oauth.save_tokens(1, {"access_token": "AT"})
    labels3 = [b["text"] for row in bot.accounts_keyboard(1)["inline_keyboard"] for b in row]
    assert any("Отключить" in l for l in labels3)


def test_accounts_login_button_and_logout():
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    bot.profile(1)["oauth"] = {"client_id": "CID", "client_secret": "SEC"}
    markups = []
    api.send_message = lambda chat_id, text, **kw: (markups.append(kw.get("reply_markup")),
                                                    api.sent.append((chat_id, text)),
                                                    {"ok": True, "result": {"message_id": 1}})[2]
    bot.handle_callback({"id": "c", "data": "acc:vk_login", "message": {"chat": {"id": 1}, "message_id": 5}})
    url = markups[-1]["inline_keyboard"][0][0]["url"]
    assert "oauth2/auth" in url and url.startswith("https://oauth.vkusvill.ru/")

    bot.oauth.save_tokens(1, {"access_token": "AT"})
    bot.handle_callback({"id": "c2", "data": "acc:vk_logout", "message": {"chat": {"id": 1}, "message_id": 6}})
    assert not bot.oauth.is_authorized(1)


def test_accounts_help_and_refresh_callbacks():
    from tests.test_bot import FakeAPI as F, SeqProvider
    from grocery.bot import GroceryBot
    api = F()
    bot = GroceryBot(token="x", db_path=":memory:", api=api,
                     providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                "lenta": SeqProvider("lenta", "Лента", {})})
    bot.handle_callback({"id": "c", "data": "acc:vk_help", "message": {"chat": {"id": 1}, "message_id": 5}})
    assert "Зарегистрируйте" in api.sent[-1][1]
    bot.handle_callback({"id": "c2", "data": "acc:refresh", "message": {"chat": {"id": 1}, "message_id": 6}})
    # refresh edits the existing message (editMessageText), so check the API call
    assert any(m == "editMessageText" for m, _ in api.callbacks)


def test_verify_client_uses_auth_code_probe(monkeypatch):
    import urllib.error, io
    sent = {}
    def fake(req, timeout=20):
        sent["body"] = req.data.decode()
        raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, io.BytesIO(b'{"error":"invalid_grant"}'))
    monkeypatch.setattr("grocery.oauth.urllib.request.urlopen", fake)
    m = _mgr(None)
    res = m.verify_client("CID", "SEC")
    # invalid_grant means the client authenticated -> creds are accepted
    assert res["ok"] is True
    assert "grant_type=authorization_code" in sent["body"]
