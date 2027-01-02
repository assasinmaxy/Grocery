import io
from tests.test_bot import FakeAPI, SeqProvider, GroceryBot, _bot_with, _prod, make_bot
from tests.test_bot import FakeAPI as _F


def _fresh():
    api = _F()
    vv = SeqProvider("vkusvill", "ВкусВилл", {})
    ln = SeqProvider("lenta", "Лента", {})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    return bot, api, vv, ln


def test_profile_restored_after_restart():
    """Profile is stored in chat (pinned profile.yaml); after restart it is read back."""
    api = _F()
    vv = SeqProvider("vkusvill", "ВкусВилл", {})
    ln = SeqProvider("lenta", "Лента", {})
    bot1 = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    stored = {}
    def fake_doc(chat_id, filename, content, caption=None):
        stored[chat_id] = content
        return {"ok": True, "result": {"message_id": 42, "document": {"file_id": "f42"}}}
    api.send_document = fake_doc
    bot1.cmd(1, {}, "/threshold 6500")
    bot1.cmd(1, {}, "/address Москва, Тверская 1")
    # fake getChat/getFile/download_file for the new bot instance
    api.get_chat = lambda chat_id: {"pinned_message": {"message_id": 42, "document": {"file_id": "f42"}}}
    api.get_file = lambda fid: {"file_path": "p/f"}
    api.download_file = lambda fp, timeout=60: stored[1]
    bot2 = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    p = bot2.profile(1)
    assert p["switch_threshold"] == 6500
    assert "Тверская" in p["address"]


def test_mode_b_balancing_two_carts():
    # S > 3000, diff > 300: 4 items, both stores can fill >= 1200
    vv_cat = {k: [_prod(i, 1000)] for i, k in enumerate(["a", "b", "c", "d"], start=1)}
    ln_cat = {k: [_prod(i, 800)] for i, k in enumerate(["a", "b", "c", "d"], start=11)}
    bot, api, vv, ln = _bot_with(vv_cat, ln_cat)
    bot.profile(1)["balance_min_cart"] = {"vkusvill": 1200, "lenta": 1200}
    bot._effective_min_cart = lambda bm: dict(bm)  # old 1200 floor in these fixtures
    for i, k in enumerate(["a", "b", "c", "d"], start=1):
        bot.state.save_message(1, i, "u", k)
    bot.cmd(1, {}, "/collect")
    # totals: vv=4000, lenta=3200 -> S=3200 > 3000, diff=800 > 300 -> balancing
    assert len(vv.carts) >= 1 and len(ln.carts) >= 1


def test_mode_b_small_diff_still_balances_two_carts():
    # S > 3000, total diff = 200 <= 300: still balances across both stores when each item picks cheapest!
    # a,b cheaper in VV (700 vs 900); c,d cheaper in Lenta (700 vs 1000) -> vv_total=3400, ln_total=3200 (diff 200)
    vv_cat = {"a": [_prod(1, 700)], "b": [_prod(2, 700)], "c": [_prod(3, 1000)], "d": [_prod(4, 1000)]}
    ln_cat = {"a": [_prod(11, 900)], "b": [_prod(12, 900)], "c": [_prod(13, 700)], "d": [_prod(14, 700)]}
    bot, api, vv, ln = _bot_with(vv_cat, ln_cat)
    bot.profile(1)["balance_min_cart"] = {"vkusvill": 1200, "lenta": 1200}
    bot._effective_min_cart = lambda bm: dict(bm)  # old 1200 floor in these fixtures
    for i, k in enumerate(["a", "b", "c", "d"], start=1):
        bot.state.save_message(1, i, "u", k)
    bot.cmd(1, {}, "/collect")
    assert len(vv.carts) == 1 and len(ln.carts) == 1
    assert any("ВкусВилл: 1400 ₽" in t and "Лента: 1400 ₽" in t for _, t in api.sent)


def test_mode_a_missing_cart_warns_and_offers_choice():
    # In one store a product is missing -> full cart only in one store
    bot, api, vv, ln = _bot_with({"говядина": [_prod(1, 1000)], "хлеб": [_prod(2, 50)]},
                                 {"говядина": [_prod(3, 1000)]})
    bot.state.save_message(1, 1, "u", "говядина")
    bot.state.save_message(1, 2, "u", "хлеб")
    bot.cmd(1, {}, "/collect")
    txt = api.sent[-1][1]
    assert "ВкусВилл" in txt or "Лента" in txt


def test_401_handling_message():
    # Simulate provider raising auth error
    class AuthFail(SeqProvider):
        def search(self, query, **kw):
            raise RuntimeError("401 unauthorized")
    api = _F()
    vv = AuthFail("vkusvill", "ВкусВилл", {})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(2, 100)]})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    assert api.sent


def test_unknown_store_ignored():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/stores unknown")
    assert bot.profile(1)["stores"] == ["vkusvill", "lenta"] or "Нет таких" in api.sent[-1][1]


def test_address_without_arg_prompt():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/address")
    assert "Адрес доставки" in api.sent[-1][1]


def test_budget_command_no_longer_supported():
    bot, api, vv, ln = _bot_with({}, {})
    assert "budget" not in bot.profile(1)
    bot.cmd(1, {}, "/budget abc")
    assert "budget" not in bot.profile(1)


def test_balance_no_args_shows():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/balance")
    assert "ВкусВилл" in api.sent[-1][1]


def test_questions_default_all():
    bot, api, vv, ln = _bot_with({}, {})
    assert bot.profile(1)["question_level"] == "all"
    bot.cmd(1, {}, "/questions")
    assert "all" in api.sent[-1][1]


