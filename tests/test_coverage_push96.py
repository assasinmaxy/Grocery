"""Targeted meaningful tests for remaining uncovered branches across grocery/."""
import io
import json
import urllib.error
from datetime import datetime
from pathlib import Path

import pytest

from grocery.audit_log import AuditLogger
from grocery.balance import find_plan, threshold_choice
from grocery.bot import GroceryBot
from grocery.llm import LLMClient, LLMError
from grocery.mcp_client import MCPClient, MCPError
from grocery.oauth import OAuthConfig, OAuthManager
from grocery.parsing import parse_wish, split_message_products
from grocery.ranking import score_candidate
from grocery.state import State
from grocery.store_provider import StoreProvider, clean_product_name
from grocery.stores.lenta import LentaProvider, format_hub_label, geocode_address
from grocery.stores.vkusvill import VkusVillProvider, _extract_availability
from grocery.telegram_api import TelegramAPI


class _Resp:
    def __init__(self, body: str, headers: dict | None = None):
        self._body = body.encode()
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_clean_product_name_decodes_html_entities():
    assert clean_product_name('Сыр "Моцарелла перлини", 120&nbsp;г') == 'Сыр "Моцарелла перлини", 120 г'
    assert clean_product_name("Хлеб &amp; соль\xa0  250г") == "Хлеб & соль 250г"
    assert clean_product_name(None) == ""

    vv = VkusVillProvider()
    vv.client.call_tool = lambda tool, args: {"data": {"items": [{"id": 1, "name": "Яйцо С1, 20&nbsp;шт", "price": {"current": 268}}]}}
    items = vv.search("яйцо")
    assert items[0]["name"] == "Яйцо С1, 20 шт"

    ln = LentaProvider()
    ln.client.call_tool = lambda tool, args: {"data": {"items": [{"id": 2, "name": "Молоко&nbsp;3,2%", "price": 99}]}}
    assert ln.search("молоко")[0]["name"] == "Молоко 3,2%"


def test_vkusvill_search_available_quantity_filter_regression():
    # Regression: authorized VkusVill returns available_quantity; 0 means out of stock
    vv = VkusVillProvider()
    captured = {}

    def call_tool(tool, args):
        captured["tool"] = tool
        return {"data": {"items": [
            {"id": 10, "name": "Молоко&nbsp;3,2%", "price": {"current": 120}, "available_quantity": 0},
            {"id": 11, "name": "Молоко 2,5%", "price": {"current": 110}, "available_quantity": 7},
        ]}}

    vv.client.call_tool = call_tool
    res = vv.search("молоко")
    assert captured["tool"] == "vkusvill_products_search"
    assert len(res) == 1 and res[0]["id"] == 11
    assert res[0]["name"] == "Молоко 2,5%"


def test_lenta_search_filters_out_of_stock(monkeypatch):
    lp = LentaProvider()
    lp.client.call_tool = lambda tool, args: {"data": {"items": [
        {"id": 1, "name": "Молоко&nbsp;0%", "price": 100, "stock": 0},
        {"id": 2, "name": "Молоко 3,2%", "price": 110, "stock": 42},
        {"id": 3, "name": "Молоко 2,5%", "price": 120},
    ]}}
    res = lp.search("молоко")
    assert [it["id"] for it in res] == [2, 3]
    assert res[0]["available"] is True
    assert res[1]["available"] is None


# ---------- stores/lenta.py ----------
def test_lenta_format_hub_label_and_geocode_empty(monkeypatch):
    assert format_hub_label({"type": "hypermarket", "address": "Москва, Ленина 1"}) == "Гипер Лента Ленина 1"
    assert format_hub_label({"type": "supermarket", "address": "СПб, Невский 1"}) == "Супер Лента СПб, Невский 1"
    assert geocode_address("   ") is None
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=15: _Resp("[]"))
    assert geocode_address("несуществующий город 9999") is None


def test_lenta_list_stores_pagination_and_resolve_store_fallback(monkeypatch):
    lp = LentaProvider()
    pages = {
        1: {"data": {"total": 12, "items": [
            {"id": "10", "type": "supermarket", "address": "ул. 1", "latitude": 55.75, "longitude": 37.61},
        ]}},
        2: {"data": {"total": 12, "items": [
            {"id": "11", "type": "supermarket", "address": "ул. 2", "latitude": 55.76, "longitude": 37.61},
        ]}},
    }

    def fake_call(tool, args):
        if tool == "storefront_stores_list":
            if args.get("query") == "supermarket":
                return pages.get(args["page"], {"data": {"total": 12, "items": []}})
            return {"data": {"total": 0, "items": []}}
        if tool == "storefront_resolve_store":
            raise RuntimeError("resolve down")
        return {}

    monkeypatch.setattr(lp.client, "call_tool", fake_call)
    monkeypatch.setattr("grocery.stores.lenta.time.sleep", lambda *a: None)
    hubs = lp.resolve_hubs(55.75, 37.61, city="Москва", super_limit=5, hyper_limit=2)
    # Fallback to numeric storeCode when storefront_resolve_store fails
    assert [h["store_id"] for h in hubs] == [10, 11]


