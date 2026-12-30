import re
from tests.test_bot import FakeAPI, SeqProvider, GroceryBot, _prod


def _bot():
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {"говядина": [_prod(1, 1000)]})
    ln = SeqProvider("lenta", "Лента", {"говядина": [_prod(2, 900)]})
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={"vkusvill": vv, "lenta": ln})
    return bot, api, vv, ln


def _deleted_ids(api):
    return [p.get("message_id") for m, p in api.callbacks if m == "deleteMessage"]


def test_menu_no_emojis_and_no_slash_prompts_anywhere():
    bot, api, _, _ = _bot()
    # open every submenu
    for action in ("main", "stores", "priority", "budget", "threshold", "balance",
                   "triggers", "questions", "manifest", "address", "accounts", "settings", "profile", "help"):
        bot.handle_callback({"id": "c", "data": f"menu:{action}", "message": {"chat": {"id": 1}, "message_id": 10}})
    texts = [t for _, t, _ in api.edited] + [t for _, t in api.sent]
    for txt in texts:
        assert not re.search(r'[\U0001F300-\U0001FAFF\u2600-\u27BF]', txt), txt
        # no "/" commands instructed to user (allow URLs http:// / https:// and A/B)
        cleaned = re.sub(r'https?://\S+|A/B', '', txt)
        assert not re.search(r'(?:^|\s)/[a-zA-Zа-яА-ЯёЁ_]+', cleaned), f"Slash command found in UI text: {txt}"
    # check all button labels
    for _, _, kb in api.edited:
        if not kb:
            continue
        for row in kb.get("inline_keyboard", []):
            for btn in row:
                assert not re.search(r'[\U0001F300-\U0001FAFF\u2600-\u27BF]', btn["text"]), btn["text"]


def test_every_submenu_has_back_button():
    bot, api, _, _ = _bot()
    settings_submenus = ("shops", "priority", "budget", "threshold", "diff", "balance",
                         "triggers", "questions", "stores")
    for action in settings_submenus:
        bot.handle_callback({"id": "c", "data": f"menu:{action}", "message": {"chat": {"id": 1}, "message_id": 10}})
        kb = api.edited[-1][2]
        backs = [b for row in kb["inline_keyboard"] for b in row if b["text"] == "Назад"]
        assert backs, f"{action} submenu has no Back button"
        bot.handle_callback({"id": "c2", "data": backs[0]["callback_data"], "message": {"chat": {"id": 1}, "message_id": 10}})
        assert "Настройки чата" in api.edited[-1][1]
    # Store settings submenus return to the unified store settings section
    bot.handle_callback({"id": "c3", "data": "menu:shop_vv", "message": {"chat": {"id": 1}, "message_id": 10}})
    kb = api.edited[-1][2]
    backs = [b for row in kb["inline_keyboard"] for b in row if b["text"] == "Назад"]
    assert backs and backs[0]["callback_data"] == "menu:shops"
    bot.handle_callback({"id": "c4", "data": "menu:shop_lenta", "message": {"chat": {"id": 1}, "message_id": 10}})
    kb = api.edited[-1][2]
    backs = [b for row in kb["inline_keyboard"] for b in row if b["text"] == "Назад"]
    assert backs and backs[0]["callback_data"] == "menu:shops"
    for action in ("manifest", "settings", "help"):
        bot.handle_callback({"id": "c", "data": f"menu:{action}", "message": {"chat": {"id": 1}, "message_id": 10}})
        kb = api.edited[-1][2]
        backs = [b for row in kb["inline_keyboard"] for b in row if b["text"] == "Назад"]
        assert backs, f"{action} submenu has no Back button"
        bot.handle_callback({"id": "c2", "data": backs[0]["callback_data"], "message": {"chat": {"id": 1}, "message_id": 10}})
        assert "Главное меню" in api.edited[-1][1]


