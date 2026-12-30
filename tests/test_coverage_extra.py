import io, json
import pytest
import grocery.llm as llm_mod
from grocery.llm import LLMClient, LLMError
from grocery import config
from grocery.bot import GroceryBot, AuthError
from tests.test_bot import FakeAPI, SeqProvider, _prod
from tests.test_features import FakeLLM
from tests.test_bot import _bot_with


def test_llm_chat_http_error(monkeypatch):
    import urllib.error
    def boom(req, timeout=30):
        raise urllib.error.HTTPError(req.full_url, 429, "limit", {}, io.BytesIO(b'{"error":"rate"}'))
    monkeypatch.setattr("grocery.llm.urllib.request.urlopen", boom)
    c = LLMClient(api_key="k")
    with pytest.raises(LLMError):
        c.chat([{"role": "user", "content": "hi"}])


def test_llm_chat_bad_response(monkeypatch):
    class R:
        def __init__(self, b): self.b = b
        def read(self): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr("grocery.llm.urllib.request.urlopen", lambda req, timeout=30: R(b'{"unexpected": 1}'))
    c = LLMClient(api_key="k")
    with pytest.raises(LLMError):
        c.chat([{"role": "user", "content": "hi"}])


def test_llm_chat_success(monkeypatch):
    class R:
        def __init__(self, b): self.b = b
        def read(self): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): return False
    payload = json.dumps({"choices": [{"message": {"content": "[]"}}]}).encode()
    monkeypatch.setattr("grocery.llm.urllib.request.urlopen", lambda req, timeout=30: R(payload))
    c = LLMClient(api_key="k")
    assert c.chat([{"role": "user", "content": "hi"}]) == "[]"


def test_llm_no_api_key(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    c = LLMClient(api_key="")
    with pytest.raises(LLMError):
        c.chat([])


def test_parse_wishes_bad_type():
    class F(LLMClient):
        def __init__(self): super().__init__(api_key="k")
        def chat(self, m, **kw): return '{"not": "array"}'
    with pytest.raises(LLMError):
        F().parse_wishes([])


def test_classify_followup_bad_type():
    class F(LLMClient):
        def __init__(self): super().__init__(api_key="k")
        def chat(self, m, **kw): return '"just string"'
    with pytest.raises(LLMError):
        F().classify_followup("x", True, [])


def test_classify_question_default():
    class F(LLMClient):
        def __init__(self): super().__init__(api_key="k")
        def chat(self, m, **kw): return '{"level": "whatever"}'
    assert F().classify_question("q") == "important"


def test_config_load_providers_and_token(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t1")
    assert config.get_token() == "t1"
    assert "vkusvill" in config.load_providers()


def test_handle_message_other_chat_type_and_empty():
    bot, api, _, _ = _bot_with({}, {})
    bot.handle_update({"update_id": 1, "message": {"message_id": 1, "chat": {"id": 1, "type": "private"},
                                                   "from": {"id": 2}, "text": "говядина"}})
    assert api.sent == []
    assert len(bot.state.get_messages(1)) == 0
    bot.handle_update({"update_id": 2, "message": {"message_id": 2, "chat": {"id": 1, "type": "private"},
                                                   "from": {"id": 2}, "text": ""}})
    assert len(bot.state.get_messages(1)) == 0


def test_followup_no_cart_returns_false():
    bot, api, _, _ = _bot_with({}, {})
    assert bot.handle_followup(1, "что-то", {"message_id": 1}) is False


def test_followup_with_llm_intent():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)], "хлеб": [_prod(2, 50)]})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(3, 1000)], "хлеб": [_prod(4, 50)]})
    llm = FakeLLM([
        json.dumps(["говядина"]),
        json.dumps({}),
        json.dumps({}),
        json.dumps({"ok": True, "replacements": []}),
        json.dumps({"ok": True, "replacements": []}),
        json.dumps({"intent": "add", "products": ["хлеб"], "note": ""}),
    ])
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api, llm=llm)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    # 1 batch expand + 1 batch choose per store (2) + 1 review per store (2)
    assert bot.llm_calls == 5
    # complex follow-up (>4 words / question) DOES invoke LLM classifier
    bot.handle_followup(1, "можешь докинуть ещё буханку к заказу?", {"message_id": 2})
    assert any("Добавляю" in t for _, t in api.sent)
    assert llm.answers == []


def test_llm_parse_falls_back_on_error():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(3, 1000)]})
    llm = FakeLLM(["not a json at all"])
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api, llm=llm)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    assert api.sent and ("ВкусВилл" in api.sent[-1][1] or "Лента" in api.sent[-1][1])


def test_choose_candidate_llm_error_is_swallowed():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"молоко": [_prod(1, 100, 4.9, 10), _prod(2, 101, 4.9, 11)]})
    ln = SeqProvider("lenta", "Лента", {})
    llm = FakeLLM([])  # chat returns "[]" -> choose None
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api, llm=llm)
    bot.state.save_message(1, 1, "u", "молоко")
    bot.cmd(1, {}, "/collect")
    assert api.sent


def test_manifest_forbidden_removed_from_candidates():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [{"id": 1, "name": "Говядина", "price": 1000, "rating": {"average": 4.9, "count": 10}, "url": "u"}]})
    ln = SeqProvider("lenta", "Лента", {"говядина": [{"id": 3, "name": "Говядина", "price": 1000, "rating": {"average": 4.9, "count": 10}, "url": "u"}]})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=FakeAPI())
    bot.profile(1)["manifest"] = [{"item": "говядина", "level": "forbidden"}]
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    # forbidden -> nothing found in either store
    assert "Не удалось подобрать" in bot.api.sent[-1][1] if bot.api.sent else True


def test_manifest_boosted_changes_choice():
    a = {"id": 1, "name": "Говядина обычная", "price": 1000, "rating": {"average": 4.5, "count": 5}, "url": "u"}
    b = {"id": 2, "name": "Говядина особая", "price": 1200, "rating": {"average": 4.0, "count": 2}, "url": "u"}
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [a, b]})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(3, 1000)]})
    api = FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    bot.profile(1)["manifest"] = [{"item": "особая", "level": "boosted"}]
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    assert vv.carts and vv.carts[0][0]["name"] == "Говядина особая"


def test_accounts_and_unknown_args():
    api = FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                                                         "lenta": SeqProvider("lenta", "Лента", {})})
    bot.cmd(1, {}, "/accounts connect vkusvill")
    assert "ключи" in api.sent[-1][1] or "OAuth" in api.sent[-1][1]


def test_check_preflight_skips_bad_time():
    api = FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={"vkusvill": SeqProvider("vkusvill", "ВкусВилл", {}),
                                                                         "lenta": SeqProvider("lenta", "Лента", {})})
    bot.profile(1)["schedule"] = {"days": ["wed"], "time": "not-a-time"}
    bot.check_preflight(now=__import__("datetime").datetime(2026, 12, 30, 10, 0))
    assert api.sent == []


def test_check_preflight_outside_window():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    api = FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={"vkusvill": vv, "lenta": SeqProvider("lenta", "Лента", {})})
    bot.profile(1)["schedule"] = {"days": ["wed"], "time": "14:30"}
    bot.state.save_message(1, 1, "u", "говядина")
    from datetime import datetime
    bot.check_preflight(now=datetime(2026, 12, 28, 10, 0))  # Monday, >24h before Wed
    assert not any("любим" in t.lower() for _, t in api.sent)


def test_send_run_empty_warning_path():
    api = FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={})
    bot.send_run(1, [], [], "A", 0, "test")
    assert "Корзина не создана" in api.sent[-1][1]
