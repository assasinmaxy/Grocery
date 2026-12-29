"""Tests for LLM query expansion, iterative cart review, progress edit fix, and 'Убрать' button."""
import json
from grocery.llm import LLMClient
from grocery.bot import GroceryBot


class FakeTelegramAPI:
    def __init__(self):
        self.sent = []
        self.edited = []
        self.deleted = []
        self._mid = 500

    def call_json(self, method, params=None):
        params = params or {}
        if method == "sendMessage":
            self._mid += 1
            self.sent.append((params.get("chat_id"), params.get("text", ""), params.get("reply_markup")))
            # Real Telegram Bot API wraps response inside {"ok": True, "result": {"message_id": ...}}
            return {"ok": True, "result": {"message_id": self._mid}}
        if method == "editMessageText":
            self.edited.append((params.get("chat_id"), params.get("message_id"), params.get("text", ""), params.get("reply_markup")))
            return {"ok": True, "result": {"message_id": params.get("message_id")}}
        if method == "deleteMessage":
            self.deleted.append((params.get("chat_id"), params.get("message_id")))
            return {"ok": True, "result": True}
        return {"ok": True}

    def send_message(self, chat_id, text, reply_markup=None):
        self._mid += 1
        self.sent.append((chat_id, text, reply_markup))
        return {"ok": True, "result": {"message_id": self._mid}}

    def send_document(self, *a, **k):
        return {"ok": True, "result": {"message_id": 1}}

    def pin_chat_message(self, *a, **k):
        return True

    def unpin_chat_message(self, *a, **k):
        return True


class FakeProv:
    def __init__(self, sid, name, db):
        self.id = sid
        self.name = name
        self.db = db
        self.queries = []

    def search(self, query, page=1, limit=10):
        self.queries.append(query)
        if page > 1:
            return []
        ql = query.lower()
        for k, v in self.db.items():
            if k in ql:
                return v
        return []

    def create_cart(self, items):
        return {"url": f"https://{self.id}.example/cart"}


class FakeLLM:
    def __init__(self, expanded=None, reviews=None):
        self.expanded = expanded
        self.reviews = list(reviews or [])
        self.expand_calls = 0
        self.review_calls = 0

    def expand_queries(self, wishes):
        self.expand_calls += 1
        return self.expanded if self.expanded is not None else wishes

    def review_cart(self, wishes, cart):
        self.review_calls += 1
        if self.reviews:
            return self.reviews.pop(0)
        return {"ok": True, "replacements": []}

    def check_cart(self, wishes, items):
        return []


def _c(cid, name, price):
    return {"id": cid, "name": name, "price": price, "rating": {"average": 4.8, "count": 200}}


def test_progress_message_uses_telegram_result_message_id_and_edits_in_place():
    api = FakeTelegramAPI()
    ln = FakeProv("lenta", "Лента", {"сыр": [_c("1", "Сыр Пармезан", 300)]})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": ln}, api=api)
    bot.profile(1)["stores"] = ["lenta"]
    bot.state.save_message(1, 1, "u", "Сыр пармезан")
    bot.run_purchase(1, trigger="command")

    # Only ONE progress message sent (not a new message per stage!)
    prog_sends = [t for _, t, _ in api.sent if t.startswith("Сборка корзины:")]
    assert len(prog_sends) == 1
    assert len(api.edited) >= 3
    assert len(api.deleted) == 1
    assert api.deleted[0] == (1, 501)


def test_llm_expand_and_iterative_review_replaces_bad_item():
    api = FakeTelegramAPI()
    ln = FakeProv("lenta", "Лента", {
        "сдобное": [_c("good1", "Печенье сдобное, 250г", 120)],
        "печенье": [_c("bad1", "Сок с печеньем, 200мл", 60)],
        "сливочное": [_c("good2", "Масло сливочное 82.5%, 180г", 180)],
        "масло": [_c("bad2", "Машинное масло 1л", 500)],
        "сыр": [_c("good3", "Сыр Российский, 200г", 160)],
    })
    llm = FakeLLM(
        expanded=["печенье", "масло", "сыр"],
        reviews=[
            {"ok": False, "replacements": [
                {"index": 1, "query": "печенье сдобное", "reason": "сок вместо печенья"},
                {"index": 2, "query": "масло сливочное 82.5", "reason": "машинное вместо сливочного"},
            ]},
            {"ok": True, "replacements": []},
        ],
    )
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": ln}, api=api, llm=llm)
    bot.profile(1)["stores"] = ["lenta"]
    bot.state.save_message(1, 1, "u", "печенье")
    bot.state.save_message(1, 2, "u", "масло")
    bot.state.save_message(1, 3, "u", "сыр")
    bot.run_purchase(1, trigger="command")

    assert llm.expand_calls == 1
    assert llm.review_calls == 2
    final_names = [it["name"] for it in bot.last_cart[1]["items"]]
    assert "Печенье сдобное, 250г" in final_names
    assert "Масло сливочное 82.5%, 180г" in final_names
    assert "Сыр Российский, 200г" in final_names


def test_llm_review_fails_after_5_iterations_triggers_remove_button_not_stoplist():
    api = FakeTelegramAPI()
    ln = FakeProv("lenta", "Лента", {
        "печенье": [_c("bad1", "Сок с печеньем, 200мл", 60)],
    })
    llm = FakeLLM(
        expanded=["печенье"],
        reviews=[{"ok": False, "replacements": [{"index": 1, "query": "печенье", "reason": "не то"}]}] * 6,
    )
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": ln}, api=api, llm=llm)
    bot.profile(1)["stores"] = ["lenta"]
    bot.state.save_message(1, 1, "u", "печенье")
    bot.run_purchase(1, trigger="command")

    q_cards = [(t, rm) for _, t, rm in api.sent if rm and "inline_keyboard" in rm]
    assert len(q_cards) == 1
    btns = q_cards[0][1]["inline_keyboard"][0]
    assert [b["text"] for b in btns] == ["Да", "Убрать", "Замена"]

    # Press "Убрать" -> removes item from last_cart, does NOT add to manifest forbidden list
    rm_cb = btns[1]["callback_data"]
    bot.handle_callback({"id": "c1", "data": rm_cb, "message": {"chat": {"id": 1}, "message_id": 60}})
    assert "Убрано из корзины" in api.edited[-1][2]
    assert bot.last_cart[1]["items"] == []
    assert not any(m.get("level") == "forbidden" for m in bot.profile(1)["manifest"])


def test_llm_client_expand_and_review_json_parsing(monkeypatch):
    client = LLMClient(api_key="test-key")
    monkeypatch.setattr(client, "chat", lambda *a, **k: json.dumps(["яблоки свежие", "молоко северная долина"]))
    assert client.expand_queries(["яблоки", "молоко 10 пачек северная долина"]) == ["яблоки свежие", "молоко северная долина"]

    monkeypatch.setattr(client, "chat", lambda *a, **k: json.dumps({"ok": False, "replacements": [{"index": 1, "query": "масло сливочное", "reason": "не то"}]}))
    rev = client.review_cart(["масло"], [{"index": 1, "wish": "масло", "name": "Машинное масло"}])
    assert rev["ok"] is False and rev["replacements"][0]["index"] == 1