def test_manifest_reset():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/manifest +a")
    bot.cmd(1, {}, "/manifest reset")
    assert bot.profile(1)["manifest"] == []


def test_triggers_info():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/triggers")
    assert "Расписание" in api.sent[-1][1]


def test_settings_info():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/settings")
    assert "Настройки чата" in api.sent[-1][1] or "Чат" in api.sent[-1][1]


def test_profile_cmd():
    bot, api, vv, ln = _bot_with({}, {})
    bot.cmd(1, {}, "/profile")
    assert "Настройки чата" in api.all_texts()[-1]


def test_handle_update_callback_store_toggle_off():
    bot, api, vv, ln = _bot_with({}, {})
    bot.handle_callback({"id": "cb", "data": "store:vkusvill", "message": {"chat": {"id": 1}, "message_id": 1}})
    assert bot.profile(1)["stores"] == ["lenta"]


def test_mode_a_no_full_cart_offers_choice():
    # VV misses хлеб, Lenta misses говядина -> no full cart in either store
    bot, api, vv, ln = _bot_with({"говядина": [_prod(1, 1000)]},
                                 {"хлеб": [_prod(2, 50)]})
    bot.state.save_message(1, 1, "u", "говядина")
    bot.state.save_message(1, 2, "u", "хлеб")
    bot.cmd(1, {}, "/collect")
    txt = api.sent[-1][1]
    assert "Полной корзины нет" in txt and "хлеб" in txt
    assert 1 in bot.pending

def test_choose_callback_creates_cart():
    bot, api, vv, ln = _bot_with({"говядина": [_prod(1, 1000)]},
                                 {"хлеб": [_prod(2, 50)]})
    bot.state.save_message(1, 1, "u", "говядина")
    bot.state.save_message(1, 2, "u", "хлеб")
    bot.cmd(1, {}, "/collect")
    bot.handle_callback({"id": "c", "data": "choose:vkusvill", "message": {"chat": {"id": 1}, "message_id": 5}})
    assert any("ВкусВилл" in t for _, t in api.sent)

def test_401_asks_and_wait():
    class AuthFail(SeqProvider):
        def search(self, query, **kw):
            raise RuntimeError("401 unauthorized")
    api = _F()
    vv = AuthFail("vkusvill", "ВкусВилл", {})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(2, 100)]})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    assert "401" in api.sent[-1][1]
    assert bot.pending.get(1, {}).get("kind") == "auth"
    bot.handle_callback({"id": "c2", "data": "auth:continue:vkusvill", "message": {"chat": {"id": 1}, "message_id": 6}})
    assert bot.profile(1)["stores"] == ["lenta"]

def test_401_wait_schedules_retry(monkeypatch):
    class AuthFail(SeqProvider):
        def search(self, query, **kw):
            raise RuntimeError("401 unauthorized")
    api = _F()
    vv = AuthFail("vkusvill", "ВкусВилл", {})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(2, 100)]})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    calls = {}
    def fake_retry(chat_id, delay):
        calls["chat"] = chat_id; calls["delay"] = delay
    monkeypatch.setattr(bot, "schedule_retry", fake_retry)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    bot.handle_callback({"id": "c3", "data": "auth:wait:vkusvill", "message": {"chat": {"id": 1}, "message_id": 7}})
    assert calls == {"chat": 1, "delay": 3600}


def test_schedule_check_no_double_run():
    from datetime import datetime
    bot, api, vv, ln = _bot_with({"говядина": [_prod(1, 100)]}, {"говядина": [_prod(2, 100)]})
    bot.state.save_message(1, 1, "u", "говядина")
    now = datetime(2026, 12, 30, 14, 30)
    bot.check_schedule(now=now)
    n = len(api.sent)
    bot.check_schedule(now=now)
    assert len(api.sent) == n

def test_poll_forever_smoke(monkeypatch):
    from grocery.bot import GroceryBot
    bot, api = make_bot()
    calls = {"n": 0}
    def fake_updates(offset=None, timeout=25):
        calls["n"] += 1
        if calls["n"] > 1:
            raise KeyboardInterrupt()
        return [{"update_id": 5, "message": {"message_id": 1, "chat": {"id": 2, "type": "group"},
                                             "from": {"id": 1, "username": "u"}, "text": "говядина"}}]
    api.get_updates = fake_updates
    try:
        bot.poll_forever()
    except KeyboardInterrupt:
        pass
    assert calls["n"] == 2 and bot.state.get_messages(2)

def test_schedule_retry_runs(monkeypatch):
    import threading
    bot, _api, _vv, _ln = _bot_with({"говядина": [_prod(1, 100)]}, {"говядина": [_prod(2, 100)]})
    bot.state.save_message(1, 1, "u", "говядина")
    events = []
    real_timer = threading.Timer
    class T:
        def __init__(self, interval, fn, args=()):
            self._t = real_timer(interval, fn, args); self.interval = interval; self.fn = fn; self.daemon = False
            events.append(("timer", interval))
        def start(self):
            events.append(("start", self.daemon))
    monkeypatch.setattr(threading, "Timer", T)
    bot.schedule_retry(1, 3600)
    assert ("timer", 3600) in events and ("start", True) in events

def test_load_profile_errors(monkeypatch):
    bot, api = make_bot()
    assert bot.load_profile(1) is None
    api.get_chat = lambda cid: {"pinned_message": {"document": {"file_id": "f"}}}
    api.get_file = lambda fid: {}
    assert bot.load_profile(1) is None
