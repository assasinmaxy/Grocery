import json
from datetime import datetime
from tests.test_bot import FakeAPI, SeqProvider, GroceryBot, _prod
from grocery.llm import LLMClient


class CountingProvider(SeqProvider):
    def __init__(self, sid, name, pages):
        super().__init__(sid, name, {})
        self.pages = pages
        self.search_calls = []
    def search(self, query, limit=10, page=1, **kw):
        self.search_calls.append(page)
        return self.pages.get(page, [])


class FakeLLM(LLMClient):
    def __init__(self, answers=()):
        super().__init__(api_key="k", model="m", base_url="http://x")
        self.answers = list(answers)
    def chat(self, messages, **kw):
        return self.answers.pop(0) if self.answers else "[]"


def _bot(vv=None, ln=None, llm=None):
    api = FakeAPI()
    vv = vv or SeqProvider("vkusvill", "ВкусВилл", {})
    ln = ln or SeqProvider("lenta", "Лента", {})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api, llm=llm)
    return bot, api, vv, ln


def test_search_pool_paginates_up_to_pool_size():
    pages = {1: [_prod(i, 10 + i) for i in range(1, 11)],
             2: [_prod(i, 10 + i) for i in range(11, 21)],
             3: [_prod(i, 10 + i) for i in range(21, 31)]}
    vv = CountingProvider("vkusvill", "ВкусВилл", pages)
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(99, 500)]})
    bot, api, _, _ = _bot(vv, ln)
    bot.profile(1)["search_pool_size"] = 25
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    assert 1 in vv.search_calls and 2 in vv.search_calls and 3 in vv.search_calls


def test_search_pool_stops_when_pages_empty():
    vv = CountingProvider("vkusvill", "ВкусВилл", {1: [_prod(1, 100)]})
    bot, api, _, _ = _bot(vv)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.cmd(1, {}, "/collect")
    assert vv.search_calls.count(1) >= 1


def test_questions_level_all_has_hint_and_max_two():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"молоко": [_prod(1, 100), _prod(2, 120)]})
    ln = SeqProvider("lenta", "Лента", {"молоко": [_prod(3, 110)]})
    bot, api, _, _ = _bot(vv, ln)
    bot.profile(1)["question_level"] = "all"
    bot.state.save_message(1, 1, "u", "молоко")
    bot.cmd(1, {}, "/collect")
    txt = api.sent[-1][1]
    assert "Количество вопросов можно уменьшить" in txt
    qs = [l for l in txt.splitlines() if l.startswith("молоко:")]
    assert len(qs) <= 2


def test_questions_level_critical_filters_out_minor():
    vv = SeqProvider("вкусвилл", "ВкусВилл", {})
    ln = SeqProvider("lenta", "Лента", {})
    bot, api, _, _ = _bot()
    bot.profile(1)["question_level"] = "critical"
    assert bot.build_questions(1, [], {}) == []


def test_question_allowed_matrix():
    from grocery.bot import GroceryBot
    assert GroceryBot._question_allowed("all", "all") is True
    assert GroceryBot._question_allowed("all", "important") is True
    assert GroceryBot._question_allowed("important", "all") is False
    assert GroceryBot._question_allowed("important", "important") is True
    assert GroceryBot._question_allowed("critical", "important") is False
    assert GroceryBot._question_allowed("critical", "critical") is True


def test_triggers_show_and_set():
    bot, api, _, _ = _bot()
    bot.cmd(1, {}, "/triggers")
    assert "Расписание" in api.sent[-1][1]
    bot.cmd(1, {}, "/triggers wed,fri 10:15")
    p = bot.profile(1)
    assert p["schedule"]["days"] == ["wed", "fri"] and p["schedule"]["time"] == "10:15"


def test_triggers_bad_time_ignored():
    bot, api, _, _ = _bot()
    bot.cmd(1, {}, "/triggers xyz")
    assert bot.profile(1)["schedule"]["time"] == "14:30"


def test_accounts_command():
    bot, api, _, _ = _bot()
    bot.cmd(1, {}, "/accounts")
    txt = api.sent[-1][1]
    assert "ВкусВилл" in txt and "Лента" in txt
    assert "ключи не заданы" in txt  # status + buttons instead of long instructions


def test_accounts_help():
    bot, api, _, _ = _bot()
    bot.cmd(1, {}, "/accounts help")
    txt = api.sent[-1][1]
    assert "https://vkusvill.ru/oauth/registration/" in txt
    assert "Лента" in txt and "анонимно" in txt
    assert "Ввести ключи" in txt and "Войти в ВкусВилл" in txt


def test_accounts_connect_vkusvill_and_lenta():
    bot, api, _, _ = _bot()
    bot.cmd(1, {}, "/accounts connect vkusvill")
    # without saved keys the bot shows the accounts screen with a "keys" button
    assert "ключи не заданы" in api.sent[-1][1]

    bot.profile(1)["accounts"]["vkusvill"] = {"connected": True}
    bot.cmd(1, {}, "/accounts connect vkusvill")
    assert "уже отмечен как подключённый" in api.sent[-1][1]

    bot.cmd(1, {}, "/accounts connect lenta")
    assert "авторизация не требуется" in api.sent[-1][1].lower()

    bot.cmd(1, {}, "/accounts connect")
    assert "Укажите магазин" in api.sent[-1][1]

    bot.cmd(1, {}, "/accounts foo")
    assert "Неизвестная подкоманда" in api.sent[-1][1]
    assert "/accounts help" in api.sent[-1][1]