def test_lenta_resolve_store_id_non_numeric_and_list_error(monkeypatch):
    lp = LentaProvider()
    assert lp._resolve_store_id("bad_code", "super") is None
    monkeypatch.setattr(lp.client, "call_tool", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert lp._list_stores_by_type("Москва", "supermarket", max_pages=2) == []


# ---------- stores/vkusvill.py ----------
def test_vkusvill_extract_availability_variants():
    assert _extract_availability({"is_available": False}) is False
    assert _extract_availability({"availability": {"available": True}}) is True
    assert _extract_availability({"availability": {"status": "unavailable"}}) is False
    assert _extract_availability({"availability": {"status": "в наличии"}}) is True
    assert _extract_availability({"availability": "нет в наличии"}) is False
    assert _extract_availability({"availability": "в наличии"}) is True
    # available_quantity (only for authorized requests) and string flags
    assert _extract_availability({"available_quantity": 0}) is False
    assert _extract_availability({"available_quantity": 5}) is True
    assert _extract_availability({"available_quantity": None}) is None
    assert _extract_availability({"availability": {"available_quantity": 0}}) is False
    assert _extract_availability({"availability": {"available_quantity": 3}}) is True
    assert _extract_availability({"available": "false"}) is False
    assert _extract_availability({"available": "true"}) is True
    assert _extract_availability({"stock": "0"}) is None  # non-numeric stock ignored

    vv = VkusVillProvider()
    vv.client.call_tool = lambda tool, args: {"data": {"items": [
        {"id": 1, "name": "Сыр&nbsp;Моцарелла", "price": {"current": 300}, "available_quantity": 0},
        {"id": 2, "name": "Сыр Пармезан", "price": {"current": 400}, "available_quantity": 4},
        {"id": 3, "name": "Сыр Гауда", "price": {"current": 350}},
    ]}}
    items = vv.search("сыр")
    # out-of-stock item is excluded at the provider boundary; unknown stock is kept
    assert [it["id"] for it in items] == [2, 3]
    assert items[0]["available"] is True
    assert items[1]["available"] is None

    assert vv.check_auth()["authorized"] is False
    vv.set_token("tok")
    assert vv.check_auth()["authorized"] is True
    assert vv.client.headers["Authorization"] == "Bearer tok"


# ---------- telegram_api.py ----------
def test_telegram_api_send_photo_and_send_document(monkeypatch):
    captured = []

    def fake_urlopen(req, timeout=30):
        captured.append((req.full_url, req.data))
        return _Resp(json.dumps({"ok": True, "result": {"message_id": 77}}))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    api = TelegramAPI("tok")
    r_photo = api.send_photo(1, "https://img/p.png", caption="Сыр" * 400)
    assert r_photo["ok"] is True
    payload = json.loads(captured[-1][1].decode())
    assert len(payload["caption"]) <= 1024

    r_doc = api.send_document(1, "profile.yaml", b"budget: 5000\n", caption="cfg")
    assert r_doc["ok"] is True
    assert b"profile.yaml" in captured[-1][1]


def test_telegram_api_get_updates_handles_not_ok(monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30: _Resp(json.dumps({"ok": False})))
    api = TelegramAPI("tok")
    assert api.get_updates() == []


# ---------- llm.py ----------
def test_llm_json_and_choose_candidates_batch_variants(monkeypatch):
    client = LLMClient(api_key="k")
    # Integer shortcut in choose_candidates_batch
    monkeypatch.setattr(client, "chat", lambda *a, **k: json.dumps({"k1": 0, "k2": "bad", "unknown": 0}))
    res = client.choose_candidates_batch([
        {"key": "k1", "wish": "сыр", "store": "lenta", "candidates": [{"name": "Сыр", "price": 100}]},
        {"key": "k2", "wish": "хлеб", "store": "lenta", "candidates": [{"name": "Хлеб", "price": 50}]},
    ])
    assert res["k1"] == {"index": 0, "match_pct": 80, "reason": ""}
    assert res["k2"]["index"] is None
    assert "unknown" not in res

    monkeypatch.setattr(client, "chat", lambda *a, **k: "[]")
    with pytest.raises(LLMError, match="expected object"):
        client.choose_candidates_batch([{"key": "k1", "wish": "сыр", "store": "lenta", "candidates": []}])

    # Non-JSON error in _json includes preview
    with pytest.raises(LLMError, match="did not return valid JSON"):
        client._json("not json")


# ---------- oauth.py ----------
def test_oauth_verify_client_network_and_refresh_error(monkeypatch):
    saved = {}
    oa = OAuthManager(
        OAuthConfig(client_id="cid", client_secret="sec", redirect_uri="https://157-228-141-19.nip.io/callback"),
        get_state=lambda cid: saved.get(cid, {}),
        set_state=lambda cid, st: saved.__setitem__(cid, st),
    )

    def fail_urlopen(req, timeout=30):
        raise urllib.error.HTTPError(req.full_url, 400, "Bad", {}, io.BytesIO(b'{"error":"invalid_client"}'))

    monkeypatch.setattr("urllib.request.urlopen", fail_urlopen)
    res = oa.verify_client("cid", "sec")
    assert isinstance(res, dict) and res.get("ok") is False

    # Refresh with stored refresh_token failing returns None cleanly
    saved[1] = {"tokens": {"refresh_token": "rt1"}}
    assert oa.refresh(1) is None


# ---------- parsing.py ----------
def test_parsing_empty_and_multi_product_split():
    w = parse_wish("   ")
    assert w.unclear is True and w.name == ""
    assert split_message_products("") == []
    assert split_message_products("молоко, хлеб и сыр") == ["молоко", "хлеб", "сыр"]


# ---------- balance.py ----------
def test_balance_threshold_choice_single_and_empty():
    assert threshold_choice({}) == ("vkusvill", False)
    assert threshold_choice({"lenta": 500}) == ("lenta", False)
    assert threshold_choice({"vkusvill": 1000, "lenta": 900}, threshold=300) == ("vkusvill", False)
    assert threshold_choice({"vkusvill": 1500, "lenta": 1000}, threshold=300) == ("lenta", True)


# ---------- state.py ----------
def test_state_preflight_and_chat_ids(tmp_path):
    st = State(str(tmp_path / "s.sqlite"))
    st.save_message(10, 1, "u", "сыр")
    assert 10 in st.chat_ids()
    st.add_preflight(10, "id1", "Сыр", "link_sent", run_date="2026-12-30")
    assert st.has_preflight(10, "2026-12-30") is True
    assert st.has_preflight(10, "2026-12-31") is False


# ---------- audit_log.py ----------
def test_audit_logger_ignores_unwritable_dir(tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    al = AuditLogger(log_dir=str(blocker / "sub"))
    # Must never crash the bot even if log directory cannot be created
    al.log("evt", {"a": 1})
    al.prune()


# ---------- ranking.py ----------
def test_ranking_score_candidate_empty_tokens():
    w = parse_wish("")
    sc = score_candidate(w, {"name": "", "price": 50})
    assert sc[0] == 5


# ---------- bot.py ----------
def test_bot_favorite_action_no_state_and_no_more_alts():
    class _API:
        def __init__(self):
            self.edited = []
            self.deleted = []

        def call_json(self, method, params=None):
            if method == "deleteMessage":
                self.deleted.append((params["chat_id"], params["message_id"]))
            if method == "editMessageText":
                self.edited.append(params["text"])
            return {"ok": True}

    api = _API()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    # alt with no pending_fav deletes stale message
    bot._handle_favorite_action(1, 55, "alt")
    assert (1, 55) in api.deleted

    # alt with single item and no alternatives reports none left
    bot.pending_fav[1] = {
        "items": [{"id": "1", "key": "k", "name": "Сыр", "price": 300, "q": 1}],
        "best": {"id": "1", "key": "k", "name": "Сыр", "price": 300, "q": 1},
        "alternatives": [],
        "alternatives_by_key": {},
    }
    bot._handle_favorite_action(1, 56, "alt")
    assert "не нашлось" in api.edited[-1]
    assert 1 not in bot.pending_fav


def test_bot_edit_card_with_photo_fallback_to_text():
    calls = []

    class _API:
        def call_json(self, method, params=None):
            calls.append(method)
            if method in ("editMessageMedia", "editMessageCaption"):
                return {"ok": False, "description": "fail"}
            return {"ok": True}

    bot = GroceryBot(token="x", db_path=":memory:", api=_API())
    res = bot._edit_card_with_photo(1, 10, "text", image="https://img/a.png", has_photo=True)
    assert res is False
    assert calls == ["editMessageMedia", "editMessageCaption", "editMessageText"]


class _MiniAPI:
    def __init__(self):
        self.sent = []

    def call_json(self, method, params=None):
        return {"ok": True}

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        return {"ok": True, "result": {"message_id": 1}}

    def get_chat(self, chat_id):
        return {}

    def get_file(self, file_id):
        return {}

    def send_document(self, chat_id, filename, content, caption=None):
        self._doc = getattr(self, "_doc", 500)
        self._doc += 1
        return {"ok": True, "result": {"message_id": self._doc, "document": {"file_id": f"df{self._doc}"}}}

    def download_file(self, path):
        return b""


def test_apply_chat_token_refreshes_expired_oauth_token(monkeypatch):
    import time as _time
    from grocery.bot import GroceryBot

    class _Store:
        def __init__(self):
            self.token = None
            self.headers = {}

        def set_token(self, tok):
            self.token = tok
            if tok:
                self.headers["Authorization"] = f"Bearer {tok}"
            else:
                self.headers.pop("Authorization", None)

    st = _Store()
    bot = GroceryBot(token="x", db_path=":memory:", api=_MiniAPI(), providers={"vkusvill": st, "lenta": _Store()})
    # expired token: saved_at far in the past, expires_in small
    bot.profile(1)["oauth"] = {"client_id": "cid", "client_secret": "sec", "tokens": {
        "access_token": "OLD", "refresh_token": "RT", "saved_at": _time.time() - 10000, "expires_in": 3600,
    }}
    monkeypatch.setattr(bot.oauth, "refresh", lambda cid: (bot.oauth.save_tokens(cid, {"access_token": "NEW", "refresh_token": "RT", "saved_at": _time.time(), "expires_in": 3600}) or "NEW"))
    bot._apply_chat_token(1)
    assert st.token == "NEW"
    assert st.headers["Authorization"] == "Bearer NEW"


def test_handle_update_restores_profile_from_document(monkeypatch):
    api = _MiniAPI()
    api.get_file = lambda fid: {"file_path": f"docs/{fid}.yaml"}
    api.download_file = lambda fp: b"chat_id: 1\nswitch_threshold: 8888\n"
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.handle_update({"update_id": 1, "message": {
        "message_id": 501, "chat": {"id": 1, "type": "private"}, "from": {"id": 2, "is_bot": False},
        "document": {"file_name": "profile.yaml", "file_id": "f501"}}})
    assert bot.profile(1)["switch_threshold"] == 8888
    assert bot.state.get_profile_ref(1) == {"message_id": 501, "file_id": "f501"}
    assert any("Профиль восстановлен" in t for _, t in api.sent)


def test_profile_docs_tracking_and_single_file_cleanup():
    from grocery.bot import GroceryBot
    from grocery.telegram_api import TelegramAPI

    api = _MiniAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.profile(1)
    bot.save_profile(1, bot.profile(1))
    first = bot.profile(1)["profile_message_id"]
    docs1 = bot.state.list_profile_docs(1)
    assert [d["message_id"] for d in docs1] == [first]

    bot.save_profile(1, bot.profile(1))
    second = bot.profile(1)["profile_message_id"]
    assert second != first
    docs2 = bot.state.list_profile_docs(1)
    assert [d["message_id"] for d in docs2] == [second]
    assert bot.state.get_profile_ref(1)["message_id"] == second

    # Stale untracked ref from an older message is also cleaned up on save
    bot.state.set_profile_ref(1, 777, "stale_file")
    bot.save_profile(1, bot.profile(1))
    third = bot.profile(1)["profile_message_id"]
    assert third != second
    assert [d["message_id"] for d in bot.state.list_profile_docs(1)] == [third]


def test_state_profile_docs_helpers(tmp_path):
    from grocery.state import State
    st = State(str(tmp_path / "s.sqlite"))
    st.add_profile_doc(1, 10, "f10")
    st.add_profile_doc(1, 11, "f11")
    assert [d["message_id"] for d in st.list_profile_docs(1)] == [10, 11]
    st.remove_profile_doc(1, 10)
    assert [d["message_id"] for d in st.list_profile_docs(1)] == [11]


def test_query_parts_and_modifier_in_candidates():
    from grocery.ranking import query_parts, modifier_in_candidates, mark_brand_candidates
    assert query_parts("Молоко 10 пачек северная долина") == ("молоко", "северная долина")
    assert query_parts("мандарины") == ("мандарины", "")
    found, head, mod = modifier_in_candidates(
        "Молоко 10 пачек северная долина",
        [{"name": "Молоко ультрапастеризованное 3,2%", "price": 144}],
    )
    assert found is False and head == "молоко" and mod == "северная долина"
    found2, _, _ = modifier_in_candidates(
        "Молоко северная долина",
        [{"name": "Молоко Северная Долина 3,2%", "price": 150}],
    )
    assert found2 is True
    marked = mark_brand_candidates("молоко", [
        {"name": "Сливки 15%", "price": 100},
        {"name": "Молоко ультрапастеризованное 3,2%", "price": 144},
    ])
    assert [c["name"] for c in marked] == ["Молоко ультрапастеризованное 3,2%"]
    assert all(c.get("brand_match") for c in marked)


def test_brand_match_candidate_ranks_first():
    from grocery.parsing import parse_wish
    from grocery.ranking import rank_candidates
    w = parse_wish("Молоко 10 пачек северная долина")
    plain = {"id": "1", "name": "Молоко 3,2%, 1 л", "price": 96, "rating": {"average": 4.9, "count": 100}}
    branded = {"id": "2", "name": "Молоко ультрапастеризованное 3,2%", "price": 144,
               "rating": {"average": 4.9, "count": 100}, "brand_match": True}
    ordered, tier = rank_candidates(w, [plain, branded], [])
    assert ordered[0]["id"] == "2"
    assert tier == 0


def test_purchase_searches_brand_phrase_when_missing():
    # VkusVill hides brand in product names: bot must search by brand phrase too
    from grocery.bot import GroceryBot
    from grocery.parsing import Wish

    calls = []

    class _Prov:
        id = "vkusvill"
        name = "ВкусВилл"

        def search(self, query, limit=10, page=1, **kw):
            calls.append(query)
            if page > 1:
                return []
            if "северная" in query.lower():
                return [{"id": "2", "name": "Молоко ультрапастеризованное 3,2%", "price": 144,
                         "rating": {"average": 4.9, "count": 100}}]
            return [{"id": "1", "name": "Молоко 3,2%, 1 л", "price": 96,
                     "rating": {"average": 4.9, "count": 100}}]

        def create_cart(self, items):
            return {"url": "https://vkusvill/1"}

    api = _MiniAPI()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": _Prov()}, api=api)
    bot.profile(1)["stores"] = ["vkusvill"]
    bot.state.save_message(1, 1, "u", "Молоко 10 пачек северная долина")
    bot.run_purchase(1, trigger="command")
    assert any("северная" in q.lower() for q in calls), calls
    items = bot.last_cart[1]["items"]
    assert items and items[0]["name"] == "Молоко ультрапастеризованное 3,2%"


def test_vkusvill_search_records_availability_meta():
    vv = VkusVillProvider()
    vv.client.call_tool = lambda tool, args: {"data": {
        "meta": {"personalized": False, "availability_context": {"status": "unknow"}},
        "items": [{"id": 1, "name": "Молоко 3,2%", "price": {"current": 96}}],
    }}
    vv.search("молоко")
    assert vv.last_personalized is False
    assert vv.last_availability_status == "unknow"

    vv.client.call_tool = lambda tool, args: {"data": {
        "meta": {"personalized": True, "availability_context": {"status": "resolved"}},
        "items": [{"id": 1, "name": "Молоко 3,2%", "price": {"current": 96}, "available_quantity": 5}],
    }}
    vv.search("молоко")
    assert vv.last_personalized is True
    assert vv.last_availability_status == "resolved"


def test_run_warns_when_vkusvill_availability_unavailable():
    from grocery.bot import GroceryBot

    class _Prov:
        id = "vkusvill"
        name = "ВкусВилл"
        last_personalized = False
        last_availability_status = "unknow"

        def search(self, query, limit=10, page=1, **kw):
            return [{"id": 1, "name": "Молоко 3,2%", "price": 96,
                     "rating": {"average": 4.9, "count": 100}}] if page == 1 else []

        def create_cart(self, items):
            return {"url": "https://vkusvill/1"}

    api = _MiniAPI()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": _Prov()}, api=api)
    bot.profile(1)["stores"] = ["vkusvill"]
    bot.state.save_message(1, 1, "u", "молоко")
    bot.run_purchase(1, trigger="command")
    assert any("наличие не проверено" in str(s) for s in api.sent), api.sent


def test_unified_store_settings_navigation():
    from grocery.bot import GroceryBot

    class _API2:
        def __init__(self):
            self.edited = []
            self.sent = []

        def call_json(self, method, params=None):
            params = params or {}
            if method == "editMessageText":
                self.edited.append((params.get("chat_id"), params.get("text", ""), params.get("reply_markup")))
            return {"ok": True, "result": {"message_id": params.get("message_id", 1)}}

        def send_message(self, chat_id, text, **kw):
            self.sent.append((chat_id, text, kw.get("reply_markup")))
            return {"ok": True, "result": {"message_id": 99}}

        def get_chat(self, chat_id):
            return {}

    api = _API2()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.show_settings(1, 10)
    labels = [b["text"] for row in api.edited[-1][2]["inline_keyboard"] for b in row]
    assert "Настройки магазинов" in labels
    assert "Адрес доставки" not in labels and "Аккаунты магазинов" not in labels

    bot.handle_callback({"id": "c1", "data": "menu:shops", "message": {"chat": {"id": 1}, "message_id": 10}})
    text, kb = api.edited[-1][1], api.edited[-1][2]
    assert "Настройки магазинов" in text and "ВкусВилл:" in text and "Лента:" in text
    cbs = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
    assert "menu:shop_vv" in cbs and "menu:shop_lenta" in cbs
    assert "menu:settings" in cbs

    bot.handle_callback({"id": "c2", "data": "menu:shop_vv", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert "ВкусВилл — аккаунт" in api.edited[-1][1]
    vv_back = [b["callback_data"] for row in api.edited[-1][2]["inline_keyboard"] for b in row if b["text"] == "Назад"]
    assert vv_back == ["menu:shops"]

    bot.handle_callback({"id": "c3", "data": "menu:shop_lenta", "message": {"chat": {"id": 1}, "message_id": 10}})
    lenta_text = api.edited[-1][1]
    assert "Лента — доставка" in lenta_text and "Адрес доставки:" in lenta_text
    assert "Формат магазина:" in lenta_text
    lenta_cbs = [b["callback_data"] for row in api.edited[-1][2]["inline_keyboard"] for b in row]
    assert "ask:address" in lenta_cbs and "lenta_fmt:hyper" in lenta_cbs and "lenta_fmt:super" in lenta_cbs
    assert "menu:shops" in lenta_cbs
    # нет выбора конкретного магазина
    assert not any(cb.startswith("addr:pick_lenta") for cb in lenta_cbs)


def test_reminder_two_hours_before_scheduled_purchase():
    from datetime import datetime
    from grocery.bot import GroceryBot

    api = _MiniAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    p = bot.profile(1)
    p["schedule"] = {"days": ["wed"], "time": "14:30"}
    # Wednesday 12:30 — exactly 2 hours before scheduled purchase
    bot.check_reminders(datetime(2026, 12, 30, 12, 30))
    assert any("Напоминание" in t for _, t in api.sent), api.sent
    assert "плановую" in api.sent[0][1] or "плановая" in api.sent[0][1]
    assert any("Список продуктов пока пуст" in t for _, t in api.sent)

    # Repeated check in the same window does not spam
    before = len(api.sent)
    bot.check_reminders(datetime(2026, 12, 30, 13, 15))
    assert len(api.sent) == before

    # 3 hours before — no reminder yet
    api2 = _MiniAPI()
    bot2 = GroceryBot(token="x", db_path=":memory:", api=api2)
    bot2.profile(2)["schedule"] = {"days": ["wed"], "time": "14:30"}
    bot2.check_reminders(datetime(2026, 12, 30, 11, 15))
    assert api2.sent == []

    # With products already in the list — different wording
    api3 = _MiniAPI()
    bot3 = GroceryBot(token="x", db_path=":memory:", api=api3)
    bot3.profile(3)["schedule"] = {"days": ["wed"], "time": "14:30"}
    bot3.state.save_message(3, 1, "u", "молоко")
    bot3.check_reminders(datetime(2026, 12, 30, 13, 30))
    assert any("допишите" in t for _, t in api3.sent), api3.sent


def test_callback_survives_answer_callback_network_error():
    """A failed answerCallbackQuery (Connection reset) must not swallow the button press."""
    from grocery.bot import GroceryBot

    class _FlakyAPI:
        def __init__(self):
            self.edited = []
            self.sent = []
            self.fail_answers = True

        def call_json(self, method, params=None):
            params = params or {}
            if method == "answerCallbackQuery" and self.fail_answers:
                raise ConnectionResetError("[Errno 104] Connection reset by peer")
            if method == "editMessageText":
                self.edited.append((params.get("chat_id"), params.get("text", ""), params.get("reply_markup")))
                return {"ok": True, "result": {"message_id": params.get("message_id")}}
            return {"ok": True}

        def send_message(self, chat_id, text, **kw):
            self.sent.append((chat_id, text, kw.get("reply_markup")))
            return {"ok": True, "result": {"message_id": 77}}

        def get_chat(self, chat_id):
            return {}

    api = _FlakyAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    # "ВкусВилл: аккаунт" button must still open the account screen even though ack fails
    bot.handle_callback({"id": "cb1", "data": "menu:shop_vv",
                         "message": {"chat": {"id": 1}, "message_id": 10}})
    assert api.edited, "store account screen must still render"
    assert "ВкусВилл — аккаунт" in api.edited[-1][1]

    # And the same for menu:shops
    bot.handle_callback({"id": "cb2", "data": "menu:shops",
                         "message": {"chat": {"id": 1}, "message_id": 10}})
    assert "Настройки магазинов" in api.edited[-1][1]


def test_main_menu_shows_only_title():
    from grocery.bot import GroceryBot

    api = _MiniAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.profile(1)["stores"] = ["vkusvill", "lenta"]
    bot.show_menu(1)
    text = api.sent[-1][1]
    assert text == "Главное меню"
    assert "Магазины:" not in text and "Разделение" not in text


def test_lenta_find_stores_by_tk_and_address(monkeypatch):
    from grocery.stores.lenta import LentaProvider
    lp = LentaProvider()
    stores = [
        {"id": "0293", "address": "ш. Дмитровское., д.116Д", "city": "Москва", "type": "hypermarket",
         "latitude": 55.9016, "longitude": 37.5473},
        {"id": "0108", "address": "ш. Дмитровское, д.10", "city": "Москва", "type": "hypermarket",
         "latitude": 55.75, "longitude": 37.6},
    ]

    def fake_call(tool, args):
        q = (args.get("query") or "").lower()
        if tool == "storefront_stores_list":
            items = [s for s in stores if q and (q in s["address"].lower() or q.lstrip("0") in s["id"].lstrip("0") or q in "тк" + s["id"])]
            return {"data": {"total": len(items), "items": items}, "ok": True}
        if tool == "storefront_resolve_store":
            code = int(args["storeCode"])
            return {"data": {"hubs": [
                {"storeId": 293, "format": "hyper", "address": "Москва, Дмитровское ш., 116Д", "distance": 0},
            ]}, "ok": True}
        return {"ok": True, "data": {}}

    lp.client.call_tool = fake_call
    # "ТК293" -> searches "293"
    found = lp.find_stores("ТК293", city="Москва")
    assert [it["id"] for it in found] == ["0293"]
    hub = lp.store_from_list_item(found[0])
    assert hub["store_id"] == 293 and hub["format"] == "hyper"
    assert "Дмитровское" in hub["label"]

    # Address query finds the matching store first
    found2 = lp.find_stores("Дмитровское 116Д", city="Москва")
    assert found2 and found2[0]["id"] == "0293"

    # Empty query -> nothing
    assert lp.find_stores("  ") == []


def test_send_run_prints_lenta_delivery_format_and_address():
    from grocery.bot import GroceryBot

    class _P:
        name = "Лента"

    api = _MiniAPI()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _P()}, api=api)
    bot.profile(1)["lenta_format"] = "hyper"
    bot.profile(1)["address"] = "Москва, Ильменский проезд 14к3"
    bot.send_run(1, [("lenta", "https://lenta.com/basket/?share_id=1", 1500.0)], [], "A", 1500.0, "command")
    text = api.sent[-1][1]
    assert "Доставка: Гипер Лента, Москва, Ильменский проезд 14к3." in text
    # no concrete store is mentioned anymore
    assert "Магазин:" not in text

    api2 = _MiniAPI()
    bot2 = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _P()}, api=api2)
    bot2.send_run(1, [("lenta", "https://lenta.com/basket/?share_id=1", 1500.0)], [], "A", 1500.0, "command")
    assert "Адрес доставки не задан" in api2.sent[-1][1]


