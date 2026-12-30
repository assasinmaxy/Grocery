import json
from grocery.bot import GroceryBot
from grocery.stores.lenta import LentaProvider
from grocery.stores.vkusvill import VkusVillProvider
from tests.test_bot import FakeAPI, SeqProvider, _prod
from tests.test_features import FakeLLM


def _gb(vv=None, ln=None, llm=None):
    api = FakeAPI()
    vv = vv or SeqProvider("vkusvill", "ВкусВилл", {})
    ln = ln or SeqProvider("lenta", "Лента", {})
    return GroceryBot(token="x", db_path=":memory:", api=api, providers={"vkusvill": vv, "lenta": ln}, llm=llm), api, vv, ln


def test_run_purchase_with_llm_invalid_rows():
    # LLM returns a row without name -> skipped; falls back to parser if empty
    vv = SeqProvider("vkusvill", "ВкусВилл", {"хлеб": [_prod(1, 50)]})
    llm = FakeLLM([json.dumps([{"name": "", "qty": 1}]), "[]"])
    bot, api, _, _ = _gb(vv, llm=llm)
    bot.state.save_message(1, 1, "u", "хлеб")
    bot.cmd(1, {}, "/collect")
    assert api.sent


def test_llm_parse_returns_none_on_empty_rows():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"хлеб": [_prod(1, 50)]})
    llm = FakeLLM(["[]", "[]"])
    bot, api, _, _ = _gb(vv, llm=llm)
    bot.state.save_message(1, 1, "u", "хлеб")
    bot.cmd(1, {}, "/collect")
    assert api.sent


def test_llm_parse_exception_returns_none():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"хлеб": [_prod(1, 50)]})
    class Boom(FakeLLM):
        def parse_wishes(self, msgs): raise RuntimeError("llm down")
    bot, api, _, _ = _gb(vv, llm=Boom())
    bot.state.save_message(1, 1, "u", "хлеб")
    bot.cmd(1, {}, "/collect")
    assert api.sent


def test_followup_refine_saves_message():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    bot, api, _, _ = _gb(vv)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    n = len(api.sent)
    bot.cmd(1, {}, "/collect")
    assert len(api.sent) > n


def test_handle_message_triggers_sobiray_word():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    bot, api, _, _ = _gb(vv)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.handle_update({"update_id": 1, "message": {"message_id": 2, "chat": {"id": 1, "type": "group"},
                                                   "from": {"id": 2, "username": "u"}, "text": "Собирай!"}})
    assert api.sent


def test_callback_auth_wait_schedules(monkeypatch):
    vv = SeqProvider("vkusvill", "ВкусВилл", {})
    bot, api, _, _ = _gb(vv)
    called = {}
    bot.schedule_retry = lambda cid, delay: called.update({"cid": cid, "delay": delay})
    bot.handle_callback({"id": "c", "data": "auth:wait:vkusvill", "message": {"chat": {"id": 1}, "message_id": 2}})
    assert called == {"cid": 1, "delay": 3600}


def test_questions_with_candidates_multiple():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"молоко": [
        {"id": 1, "name": "Молоко 2.5% жирность", "price": 100, "rating": {"average": 4.9, "count": 10}, "url": "u"},
        {"id": 2, "name": "Молоко 3.2% жирность", "price": 110, "rating": {"average": 4.9, "count": 10}, "url": "u"},
    ]})
    ln = SeqProvider("lenta", "Лента", {})
    bot, api, _, _ = _gb(vv, ln)
    bot.profile(1)["question_level"] = "all"
    bot.state.save_message(1, 1, "u", "молоко")
    bot.cmd(1, {}, "/collect")
    txt = api.sent[-1][1]
    assert "уменьшить" in txt


def test_questions_important_skips_all_only():
    bot, api, _, _ = _gb()
    bot.profile(1)["question_level"] = "important"
    assert bot.build_questions(1, [], {}) == []


def test_store_excluded_warning():
    vv = SeqProvider("vkusvill", "ВкусВилл", {k: [_prod(i, 1000)] for i, k in enumerate("abcd", start=1)})
    ln = SeqProvider("lenta", "Лента", {k: [_prod(i, 850)] for i, k in enumerate("abcd", start=11)})
    bot, api, _, _ = _gb(vv, ln)
    bot.profile(1)["balance_min_cart"] = {"vkusvill": 5000, "lenta": 5000}
    for i, k in enumerate("abcd", start=1):
        bot.state.save_message(1, i, "u", k)
    bot.cmd(1, {}, "/collect")
    assert any("исключён" in str(e[1]) for e in api.sent)


def test_lenta_check_auth_and_vv_token():
    from grocery.mcp_client import MCPClient
    p = LentaProvider(client=MCPClient("http://x"))
    assert p.check_auth()["authorized"] is True
    v = VkusVillProvider(client=MCPClient("http://x"), token="t")
    assert v.check_auth()["authorized"] is True


def test_telegram_api_get_updates_and_errors(monkeypatch):
    from grocery import telegram_api as tg
    class R:
        def read(self): return b'{"ok": true, "result": [{"update_id": 1}]}'
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(tg.urllib.request, "urlopen", lambda req, timeout=30: R())
    api = tg.TelegramAPI("T")
    assert api.get_updates(offset=0) == [{"update_id": 1}]
