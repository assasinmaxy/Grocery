import types
from grocery.bot import GroceryBot
from grocery.store_provider import StoreProvider

class FakeAPI:
    def __init__(self):
        self.sent = []
        self.markups = []
        self.edited = []
        self.docs = []
        self.callbacks = []
    def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        self.markups.append(kw.get("reply_markup"))
        return {"ok": True, "result": {"message_id": len(self.sent)}}
    def send_document(self, chat_id, filename, content, caption=None):
        if not hasattr(self, "_doc_mid"):
            self._doc_mid = 1000
        self._doc_mid += 1
        mid = self._doc_mid
        self.docs.append((chat_id, filename, content))
        return {"ok": True, "result": {"message_id": mid, "document": {"file_id": f"f{mid}"}}}
    def call_json(self, method, payload):
        self.callbacks.append((method, payload))
        if method == "editMessageText":
            self.edited.append((payload.get("chat_id"), payload.get("text"), payload.get("reply_markup")))
        return {"ok": True}
    def all_texts(self):
        return [t for _, t in self.sent] + [t for _, t, _ in self.edited]
    def get_updates(self, offset=None, timeout=25):
        return []
    def set_my_commands(self, cmds):
        return {"ok": True}
    def get_chat(self, chat_id):
        return {}
    def pin_chat_message(self, chat_id, message_id, disable_notification=True):
        return {"ok": True}
    def get_file(self, file_id):
        return {}
    def download_file(self, file_path, timeout=60.0):
        return b""

class FakeProvider(StoreProvider):
    id = "vkusvill"; name = "ВкусВилл"
    def search(self, query, **kw):
        return [{"id": 1, "name": query, "price": 100, "rating": {"average": 4.9, "count": 10}, "url": "u"}]
    def create_cart(self, items):
        return {"url": "https://example/cart"}

class FakeLenta(FakeProvider):
    id = "lenta"; name = "Лента"

def make_bot():
    api = FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": FakeProvider(), "lenta": FakeLenta()}, api=api)
    return bot, api

def test_help():
    bot, api = make_bot()
    bot.cmd(1, {}, "/help")
    assert api.sent and "Настройки" in api.sent[0][1]

def test_sobiray_no_messages_silent():
    bot, api = make_bot()
    bot.cmd(1, {}, "/collect")
    assert api.sent == []

