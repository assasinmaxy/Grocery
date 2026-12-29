import types
from grocery.bot import GroceryBot
from grocery.store_provider import StoreProvider

class FakeAPI:
    def __init__(self):
        self.sent = []
        self.docs = []
        self.callbacks = []
    def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text)); return {"ok": True, "result": {"message_id": len(self.sent)}}
    def send_document(self, chat_id, filename, content, caption=None):
        self.docs.append((chat_id, filename, content)); return {"ok": True, "result": {"message_id": 1, "document": {"file_id": "f"}}}
    def call_json(self, method, payload):
        self.callbacks.append((method, payload)); return {"ok": True}
    def get_updates(self, offset=None, timeout=25):
        return []
    def set_my_commands(self, cmds):
        return {"ok": True}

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
    bot.cmd(1, {}, "/pomoshch")
    assert api.sent and "Команды" in api.sent[0][1]

def test_sobiray_no_messages_silent():
    bot, api = make_bot()
    bot.cmd(1, {}, "/sobiray")
    assert api.sent == []

def test_sobiray_creates_cart():
    bot, api = make_bot()
    bot.state.save_message(1, 10, "u", "говядина")
    bot.cmd(1, {}, "/sobiray")
    assert any("vkusvill" in t.lower() or "вкусвилл" in t.lower() or "example/cart" in t for _, t in api.sent)

def test_stores_toggle():
    bot, api = make_bot()
    bot.handle_callback({"id": "cb", "data": "store:lenta", "message": {"chat": {"id": 1}, "message_id": 5}})
    p = bot.profile(1)
    assert "lenta" not in p["stores"]

def test_reset_clears():
    bot, api = make_bot()
    bot.state.save_message(1, 10, "u", "говядина")
    bot.cmd(1, {}, "/sbros")
    assert bot.state.get_messages(1) == []


def test_russian_aliases():
    bot, api = make_bot()
    bot.cmd(1, {}, "/настройки")
    assert api.sent
    bot.cmd(1, {}, "/профиль")
    assert len(api.sent) >= 2

def test_english_legacy_alias():
    bot, api = make_bot()
    bot.cmd(1, {}, "/settings")
    assert "Настройки" in api.sent[-1][1] or "Чат" in api.sent[-1][1]

def test_commands_latin():
    import re
    from grocery.bot import COMMANDS
    for c, _ in COMMANDS:
        assert re.fullmatch(r"[a-z0-9_]+", c), c