def test_lenta_nearest_store_by_format(monkeypatch):
    """With no manual store pick, bot resolves nearest store of the chosen format."""
    from grocery.stores.lenta import LentaProvider
    lp = LentaProvider()

    class FakeClient:
        def call_tool(self, name, args):
            if name == "storefront_stores_list":
                q = (args.get("query") or "").lower()
                if "supermarket" in q:
                    return {"data": {"total": 2, "items": [
                        {"id": "0010", "type": "supermarket", "address": "ул. Супер", "latitude": 55.75, "longitude": 37.61},
                    ]}}
                return {"data": {"total": 0, "items": []}}
            if name == "storefront_resolve_store":
                return {"data": {"hubs": [{"storeId": 10, "format": "super", "address": "ул. Супер", "distance": 0}]}}
            return {"data": {}}

    lp.client = FakeClient()
    hub = lp.nearest_store(55.75, 37.61, fmt="super", city="Москва")
    assert hub is not None and hub["store_id"] == 10 and hub["format"] == "super"



def test_geocode_prefers_building_over_street(monkeypatch):
    from grocery.stores.lenta import geocode_address

    street = {"lat": "55.8581505", "lon": "37.5470690", "class": "highway", "type": "tertiary"}
    building = {"lat": "55.8606578", "lon": "37.5452889", "class": "building", "type": "apartments"}

    def fake_urlopen(req, timeout=15):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        body = json.dumps([street, building] if "14" in url else [building]).encode()

        class R:
            def read(self): return body
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return R()

    monkeypatch.setattr("grocery.stores.lenta.urllib.request.urlopen", fake_urlopen)
    # "14 корпус 3" is compacted to "14к3" and a building hit wins over the street
    assert geocode_address("Москва, Ильменский проезд 14 корпус 3") == (55.8606578, 37.5452889)

    # if only a street is returned, treat as unreliable (None) instead of a point 400 m away
    def street_only(req, timeout=15):
        class R:
            def read(self): return json.dumps([street]).encode()
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return R()

    monkeypatch.setattr("grocery.stores.lenta.urllib.request.urlopen", street_only)
    assert geocode_address("Москва, Несуществующая улица 999") is None


