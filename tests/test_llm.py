import json
import pytest
from grocery.llm import LLMClient, LLMError
from tests.test_bot import FakeAPI, SeqProvider, GroceryBot, _prod


class FakeLLM(LLMClient):
    def __init__(self, answers):
        super().__init__(api_key="k", model="m", base_url="http://x")
        self.answers = list(answers)
        self.calls = []
    def chat(self, messages, **kw):
        self.calls.append(messages)
        return self.answers.pop(0)


def test_json_extraction_with_fences():
    assert LLMClient._json("```json\n[1,2]\n```") == [1, 2]
    assert LLMClient._json("prefix {\"a\": 1} suffix") == {"a": 1}
    with pytest.raises(LLMError):
        LLMClient._json("no json here at all")


def test_parse_wishes():
    llm = FakeLLM([json.dumps([{"name": "говядина", "qty": 2, "unit": "кг", "weight": 2.0,
                                "weight_unit": "кг", "source_message_id": 1}])])
    rows = llm.parse_wishes([{"message_id": 1, "text": "говядина 2 кг"}])
    assert rows[0]["name"] == "говядина" and rows[0]["qty"] == 2


def test_choose_candidate_and_cart_check_and_followup_and_question():
    llm = FakeLLM([json.dumps({"index": 1}), json.dumps(["Не тот бренд"]),
                   json.dumps({"intent": "add", "products": ["хлеб"], "note": ""}),
                   json.dumps({"level": "critical"})])
    assert llm.choose_candidate("говядина", [{"name": "a"}, {"name": "b"}]) == 1
    assert llm.check_cart(["a"], [{"name": "b"}]) == ["Не тот бренд"]
    assert llm.classify_followup("добавь хлеб", True, ["говядина"])["intent"] == "add"
    assert llm.classify_question("сервис не отвечает") == "critical"


def test_choose_candidate_bad_index():
    llm = FakeLLM([json.dumps({"index": 99})])
    assert llm.choose_candidate("x", [{"name": "a"}]) is None


def test_llm_parse_in_bot_and_warnings():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)], "хлеб": [_prod(2, 50)]})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(3, 1000)], "хлеб": [_prod(4, 50)]})
    llm = FakeLLM([
        json.dumps([{"name": "говядина", "qty": 1, "unit": "шт", "source_message_id": 1}]),
        json.dumps(["говядина"]),
        json.dumps({}),
        json.dumps({}),
        json.dumps({"ok": True, "replacements": []}),
        json.dumps({"ok": True, "replacements": []}),
        json.dumps(["ВкусВилл: использован аналог"]),
    ])
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api, llm=llm)
    # complex message (>5 words) triggers LLM parse and cart check
    bot.state.save_message(1, 1, "u", "возьми пожалуйста свежую фермерскую говядину для супа")
    bot.cmd(1, {}, "/collect")
    txt = api.sent[-1][1]
    assert "использован аналог" in txt
    assert bot.llm_calls >= 2


def test_simple_wish_uses_batch_expand_choose_review():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(3, 1000)]})
    llm = FakeLLM([
        json.dumps(["говядина"]),
        json.dumps({}),
        json.dumps({}),
        json.dumps({"ok": True, "replacements": []}),
        json.dumps({"ok": True, "replacements": []}),
    ])
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api, llm=llm)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    # 1 batch expand + 1 batch choose per store (2) + 1 review per store (2)
    assert bot.llm_calls == 5


def test_preflight_two_chats_no_repeat_and_uses_llm_pipeline():
    from datetime import datetime
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    ln = SeqProvider("lenta", "Лента", {})
    llm = FakeLLM([
        json.dumps(["говядина"]),
        json.dumps({"ok": True, "replacements": []}),
        json.dumps(["говядина"]),
        json.dumps({"ok": True, "replacements": []}),
    ])
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api, llm=llm)
    for cid in (-1001, -1002):
        bot.profile(cid)["schedule"] = {"days": ["wed"], "time": "14:30"}
        bot.state.save_message(cid, 1, "u", "говядина")
    now = datetime(2026, 12, 30, 10, 0)  # Wed 10:00, within 24h window
    bot.check_preflight(now=now)
    first_count = len(api.sent)
    assert first_count == 2
    assert len(llm.calls) == 4  # 1 expand + 1 review per chat
    # subsequent 30s ticks must NOT repeat for either chat
    bot.check_preflight(now=now)
    bot.check_preflight(now=now)
    assert len(api.sent) == first_count
    # even with a fresh in-memory cache (simulating restart), DB prevents repeat
    bot._last_preflight.clear()
    bot.check_preflight(now=now)
    assert len(api.sent) == first_count


def test_preflight_records_not_found_and_empty_msgs_ignored():
    from datetime import datetime
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {})
    ln = SeqProvider("lenta", "Лента", {})
    llm = FakeLLM([json.dumps(["несуществующийтовар"])])
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api, llm=llm)
    bot.profile(1)["schedule"] = {"days": ["wed"], "time": "14:30"}
    bot.state.save_message(1, 1, "u", "")
    bot.state.save_message(1, 2, "u", "   ")
    assert bot.state.get_messages(1) == []
    bot.state.save_message(1, 3, "u", "несуществующийтовар")
    now = datetime(2026, 12, 30, 10, 0)
    bot.check_preflight(now=now)
    assert bot.state.has_preflight(1, "2026-12-30")
    assert len(llm.calls) == 1
    # calling again does not re-run
    bot._last_preflight.clear()
    bot.check_preflight(now=now)
    assert len(llm.calls) == 1


def test_schedule_two_chats_independent_dedup():
    from datetime import datetime
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    ln = SeqProvider("lenta", "Лента", {})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    for cid in (10, 20):
        bot.profile(cid)["schedule"] = {"days": ["wed"], "time": "14:30"}
        bot.state.save_message(cid, 1, "u", "говядина")
    now = datetime(2026, 12, 30, 14, 30)
    bot.check_schedule(now=now)
    # 1 run message per chat (fake _prod 'p1' is a low-relevance stub so it also sends 1 question card per chat)
    run_msgs = [item[1] for item in api.sent if "₽ —" in item[1]]
    assert len(run_msgs) == 2
    n = len(api.sent)
    bot.check_schedule(now=now)
    assert len(api.sent) == n


def test_followup_new_list_after_cart():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)], "хлеб": [_prod(2, 50)]})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(3, 1000)], "хлеб": [_prod(4, 50)]})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    bot.handle_update({"update_id": 2, "message": {"message_id": 2, "chat": {"id": 1, "type": "group"},
                                                   "from": {"id": 1, "username": "u"}, "text": "молоко"}})
    msgs = bot.state.get_messages(1)
    assert len(msgs) == 1 and msgs[0]["text"] == "молоко"


def test_followup_add_extends_cart():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)], "хлеб": [_prod(2, 50)]})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(3, 1000)], "хлеб": [_prod(4, 50)]})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    before = len(api.sent)
    bot.handle_update({"update_id": 2, "message": {"message_id": 2, "chat": {"id": 1, "type": "group"},
                                                   "from": {"id": 1, "username": "u"}, "text": "добавь в заказ хлеб"}})
    assert len(api.sent) > before
    assert any("Добавляю" in t for _, t in api.sent)


def test_followup_refine_triggers_rebuild():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(3, 1000)]})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    n = len(api.sent)
    bot.handle_update({"update_id": 2, "message": {"message_id": 2, "chat": {"id": 1, "type": "group"},
                                                   "from": {"id": 1, "username": "u"}, "text": "убери говядину"}})
    assert len(api.sent) > n
