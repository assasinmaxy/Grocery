"""Tests for relevance ranking, parsing word boundaries, progress updates, and Да/Нет/Замена buttons."""
from grocery.parsing import parse_wish, parse_messages
from grocery.ranking import rank_candidates, compute_order_qty
from grocery.bot import GroceryBot


class FakeAPI:
    def __init__(self):
        self.sent = []
        self.edited = []
        self.deleted = []
        self._mid = 100

    def call_json(self, method, params=None):
        params = params or {}
        if method == "sendMessage":
            self._mid += 1
            self.sent.append((params.get("chat_id"), params.get("text", ""), params.get("reply_markup")))
            return {"message_id": self._mid}
        if method == "editMessageText":
            self.edited.append((params.get("chat_id"), params.get("message_id"), params.get("text", ""), params.get("reply_markup")))
            return {"ok": True}
        if method == "deleteMessage":
            self.deleted.append((params.get("chat_id"), params.get("message_id")))
            return {"ok": True}
        return {"ok": True}

    def send_message(self, chat_id, text, reply_markup=None):
        self._mid += 1
        self.sent.append((chat_id, text, reply_markup))
        return {"message_id": self._mid}

    def send_document(self, *a, **k):
        return {"message_id": 1}

    def pin_chat_message(self, *a, **k):
        return True

    def unpin_chat_message(self, *a, **k):
        return True


class FakeProvider:
    def __init__(self, sid, name, catalog):
        self.id = sid
        self.name = name
        self.catalog = catalog

    def search(self, query, page=1, limit=10):
        if page > 1:
            return []
        for k, v in self.catalog.items():
            if k in query.lower():
                return v
        return []

    def create_cart(self, items):
        return {"url": f"https://{self.id}.example/cart"}


def _cand(cid, name, price, avg=4.8, cnt=500, pkg=""):
    return {"id": cid, "name": name, "price": price, "rating": {"average": avg, "count": cnt}, "package": pkg}


def test_parsing_word_boundaries_and_prefer_cheap():
    w1 = parse_wish("Очень острый соус недорогой")
    assert w1.name == "Очень острый соус"
    assert w1.prefer_cheap is True
    assert "нерогой" not in w1.name

    w2 = parse_wish("Молоко 10 пачек северная долина")
    assert w2.name == "Молоко северная долина"
    assert w2.qty == 10.0
    assert " лина" not in w2.name


def test_ranking_real_world_lenta_cases():
    # Мандарины vs лимонад с мандарином vs мандарины в сиропе
    w = parse_wish("Мандарины")
    cands = [
        _cand("1", "Лимонад BORJOMI Аджарский мандарин, 0.33л", 149.99, 5.0, 107),
        _cand("2", "Мандарины ЛЕНТА кусочки в сиропе, 314мл", 99.99, 4.9, 500),
        _cand("3", "Мандарины свежие, весовые", 189.99, 4.8, 300),
    ]
    ordered, tier = rank_candidates(w, cands)
    assert ordered[0]["id"] == "3" and tier == 0

    # Картофель vs приправа для картофеля
    w = parse_wish("Картофель 3 кг")
    cands = [
        _cand("1", "Приправа для картофеля ИНДАНА, 15г", 44.99, 5.0, 569),
        _cand("2", "Картофель для варки фасованный ЛЕНТА FRESH, весовой", 89.99, 4.6, 200),
    ]
    ordered, tier = rank_candidates(w, cands)
    assert ordered[0]["id"] == "2" and tier == 0
    assert compute_order_qty(w, ordered[0]) == 3

    # Соус терияки vs корм для кошек
    w = parse_wish("Соус терияки для жарки")
    cands = [
        _cand("1", "Корм влажный для кошек FELIX Кролик в желе, 75г", 28.99, 5.0, 1607),
        _cand("2", "Соус соевый HEINZ Терияки, 200г", 129.99, 4.9, 400),
    ]
    ordered, tier = rank_candidates(w, cands)
    assert ordered[0]["id"] == "2" and tier <= 1

    # Лук замороженный vs лепешка с луком
    w = parse_wish("Лук замороженный")
    cands = [
        _cand("1", "Лепешка РИЗЫК Roti, с зеленым луком, 450г", 184.99, 4.9, 632),
        _cand("2", "Лук репчатый быстрозамороженный И ЗИМОЙ И ЛЕТОМ, 400г", 139.99, 4.8, 250),
    ]
    ordered, tier = rank_candidates(w, cands)
    assert ordered[0]["id"] == "2" and tier <= 1

    # Куриные ножки vs яйцо куриное vs колбаски куриные
    w = parse_wish("Куриные ножки на косточке 2 кг")
    cands = [
        _cand("1", "Яйцо куриное ЛЕТО С1 столовое, 10шт", 119.99, 5.0, 1253),
        _cand("2", "Колбаски куриные ТРОЕКУРОВО, 350г", 169.99, 4.9, 38),
        _cand("3", "Голень куриная ПЕТЕЛИНКА с кожей, весовая", 263.99, 4.8, 500),
    ]
    ordered, tier = rank_candidates(w, cands)
    assert ordered[0]["id"] == "3" and tier <= 1

    # Яйцо куриное vs перепелиное
    w = parse_wish("Яйцо")
    cands = [
        _cand("1", "Яйцо перепелиное ЛЕНТА FRESH, 20шт", 139.99, 5.0, 900),
        _cand("2", "Яйцо куриное ЛЕТО С1 столовое, 10шт", 119.99, 4.9, 800),
    ]
    ordered, tier = rank_candidates(w, cands)
    assert ordered[0]["id"] == "2" and tier == 0

    # Виноград без косточек vs йогурт
    w = parse_wish("Виноград без косточек")
    cands = [
        _cand("1", "Йогурт TEOS Греческий 2%, 250г", 104.99, 5.0, 2883),
        _cand("2", "Виноград Кишмиш без косточек, весовой", 229.99, 4.7, 300),
    ]
    ordered, tier = rank_candidates(w, cands)
    assert ordered[0]["id"] == "2" and tier == 0

    # Сардельки vs сосиски
    w = parse_wish("Сардельки")
    cands = [
        _cand("1", "Сосиски КЛИНСКИЙ Сливочные, 410г", 209.99, 4.9, 330),
        _cand("2", "Сардельки ЛЕНТА Свиные, весовые", 595.19, 4.7, 200),
    ]
    ordered, tier = rank_candidates(w, cands)
    assert ordered[0]["id"] == "2" and tier == 0