def test_lenta_ban_list_max_five_and_fifo_evict():
    from grocery.bot import GroceryBot

    api = _MiniAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    p = bot.profile(1)
    for i in range(5):
        bot._add_lenta_banned(1, p, {"store_id": 100 + i, "name": f"Гипер {i}", "address": f"адрес {i}"})
    assert [b["store_id"] for b in p["lenta_banned_stores"]] == [100, 101, 102, 103, 104]
    # 6th evicts the oldest (100)
    bot._add_lenta_banned(1, p, {"store_id": 105, "name": "Гипер 5", "address": "адрес 5"})
    ids = [b["store_id"] for b in p["lenta_banned_stores"]]
    assert len(ids) == 5 and 100 not in ids and ids[-1] == 105
    assert any("самый давний" in str(e[1]) for e in api.sent)


def test_lenta_ban_remove_and_show():
    from grocery.bot import GroceryBot

    class _API2:
        def __init__(self):
            self.sent = []
            self.edited = []

        def call_json(self, method, params=None):
            params = params or {}
            if method == "editMessageText":
                self.edited.append((params.get("chat_id"), params.get("text", ""), params.get("reply_markup")))
            return {"ok": True, "result": {"message_id": params.get("message_id", 1)}}

        def send_message(self, chat_id, text, **kw):
            self.sent.append((chat_id, text, kw.get("reply_markup")))
            return {"ok": True, "result": {"message_id": 9}}

        def get_chat(self, chat_id):
            return {}

    api = _API2()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    p = bot.profile(1)
    bot._add_lenta_banned(1, p, {"store_id": 293, "name": "Гипер Лента", "address": "Дмитровское 116Д"})
    bot.show_lenta_banned(1, 10)
    kb = api.edited[-1][2]
    cbs = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
    assert "lenta_ban:del:293" in cbs
    bot.handle_callback({"id": "c1", "data": "lenta_ban:del:293", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["lenta_banned_stores"] == []


def test_lenta_check_ok_and_missing_ban_current_hub():
    from grocery.bot import GroceryBot

    class _API2:
        def __init__(self):
            self.sent = []
            self.edited = []

        def call_json(self, method, params=None):
            params = params or {}
            if method == "editMessageText":
                self.edited.append((params.get("chat_id"), params.get("text", ""), params.get("reply_markup")))
            return {"ok": True, "result": {"message_id": params.get("message_id", 1)}}

        def send_message(self, chat_id, text, **kw):
            self.sent.append((chat_id, text, kw.get("reply_markup")))
            return {"ok": True, "result": {"message_id": 9}}

        def get_chat(self, chat_id):
            return {}

    api = _API2()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    p = bot.profile(1)
    p["lenta_active_hub"] = {"store_id": 293, "label": "Гипер Лента Дмитровское 116Д", "address": "ш. Дмитровское, 116Д"}
    bot.pending[1] = {"kind": "lenta_check", "wishes": []}
    # "Всё в наличии" -> nothing changes
    bot.handle_callback({"id": "c1", "data": "lenta_check:ok", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert not bot.profile(1).get("lenta_banned_stores")

    # "Есть отсутствующие" -> current hub added to stop-list
    bot.pending[1] = {"kind": "lenta_check", "wishes": [{"name": "сыр", "text": "сыр"}]}
    bot.handle_callback({"id": "c2", "data": "lenta_check:missing", "message": {"chat": {"id": 1}, "message_id": 10}})
    banned = bot.profile(1)["lenta_banned_stores"]
    assert [b["store_id"] for b in banned] == [293]
    assert any("стоп-лист" in str(e[1]).lower() for e in api.sent)


def test_lenta_banned_store_skipped_by_nearest_store():
    from grocery.stores.lenta import LentaProvider

    stores = [
        {"id": "1634", "type": "hypermarket", "address": "Головинское", "latitude": 55.8402, "longitude": 37.4920},
        {"id": "0293", "type": "hypermarket", "address": "Дмитровское 116Д", "latitude": 55.9016, "longitude": 37.5473},
    ]

    class FakeClient:
        def call_tool(self, tool, args):
            if tool == "storefront_resolve_store":
                if args.get("storeCode"):
                    code = int(args["storeCode"])
                    return {"data": {"hubs": [{"storeId": code, "format": "hyper", "address": "x"}]}}
                return {"data": {"hubs": [{"storeId": 1634, "format": "hyper", "address": "Головинское", "distance": 4026}]}}
            if tool == "storefront_stores_list":
                return {"data": {"total": 2, "items": stores}}
            return {"data": {}}

    lp = LentaProvider()
    lp.client = FakeClient()
    # nothing banned -> MCP hub 1634
    h1 = lp.nearest_store(55.8606, 37.5452, fmt="hyper", city="Москва")
    assert h1["store_id"] == 1634
    # 1634 banned -> next nearest hyper 293 (Dmitrovskoye, ~4.5 km vs 4.0)
    h2 = lp.nearest_store(55.8606, 37.5452, fmt="hyper", city="Москва", banned_ids=[1634])
    assert h2["store_id"] == 293
    # both banned -> fall back to MCP hub anyway (no other option)
    h3 = lp.nearest_store(55.8606, 37.5452, fmt="hyper", city="Москва", banned_ids=[1634, 293])
    assert h3["store_id"] == 1634


def test_single_store_missing_all_does_not_ask_to_choose_store():
    """With only Lenta enabled there is no point asking 'Выберите магазин'."""
    from grocery.bot import GroceryBot

    class _Prov:
        id = "lenta"
        name = "Лента"

        def search(self, query, limit=10, page=1, **kw):
            return [{"id": "1", "name": "Другой товар", "price": 100,
                     "rating": {"average": 4.5, "count": 10}}] if page == 1 else []

        def create_cart(self, items):
            return {"url": "https://lenta.com/basket/?share_id=1"}

    api = _MiniAPI()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _Prov()}, api=api)
    bot.profile(1)["stores"] = ["lenta"]
    bot.profile(1)["question_level"] = "critical"
    bot.state.save_message(1, 1, "u", "Сыр пармезан")
    bot.run_purchase(1, trigger="command")
    texts = [str(e[1]) for e in api.sent]
    # No "Выберите магазин" question and a cart link is sent instead
    assert not any("Выберите магазин" in t for t in texts), texts
    assert any("share_id" in t or "lenta.com" in t for t in texts), texts


def test_rebuild_deletes_previous_cart_link_and_status_and_reasks():
    """Second iteration: old cart link + status message removed, new question asked."""
    from grocery.bot import GroceryBot

    class _API:
        def __init__(self):
            self.sent = []
            self.deleted = []
            self._mid = 500

        def call_json(self, method, params=None):
            params = params or {}
            if method == "deleteMessage":
                self.deleted.append(params.get("message_id"))
                return {"ok": True}
            return {"ok": True, "result": {"message_id": params.get("message_id", 1)}}

        def send_message(self, chat_id, text, **kw):
            self._mid += 1
            self.sent.append((self._mid, text, kw.get("reply_markup")))
            return {"ok": True, "result": {"message_id": self._mid}}

        def get_chat(self, chat_id):
            return {}

        def send_document(self, *a, **k):
            return {"ok": True, "result": {"message_id": 1}}

    class _Lenta:
        id = "lenta"
        name = "Лента"

        def __init__(self):
            self.store_id = 1634

        def set_location(self, **kw):
            self.store_id = kw.get("store_id") or self.store_id

        def nearest_store(self, lat, lon, fmt="", city=None, banned_ids=None):
            for sid in (1634, 291, 293):
                if sid not in set(banned_ids or []):
                    return {"store_id": sid, "format": "hyper", "address": f"адрес {sid}",
                            "distance": 4000, "label": f"Гипер {sid}"}
            return None

        def search(self, query, limit=10, page=1, **kw):
            return [{"id": "1", "name": "Сыр", "price": 300,
                     "rating": {"average": 4.8, "count": 10}}] if page == 1 else []

        def create_cart(self, items):
            return {"url": f"https://lenta.com/basket/?share_id=s{self.store_id}"}

    api = _API()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _Lenta()}, api=api)
    p = bot.profile(1)
    p["stores"] = ["lenta"]
    p["lenta_format"] = "hyper"
    p["lenta_lat"], p["lenta_lon"] = 55.8606578, 37.5452889
    p["lenta_active_hub"] = {"store_id": 1634, "label": "Гипер 1634", "address": "адрес 1634"}
    bot.state.save_message(1, 1, "u", "Сыр")
    bot.run_purchase(1, trigger="command")
    link_mid = api.sent[0][0]
    q_mid = api.sent[-1][0]
    assert "В корзине Ленты всё есть" in api.sent[-1][1]
    api.sent.clear()
    api.deleted.clear()

    bot.handle_callback({"id": "c1", "data": "lenta_check:missing",
                         "message": {"chat": {"id": 1}, "message_id": q_mid}})
    # Previous link and question are deleted, plus the temporary "Понял..." note
    assert link_mid in api.deleted and q_mid in api.deleted
    texts = [str(e[1]) for e in api.sent]
    assert any("В корзине Ленты всё есть" in t for t in texts), texts
    # Second iteration used the next store (1634 banned -> 291); link is url-encoded via /go
    import urllib.parse as _up
    assert any("s291" in _up.unquote(t) for t in texts), texts
    # Temporary "Понял..." note is removed too
    assert any(m for m in api.deleted if m not in (q_mid, link_mid)), api.deleted
    assert [b["store_id"] for b in bot.profile(1)["lenta_banned_stores"]] == [1634]
    # And a third iteration is possible (question is pending again)
    assert (bot.pending.get(1) or {}).get("kind") == "lenta_check"


