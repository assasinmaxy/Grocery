import io, json
import pytest
import grocery.telegram_api as tg
from grocery.bot import GroceryBot
from grocery.balance import find_plan, threshold_choice
from tests.test_bot import FakeAPI, FakeProvider, FakeLenta, make_bot


def test_send_document_multipart(monkeypatch):
    seen = {}
    def fake_urlopen(req, timeout=60):
        seen["url"] = req.full_url
        seen["body"] = req.data
        class R:
            def read(self): return b'{"ok": true, "result": {"message_id": 9, "document": {"file_id": "f"}}}'
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return R()
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_urlopen)
    api = tg.TelegramAPI("T")
    res = api.send_document(1, "profile.yaml", b"a: 1", caption="c")
    assert res["ok"] and b'name="document"' in seen["body"] and b"a: 1" in seen["body"]

def test_download_and_get_file(monkeypatch):
    class R:
        def __init__(self, b): self.b = b
        def read(self): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(tg.urllib.request, "urlopen", lambda req, timeout=60: R(b"data"))
    api = tg.TelegramAPI("T")
    assert api.download_file("p/f") == b"data"
    monkeypatch.setattr(api, "call", lambda m, p=None, timeout=30: {"ok": True, "result": {"file_path": "x"}})
    assert api.get_file("fid")["file_path"] == "x"

def test_telegram_http_error_nonjson(monkeypatch):
    import urllib.error
    def fake_urlopen(req, timeout=30):
        raise urllib.error.HTTPError(req.full_url, 500, "err", {}, io.BytesIO(b"plain text"))
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_urlopen)
    api = tg.TelegramAPI("T")
    assert api.call("getMe")["ok"] is False

def test_get_addrinfo_patch(monkeypatch):
    # non-telegram host goes to original
    res = tg._ipv4_first_getaddrinfo("localhost", 80)
    assert res
    monkeypatch.setenv("TELEGRAM_API_IP", "127.0.0.1")
    r2 = tg._ipv4_first_getaddrinfo("api.telegram.org", 443)
    assert r2[0][4][0] == "127.0.0.1"

def test_balance_edge_cases():
    assert threshold_choice({}, 300) == ("vkusvill", False)
    assert threshold_choice({"lenta": 100}, 300) == ("lenta", False)
    costs = {"vkusvill": {"a": 1000, "b": 700}, "lenta": {"a": 900, "b": 650}}
    plan, active, sums = find_plan(["vkusvill", "lenta"], costs, {"vkusvill": 1200, "lenta": 1200}, ["vkusvill", "lenta"])
    # total 2300 cannot fill both min 1200 -> one store excluded, single active
    assert len(active) == 1

def test_bot_profile_persistence_via_chat(monkeypatch):
    bot, api = make_bot()
    sent_profiles = []
    def fake_doc(chat_id, filename, content, caption=None):
        sent_profiles.append(content.decode())
        return {"ok": True, "result": {"message_id": 42, "document": {"file_id": "f42"}}}
    api.send_document = fake_doc
    bot.cmd(1, {}, "/threshold 6500")
    assert sent_profiles and "switch_threshold: 6500" in sent_profiles[-1]

def test_bot_handle_update_message():
    bot, api = make_bot()
    upd = {"update_id": 1, "message": {"message_id": 7, "chat": {"id": -100, "type": "supergroup"},
                                       "from": {"id": 1, "username": "u"}, "text": "говядина"}}
    bot.handle_update(upd)
    msgs = bot.state.get_messages(-100)
    assert len(msgs) == 1 and msgs[0]["text"] == "говядина"

def test_bot_skips_bot_and_command_messages():
    bot, api = make_bot()
    upd = {"update_id": 1, "message": {"message_id": 8, "chat": {"id": -100, "type": "supergroup"},
                                       "from": {"id": 1, "username": "u"}, "text": "/help"}}
    bot.handle_update(upd)
    assert bot.state.get_messages(-100) == []
    assert api.sent

def test_bot_edited_message_updates_buffer():
    bot, api = make_bot()
    bot.handle_update({"update_id": 1, "message": {"message_id": 9, "chat": {"id": 5, "type": "group"},
                                                   "from": {"id": 1, "username": "u"}, "text": "говядина"}})
    bot.handle_update({"update_id": 2, "edited_message": {"message_id": 9, "chat": {"id": 5, "type": "group"},
                                                          "from": {"id": 1, "username": "u"}, "text": "говядина 2 кг"}})
    msgs = bot.state.get_messages(5)
    assert msgs[0]["text"] == "говядина 2 кг"

def test_bot_callback_answer():
    bot, api = make_bot()
    bot.handle_update({"update_id": 1, "callback_query": {"id": "cb1", "data": "store:lenta",
                                                          "message": {"chat": {"id": 1}, "message_id": 3}}})
    assert "lenta" not in bot.profile(1)["stores"]