def test_ranking_prefer_cheap_picks_cheaper_relevant():
    w = parse_wish("Очень острый соус недорогой")
    cands = [
        _cand("1", "Соус TABASCO очень острый, 60мл", 349.99, 4.9, 500),
        _cand("2", "Соус Чили очень острый, 200мл", 119.99, 4.5, 100),
    ]
    ordered, tier = rank_candidates(w, cands)
    assert ordered[0]["id"] == "2" and tier == 0


def test_progress_message_updated_and_deleted():
    api = FakeAPI()
    ln = FakeProvider("lenta", "Лента", {"сыр": [_cand("1", "Сыр Пармезан 45%, весовой", 300)]})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": ln}, api=api)
    bot.profile(1)["stores"] = ["lenta"]
    bot.state.save_message(1, 1, "u", "Сыр пармезан")
    bot.run_purchase(1, trigger="command")

    # Progress message was created as first send, edited with stages, and deleted at the end
    assert any("Сборка корзины: разбор списка" in t for _, t, _ in api.sent)
    assert any("поиск в Лента" in t for _, _, t, _ in api.edited)
    assert any("расчёт корзин" in t for _, _, t, _ in api.edited)
    assert any("формирование ссылок" in t for _, _, t, _ in api.edited)
    assert len(api.deleted) == 1
    assert any("Лента: 300 ₽" in t for _, t, _ in api.sent)


def test_build_questions_does_not_flag_two_stores_as_analog():
    api = FakeAPI()
    vv = FakeProvider("vkusvill", "ВкусВилл", {"сыр": [_cand("1", "Сыр Пармезан 45%, весовой", 320)]})
    ln = FakeProvider("lenta", "Лента", {"сыр": [_cand("2", "Сыр Пармезан 45%, весовой", 300)]})
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    bot.state.save_message(1, 1, "u", "Сыр пармезан")
    bot.run_purchase(1, trigger="command")

    # Exact match in both stores -> zero "подходит?" question cards
    q_cards = [m for m in api.sent if m[2] and "inline_keyboard" in m[2]]
    assert q_cards == []
    assert not any("аналог/другой товар" in t for _, t, _ in api.sent)


def test_question_cards_yes_no_alt_buttons():
    api = FakeAPI()
    ln = FakeProvider("lenta", "Лента", {
        "экзотика": [
            _cand("1", "Совершенно другой товар А", 100),
            _cand("2", "Совершенно другой товар Б", 120),
        ]
    })
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": ln}, api=api)
    bot.profile(1)["stores"] = ["lenta"]
    bot.state.save_message(1, 1, "u", "Экзотика")
    bot.run_purchase(1, trigger="command")

    q_cards = [(t, rm) for _, t, rm in api.sent
               if rm and "inline_keyboard" in rm and not str(rm).startswith("{'inline_keyboard': [[{'text': 'Всё в наличии'")]
    assert len(q_cards) == 1
    text, rm = q_cards[0]
    assert "Вы просили: «Экзотика»" in text
    assert "Совершенно другой товар А" in text
    btns = rm["inline_keyboard"][0]
    assert [b["text"] for b in btns] == ["Да", "Убрать", "Замена"]

    # Click "Замена" -> switches to товар Б
    alt_cb = btns[2]["callback_data"]
    bot.handle_callback({"id": "c1", "data": alt_cb, "message": {"chat": {"id": 1}, "message_id": 50}})
    assert "Замена: Совершенно другой товар Б" in api.edited[-1][2]

    # Click "Убрать" -> removes from cart, does NOT add to forbidden manifest
    no_cb = api.edited[-1][3]["inline_keyboard"][0][1]["callback_data"]
    bot.handle_callback({"id": "c2", "data": no_cb, "message": {"chat": {"id": 1}, "message_id": 50}})
    assert (1, 50) in api.deleted
    assert not any(m["item"] == "Совершенно другой товар Б" and m["level"] == "forbidden" for m in bot.profile(1)["manifest"])

    # Another question: click "Да" -> adds to normal manifest
    bot.state.save_message(1, 2, "u", "Экзотика")
    bot.run_purchase(1, trigger="command")
    q_cards2 = [(t, rm) for _, t, rm in api.sent if rm and "inline_keyboard" in rm]
    yes_cb = q_cards2[-1][1]["inline_keyboard"][0][0]["callback_data"]
    bot.handle_callback({"id": "c3", "data": yes_cb, "message": {"chat": {"id": 1}, "message_id": 51}})
    assert (1, 51) in api.deleted