def test_infer_city_handles_address_without_comma():
    from grocery.stores.lenta import infer_city
    # The real chat address has no comma after the city -> must still resolve to Москва
    assert infer_city("Москва Ильменский проезд 14 корпус 3") == "Москва"
    assert infer_city("Москва, Ильменский проезд 14к3") == "Москва"
    assert infer_city("Санкт-Петербург, Невский 10") == "Санкт-Петербург"
    assert infer_city("ул. Ленина 5") == "Москва"
    assert infer_city("Казань, Баумана 1") == "Казань"


def test_nearest_store_banned_chain_live_fallback(monkeypatch):
    """Banned MCP hub must fall back to the next nearest store (not the same one again)."""
    from grocery.stores.lenta import LentaProvider

    stores = [
        {"id": "0293", "type": "hypermarket", "address": "Дмитровское 116Д", "latitude": 55.9016, "longitude": 37.5473},
        {"id": "0291", "type": "hypermarket", "address": "Бибиревская 10к2", "latitude": 55.8818, "longitude": 37.6030},
        {"id": "1634", "type": "hypermarket", "address": "Головинское 5к1", "latitude": 55.8402, "longitude": 37.4920},
    ]

    class FakeClient:
        def call_tool(self, tool, args):
            if tool == "storefront_resolve_store":
                if args.get("storeCode"):
                    code = int(args["storeCode"])
                    return {"data": {"hubs": [{"storeId": code, "format": "hyper", "address": "x"}]}}
                return {"data": {"hubs": [{"storeId": 1634, "format": "hyper", "address": "Головинское", "distance": 4026}]}}
            if tool == "storefront_stores_list":
                if args.get("city") == "Москва":
                    return {"data": {"total": 3, "items": stores}}
                return {"data": {"total": 0, "items": []}}
            return {"data": {}}

    lp = LentaProvider()
    lp.client = FakeClient()
    # notice: city="Москва" — with the old buggy infer_city (address w/o comma) it was the whole address
    h = lp.nearest_store(55.8607, 37.5453, fmt="hyper", city="Москва", banned_ids=[1634])
    assert h["store_id"] in (291, 293) and h["store_id"] != 1634
    # fallback also works when the passed city is unparseable garbage
    h2 = lp.nearest_store(55.8607, 37.5453, fmt="hyper", city="Москва Ильменский проезд 14 корпус 3",
                          banned_ids=[1634])
    assert h2["store_id"] != 1634