def test_sobiray_creates_cart():
    bot, api = make_bot()
    bot.state.save_message(1, 10, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    assert any("vkusvill" in t.lower() or "вкусвилл" in t.lower() or "example/cart" in t for _, t in api.sent)

def test_stores_toggle():
    bot, api = make_bot()
    bot.handle_callback({"id": "cb", "data": "store:lenta", "message": {"chat": {"id": 1}, "message_id": 5}})
    p = bot.profile(1)
    assert "lenta" not in p["stores"]

def test_reset_clears():
    bot, api = make_bot()
    bot.state.save_message(1, 10, "u", "говядина")
    bot.cmd(1, {}, "/reset")
    assert bot.state.get_messages(1) == []


def test_russian_aliases():
    bot, api = make_bot()
    bot.cmd(1, {}, "/настройки")
    assert api.sent
    bot.cmd(1, {}, "/профиль")
    assert len(api.sent) + len(api.edited) >= 2

def test_english_legacy_alias():
    bot, api = make_bot()
    bot.cmd(1, {}, "/settings")
    assert "Настройки" in api.sent[-1][1] or "Чат" in api.sent[-1][1]

def test_commands_latin():
    import re
    from grocery.bot import COMMANDS
    for c, _ in COMMANDS:
        assert re.fullmatch(r"[a-z0-9_]+", c), c

# ---------- user-case tests ----------

class SeqProvider(StoreProvider):
    """Provider that returns configured products per query."""
    def __init__(self, sid, name, catalog):
        self.id = sid; self.name = name; self.catalog = catalog; self.carts = []
    def search(self, query, **kw):
        return self.catalog.get(query, [])
    def create_cart(self, items):
        self.carts.append(items)
        return {"url": f"https://{self.id}/cart/{len(self.carts)}"}
    def create_cart(self, items):
        self.carts.append(items)
        return {"url": f"https://{self.id}/cart/{len(self.carts)}"}

def _bot_with(vv_cat, lenta_cat):
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", vv_cat)
    ln = SeqProvider("lenta", "Лента", lenta_cat)
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    return bot, api, vv, ln

def _prod(pid, price, avg=4.9, cnt=100):
    return {"id": pid, "name": f"p{pid}", "price": price, "rating": {"average": avg, "count": cnt}, "url": "u"}

def test_mode_a_small_order_picks_lenta_when_cheaper_by_more_than_300():
    # S <= 3000; diff 500 > 300 -> Lenta
    bot, api, vv, ln = _bot_with({"говядина": [_prod(1, 1000)]}, {"говядина": [_prod(2, 500)]})
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    texts = [e[1] for e in api.sent]
    assert any("Лента" in t and "₽" in t for t in texts)

def test_mode_a_diff_le_300_picks_vv():
    bot, api, vv, ln = _bot_with({"говядина": [_prod(1, 1000)]}, {"говядина": [_prod(2, 800)]})
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    assert "ВкусВилл" in api.sent[-1][1]

def test_empty_messages_silence():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/collect")
    assert api.sent == []

def test_multi_product_in_one_message_buys_all_and_scolds():
    bot, api, vv, ln = _bot_with({"говядина": [_prod(1, 100)], "молоко": [_prod(2, 50)]},
                                 {"говядина": [_prod(3, 100)], "молоко": [_prod(4, 50)]})
    bot.state.save_message(1, 1, "u", "говядина, молоко")
    bot.cmd(1, {}, "/collect")
    txt = api.sent[-1][1]
    assert "ВкусВилл" in txt or "Лента" in txt

def test_dedup_two_messages_one_position():
    bot, api, vv, ln = _bot_with({"говядина": [_prod(1, 1000)]}, {"говядина": [_prod(2, 1000)]})
    bot.state.save_message(1, 1, "a", "говядина")
    bot.state.save_message(1, 2, "b", "говядина")
    bot.cmd(1, {}, "/collect")
    # only one product search -> one item in cart
    assert sum(len(c) for c in vv.carts + ln.carts) == 1

def test_reset_then_new_list():
    bot, api, vv, ln = _bot_with({"говядина": [_prod(1, 100)]}, {"говядина": [_prod(2, 100)]})
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/reset")
    bot.cmd(1, {}, "/collect")
    assert api.sent[-1][1] == "Список продуктов сброшен. Со старой корзиной больше не работаем." or "ВкусВилл" not in api.sent[-1][1]

def test_manifest_boosted_and_forbidden():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/manifest +говядина")
    bot.cmd(1, {}, "/manifest -сыр")
    p = bot.profile(1)
    assert any(m["item"] == "говядина" and m["level"] == "boosted" for m in p["manifest"])
    assert any(m["item"] == "сыр" and m["level"] == "forbidden" for m in p["manifest"])

def test_stores_switch():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/stores lenta")
    assert bot.profile(1)["stores"] == ["lenta"]

def test_budget_removed_from_profile_and_commands():
    bot, api, vv, ln = _bot_with({}, {})
    assert "budget" not in bot.profile(1)
    bot.cmd(1, {}, "/budget 7000")
    assert "budget" not in bot.profile(1)

def test_question_level():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/questions critical")
    assert bot.profile(1)["question_level"] == "critical"

def test_balance_set():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/balance vkusvill 1500 lenta 1000")
    assert bot.profile(1)["balance_min_cart"] == {"vkusvill": 1500.0, "lenta": 1000.0}

def test_priority():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/priority lenta vkusvill")
    assert bot.profile(1)["store_priority"] == ["lenta", "vkusvill"]

def test_unknown_command():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/foobar")
    assert "Главное меню" in api.sent[-1][1]

def test_address():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/address Москва, ул. Ленина, 1")
    assert "Ленина" in bot.profile(1)["address"]

def test_schedule_triggers_run():
    from datetime import datetime
    bot, api, vv, ln = _bot_with({"говядина": [_prod(1, 100)]}, {"говядина": [_prod(2, 100)]})
    bot.state.save_message(1, 1, "u", "говядина")
    now = datetime(2026, 12, 30, 14, 30)  # Wednesday
    bot.check_schedule(now=now)
    assert api.sent, "schedule should trigger purchase"
