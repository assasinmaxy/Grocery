import io, json
import pytest
from grocery import telegram_api as tg
from grocery.bot import GroceryBot
from grocery.balance import find_plan, threshold_choice
from grocery.parsing import parse_wish, parse_messages, dedupe_wishes, split_message_products
from grocery.rating import rating_score, better_by_rating
from tests.test_bot import FakeAPI, SeqProvider, _prod
from tests.test_features import FakeLLM


def test_telegram_api_multipart_and_pin_and_file(monkeypatch):
    calls = []

    class R:
        def __init__(self, b=b'{"ok": true, "result": {}}'): self.b = b
        def read(self): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=30):
        calls.append(req.full_url)
        return R()

    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_urlopen)
    api = tg.TelegramAPI("T")
    api.send_document(1, "f.yaml", b"x: 1", caption="c")
    api.pin_chat_message(1, 5)
    api.call("getMe")
    assert any("sendDocument" in c for c in calls)


def test_telegram_call_not_ok(monkeypatch):
    class R:
        def read(self): return b'{"ok": false, "description": "bad"}'
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(tg.urllib.request, "urlopen", lambda req, timeout=30: R())
    api = tg.TelegramAPI("T")
    assert api.get_updates(offset=1) == []
    assert api.call("getMe")["ok"] is False


def test_bot_profile_load_exceptions():
    api = FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={})
    api.get_chat = lambda cid: (_ for _ in ()).throw(RuntimeError("boom"))
    assert bot.load_profile(1) is None


def test_bot_save_profile_failure_is_swallowed():
    api = FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={})
    api.send_document = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("fail"))
    bot.save_profile(1, bot.profile(1))  # must not raise
    assert bot.profile(1)["chat_id"] == 1


def test_bot_handle_update_edited_and_delete_flow():
    api = FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={})
    bot.handle_update({"update_id": 1, "message": {"message_id": 3, "chat": {"id": 1, "type": "group"},
                                                   "from": {"id": 1, "username": "u"}, "text": "хлеб"}})
    bot.handle_update({"update_id": 2, "edited_message": {"message_id": 3, "chat": {"id": 1, "type": "group"},
                                                          "from": {"id": 1, "username": "u"}, "text": "батон"}})
    assert bot.state.get_messages(1)[0]["text"] == "батон"


def test_bot_schedule_retry_real_timer(monkeypatch):
    api = FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={})
    t = bot.schedule_retry(1, 0.01)
    t.join(timeout=2)


def test_bot_choose_callback_unknown_store():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {})
    ln = SeqProvider("lenta", "Лента", {})
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={"vkusvill": vv, "lenta": ln})
    bot.handle_callback({"id": "c", "data": "choose:nope", "message": {"chat": {"id": 1}, "message_id": 2}})
    # no crash, no cart
    assert vv.carts == [] and ln.carts == []


def test_bot_auth_continue_no_stores_left():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {})
    ln = SeqProvider("lenta", "Лента", {})
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={"vkusvill": vv, "lenta": ln})
    bot.profile(1)["stores"] = ["vkusvill"]
    bot.handle_callback({"id": "c", "data": "auth:continue:vkusvill", "message": {"chat": {"id": 1}, "message_id": 2}})
    assert bot.profile(1)["stores"] == ["vkusvill"]


def test_bot_parse_wishes_with_llm_weights():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"молоко": [_prod(1, 90)]})
    ln = SeqProvider("lenta", "Лента", {})
    llm = FakeLLM([json.dumps([{"name": "молоко", "qty": 1, "unit": "л", "weight": 1.0, "weight_unit": "л",
                                "source_message_id": 1}]), "[]"])
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={"vkusvill": vv, "lenta": ln}, llm=llm)
    bot.state.save_message(1, 1, "u", "молоко 1 л")
    bot.cmd(1, {}, "/sobiray")
    assert api.sent


def test_bot_llm_check_cart_exception_sets_empty_warnings():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"хлеб": [_prod(1, 50)]})
    ln = SeqProvider("lenta", "Лента", {})
    class BoomLLM(FakeLLM):
        def check_cart(self, *a, **k): raise RuntimeError("boom")
    llm = BoomLLM([json.dumps([{"name": "хлеб", "qty": 1, "unit": "шт", "source_message_id": 1}])])
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={"vkusvill": vv, "lenta": ln}, llm=llm)
    bot.state.save_message(1, 1, "u", "хлеб")
    bot.cmd(1, {}, "/sobiray")
    assert api.sent


def test_balance_plans():
    # total enough for both minima
    costs = {"vkusvill": {"a": 1000, "b": 1000}, "lenta": {"a": 900, "b": 900}}
    plan, active, sums = find_plan(["vkusvill", "lenta"], costs, {"vkusvill": 1200, "lenta": 1200},
                                   ["vkusvill", "lenta"])
    # each store needs 1200 minimum: 2 items, can't do both -> one store excluded
    assert len(active) >= 1

    costs2 = {"vkusvill": {"a": 1500, "b": 100}, "lenta": {"a": 900, "b": 1500}}
    plan, active, sums = find_plan(["vkusvill", "lenta"], costs2, {"vkusvill": 1200, "lenta": 1200},
                                   ["vkusvill", "lenta"])
    assert plan is not None and len(active) == 2


def test_balance_none_positions():
    plan, active, sums = find_plan(["vkusvill"], {}, {"vkusvill": 1200}, ["vkusvill"])
    # empty positions -> product() yields one empty combo
    assert plan == {} or plan is None


def test_parsing_edge_cases():
    w = parse_wish("")
    assert w.unclear is True
    w2 = parse_wish("2 упаковки йогурта")
    assert w2.qty == 2
    w3 = parse_wish("сыр не дороже 500")
    assert w3.max_price == 500
    assert split_message_products("") == []
    ws = dedupe_wishes([parse_wish("говядина 2 кг"), parse_wish("говядина 500 г")])
    assert len(ws) == 2
    assert rating_score(None, 0) is None
    assert better_by_rating({"average": None}, {"average": None}) == 0
    assert better_by_rating({"average": 4.9}, {"average": None}) == 1


def test_llm_no_key_env(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    from grocery.bot import GroceryBot as GB
    api = FakeAPI()
    bot = GB(token="x", db_path=":memory:", api=api, providers={})
    assert bot.llm is None