def test_restore_profile_document_deletes_oldest_bot_profile_file():
    from grocery.bot import GroceryBot

    class _API:
        def __init__(self):
            self.deleted = []
            self.sent = []

        def call_json(self, method, params=None):
            params = params or {}
            if method == "deleteMessage":
                self.deleted.append(params.get("message_id"))
            return {"ok": True}

        def get_file(self, fid):
            return {"file_path": f"docs/{fid}.yaml"}

        def download_file(self, fp):
            return b"chat_id: 1\nswitch_threshold: 4321\n"

        def send_message(self, chat_id, text, **kw):
            self.sent.append(text)
            return {"ok": True, "result": {"message_id": 900}}

        def get_chat(self, chat_id):
            return {}

    api = _API()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    # old bot-sent profile doc exists in chat
    bot.state.set_profile_ref(1, 500, "f500")
    bot.state.add_profile_doc(1, 500, "f500")
    # user forwards a fresh profile.yaml
    bot._restore_profile_document(1, {"message_id": 777}, {"file_id": "f777"})
    assert 500 in api.deleted
    assert bot.state.get_profile_ref(1)["message_id"] == 777
    assert [d["message_id"] for d in bot.state.list_profile_docs(1)] == [777]


def test_rebuild_keeps_weight_and_qty_from_original_text():
    """Regression: rebuild stored only w.name, losing '3 кг' and '10 пачек'."""
    from grocery.bot import GroceryBot
    from grocery.parsing import parse_wish

    class _API:
        def __init__(self):
            self.sent = []
            self._mid = 100

        def call_json(self, m, p=None):
            return {"ok": True, "result": {"message_id": (p or {}).get("message_id", 1)}}

        def send_message(self, chat_id, text, **kw):
            self._mid += 1
            self.sent.append((self._mid, text, kw.get("reply_markup")))
            return {"ok": True, "result": {"message_id": self._mid}}

        def get_chat(self, cid):
            return {}

        def send_document(self, *a, **k):
            return {"ok": True, "result": {"message_id": 1}}

    class _Lenta:
        id = "lenta"
        name = "Лента"

        def search(self, q, limit=10, page=1, **kw):
            if page > 1:
                return []
            ql = q.lower()
            if "картоф" in ql:
                return [{"id": "1", "name": "Картофель белый мытый, весовой", "price": 37.5,
                         "rating": {"average": 4.6, "count": 10}}]
            if "молок" in ql:
                return [{"id": "2", "name": "Молоко ультрапастеризованное СЕВЕРНАЯ ДОЛИНА 3,2%, 950г",
                         "price": 92.99, "rating": {"average": 4.8, "count": 50}}]
            return []

        def create_cart(self, items):
            return {"url": "https://lenta.com/basket/?share_id=z"}

    api = _API()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _Lenta()}, api=api)
    p = bot.profile(1)
    p["stores"] = ["lenta"]
    bot._run_with_wishes(1, [parse_wish("Картофель 3 кг"),
                             parse_wish("Молоко 10 пачек северная долина")], trigger="rebuild")
    items = {i["name"]: i["q"] for i in bot.last_cart[1]["items"]}
    assert any("Картофель" in k and q == 3 for k, q in items.items()), items
    assert any("Молоко" in k and q == 10 for k, q in items.items()), items


def test_update_manifest_skips_address_like_entry():
    from grocery.bot import GroceryBot
    from grocery.parsing import parse_wish

    class _API:
        def __init__(self):
            self.sent = []

        def call_json(self, m, p=None):
            return {"ok": True}

        def send_message(self, chat_id, text, **kw):
            self.sent.append(text)
            return {"ok": True, "result": {"message_id": 1}}

        def get_chat(self, cid):
            return {}

    bot = GroceryBot(token="x", db_path=":memory:", api=_API())
    p = bot.profile(1)
    p["address"] = "Москва Ильменский проезд 14 корпус 3"
    bot.update_manifest(1, [parse_wish("Москва Ильменский проезд 14к3"), parse_wish("Сыр пармезан")])
    manifest_items = [m["item"] for m in bot.profile(1)["manifest"]]
    assert "Сыр пармезан" in manifest_items
    assert not any("Ильменский" in x or "проезд" in x.lower() for x in manifest_items), manifest_items


class _ProbeAPI:
    def __init__(self, deleted_ids=()):
        self.deleted_ids = set(deleted_ids)
        self.sent = []
        self.deleted = []
        self._mid = 100

    def call_json(self, method, params=None):
        params = params or {}
        if method == "deleteMessage":
            self.deleted.append(params.get("message_id"))
            return {"ok": True}
        if method == "editMessageText":
            self.sent.append((params.get("message_id"), params.get("text", ""), params.get("reply_markup")))
            return {"ok": True, "result": {"message_id": params.get("message_id")}}
        if method == "setMessageReaction":
            mid = params.get("message_id")
            if mid in self.deleted_ids:
                return {"ok": False, "description": "Bad Request: message to react not found"}
            return {"ok": True, "result": True}
        return {"ok": True, "result": {"message_id": params.get("message_id", 1)}}

    def send_message(self, chat_id, text, **kw):
        self._mid += 1
        self.sent.append((self._mid, text, kw.get("reply_markup")))
        return {"ok": True, "result": {"message_id": self._mid}}

    def message_exists(self, chat_id, message_id):
        if message_id in self.deleted_ids:
            return False
        return True

    def get_chat(self, chat_id):
        return {}

    def send_document(self, *a, **k):
        return {"ok": True, "result": {"message_id": 1, "document": {"file_id": "f1"}}}


def test_prune_deleted_messages_drops_user_deleted_wish():
    from grocery.bot import GroceryBot
    from grocery.parsing import parse_wish

    api = _ProbeAPI(deleted_ids={225})
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.profile(1)
    bot.state.save_message(1, 112, "u", "Сыр пармезан")
    bot.state.save_message(1, 225, "u", "Москва Ильменский проезд 14к3")
    kept = bot._prune_deleted_messages(1, bot.state.get_messages(1))
    assert [m["message_id"] for m in kept] == [112]
    # and the DB is updated so the deleted wish never comes back
    assert [m["message_id"] for m in bot.state.get_messages(1)] == [112]