def test_button_settings_and_presets():
    bot, api, _, _ = _bot()
    bot.handle_callback({"id": "c", "data": "prio:lenta", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["store_priority"][0] == "lenta"

    bot.handle_callback({"id": "c", "data": "num:budget:10000", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["budget"] == 10000.0

    bot.handle_callback({"id": "c", "data": "num:switch_threshold:5000", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["switch_threshold"] == 5000.0

    bot.handle_callback({"id": "c", "data": "sched:mon,thu:18:00", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["schedule"] == {"days": ["mon", "thu"], "time": "18:00"}

    bot.handle_callback({"id": "c", "data": "qlevel:important", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["question_level"] == "important"

    bot.profile(1)["manifest"] = [{"item": "сыр", "level": "forbidden"}]
    bot.handle_callback({"id": "c", "data": "man:reset", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["manifest"] == []


def test_text_prompts_for_all_inputs_and_cleanup():
    bot, api, _, _ = _bot()

    def send_text(kind, text, mid_user=100):
        bot.handle_callback({"id": "c", "data": f"ask:{kind}", "message": {"chat": {"id": 1}, "message_id": 10}})
        prompt_mid = bot.setup_state[1]["prompt_msg"]
        bot.handle_update({"update_id": mid_user, "message": {
            "message_id": mid_user, "chat": {"id": 1, "type": "group"},
            "from": {"id": 5, "username": "u"}, "text": text}})
        deleted = _deleted_ids(api)
        assert mid_user in deleted, f"user input msg for {kind} should be deleted"
        assert prompt_mid in deleted, f"bot prompt msg for {kind} should be deleted"
        assert not bot.setup_state.get(1)
        assert bot.state.get_messages(1) == [], "input text must not be saved as grocery wish"

    send_text("address", "Москва, Тверская 10", 101)
    assert bot.profile(1)["address"] == "Москва, Тверская 10"

    send_text("budget", "7500", 102)
    assert bot.profile(1)["budget"] == 7500.0

    send_text("threshold", "4200", 103)
    assert bot.profile(1)["switch_threshold"] == 4200.0

    send_text("balance:lenta", "1500", 104)
    assert bot.profile(1)["balance_min_cart"]["lenta"] == 1500.0

    send_text("schedule", "wed,fri 19:00", 105)
    assert bot.profile(1)["schedule"] == {"days": ["wed", "fri"], "time": "19:00"}

    send_text("manifest_boost", "говядина", 106)
    assert {"item": "говядина", "level": "boosted"} in bot.profile(1)["manifest"]

    send_text("manifest_forbid", "лук", 107)
    assert {"item": "лук", "level": "forbidden"} in bot.profile(1)["manifest"]


def test_menu_command_deletes_user_slash_message_and_old_profile_doc():
    bot, api, _, _ = _bot()
    bot.handle_update({"update_id": 1, "message": {
        "message_id": 55, "chat": {"id": 1, "type": "group"},
        "from": {"id": 5, "username": "u"}, "text": "/menu"}})
    assert 55 in _deleted_ids(api)
    # saving profile a second time deletes the previously sent profile.yaml document
    bot.save_profile(1, bot.profile(1))
    first_profile_mid = bot.profile(1)["profile_message_id"]
    bot.save_profile(1, bot.profile(1))
    second_profile_mid = bot.profile(1)["profile_message_id"]
    assert first_profile_mid != second_profile_mid
    assert first_profile_mid in _deleted_ids(api)


def test_cancel_prompt_cleans_up_bot_prompt():
    bot, api, _, _ = _bot()
    bot.handle_callback({"id": "c", "data": "ask:address", "message": {"chat": {"id": 1}, "message_id": 10}})
    pmid = bot.setup_state[1]["prompt_msg"]
    bot.handle_callback({"id": "c2", "data": "menu:main", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert pmid in _deleted_ids(api)
    assert not bot.setup_state.get(1)


def test_show_profile_redirects_to_settings_without_secrets():
    bot, api, _, _ = _bot()
    bot.profile(1)["oauth"] = {"client_id": "CID", "client_secret": "SUPERSECRET", "tokens": {"access_token": "AT"}}
    bot.show_profile(1, edit_message_id=10)
    txt = api.edited[-1][1]
    assert "SUPERSECRET" not in txt and "AT" not in txt and "Настройки чата" in txt


def test_no_ab_abbreviation_and_no_commands_phrase():
    bot, api, _, _ = _bot()
    for action in ("main", "stores", "priority", "budget", "threshold", "diff", "balance",
                   "triggers", "questions", "manifest", "address", "accounts", "settings", "help"):
        bot.handle_callback({"id": "c", "data": f"menu:{action}", "message": {"chat": {"id": 1}, "message_id": 10}})
    for txt in api.all_texts():
        assert "A/B" not in txt and "a/b" not in txt.lower() and "а/б" not in txt.lower(), txt
        assert "команды вводить не нужно" not in txt.lower(), txt


def test_single_menu_message_on_refresh_and_not_modified():
    bot, api, _, _ = _bot()
    bot.show_menu(1)
    assert len(api.sent) == 1
    first_mid = bot._last_menu_msg[1]

    # simulate Telegram returning "message is not modified" on refresh
    def fake_call_json(method, payload):
        api.callbacks.append((method, payload))
        if method == "editMessageText":
            return {"ok": False, "description": "Bad Request: message is not modified"}
        return {"ok": True}
    api.call_json = fake_call_json

    bot.handle_callback({"id": "r", "data": "acc:refresh", "message": {"chat": {"id": 1}, "message_id": first_mid}})
    # must NOT send a duplicate menu message
    assert len(api.sent) == 1

    # opening /menu again edits in place (still only 1 menu message)
    bot.show_menu(1)
    assert len(api.sent) == 1
    assert bot._last_menu_msg[1] == first_mid


def test_diff_setting_and_all_buttons_present():
    bot, api, _, _ = _bot()
    kb = bot.settings_keyboard(1)
    labels = [b["text"] for row in kb["inline_keyboard"] for b in row]
    for expected in ("Настройки магазинов", "Приоритет магазинов", "Бюджет", "Порог разделения корзин",
                     "Разница для разделения", "Минимум корзины при разделении",
                     "Расписание", "Уровень вопросов", "Назад"):
        assert expected in labels, expected
    # Unified store settings holds both stores: account and Lenta hub picker
    bot.handle_callback({"id": "s", "data": "menu:shops", "message": {"chat": {"id": 1}, "message_id": 10}})
    shops_kb = api.edited[-1][2]
    shop_cbs = [b["callback_data"] for row in shops_kb["inline_keyboard"] for b in row]
    assert "menu:shop_vv" in shop_cbs and "menu:shop_lenta" in shop_cbs
    assert all(cb.startswith("store:") or cb in ("menu:shop_vv", "menu:shop_lenta", "menu:settings") for cb in shop_cbs)
    shops_text = api.edited[-1][1]
    assert "Настройки магазинов" in shops_text and "ВкусВилл:" in shops_text and "Лента:" in shops_text
    main_labels = [b["text"] for row in bot.menu_keyboard(1)["inline_keyboard"] for b in row]
    assert "Манифест предпочтений" in main_labels
    assert "Аккаунты магазинов" not in main_labels
    # one button per row so text is never truncated on mobile
    for row in kb["inline_keyboard"]:
        assert len(row) == 1, row

    bot.handle_callback({"id": "d", "data": "num:balance_diff_threshold:500", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["balance_diff_threshold"] == 500.0


def test_manifest_view_update_and_delete_item():
    bot, api, _, _ = _bot()
    bot.profile(1)["manifest"] = [
        {"item": "молоко", "level": "normal"},
        {"item": "сыр", "level": "boosted"},
    ]
    # view format: Можно / Нельзя / Подходит
    bot.handle_callback({"id": "v", "data": "man:view", "message": {"chat": {"id": 1}, "message_id": 10}})
    txt = api.edited[-1][1]
    assert "Можно: сыр" in txt
    assert "Нельзя: —" in txt
    assert "Подходит: молоко" in txt

    # moving existing item "молоко" from normal -> forbidden removes it from normal
    bot.set_manifest_item(1, "Молоко", "forbidden")
    txt2 = bot.manifest_text(1)
    assert "Нельзя: Молоко" in txt2
    assert "Подходит: —" in txt2
    assert len([m for m in bot.profile(1)["manifest"] if m["item"].lower() == "молоко"]) == 1

    # per-item delete UI
    bot.handle_callback({"id": "e", "data": "man:edit", "message": {"chat": {"id": 1}, "message_id": 10}})
    kb = api.edited[-1][2]
    del_btns = [b for row in kb["inline_keyboard"] for b in row if b["callback_data"].startswith("man:del:")]
    assert len(del_btns) == 2
    assert any("Удалить: сыр (можно)" in b["text"] for b in del_btns)
    assert any("Удалить: Молоко (нельзя)" in b["text"] for b in del_btns)

    # delete first item (сыр)
    bot.handle_callback({"id": "d1", "data": "man:del:0", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert len(bot.profile(1)["manifest"]) == 1
    assert bot.profile(1)["manifest"][0]["item"] == "Молоко"


def test_lenta_hub_selection_from_address(monkeypatch):
    from grocery.stores.lenta import LentaProvider, format_hub_label, geocode_address
    import json

    # format helper
    assert format_hub_label({"format": "hyper", "address": "Москва, 7-я Кожуховская 9"}) == "Гипер Лента 7-я Кожуховская 9"
    assert format_hub_label({"format": "super", "address": "Москва, Овчинниковская наб., 22"}) == "Супер Лента Овчинниковская наб., 22"

    # geocode helper with fake response
    class R:
        def read(self): return json.dumps([{"lat": "55.75", "lon": "37.61"}]).encode()
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr("grocery.stores.lenta.urllib.request.urlopen", lambda req, timeout=15: R())
    assert geocode_address("Москва, Тверская 1") == (55.75, 37.61)

    # resolve_hubs sorts food hubs before alco/zoo and caps to 5
    class FakeClient:
        def call_tool(self, name, args):
            return {"data": {"hubs": [
                {"storeId": 1, "format": "alco", "address": "Москва, ул. 1", "distance": 100},
                {"storeId": 2, "format": "super", "address": "Москва, ул. 2", "distance": 500},
                {"storeId": 3, "format": "hyper", "address": "Москва, ул. 3", "distance": 1200},
                {"storeId": 4, "format": "econom", "address": "Москва, ул. 4", "distance": 1500},
                {"storeId": 5, "format": "mm", "address": "Москва, ул. 5", "distance": 1800},
                {"storeId": 6, "format": "dy", "address": "Москва, ул. 6", "distance": 2000},
            ]}}
    ln = LentaProvider(client=FakeClient())
    hubs = ln.resolve_hubs(55.75, 37.61, limit=5)
    assert len(hubs) == 5
    assert hubs[0]["store_id"] == 2 and hubs[0]["label"].startswith("Супер Лента")
    assert all(h["format"] != "alco" for h in hubs)

    # bot flow: enter address -> shows 5 hub buttons -> click hub -> saved & applied
    api = FakeAPI()
    vv = SeqProvider("vkusvill", "ВкусВилл", {})
    bot = GroceryBot(token="x", db_path=":memory:", api=api, providers={"vkusvill": vv, "lenta": ln})
    monkeypatch.setattr("grocery.bot.geocode_address", lambda addr: (55.75, 37.61))
    bot.cmd_address(1, "Москва, Тверская 1")
    kb = api.markups[-1]
    hub_btns = [b for row in kb["inline_keyboard"] for b in row if b["callback_data"].startswith("lenta_hub:")]
    assert len(hub_btns) == 6
    bot.handle_callback({"id": "h", "data": "lenta_hub:3", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["lenta_store_id"] == 3
    assert "Гипер Лента" in bot.profile(1)["lenta_hub_name"]
    bot._apply_chat_token(1)
    assert ln.store_id == 3


def test_help_is_menu_manual():
    bot, api, _, _ = _bot()
    txt = bot.help_text()
    for section in ("Инструкция по меню бота", "Собрать сейчас", "Настройки", "Настройки магазинов",
                    "Очистить список продуктов", "Манифест предпочтений", "аккаунт ВкусВилла"):
        assert section in txt, section