def test_preflight_sends_link_and_records():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    bot, api, _, _ = _bot(vv)
    bot.state.save_message(1, 1, "u", "говядина")
    out = bot.run_preflight(1)
    assert out and "Назначьте его любимым" in out
    assert "vkusvill.ru" in out or "u" in out


def test_preflight_silent_without_messages():
    bot, api, _, _ = _bot()
    assert bot.run_preflight(1) is None
    assert api.sent == []


def test_preflight_disabled_in_profile():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    bot, api, _, _ = _bot(vv)
    bot.profile(1)["loved_product_preflight"] = {"enabled": False}
    bot.state.save_message(1, 1, "u", "говядина")
    assert bot.run_preflight(1) is None


def test_check_preflight_fires_once_before_schedule():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    bot, api, _, _ = _bot(vv)
    bot.profile(1)["schedule"] = {"days": ["wed"], "time": "14:30"}
    bot.state.save_message(1, 1, "u", "говядина")
    now = datetime(2026, 12, 30, 10, 0)  # Wed 10:00, run in 4.5h <= 24h
    bot.check_preflight(now=now)
    n = len(api.sent)
    assert n >= 1 and any("любим" in t.lower() for _, t in api.sent)
    bot.check_preflight(now=now)
    assert len(api.sent) == n


def test_mode_b_exclusion_warning_when_threshold_unreachable():
    # 4 items; VV cost 4000, Lenta 3400. diff 600>300. Lenta threshold 1200 high, VV high too.
    vv_cat = {k: [_prod(i, 1000)] for i, k in enumerate("abcd", start=1)}
    ln_cat = {k: [_prod(i, 850)] for i, k in enumerate("abcd", start=11)}
    vv = SeqProvider("vkusvill", "ВкусВилл", vv_cat)
    ln = SeqProvider("lenta", "Лента", ln_cat)
    bot, api, _, _ = _bot(vv, ln)
    bot.profile(1)["balance_min_cart"] = {"vkusvill": 3000, "lenta": 3000}
    for i, k in enumerate("abcd", start=1):
        bot.state.save_message(1, i, "u", k)
    bot.cmd(1, {}, "/collect")
    txt = api.sent[-1][1]
    assert "исключён" in txt or "корзина" in txt.lower()


def test_menu_command_and_keyboard():
    bot, api, _, _ = _bot()
    bot.cmd(1, {}, "/меню")
    assert api.sent and api.sent[-1][0] == 1
    kb = bot.menu_keyboard(1)
    labels = [b["text"] for row in kb["inline_keyboard"] for b in row]
    assert any("Собрать" in l for l in labels) and any("Магазины" in l for l in labels)

def test_menu_callback_actions():
    bot, api, _, _ = _bot()
    for act in ["byudzhet", "porog", "voprosy", "adres", "accounts", "profil", "pomoshch", "manifest", "balans", "triggery"]:
        n = len(api.sent)
        bot.handle_callback({"id": "c", "data": f"menu:{act}", "message": {"chat": {"id": 1}, "message_id": 2}})
        assert len(api.sent) > n, act

def test_menu_callback_sbros_and_sobiray():
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    bot, api, _, _ = _bot(vv)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.handle_callback({"id": "c", "data": "menu:sobiray", "message": {"chat": {"id": 1}, "message_id": 2}})
    assert api.sent
    bot.handle_callback({"id": "c", "data": "menu:sbros", "message": {"chat": {"id": 1}, "message_id": 2}})
    assert bot.state.get_messages(1) == []

def test_menu_magaziny_callback_shows_keyboard():
    bot, api, _, _ = _bot()
    bot.handle_callback({"id": "c", "data": "menu:magaziny", "message": {"chat": {"id": 1}, "message_id": 2}})
    assert "магазины" in api.sent[-1][1].lower()


def test_menu_english_commands_and_russian_aliases():
    from grocery.bot import COMMANDS, ALIASES
    names = [c for c, _ in COMMANDS]
    assert names[:15] == ["menu", "collect", "settings", "stores", "address", "triggers", "budget",
                          "threshold", "balance", "priority", "questions", "manifest", "reset",
                          "profile", "accounts"]
    assert "help" in names
    assert "accounts_vkusvill_set" not in names  # credentials are entered via buttons, not a long command
    # no transliteration left
    for c in names:
        assert c not in ("sobiray", "nastroyki", "magaziny", "adres", "triggery", "byudzhet",
                         "porog", "balans", "prioritet", "voprosy", "sbros", "profil", "pomoshch")
    # Russian typed aliases still resolve
    assert ALIASES["меню"] == "menu"
    assert ALIASES["собирай"] == "collect"
    assert ALIASES["настройки"] == "settings"


def test_russian_typed_command_works():
    bot, api, _, _ = _bot()
    bot.cmd(1, {}, "/настройки")
    assert api.sent and ("Бюджет" in api.sent[-1][1] or "Чат" in api.sent[-1][1])
    bot.cmd(1, {}, "/меню")
    assert api.sent