def test_reset_requires_confirmation_and_deletes_all_but_profile():
    from grocery.bot import GroceryBot
    from grocery.parsing import parse_wish

    api = _ProbeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    p = bot.profile(1)
    bot.state.set_profile_ref(1, 500, "f500")
    bot.state.add_profile_doc(1, 500, "f500")
    p["profile_message_id"] = 500
    bot.state.save_message(1, 112, "u", "Сыр пармезан")
    bot.state.add_msg_id(1, 112)
    bot.state.add_msg_id(1, 600)

    # first press: only a confirmation prompt, nothing deleted yet
    bot.handle_callback({"id": "c1", "data": "menu:reset", "message": {"chat": {"id": 1}, "message_id": 10}})
    kb_txt = "".join(str(kb) for _, _, kb in api.sent)
    assert "Удалить" in kb_txt and "Назад" in kb_txt
    assert 112 in [m["message_id"] for m in bot.state.get_messages(1)]
    assert api.deleted == []

    # confirm: user message 112 and bot message 600 deleted; profile doc 500 kept
    bot.handle_callback({"id": "c2", "data": "reset:confirm", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert 112 in api.deleted and 600 in api.deleted
    assert 500 not in api.deleted
    assert bot.state.get_messages(1) == []


def test_profile_document_caption_warns_not_to_delete():
    from grocery.bot import GroceryBot

    captured = {}

    class _API(_ProbeAPI):
        def send_document(self, chat_id, filename, content, caption=None):
            captured["caption"] = caption
            return {"ok": True, "result": {"message_id": 700, "document": {"file_id": "f700"}}}

    api = _API()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.save_profile(1, bot.profile(1))
    assert "Не удалять" in (captured.get("caption") or "")


def test_address_like_wish_is_skipped_in_run():
    from grocery.bot import GroceryBot
    from grocery.parsing import parse_messages

    api = _ProbeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    p = bot.profile(1)
    p["address"] = "Москва Ильменский проезд 14 корпус 3"
    p["stores"] = ["lenta"]
    assert bot._looks_like_address("Москва Ильменский проезд 14к3", p["address"]) is True
    assert bot._looks_like_address("Сыр пармезан", p["address"]) is False
    assert bot._looks_like_address("Картофель 3 кг", p["address"]) is False
    # rebuild-style buffer keeps the synthetic address wish -> it must be filtered out
    bot.state.save_message(1, 900012, "u", "Москва Ильменский проезд 14к3")
    bot.state.save_message(1, 900013, "u", "Сыр пармезан")
    wishes = [w for w in parse_messages(bot.state.get_messages(1)) if not w.unclear]
    kept = [w for w in wishes if not bot._looks_like_address(w.text or w.name, p["address"])]
    assert [w.name for w in kept] == ["Сыр пармезан"]


def test_llm_parse_preserves_raw_text_and_quantity():
    from grocery.bot import GroceryBot

    class _LLM:
        def parse_wishes(self, payload):
            return [
                {"name": "Картофель", "qty": 1, "unit": "шт", "source_message_id": 119},
                {"name": "Молоко северная долина", "qty": 1, "unit": "шт", "source_message_id": 124},
            ]

    class _API(_ProbeAPI):
        pass

    bot = GroceryBot(token="x", db_path=":memory:", api=_API(), llm=_LLM())
    msgs = [{"message_id": 119, "author": "u", "text": "Картофель 3 кг"},
            {"message_id": 124, "author": "u", "text": "Молоко 10 пачек северная долина"}]
    ws = bot._llm_parse(msgs)
    by_name = {w.name: w for w in ws}
    assert by_name["Картофель"].text == "Картофель 3 кг"
    assert by_name["Картофель"].weight == 3.0
    assert by_name["Молоко северная долина"].text == "Молоко 10 пачек северная долина"
    assert by_name["Молоко северная долина"].qty == 10.0


def test_reset_deletes_user_messages_of_all_authors_in_buffer():
    from grocery.bot import GroceryBot

    api = _ProbeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.state.set_profile_ref(1, 500, "f500")
    bot.state.add_profile_doc(1, 500, "f500")
    # buffer messages from two different authors, ids never registered in msg_ids
    bot.state.save_message(1, 112, "alice", "Сыр пармезан")
    bot.state.save_message(1, 342, "bob", "Стиральный порошок")
    bot.state.save_message(1, 900000, "u", "Сыр пармезан")  # synthetic, not a real chat message
    bot.state.add_msg_id(1, 600)

    bot.handle_callback({"id": "c2", "data": "reset:confirm", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert 112 in api.deleted
    assert 342 in api.deleted
    assert 600 in api.deleted
    assert 500 not in api.deleted
    assert 900000 not in api.deleted
    assert bot.state.get_messages(1) == []


def test_send_run_lists_only_missing_items_no_substitutions():
    from grocery.bot import GroceryBot
    from grocery.parsing import parse_wish

    api = _ProbeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": type("P", (), {"id": "lenta", "name": "Лента"})()}, api=api)
    bot.profile(1)["stores"] = ["lenta"]
    w_ok = parse_wish("Молоко")
    w_miss = parse_wish("Батон")
    picks = {"lenta": [{"name": "Молоко 950г", "key": bot._wish_key(w_ok), "q": 1, "price": 92.99}]}
    wants = "Проверь, какие позиции"
    import grocery.llm as _llm
    assert "ОТСУТСТВУЮТ" in _llm.LLMClient.check_cart.__doc__ if _llm.LLMClient.check_cart.__doc__ else True

    warnings = ["«Сервилат» → Колбаса: не нашли точного совпадения.",
                "Томаты «Рамм» заменены на тепличные весовые без указания сорта.",
                "Вместо газированной воды в корзине минеральная вода «Архыз Vita»."]
    bot.pending_finalize[1] = {"picks": picks, "wishes": [w_ok, w_miss], "warnings": list(warnings),
                               "llm_warnings": [], "trigger": "command", "pending_qids": set()}
    bot.providers["lenta"].create_cart = lambda items: {"url": "https://lenta/1"}
    bot._finalize_purchase(1)
    texts = [t for _, t, *_ in [(m[0], m[1]) + tuple(m[2:]) for m in api.sent]]
    joined = "\n".join(str(x) for x in texts)
    assert "Нет в корзине: Батон." in joined
    assert "Сервилат" not in joined and "заменены" not in joined and "Вместо" not in joined


def test_llm_gets_whole_candidate_pool_not_top15():
    from grocery.bot import GroceryBot
    from grocery.parsing import parse_wish

    class _Prov:
        id = "lenta"
        name = "Лента"

        def search(self, query, limit=10, page=1, **kw):
            if page != 1:
                return []
            return [{"id": i, "name": f"Молоко {i}", "price": 90 + i,
                     "rating": {"average": 4.5, "count": 10}} for i in range(50)]

        def create_cart(self, items):
            return {"url": "https://lenta/1"}

    class _LLM:
        seen = []

        def expand_queries(self, names):
            return list(names)

        def choose_candidates_batch(self, items):
            _LLM.seen.extend(len(it["candidates"]) for it in items)
            return {}

    api = _ProbeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _Prov()}, api=api, llm=_LLM())
    p = bot.profile(1)
    p["stores"] = ["lenta"]
    p["search_pool_size"] = 50
    bot.state.save_message(1, 1, "u", "молоко")
    bot.run_purchase(1, trigger="command")
    assert _LLM.seen and _LLM.seen[0] == 50


def test_llm_selection_batches_of_five_wishes():
    from grocery.bot import GroceryBot

    class _Prov:
        id = "lenta"
        name = "Лента"

        def search(self, query, limit=10, page=1, **kw):
            if page != 1:
                return []
            return [{"id": i, "name": f"{query} {i}", "price": 90 + i,
                     "rating": {"average": 4.5, "count": 10}} for i in range(12)]

        def create_cart(self, items):
            return {"url": "https://lenta/1"}

    class _LLM:
        batches = []

        def expand_queries(self, names):
            return list(names)

        def choose_candidates_batch(self, items):
            _LLM.batches.append([it["wish"] for it in items])
            return {}

    api = _ProbeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _Prov()}, api=api, llm=_LLM())
    p = bot.profile(1)
    p["stores"] = ["lenta"]
    p["search_pool_size"] = 12
    for i, name in enumerate(["молоко", "хлеб", "сыр", "яйцо", "сметана", "кефир", "творог"]):
        bot.state.save_message(1, 100 + i, "u", name)
    bot.run_purchase(1, trigger="command")
    sizes = [len(b) for b in _LLM.batches]
    assert sizes == [5, 2], sizes


def test_llm_uses_large_token_budget_and_compact_prompts():
    import grocery.llm as _llm

    class _Client(_llm.LLMClient):
        def __init__(self):
            super().__init__(base_url="http://x", api_key="k", model="m")
            self.sent = []

        def chat(self, messages, temperature=0.0, max_tokens=32768, response_format=None):
            self.sent.append({"messages": messages, "max_tokens": max_tokens})
            return '{"k1": {"index": 0, "match_pct": 90}}'

    c = _Client()
    c.choose_candidates_batch([{"key": "k1", "wish": "сыр", "store": "lenta",
                                "candidates": [{"name": "Сыр", "price": 100}]}])
    call = c.sent[-1]
    assert call["max_tokens"] == 32768
    payload = json.loads(call["messages"][1]["content"])
    cand = payload["items"][0]["candidates"][0]
    assert set(cand) == {"i", "name"}  # price dropped
    assert "store" not in payload["items"][0]
    assert "reason" not in call["messages"][0]["content"].split("Верни СТРОГО")[-1]


def test_parse_wishes_prompt_drops_unused_fields():
    import grocery.llm as _llm

    class _Client(_llm.LLMClient):
        def __init__(self):
            super().__init__(base_url="http://x", api_key="k", model="m")
            self.sys = None

        def chat(self, messages, **kw):
            self.sys = messages[0]["content"]
            return '[{"name": "сыр", "qty": 1, "unit": "шт", "source_message_id": 1}]'

    c = _Client()
    rows = c.parse_wishes([{"message_id": 1, "text": "сыр"}])
    assert rows[0]["name"] == "сыр"
    for dropped in ("position_id", "only_exact", "allow_substitute"):
        assert dropped not in c.sys


def test_llm_chat_retries_twice_then_succeeds(monkeypatch):
    import grocery.llm as _llm

    calls = {"n": 0}

    class _Resp:
        def __init__(self, payload):
            self._b = payload

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("network down")
        return _Resp(json.dumps({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}).encode())

    monkeypatch.setattr(_llm.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(_llm.time, "sleep", lambda s: None)
    c = _llm.LLMClient(base_url="http://x", api_key="k", model="m")
    assert c.chat([{"role": "user", "content": "hi"}]) == "ok"
    assert calls["n"] == 3


def test_llm_chat_gives_up_after_retries_and_does_not_retry_4xx(monkeypatch):
    import grocery.llm as _llm
    import urllib.error

    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        raise RuntimeError("always down")

    monkeypatch.setattr(_llm.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(_llm.time, "sleep", lambda s: None)
    c = _llm.LLMClient(base_url="http://x", api_key="k", model="m")
    try:
        c.chat([{"role": "user", "content": "hi"}])
        assert False, "expected LLMError"
    except _llm.LLMError:
        pass
    assert calls["n"] == 3  # 1 try + 2 retries

    calls["n"] = 0

    class _Err:
        code = 400

        def read(self):
            return b"bad request"

    def fake_400(req, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError("u", 400, "bad", {}, _Err())

    monkeypatch.setattr(_llm.urllib.request, "urlopen", fake_400)
    try:
        c.chat([{"role": "user", "content": "hi"}])
        assert False, "expected LLMError"
    except _llm.LLMError:
        pass
    assert calls["n"] == 1  # 4xx is not retried


def test_llm_chat_retries_on_empty_content(monkeypatch):
    import grocery.llm as _llm

    calls = {"n": 0}

    class _Resp:
        def __init__(self, payload):
            self._b = payload

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return _Resp(json.dumps({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}).encode())
        return _Resp(json.dumps({"choices": [{"message": {"content": "json"}, "finish_reason": "stop"}]}).encode())

    monkeypatch.setattr(_llm.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(_llm.time, "sleep", lambda s: None)
    c = _llm.LLMClient(base_url="http://x", api_key="k", model="m")
    assert c.chat([{"role": "user", "content": "hi"}]) == "json"
    assert calls["n"] == 2


def test_order_qty_capped_by_stock():
    from grocery.parsing import parse_wish
    from grocery.ranking import compute_order_qty

    w = parse_wish("Молоко 10 пачек")
    assert compute_order_qty(w, {"name": "Молоко 1л", "package": "1л", "price": 141.99}) == 10
    # promo item limited to 1 pc in this hub -> never ask for 10
    assert compute_order_qty(w, {"name": "Молоко 1л", "package": "1л", "price": 141.99, "stock": 1}) == 1
    assert compute_order_qty(w, {"name": "Молоко 1л", "package": "1л", "price": 141.99, "stock": 3}) == 3
    assert compute_order_qty(w, {"name": "Молоко 1л", "package": "1л", "price": 141.99, "stock": 0}) == 1


def test_lenta_search_keeps_stock():
    from grocery.stores.lenta import LentaProvider

    lp = LentaProvider()
    lp.set_location(store_id=293)
    lp.client = type("C", (), {"call_tool": staticmethod(lambda tool, args: {"data": {"items": [
        {"id": 1, "name": "Молоко 1л", "price": 141.99, "stock": 1},
        {"id": 2, "name": "Молоко 1л другой", "price": 99, "stock": 0},
    ]}})})()

    res = lp.search("молоко")
    assert len(res) == 1
    assert res[0]["stock"] == 1


def test_rank_candidates_drops_low_stock_with_30pct_headroom():
    from grocery.parsing import parse_wish
    from grocery.ranking import rank_candidates

    w = parse_wish("Молоко 10 пачек")
    cands = [
        {"id": 1, "name": "Молоко 1л A", "price": 100, "package": "1л", "stock": 10},
        {"id": 2, "name": "Молоко 1л B", "price": 110, "package": "1л", "stock": 12},
        {"id": 3, "name": "Молоко 1л C", "price": 120, "package": "1л", "stock": 13},
        {"id": 4, "name": "Молоко 1л D", "price": 130, "package": "1л", "stock": 44},
    ]
    ordered, _ = rank_candidates(w, cands)
    ids = [c["id"] for c in ordered]
    assert 1 not in ids and 2 not in ids      # 10 and 12 are below 13 (10 * 1.3)
    assert 3 in ids and 4 in ids


def test_rank_candidates_without_stock_keeps_items():
    from grocery.parsing import parse_wish
    from grocery.ranking import rank_candidates

    w = parse_wish("Молоко 10 пачек")
    cands = [{"id": 1, "name": "Молоко 1л", "price": 100, "package": "1л"}]
    ordered, _ = rank_candidates(w, cands)
    assert [c["id"] for c in ordered] == [1]


def test_lenta_stock_check_silent_on_ok_and_stops_after_5():
    from grocery.bot import GroceryBot

    classic = _ProbeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=classic)
    bot.profile(1)["lenta_active_hub"] = {"store_id": 293, "label": "Гипер Лента"}

    # no "оставлена как есть" message on ok
    bot.pending[1] = {"kind": "lenta_check", "wishes": []}
    bot.handle_callback({"id": "c1", "data": "lenta_check:ok", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert not any("оставлена как есть" in str(e[1]) for e in classic.sent)

    # after 5 confirmations on the same hub the bot stops asking
    for i in range(4):
        bot.pending[1] = {"kind": "lenta_check", "wishes": []}
        bot.handle_callback({"id": f"c{i}", "data": "lenta_check:ok", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["lenta_stock_ok_count"] == 5
    before = len(classic.sent)
    bot._ask_lenta_stock_check(1, [("lenta", "https://lenta/1", 2000)], [])
    assert len(classic.sent) == before  # no question anymore

    # switching the hub resets the counter and asks again
    bot.profile(1)["lenta_active_hub"] = {"store_id": 398, "label": "Гипер Лента другой"}
    bot._ask_lenta_stock_check(1, [("lenta", "https://lenta/1", 2000)], [])
    assert len(classic.sent) == before + 1
    assert "В корзине Ленты всё есть" in str(classic.sent[-1][1])


def test_lenta_default_min_cart_is_1700():
    from grocery.profile import new_profile
    from grocery.bot import GroceryBot

    p = new_profile(1)
    assert p["balance_min_cart"]["lenta"] == 1700
    assert p["balance_min_cart"]["vkusvill"] == 1200
    assert GroceryBot._default_min_cart("lenta") == 1700.0
    assert GroceryBot._default_min_cart("vkusvill") == 1200.0


def test_effective_min_cart_floor_for_lenta():
    from grocery.bot import GroceryBot

    eff = GroceryBot._effective_min_cart({"vkusvill": 1200, "lenta": 1200})
    assert eff == {"vkusvill": 1200, "lenta": 1700}
    eff2 = GroceryBot._effective_min_cart({"vkusvill": 2000, "lenta": 2500})
    assert eff2 == {"vkusvill": 2000, "lenta": 2500}
