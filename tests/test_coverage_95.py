"""Meaningful unit tests targeting uncovered edge cases and real user scenarios."""
import io
import json
import os
import time
import urllib.error
from datetime import datetime
from pathlib import Path

import pytest

from grocery.audit_log import AuditLogger
from grocery.balance import find_plan
from grocery.bot import GroceryBot
from grocery.llm import LLMClient, LLMError
from grocery.mcp_client import MCPClient, MCPError
from grocery.oauth import OAuthConfig, OAuthManager
from grocery.parsing import parse_wish, dedupe_wishes
from grocery.ranking import rank_candidates, compute_order_qty, tokenize, _tokens_match
from grocery.state import State
from grocery.stores.lenta import LentaProvider, geocode_address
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


class _FakeAPI:
    def __init__(self, edit_responses=None):
        self.sent = []
        self.edited = []
        self.deleted = []
        self.pinned = []
        self.edit_responses = list(edit_responses or [])
        self._mid = 10

    def call_json(self, method, params=None):
        params = params or {}
        if method == "sendMessage":
            self._mid += 1
            self.sent.append((params.get("chat_id"), params.get("text", ""), params.get("reply_markup")))
            return {"ok": True, "result": {"message_id": self._mid}}
        if method == "editMessageText":
            self.edited.append((params.get("chat_id"), params.get("message_id"), params.get("text", "")))
            if self.edit_responses:
                return self.edit_responses.pop(0)
            return {"ok": True, "result": {"message_id": params.get("message_id")}}
        if method == "deleteMessage":
            self.deleted.append((params.get("chat_id"), params.get("message_id")))
            return {"ok": True}
        return {"ok": True}

    def send_message(self, chat_id, text, reply_markup=None):
        self._mid += 1
        self.sent.append((chat_id, text, reply_markup))
        return {"ok": True, "result": {"message_id": self._mid}}

    def send_document(self, chat_id, filename, data, caption=None):
        self._mid += 1
        return {"ok": True, "result": {"message_id": self._mid, "document": {"file_id": f"f{self._mid}"}}}

    def pin_chat_message(self, chat_id, message_id):
        self.pinned.append((chat_id, message_id))
        return True

    def unpin_chat_message(self, *a, **k):
        return True


# ---------- audit_log.py ----------
def test_audit_logger_size_cap_prunes_oldest(tmp_path):
    al = AuditLogger(log_dir=str(tmp_path), max_days=7, max_bytes=250)
    f1 = tmp_path / "grocery-2026-12-28.jsonl"
    f2 = tmp_path / "grocery-2026-12-29.jsonl"
    f1.write_text("x" * 180, encoding="utf-8")
    f2.write_text("y" * 180, encoding="utf-8")
    now = time.time()
    os.utime(f1, (now - 100, now - 100))
    os.utime(f2, (now - 10, now - 10))
    al.prune()
    assert not f1.exists()
    assert f2.exists()


def test_audit_logger_env_dir_and_bad_dir(tmp_path, monkeypatch):
    target = tmp_path / "env_logs"
    monkeypatch.setenv("GROCERY_LOG_DIR", str(target))
    al = AuditLogger()
    assert al.log_dir == target
    al.log("evt", {"k": "v"}, chat_id=42, run_id="r1")
    files = list(target.glob("grocery-*.jsonl"))
    assert len(files) == 1
    rec = json.loads(files[0].read_text(encoding="utf-8").strip())
    assert rec["event"] == "evt" and rec["chat_id"] == 42 and rec["run_id"] == "r1"

    # Non-existent dir prune is a safe no-op
    missing = AuditLogger(log_dir=str(tmp_path / "nope"))
    missing.prune()


# ---------- balance.py ----------
def test_balance_handles_empty_and_unreachable():
    plan, active, sums = find_plan(["a", "b"], {"a": {}, "b": {}}, {"a": 100, "b": 100}, ["a", "b"])
    assert plan is None
    assert active == [] or isinstance(active, list)


# ---------- mcp_client.py ----------
def test_mcp_client_retries_on_429_and_unwraps_sse(monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=30):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests",
                {"Retry-After": "0"}, io.BytesIO(b'{"error":"rate limit"}')
            )
        return _Resp('data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n', headers={"Mcp-Session-Id": "sid-1"})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("time.sleep", lambda *a: None)
    mc = MCPClient("https://example.test/mcp")
    res = mc._raw({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert calls["n"] == 2
    assert mc._session_id == "sid-1"
    assert res["result"]["ok"] is True


def test_mcp_client_raises_on_non_429_and_bad_json(monkeypatch):
    def fake_500(req, timeout=30):
        raise urllib.error.HTTPError(req.full_url, 500, "ISE", {}, io.BytesIO(b"boom"))

    monkeypatch.setattr("urllib.request.urlopen", fake_500)
    mc = MCPClient("https://example.test/mcp")
    with pytest.raises(MCPError, match="HTTP 500"):
        mc._raw({"jsonrpc": "2.0", "id": 1, "method": "ping"})

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30: _Resp("not json at all"))
    with pytest.raises(MCPError, match="Bad JSON"):
        mc._raw({"jsonrpc": "2.0", "id": 1, "method": "ping"})


# ---------- llm.py ----------
def test_llm_chat_logs_and_handles_errors(tmp_path, monkeypatch):
    al = AuditLogger(log_dir=str(tmp_path))
    client = LLMClient(api_key="", audit=al)
    with pytest.raises(LLMError, match="not set"):
        client.chat([{"role": "user", "content": "hi"}])

    client2 = LLMClient(api_key="k", audit=al)

    def fake_http_err(req, timeout=60):
        raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"gw"))

    monkeypatch.setattr("urllib.request.urlopen", fake_http_err)
    with pytest.raises(LLMError, match="HTTP 502"):
        client2.chat([{"role": "user", "content": "hi"}])

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=60: _Resp(json.dumps({"bad": True})))
    with pytest.raises(LLMError, match="unexpected response"):
        client2.chat([{"role": "user", "content": "hi"}])

    # Fence-wrapped JSON and dict-wrapped array in expand_queries
    monkeypatch.setattr(client2, "chat", lambda *a, **k: '```json\n{"queries": ["молоко", "сыр"]}\n```')
    assert client2.expand_queries(["молоко", "сыр"]) == ["молоко", "сыр"]

    # Non-dict review_cart raises LLMError
    monkeypatch.setattr(client2, "chat", lambda *a, **k: '["not", "dict"]')
    with pytest.raises(LLMError, match="expected object"):
        client2.review_cart(["сыр"], [{"index": 1, "name": "Сыр"}])


# ---------- ranking.py ----------
def test_ranking_edge_cases():
    # Empty query / empty candidate name
    assert rank_candidates(parse_wish(""), [{"id": "1", "name": "", "price": 10}])[0][0]["id"] == "1"
    # Forbidden manifest item filtered out
    w = parse_wish("молоко")
    ordered, tier = rank_candidates(
        w,
        [{"id": "1", "name": "Молоко Простоквашино", "price": 100}],
        [{"item": "простоквашино", "level": "forbidden"}],
    )
    assert ordered == [] and tier == 5
    # Tier 2 / 3 / 4 coverage: head far in name, partial match, unrelated
    ordered_t2, t2 = rank_candidates(parse_wish("бульмени"), [{"id": "b", "name": "Ассорти вкусное пельмени горячая штучка бульмени", "price": 200}])
    assert ordered_t2 and t2 == 2
    ordered_t3, t3 = rank_candidates(parse_wish("сыр чеддер"), [{"id": "s", "name": "Продукт белковый с ароматом сыр", "price": 100}])
    assert ordered_t3 and t3 in (2, 3)
    ordered_t4, t4 = rank_candidates(parse_wish("мандарины"), [{"id": "l", "name": "Лимонад сладкий мандариновый", "price": 90}])
    assert ordered_t4 and t4 == 4
    # Max price filters out expensive items
    w_p = parse_wish("молоко до 80 руб")
    ordered2, _ = rank_candidates(w_p, [{"id": "1", "name": "Молоко", "price": 120}])
    assert ordered2 == []
    # Package-based quantity computation (e.g. 2 кг in 500г packs -> 4 packs)
    w_kg = parse_wish("крупа 2 кг")
    assert compute_order_qty(w_kg, {"package": "500г", "name": "Крупа"}) == 4
    # Synonym match: ножки <-> голень
    assert _tokens_match("ножки", "голень") is True
    # Brand token preserved
    assert tokenize("Молоко «Домик» 3,2%")[:2] == ["молоко", "домик"]


# ---------- bot.py edge cases ----------
def test_render_edit_failure_deletes_old_menu_before_resending():
    api = _FakeAPI(edit_responses=[{"ok": False, "description": "message can't be edited"}])
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.show_menu(1)
    first_mid = bot._last_menu_msg[1]
    bot.show_menu(1, edit_message_id=first_mid)
    assert (1, first_mid) in api.deleted
    assert bot._last_menu_msg[1] != first_mid


def test_handle_update_ignores_empty_and_bot_messages():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.handle_update({})
    bot.handle_update({"message": {"chat": {"id": 1}, "from": {"is_bot": True}, "text": "hi"}})
    assert bot.state.get_messages(1) == []


def test_setup_step_numeric_fields_handle_invalid_input_gracefully():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    for kind in ("threshold", "diff", "balance:vkusvill"):
        bot.setup_state[1] = {"kind": kind, "step": "value", "menu_mid": 10}
        bot.handle_setup_step(1, {"message_id": 99}, "not_a_number")
    assert bot.profile(1)["switch_threshold"] == 3000


def test_vk_start_login_error_is_shown_cleanly():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)

    def boom(_cid):
        raise RuntimeError("no creds")

    bot.oauth.start_auth = boom
    bot._vk_start_login(1, edit_message_id=10)
    assert any("Не удалось начать вход" in t for _, _, t in api.edited)


def test_preflight_runs_llm_review_and_replaces_wrong_vv_item():
    api = _FakeAPI()

    class _VV:
        id = "vkusvill"
        name = "ВкусВилл"

        def search(self, query, page=1, limit=10):
            if page > 1:
                return []
            if "репчатый быстрозамороженный" in query.lower():
                return [{"id": "good", "name": "Лук репчатый быстрозамороженный", "price": 95, "url": "https://vv/good", "rating": {"average": 4.9, "count": 500}}]
            return [{"id": "bad", "name": "Лепешки с луком", "price": 245, "url": "https://vv/bad", "rating": {"average": 4.8, "count": 100}}]

    class _LLM:
        def expand_queries(self, wishes):
            return ["лук замороженный"]

        def review_cart(self, wishes, cart):
            if "Лепешки" in cart[0]["name"]:
                return {"ok": False, "replacements": [{"index": 1, "query": "лук репчатый быстрозамороженный", "reason": "лепёшка вместо лука"}]}
            return {"ok": True, "replacements": []}

    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": _VV()}, api=api, llm=_LLM())
    bot.state.save_message(1, 1, "u", "Лук замороженный")
    txt = bot.run_preflight(1, run_date="2026-12-30")
    assert txt is not None
    assert "Лук репчатый быстрозамороженный" in txt
    assert "Лепешки" not in txt


def test_lenta_geocode_handles_network_error(monkeypatch):
    def boom(*a, **k):
        raise OSError("offline")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    assert geocode_address("Москва") is None


def test_telegram_api_call_handles_http_error_json(monkeypatch):
    def fake_err(req, timeout=30):
        raise urllib.error.HTTPError(req.full_url, 400, "Bad", {}, io.BytesIO(b'{"ok":false,"description":"bad"}'))

    monkeypatch.setattr("urllib.request.urlopen", fake_err)
    api = TelegramAPI("tok")
    assert api.call("getMe")["ok"] is False
    assert api.call_json("sendMessage", {"chat_id": 1, "text": "x"})["ok"] is False


def test_bot_now_for_chat_uses_timezone_and_handles_invalid():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    assert isinstance(bot._now_for_chat({"timezone": "Europe/Moscow"}), datetime)
    assert isinstance(bot._now_for_chat({"timezone": "No/Such_Zone"}), datetime)


def test_bot_oauth_accept_code_and_set_state():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot._set_oauth_state(1, {"client_id": "cid"})
    assert bot.profile(1)["oauth"]["client_id"] == "cid"
    assert bot._oauth_accept_code(1, "   ") != ""


def test_bot_send_run_empty_and_multiple_links():
    api = _FakeAPI()

    class _P:
        name = "Лента"

    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _P()}, api=api)
    bot.send_run(1, [], [], "A", 0.0, "command")
    assert "не создана" in api.sent[-1][1]
    bot.send_run(1, [("lenta", "https://lenta/1", 1234.0)], ["warn1"], "B", 1234.0, "command")
    assert "Лента: 1234 ₽" in api.sent[-1][1] and "warn1" in api.sent[-1][1]


def test_bot_setup_diff_and_schedule_text_paths():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.setup_state[1] = {"step": "input:diff", "menu_msg": 10}
    bot.handle_setup_step(1, {"message_id": 99}, "450")
    assert bot.profile(1)["balance_diff_threshold"] == 450.0
    bot.setup_state[1] = {"step": "input:schedule", "menu_msg": 10}
    bot.handle_setup_step(1, {"message_id": 99}, "вт чт 18:00")
    assert bot.profile(1)["schedule"]["time"] == "18:00"
    bot.setup_state[1] = {"step": "input:manifest_boost", "menu_msg": 10}
    bot.handle_setup_step(1, {"message_id": 99}, "сыр")
    assert any(m["item"] == "сыр" and m["level"] == "boosted" for m in bot.profile(1)["manifest"])
    bot.setup_state[1] = {"step": "input:manifest_forbid", "menu_msg": 10}
    bot.handle_setup_step(1, {"message_id": 99}, "сыр")
    assert any(m["item"] == "сыр" and m["level"] == "forbidden" for m in bot.profile(1)["manifest"])
    # Also invalid numbers stay safe
    for kind in ("threshold", "diff", "balance:vkusvill"):
        bot.setup_state[1] = {"step": f"input:{kind}", "menu_msg": 10}
        bot.handle_setup_step(1, {"message_id": 99}, "abc")
    assert bot.profile(1)["switch_threshold"] == 3000


def test_bot_question_card_edge_cases():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    # Unknown qid simply deletes the stale card message
    bot._handle_question_action(1, 55, "missing_qid", "yes")
    assert (1, 55) in api.deleted
    # Pressing "Замена" when alternatives are empty closes the card cleanly
    bot.pending_questions[1] = {"q1": {"key": "k", "wish_name": "сыр", "chosen_name": "Сыр А", "alternatives": []}}
    bot._handle_question_action(1, 56, "q1", "alt")
    assert (1, 56) in api.deleted


def test_bot_finalize_empty_picks_and_no_links():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.pending_finalize[1] = {"picks": {"lenta": []}, "wishes": [], "warnings": [], "trigger": "command", "pending_qids": set()}
    bot._finalize_purchase(1)
    assert any("корзина пуста" in t for _, t, _ in api.sent)


def test_bot_finalize_handles_provider_create_cart_error():
    api = _FakeAPI()

    class _BadProv:
        id = "lenta"
        name = "Лента"

        def create_cart(self, items):
            raise RuntimeError("mcp down")

    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _BadProv()}, api=api)
    bot.pending_finalize[1] = {
        "picks": {"lenta": [{"id": "1", "q": 1, "name": "Сыр", "price": 100, "key": "k"}]},
        "wishes": [],
        "warnings": [],
        "trigger": "command",
        "pending_qids": set(),
    }
    bot._finalize_purchase(1)
    assert any("ошибка корзины" in t for _, t, _ in api.sent)


def test_llm_json_fallback_brace_extraction_and_error():
    client = LLMClient(api_key="k")
    assert client._json('prefix {"ok": true} suffix') == {"ok": True}
    assert client._json('prefix [1, 2] suffix') == [1, 2]
    with pytest.raises(LLMError):
        client._json("no json here at all")


def test_bot_main_exits_without_token(monkeypatch):
    from grocery import bot as bot_mod
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exc:
        bot_mod.main()
    assert exc.value.code == 2


def test_bot_handle_update_group_saves_wish_and_edit_updates():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.handle_update({
        "update_id": 1,
        "message": {"message_id": 10, "chat": {"id": -100, "type": "supergroup"}, "from": {"username": "u"}, "text": "молоко"},
    })
    assert len(bot.state.get_messages(-100)) == 1
    bot.handle_update({
        "update_id": 2,
        "edited_message": {"message_id": 10, "chat": {"id": -100, "type": "supergroup"}, "from": {"username": "u"}, "text": "молоко 2л"},
    })
    assert bot.state.get_messages(-100)[0]["text"] == "молоко 2л"


def test_bot_run_purchase_no_messages_is_silent():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.run_purchase(1, trigger="command")
    assert api.sent == []


def test_bot_run_purchase_llm_expand_failure_falls_back_cleanly():
    api = _FakeAPI()

    class _P:
        id = "lenta"
        name = "Лента"

        def search(self, query, page=1, limit=10):
            return [{"id": "1", "name": "Молоко", "price": 100, "rating": {"average": 4.9, "count": 100}}] if page == 1 else []

        def create_cart(self, items):
            return {"url": "https://lenta/1"}

    class _BadLLM:
        def expand_queries(self, wishes):
            raise RuntimeError("llm timeout")

        def review_cart(self, wishes, cart):
            raise RuntimeError("llm timeout")

    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _P()}, api=api, llm=_BadLLM())
    bot.profile(1)["stores"] = ["lenta"]
    bot.state.save_message(1, 1, "u", "молоко")
    bot.run_purchase(1, trigger="command")
    assert any("Лента: 100 ₽" in t for _, t, _ in api.sent)


def test_bot_run_purchase_mode_b_single_store_and_401_fallback():
    api = _FakeAPI()

    class _VV:
        id = "vkusvill"
        name = "ВкусВилл"

        def search(self, query, page=1, limit=10):
            raise RuntimeError("HTTP 401 unauthorized")

        def create_cart(self, items):
            return {"url": "https://vv/1"}

    class _LN:
        id = "lenta"
        name = "Лента"

        def search(self, query, page=1, limit=10):
            return [{"id": "1", "name": "Сыр Пармезан", "price": 500, "rating": {"average": 4.9, "count": 100}}] if page == 1 else []

        def create_cart(self, items):
            return {"url": "https://lenta/1"}

    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": _VV(), "lenta": _LN()}, api=api)
    bot.state.save_message(1, 1, "u", "Сыр пармезан")
    bot.run_purchase(1, trigger="command")
    assert any("401" in t for _, t, _ in api.sent)


def test_bot_preflight_handles_empty_wishes_and_llm_error():
    api = _FakeAPI()

    class _VV:
        id = "vkusvill"
        name = "ВкусВилл"

        def search(self, query, page=1, limit=10):
            return [{"id": "1", "name": "Сыр", "price": 300, "url": "https://vv/1"}] if page == 1 else []

    class _BadLLM:
        def expand_queries(self, wishes):
            raise RuntimeError("boom")

        def review_cart(self, wishes, cart):
            raise RuntimeError("boom")

    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": _VV()}, api=api, llm=_BadLLM())
    bot.state.save_message(1, 1, "u", "   ")
    assert bot.run_preflight(1, run_date="2026-12-30") is None
    bot.state.save_message(1, 2, "u", "сыр")
    txt = bot.run_preflight(1, run_date="2026-12-30")
    assert txt and "Сыр" in txt


def test_bot_cmd_manifest_and_address_and_accounts():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.show_manifest(1)
    bot.show_address(1)
    bot.show_accounts(1)
    assert len(api.sent) + len(api.edited) >= 3


def test_bot_menu_callbacks_for_all_settings():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    for act in ("stores", "priority", "threshold", "diff", "balance", "triggers", "questions", "manifest", "address", "accounts", "settings", "help"):
        bot.handle_callback({"id": "c", "data": f"menu:{act}", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert len(api.edited) >= 12


def test_oauth_manager_missing_creds_and_bad_state():
    oa = OAuthManager(OAuthConfig(), get_state=lambda cid: {}, set_state=lambda cid, st: None)
    with pytest.raises(Exception):
        oa.start_auth(1)
    assert oa.load_tokens(1) is None
    assert oa.is_authorized(1) is False
    assert oa.refresh(1) is None


def test_default_profile_forbids_365_dney():
    from grocery.profile import new_profile, from_yaml, to_yaml, REMOVED_PROFILE_KEYS
    p = new_profile(1)
    # 365 дней is enforced via manifest only (blacklist_brands was a duplicate and is removed)
    assert "blacklist_brands" not in p
    assert any(m["item"] == "365 дней" and m["level"] == "forbidden" for m in p["manifest"])
    # Old profiles with legacy keys are cleaned on load and on save
    legacy_yaml = to_yaml(p) + "\nblacklist_brands:\n- 365 дней\nhistory_window_days: 7\npreferred_brands: []\n"
    loaded = from_yaml(legacy_yaml)
    for k in REMOVED_PROFILE_KEYS:
        assert k not in loaded, k
    saved = to_yaml({**p, "history_window_days": 7, "blacklist_brands": ["x"]})
    assert "history_window_days" not in saved and "blacklist_brands" not in saved
    # Ranking filters out 365 дней by default
    w = parse_wish("молоко")
    cands = [
        {"id": "1", "name": "Молоко 365 дней 3,2%, 900мл", "price": 69, "rating": {"average": 4.9, "count": 999}},
        {"id": "2", "name": "Молоко Северная Долина 3,2%, 900мл", "price": 89, "rating": {"average": 4.7, "count": 200}},
    ]
    ordered, tier = rank_candidates(w, cands, p["manifest"])
    assert len(ordered) == 1 and ordered[0]["id"] == "2" and tier == 0


def test_lenta_provider_set_location_and_format():
    lp = LentaProvider()
    lp.set_location(store_id="1234", latitude=55.7, longitude=37.6)
    assert lp.store_id == "1234"
    assert lp.latitude == 55.7


def test_parsing_edge_cases_and_dedupe_sum():
    w = parse_wish("молоко 500 г")
    assert w.weight == 0.5 and w.weight_unit == "кг"
    w_l = parse_wish("сок 250 мл")
    assert w_l.weight == 0.25 and w_l.weight_unit == "л"
    w_exact = parse_wish("сыр только это")
    assert w_exact.only_exact is True and w_exact.allow_substitute is False
    ded = dedupe_wishes([parse_wish("хлеб 1 шт"), parse_wish("хлеб 2 шт")], policy="sum")
    assert len(ded) == 1 and ded[0].qty == 3.0


def test_state_run_recording_and_clear(tmp_path):
    st = State(str(tmp_path / "test.sqlite"))
    st.save_message(1, 1, "u", "сыр")
    assert len(st.get_messages(1)) == 1
    st.add_run(1, "command", "done", "A", 100.0, ["https://x"], ["w"])
    st.clear_messages(1)
    assert st.get_messages(1) == []


def test_bot_oauth_callback_fallback_and_lenta_format_screen():
    api = _FakeAPI()

    class _LN:
        id = "lenta"
        name = "Лента"

        def set_location(self, **kw):
            pass

    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _LN()}, api=api)
    bot.profile(1)["address"] = "Москва, Тверская 1"
    # Lenta delivery screen shows address + format buttons (no concrete store picker)
    bot.show_address(1)
    kb = api.sent[-1][2] if api.sent else api.edited[-1][2]
    cbs = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
    assert "lenta_fmt:hyper" in cbs and "lenta_fmt:super" in cbs
    assert not any(cb.startswith("addr:pick_lenta") for cb in cbs)
    bot.handle_callback({"id": "c1", "data": "lenta_fmt:hyper", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["lenta_format"] == "hyper"
    assert "lenta_store_id" not in bot.profile(1)

    # _oauth_accept_code with full redirect URL missing state -> error text
    msg = bot._oauth_accept_code(1, "https://157-228-141-19.nip.io/callback?code=abc&state=bad")
    assert isinstance(msg, str) and msg


def test_bot_run_purchase_mode_b_multi_store_exclusion_and_missing():
    api = _FakeAPI()

    class _Store:
        def __init__(self, sid, name, db):
            self.id = sid
            self.name = name
            self.db = db

        def search(self, query, page=1, limit=10):
            if page > 1:
                return []
            for k, v in self.db.items():
                if k in query.lower():
                    return v
            return []

        def create_cart(self, items):
            return {"url": f"https://{self.id}.example/cart"}

    vv = _Store("vkusvill", "ВкусВилл", {
        "говядина": [{"id": "v1", "name": "Говядина вырезка", "price": 2000, "rating": {"average": 4.9, "count": 500}}],
        "сыр": [{"id": "v2", "name": "Сыр Пармезан", "price": 1800, "rating": {"average": 4.9, "count": 500}}],
    })
    ln = _Store("lenta", "Лента", {
        "говядина": [{"id": "l1", "name": "Говядина вырезка", "price": 1500, "rating": {"average": 4.8, "count": 400}}],
        "сыр": [{"id": "l2", "name": "Сыр Пармезан", "price": 1700, "rating": {"average": 4.8, "count": 400}}],
    })
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    bot.state.save_message(1, 1, "u", "говядина")
    bot.state.save_message(1, 2, "u", "сыр")
    bot.run_purchase(1, trigger="command")
    assert any("₽ —" in t for _, t, _ in api.sent)


def test_bot_handle_setup_address_saves_and_shows_format(monkeypatch):
    api = _FakeAPI()

    class _LN:
        id = "lenta"
        name = "Лента"

        def set_location(self, **kw):
            pass

    monkeypatch.setattr("grocery.bot.geocode_address", lambda addr: (55.75, 37.60))
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _LN()}, api=api)
    bot.setup_state[1] = {"step": "input:address", "menu_msg": 10}
    bot.handle_setup_step(1, {"message_id": 99}, "Москва, Арбат 10")
    assert bot.profile(1)["address"] == "Москва, Арбат 10"
    # No concrete store is chosen; the screen offers Гипер/Супер format
    assert "lenta_store_id" not in bot.profile(1)
    assert any("Формат магазина" in t for _, t, _ in api.sent) or any("Формат магазина" in (e[2] if len(e) > 2 else "") for e in api.edited)


def test_llm_chat_success_logs_audit_record(tmp_path, monkeypatch):
    al = AuditLogger(log_dir=str(tmp_path))
    client = LLMClient(api_key="k", audit=al)
    payload = {
        "choices": [{"message": {"content": '{"ok": true, "replacements": []}'}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=60: _Resp(json.dumps(payload)))
    out = client.review_cart(["сыр"], [{"index": 1, "wish": "сыр", "name": "Сыр Пармезан"}])
    assert out == {"ok": True, "replacements": []}
    files = list(tmp_path.glob("grocery-*.jsonl"))
    assert len(files) == 1
    data = files[0].read_text(encoding="utf-8")
    assert "llm_call" in data and "finish_reason" in data


def test_mcp_client_call_tool_and_error(monkeypatch):
    mc = MCPClient("https://example.test/mcp")
    mc._initialized = True
    monkeypatch.setattr(mc, "_request", lambda m, p=None: {"content": [{"type": "text", "text": '{"items": [1]}'}]})
    assert mc.call_tool("search", {"q": "сыр"}) == {"items": [1]}
    monkeypatch.setattr(mc, "_request", lambda m, p=None: {"content": [{"type": "text", "text": "plain text"}]})
    assert mc.call_tool("echo", {})["text"] == "plain text"
    mc2 = MCPClient("https://example.test/mcp")
    monkeypatch.setattr(mc2, "_raw", lambda payload: {"error": {"code": -1, "message": "fail"}})
    with pytest.raises(MCPError, match="fail"):
        mc2._request("tools/list")


def test_bot_poll_forever_single_iteration_and_keyboard_interrupt():
    class _StopAPI(_FakeAPI):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def get_updates(self, offset=None, timeout=25):
            self.calls += 1
            if self.calls == 1:
                return [{"update_id": 1, "message": {"message_id": 1, "chat": {"id": 1, "type": "private"}, "from": {"username": "u"}, "text": "/menu"}}]
            raise KeyboardInterrupt()

    api = _StopAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    with pytest.raises(KeyboardInterrupt):
        bot.poll_forever()
    assert bot._offset == 2


def test_audit_logger_default_dir_and_bad_os_errors(monkeypatch, tmp_path):
    monkeypatch.delenv("GROCERY_LOG_DIR", raising=False)
    monkeypatch.setattr("os.path.isdir", lambda p: False)
    al = AuditLogger()
    assert al.log_dir == Path("logs")
    # Simulate unreadable file during prune / write
    al2 = AuditLogger(log_dir=str(tmp_path))
    fp = tmp_path / "grocery-2026-12-30.jsonl"
    fp.write_text("ok\n", encoding="utf-8")
    monkeypatch.setattr(Path, "unlink", lambda self: (_ for _ in ()).throw(OSError("perm")))
    al2.max_bytes = 0
    al2.prune()  # must not raise


def test_lenta_provider_resolve_hubs_handles_empty_and_errors(monkeypatch):
    lp = LentaProvider()
    monkeypatch.setattr(lp.client, "call_tool", lambda *a, **k: {"stores": []})
    assert lp.resolve_hubs(55.75, 37.61) == []
    monkeypatch.setattr(lp.client, "call_tool", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    with pytest.raises(RuntimeError, match="down"):
        lp.resolve_hubs(55.75, 37.61)


def test_llm_expand_and_review_edge_cases(monkeypatch):
    client = LLMClient(api_key="k")
    assert client.expand_queries([]) == []
    assert client.review_cart([], []) == {"ok": True, "replacements": []}
    monkeypatch.setattr(client, "chat", lambda *a, **k: json.dumps({"ok": True, "replacements": "not-a-list"}))
    assert client.review_cart(["сыр"], [{"index": 1, "name": "Сыр"}]) == {"ok": True, "replacements": []}
    monkeypatch.setattr(client, "chat", lambda *a, **k: json.dumps({"ok": True, "replacements": ["bad", {"index": 0, "query": "x"}]}))
    assert client.review_cart(["сыр"], [{"index": 1, "name": "Сыр"}]) == {"ok": True, "replacements": []}


def test_bot_callbacks_lenta_hub_and_auth_and_choose():
    api = _FakeAPI()

    class _P:
        def __init__(self, sid, name):
            self.id = sid
            self.name = name

        def create_cart(self, items):
            return {"url": f"https://{self.id}.example/cart"}

        def set_location(self, **kw):
            pass

    vv, ln = _P("vkusvill", "ВкусВилл"), _P("lenta", "Лента")
    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": vv, "lenta": ln}, api=api)
    bot.handle_callback({"id": "c1", "data": "lenta_fmt:super", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["lenta_format"] == "super"
    assert "lenta_store_id" not in bot.profile(1)

    bot.pending[1] = {"kind": "choose", "trigger": "command", "picks": {"lenta": [{"id": "1", "q": 1, "name": "Сыр", "price": 100}]}, "totals": {"lenta": 100}, "mode": "A", "S": 100, "missing": {}}
    bot.handle_callback({"id": "c2", "data": "choose:lenta", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert any("Лента" in t for _, t, _ in api.sent)


def test_bot_poll_forever_recovers_from_update_error(monkeypatch):
    monkeypatch.setattr("grocery.bot.time.sleep", lambda *a: None)

    class _FlakyAPI(_FakeAPI):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def get_updates(self, offset=None, timeout=25):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient net err")
            raise KeyboardInterrupt()

    bot = GroceryBot(token="x", db_path=":memory:", api=_FlakyAPI())
    with pytest.raises(KeyboardInterrupt):
        bot.poll_forever()


def test_llm_preflight_expand_and_review_json_paths(monkeypatch):
    client = LLMClient(api_key="k")
    # _json handles nested fences and plain list/dict
    assert client._json("```json\n[1, 2, 3]\n```") == [1, 2, 3]
    monkeypatch.setattr(client, "chat", lambda *a, **k: json.dumps(["молоко"]))
    assert client.expand_queries(["молоко"]) == ["молоко"]
    monkeypatch.setattr(client, "chat", lambda *a, **k: json.dumps({"ok": True, "replacements": [{"index": 1, "query": "молоко 3.2", "reason": "жирность"}]}))
    res = client.review_cart(["молоко"], [{"index": 1, "name": "Молоко"}])
    assert res["ok"] is False and len(res["replacements"]) == 1


def test_bot_manifest_and_settings_edge_callbacks():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.set_manifest_item(1, "кефир", "normal")
    bot.handle_callback({"id": "c1", "data": "man:edit", "message": {"chat": {"id": 1}, "message_id": 10}})
    bot.handle_callback({"id": "c2", "data": "man:del:0", "message": {"chat": {"id": 1}, "message_id": 10}})
    # Deleting index 0 removes the first item (default 365 дней)
    assert len(bot.profile(1)["manifest"]) == 1


def test_bot_menu_text_and_pagination_and_search_pool_edges():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    # 15 items in manifest -> pagination buttons appear
    for i in range(15):
        bot.set_manifest_item(1, f"товар_{i}", "normal")
    bot.show_manifest_edit(1, page=0)
    bot.show_manifest_edit(1, page=1)
    assert len(api.sent) + len(api.edited) >= 2
    # _search_pool deduplicates and stops when empty page returned
    class _PagedProv:
        def search(self, query, page=1, limit=10):
            if page == 1:
                return [{"id": "1", "name": "А"}, {"id": "1", "name": "А"}, {"id": "2", "name": "Б"}]
            return []
    res = bot._search_pool(_PagedProv(), "а", pool=50)
    assert len(res) == 2
    # address screen works even without coordinates / geocoder
    bot.profile(1)["address"] = "Неизвестный адрес"
    bot.profile(1).pop("lenta_lat", None)
    bot.profile(1).pop("lenta_lon", None)
    bot.show_address(1)
    assert any("Лента — доставка" in t for _, t, _ in api.sent) or any("Лента — доставка" in (e[2] or "") for e in api.edited)


def test_bot_preflight_review_empty_and_no_change():
    api = _FakeAPI()

    class _VV:
        id = "vkusvill"
        name = "ВкусВилл"

        def search(self, query, page=1, limit=10):
            return [{"id": "1", "name": "Сыр", "price": 300, "url": "https://vv/1", "rating": {"average": 4.9, "count": 100}}] if page == 1 else []

    class _NoChangeLLM:
        def expand_queries(self, wishes):
            return ["сыр"]

        def review_cart(self, wishes, cart):
            return {"ok": False, "replacements": [{"index": 1, "query": "сыр", "reason": "same"}]}

    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": _VV()}, api=api, llm=_NoChangeLLM())
    bot.state.save_message(1, 1, "u", "сыр")
    txt = bot.run_preflight(1, run_date="2026-12-30")
    assert txt and "Сыр" in txt


def test_bot_cmd_priority_and_stores_and_questions_callbacks():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.handle_callback({"id": "c1", "data": "prio:lenta", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["store_priority"][0] == "lenta"
    bot.handle_callback({"id": "c2", "data": "qlevel:important", "message": {"chat": {"id": 1}, "message_id": 10}})
    bot.handle_callback({"id": "c3", "data": "store:toggle:lenta", "message": {"chat": {"id": 1}, "message_id": 10}})
    bot.handle_callback({"id": "c4", "data": "acc:vk_help", "message": {"chat": {"id": 1}, "message_id": 10}})
    bot.handle_callback({"id": "c5", "data": "acc:refresh", "message": {"chat": {"id": 1}, "message_id": 10}})
    bot.handle_callback({"id": "c6", "data": "acc:vk_logout", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert len(api.edited) >= 3


def test_bot_main_with_token_and_callback_disabled(monkeypatch):
    from grocery import bot as bot_mod
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy")
    monkeypatch.setenv("VKUSVILL_CALLBACK_DISABLE", "1")
    monkeypatch.setattr(bot_mod.GroceryBot, "poll_forever", lambda self: None)
    monkeypatch.setattr(bot_mod.TelegramAPI, "set_my_commands", lambda self, cmds: None)
    bot_mod.main()


def test_save_profile_does_not_pin_message():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    p = bot.profile(1)
    p["switch_threshold"] = 4500
    bot.save_profile(1, p)
    assert api.pinned == []
    assert p["profile_message_id"] is not None
    # Profile reference is remembered locally in SQLite so it survives restart without pinning
    ref = bot.state.get_profile_ref(1)
    assert ref and ref["message_id"] == p["profile_message_id"]
    assert ref["file_id"] == p["profile_file_id"]


def test_profile_restores_from_sqlite_ref_without_pin():
    api = _FakeAPI()
    yaml_doc = "chat_id: 1\nswitch_threshold: 7777\noauth:\n  tokens:\n    access_token: tok123\n"
    api.get_file = lambda fid: {"file_path": f"docs/{fid}.yaml"}
    api.download_file = lambda fp: yaml_doc.encode("utf-8")

    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.state.set_profile_ref(1, 42, "file42")
    loaded = bot.load_profile(1)
    assert loaded["switch_threshold"] == 7777
    assert loaded["profile_message_id"] == 42
    assert loaded["profile_file_id"] == "file42"
    assert loaded["oauth"]["tokens"]["access_token"] == "tok123"


def test_profile_ref_falls_back_to_pinned_document():
    api = _FakeAPI()
    yaml_doc = "chat_id: 1\nswitch_threshold: 3210\n"
    api.get_chat = lambda cid: {"pinned_message": {"message_id": 77, "document": {"file_id": "fp77"}}}
    api.get_file = lambda fid: {"file_path": f"docs/{fid}.yaml"}
    api.download_file = lambda fp: yaml_doc.encode("utf-8")
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    loaded = bot.load_profile(1)
    assert loaded["switch_threshold"] == 3210
    assert bot.state.get_profile_ref(1) == {"message_id": 77, "file_id": "fp77"}


def test_lenta_resolve_hubs_returns_5_super_and_2_hyper(monkeypatch):
    from grocery.stores.lenta import haversine_m, infer_city
    assert infer_city("Москва, Тверская 1") == "Москва"
    assert infer_city("Санкт-Петербург, Невский 10") == "Санкт-Петербург"
    assert infer_city("ул. Ленина 5") == "Москва"
    assert haversine_m(55.75, 37.61, 55.75, 37.61) == 0.0

    lp = LentaProvider()
    supers = [
        {"id": str(100 + i), "type": "supermarket", "address": f"ул. Супер {i}", "latitude": 55.75 + i * 0.01, "longitude": 37.61}
        for i in range(7)
    ]
    hypers = [
        {"id": str(200 + i), "type": "hypermarket", "address": f"ул. Гипер {i}", "latitude": 55.75 + i * 0.02, "longitude": 37.61}
        for i in range(4)
    ]

    def fake_call(tool, args):
        if tool == "storefront_stores_list":
            if args.get("query") == "supermarket":
                return {"data": {"total": len(supers), "items": supers}}
            if args.get("query") == "hypermarket":
                return {"data": {"total": len(hypers), "items": hypers}}
        if tool == "storefront_resolve_store":
            code = int(args["storeCode"])
            fmt = "super" if code < 200 else "hyper"
            return {"data": {"hubs": [{"storeId": code + 1000, "format": fmt}]}}
        return {"data": {}}

    monkeypatch.setattr(lp.client, "call_tool", fake_call)
    monkeypatch.setattr("grocery.stores.lenta.time.sleep", lambda *a: None)
    hubs = lp.resolve_hubs(55.75, 37.61, city="Москва")
    # All nearest stores of any food format in one list, strictly by distance
    assert len(hubs) == 11
    dists = [h["distance"] for h in hubs]
    assert dists == sorted(dists)
    assert hubs[0]["format"] == "super" and hubs[0]["store_id"] == 1100
    assert any(h["format"] == "hyper" for h in hubs)
    assert any(h["format"] == "super" for h in hubs)
    assert hubs[0]["label"].startswith("Супер Лента ")
    hyper_first = next(h for h in hubs if h["format"] == "hyper")
    assert hyper_first["label"].startswith("Гипер Лента ")
    assert hyper_first["store_id"] == 1200

    # Default limit is 20
    many = [
        {"id": str(300 + i), "type": "supermarket", "address": f"ул. N {i}",
         "latitude": 55.75 + i * 0.001, "longitude": 37.61}
        for i in range(30)
    ]

    def fake_many(tool, args):
        if tool == "storefront_stores_list":
            if args.get("query") == "supermarket":
                if args.get("page", 1) == 1:
                    return {"data": {"total": 30, "items": many[:10]}}
                return {"data": {"total": 30, "items": many[10 * (args["page"] - 1): 10 * args["page"]]}}
            return {"data": {"total": 0, "items": []}}
        if tool == "storefront_resolve_store":
            code = int(args["storeCode"])
            return {"data": {"hubs": [{"storeId": code, "format": "super"}]}}
        return {"data": {}}

    monkeypatch.setattr(lp.client, "call_tool", fake_many)
    nearest20 = lp.resolve_hubs(55.75, 37.61, city="Москва")
    assert len(nearest20) == 20
    assert [h["address"] for h in nearest20] == [f"ул. N {i}" for i in range(20)]
    assert [h["distance"] for h in nearest20] == sorted(h["distance"] for h in nearest20)


def test_lenta_resolve_hubs_fallback_to_resolve_store(monkeypatch):
    lp = LentaProvider()

    def fake_call(tool, args):
        if tool == "storefront_stores_list":
            return {"data": {"total": 0, "items": []}}
        if tool == "storefront_resolve_store":
            return {"data": {"hubs": [
                {"storeId": 10, "format": "super", "address": "Москва, С1", "distance": 500},
                {"storeId": 20, "format": "hyper", "address": "Москва, Г1", "distance": 1500},
            ]}}
        return {}

    monkeypatch.setattr(lp.client, "call_tool", fake_call)
    hubs = lp.resolve_hubs(55.75, 37.61)
    assert len(hubs) == 2
    assert hubs[0]["store_id"] == 10 and hubs[1]["store_id"] == 20


def test_send_run_puts_hint_last_in_italics():
    api = _FakeAPI()

    class _P:
        name = "Лента"

    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _P()}, api=api)
    bot.send_run(
        1,
        [("lenta", "https://lenta/1?a=1&b=2", 500.0)],
        ["Количество вопросов можно уменьшить в Настройках.", "Другое предупреждение"],
        "A",
        500.0,
        "command",
    )
    sent_text = api.sent[-1][1]
    assert sent_text.endswith("<i>Количество вопросов можно уменьшить в Настройках.</i>")
    assert "a=1&amp;b=2" in sent_text
    assert sent_text.index("Другое предупреждение") < sent_text.index("Количество вопросов")


def test_question_remove_only_removes_from_card_store():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.pending_finalize[1] = {
        "picks": {
            "lenta": [{"id": "l1", "key": "лук", "name": "Лук репчатый, весовой", "price": 30, "q": 1}],
            "vkusvill": [{"id": "v1", "key": "лук", "name": "Лук репчатый быстрозамороженный", "price": 95, "q": 1}],
        },
        "wishes": [],
        "warnings": [],
        "trigger": "command",
        "pending_qids": {"q1"},
    }
    bot.pending_questions[1] = {
        "q1": {
            "key": "лук",
            "store": "lenta",
            "wish_name": "Лук замороженный",
            "chosen_name": "Лук репчатый, весовой",
            "chosen_id": "l1",
        }
    }
    created = {}

    class _Store:
        def __init__(self, sid, name):
            self.id = sid
            self.name = name

        def create_cart(self, items):
            created[self.id] = items
            return {"url": f"https://{self.id}.example/cart"}

    bot.providers = {"lenta": _Store("lenta", "Лента"), "vkusvill": _Store("vkusvill", "ВкусВилл")}
    bot._handle_question_action(1, 77, "q1", "no")
    # Removed from Lenta, kept in VkusVill!
    assert "vkusvill" in created
    assert created["vkusvill"][0]["name"] == "Лук репчатый быстрозамороженный"
    assert "lenta" not in created


def test_vkusvill_availability_filtering():
    from grocery.stores.vkusvill import _extract_availability
    assert _extract_availability({"available": False}) is False
    assert _extract_availability({"in_stock": True}) is True
    assert _extract_availability({"availability": {"status": "out_of_stock"}}) is False
    assert _extract_availability({"availability": {"status": "in_stock"}}) is True
    assert _extract_availability({"stock": 0}) is False
    assert _extract_availability({"stock": 5}) is True
    assert _extract_availability({"id": 1, "name": "Сыр"}) is None

    w = parse_wish("молоко")
    cands = [
        {"id": "1", "name": "Молоко А", "price": 80, "available": False, "rating": {"average": 5.0, "count": 999}},
        {"id": "2", "name": "Молоко Б", "price": 100, "available": True, "rating": {"average": 4.7, "count": 100}},
        {"id": "3", "name": "Молоко В", "price": 90, "available": None, "rating": {"average": 4.8, "count": 100}},
    ]
    ordered, tier = rank_candidates(w, cands)
    assert all(c["id"] != "1" for c in ordered)
    assert ordered[0]["id"] == "3" and tier == 0


def test_question_alt_empty_removes_item_from_store_cart():
    api = _FakeAPI()
    created = {}

    class _Store:
        def __init__(self, sid, name):
            self.id = sid
            self.name = name

        def create_cart(self, items):
            created[self.id] = items
            return {"url": f"https://{self.id}.example/cart"}

    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _Store("lenta", "Лента"), "vkusvill": _Store("vkusvill", "ВкусВилл")}, api=api)
    bot.pending_finalize[1] = {
        "picks": {
            "vkusvill": [{"id": "v1", "key": "соус", "name": "Соус не острый", "price": 120, "q": 1}],
            "lenta": [{"id": "l1", "key": "сыр", "name": "Сыр Пармезан", "price": 300, "q": 1}],
        },
        "wishes": [],
        "warnings": [],
        "trigger": "command",
        "pending_qids": {"q1"},
    }
    bot.pending_questions[1] = {
        "q1": {"key": "соус", "store": "vkusvill", "wish_name": "Очень острый соус", "chosen_name": "Соус не острый", "alternatives": []}
    }
    bot._handle_question_action(1, 88, "q1", "alt")
    # Closed card is deleted from the chat (no leftover technical message)
    assert (1, 88) in api.deleted
    assert "vkusvill" not in created
    assert "lenta" in created and created["lenta"][0]["name"] == "Сыр Пармезан"


def test_llm_choose_candidates_batch_and_loop_guard(monkeypatch):
    client = LLMClient(api_key="k")
    monkeypatch.setattr(client, "chat", lambda *a, **k: json.dumps({
        "k1": {"index": 1, "match_pct": 92, "reason": "острый перечный"},
        "k2": {"index": None, "match_pct": 0, "reason": "свежий вместо замороженного"},
        "k3": {"index": 99, "match_pct": 80, "reason": "out of range"},
    }))
    res = client.choose_candidates_batch([
        {"key": "k1", "wish": "острый соус", "store": "lenta", "candidates": [{"name": "Кетчуп", "price": 90}, {"name": "Табаско", "price": 300}]},
        {"key": "k2", "wish": "лук замороженный", "store": "lenta", "candidates": [{"name": "Лук свежий", "price": 30}]},
        {"key": "k3", "wish": "сыр", "store": "lenta", "candidates": [{"name": "Сыр", "price": 200}]},
    ])
    assert res["k1"]["index"] == 1 and res["k1"]["match_pct"] == 92
    assert res["k2"]["index"] is None and res["k2"]["match_pct"] == 0
    assert res["k3"]["index"] is None

    # Anti-loop guard in bot: repeated replacement query is skipped on second iteration
    api = _FakeAPI()

    class _P:
        id = "lenta"
        name = "Лента"

        def __init__(self):
            self.queries = []

        def search(self, query, page=1, limit=10):
            self.queries.append(query)
            return [{"id": "1", "name": "Соус сладкий", "price": 90, "rating": {"average": 4.8, "count": 100}}] if page == 1 else []

        def create_cart(self, items):
            return {"url": "https://lenta/1"}

    class _LoopLLM:
        def __init__(self):
            self.reviews = 0

        def expand_queries(self, wishes):
            return wishes

        def choose_candidates_batch(self, items):
            return {items[0]["key"]: {"index": 0, "match_pct": 80, "reason": "ok"}}

        def review_cart(self, wishes, cart):
            self.reviews += 1
            return {"ok": False, "replacements": [{"index": 1, "query": "соус табаско", "reason": "не острый"}]}

    prov = _P()
    llm = _LoopLLM()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": prov}, api=api, llm=llm)
    bot.profile(1)["stores"] = ["lenta"]
    bot.state.save_message(1, 1, "u", "Очень острый соус")
    bot.run_purchase(1, trigger="command")
    # Stops right away instead of spinning 10 times with identical query! (2 = page 1 + page 2 of _search_pool)
    assert llm.reviews <= 2
    assert prov.queries.count("соус табаско") <= 2


def test_llm_replacement_rejects_butter_for_milk_via_match_pct():
    api = _FakeAPI()

    class _P:
        id = "lenta"
        name = "Лента"

        def search(self, query, page=1, limit=10):
            if page > 1:
                return []
            if "северная долина" in query.lower():
                return [{"id": "butter", "name": "Масло сливочное СЕВЕРНОЕ МОЛОКО 82,5%, 180г", "price": 199.99, "rating": {"average": 4.9, "count": 500}}]
            return [{"id": "milk", "name": "Молоко пастеризованное ДОМИК В ДЕРЕВНЕ 3,2%, 955г", "price": 129.99, "rating": {"average": 4.8, "count": 500}}]

        def create_cart(self, items):
            return {"url": "https://lenta/1"}

    class _MilkLLM:
        def expand_queries(self, wishes):
            return ["молоко"]

        def choose_candidates_batch(self, items):
            cand_name = items[0]["candidates"][0]["name"]
            if "Масло" in cand_name:
                return {items[0]["key"]: {"index": None, "match_pct": 0, "reason": "масло вместо молока"}}
            return {items[0]["key"]: {"index": 0, "match_pct": 85, "reason": "молоко, другой бренд"}}

        def review_cart(self, wishes, cart):
            if "ДОМИК" in cart[0]["name"] and not getattr(self, "_asked", False):
                self._asked = True
                return {"ok": False, "replacements": [{"index": 1, "query": "молоко Северная Долина", "reason": "другой бренд"}]}
            return {"ok": True, "replacements": []}

    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _P()}, api=api, llm=_MilkLLM())
    bot.profile(1)["stores"] = ["lenta"]
    bot.state.save_message(1, 1, "u", "Молоко северная долина")
    bot.run_purchase(1, trigger="command")
    # Initial search for 'молоко северная долина' only returned butter -> LLM scored match_pct=0 and rejected it!
    # Nothing misleading (butter) is added to the cart.
    assert 1 not in bot.last_cart or not any("Масло" in it["name"] for it in bot.last_cart[1]["items"])


    # Remove old test that relied on hardcoded dairy prefix blacklist
    # and replace with a test for LLM match_pct scoring + low-confidence rejection.


def test_photo_cards_send_and_edit_with_fallback():
    from grocery.stores.vkusvill import _extract_image
    assert _extract_image({"images": [{"medium": "https://img/m.webp", "small": "https://img/s.webp"}]}) == "https://img/m.webp"
    assert _extract_image({"images": ["https://img/1.jpg"]}) == "https://img/1.jpg"
    assert _extract_image({"image": "https://img/lenta.png"}) == "https://img/lenta.png"
    assert _extract_image({}) == ""

    class _PhotoAPI(_FakeAPI):
        def __init__(self, photo_ok=True):
            super().__init__()
            self.photos = []
            self.media_edits = []
            self.caption_edits = []
            self.photo_ok = photo_ok

        def send_photo(self, chat_id, photo, caption="", reply_markup=None):
            self._mid += 1
            self.photos.append((chat_id, photo, caption, reply_markup))
            if not self.photo_ok:
                return {"ok": False, "description": "bad photo"}
            return {"ok": True, "result": {"message_id": self._mid}}

        def call_json(self, method, params=None):
            params = params or {}
            if method == "editMessageMedia":
                self.media_edits.append((params.get("chat_id"), params.get("message_id"), params.get("media")))
                return {"ok": True, "result": {"message_id": params.get("message_id")}}
            if method == "editMessageCaption":
                self.caption_edits.append((params.get("chat_id"), params.get("message_id"), params.get("caption")))
                return {"ok": True, "result": {"message_id": params.get("message_id")}}
            return super().call_json(method, params)

    api = _PhotoAPI(photo_ok=True)
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    qids = bot._send_question_cards(1, [{
        "key": "k",
        "wish_name": "Сыр",
        "chosen_name": "Сыр А",
        "chosen_id": "1",
        "store": "lenta",
        "image": "https://img/a.png",
        "text": "Вы просили: «Сыр»\nВыбрали: Сыр А",
        "alternatives": [{"id": "2", "name": "Сыр Б", "price": 200, "image": "https://img/b.png", "store": "lenta"}],
    }])
    assert len(api.photos) == 1 and api.photos[0][1] == "https://img/a.png"
    assert bot.pending_questions[1][qids[0]]["has_photo"] is True

    # Alt swaps photo via editMessageMedia
    bot._handle_question_action(1, 11, qids[0], "alt")
    assert len(api.media_edits) == 1 and api.media_edits[0][2]["media"] == "https://img/b.png"

    # Yes deletes the answered card from the chat (no "Подтверждено: ..." leftovers)
    bot._handle_question_action(1, 11, qids[0], "yes")
    assert api.caption_edits == []
    assert (1, 11) in api.deleted

    # When send_photo fails, falls back gracefully to plain text message
    api_fail = _PhotoAPI(photo_ok=False)
    bot2 = GroceryBot(token="x", db_path=":memory:", api=api_fail)
    qids2 = bot2._send_question_cards(1, [{
        "key": "k",
        "wish_name": "Сыр",
        "chosen_name": "Сыр А",
        "chosen_id": "1",
        "store": "lenta",
        "image": "https://img/bad.png",
        "text": "Fallback card",
        "alternatives": [],
    }])
    assert bot2.pending_questions[1][qids2[0]]["has_photo"] is False
    assert any("Fallback card" in t for _, t, _ in api_fail.sent)


def test_llm_helper_methods_and_headers(monkeypatch):
    client = LLMClient(api_key="k")
    monkeypatch.setattr(client, "chat", lambda *a, **k: '[{"name":"сыр","qty":1,"unit":"шт","source_message_id":1}]')
    assert client.parse_wishes([{"message_id": 1, "text": "сыр"}])[0]["name"] == "сыр"
    monkeypatch.setattr(client, "chat", lambda *a, **k: '{"index": 0}')
    assert client.choose_candidate("сыр", [{"name": "Сыр"}]) == 0
    monkeypatch.setattr(client, "chat", lambda *a, **k: '["warn"]')
    assert client.check_cart(["сыр"], [{"name": "Сыр"}]) == ["warn"]
    monkeypatch.setattr(client, "chat", lambda *a, **k: '{"intent": "add", "products": ["сыр"], "note": ""}')
    assert client.classify_followup("добавь сыр", True, ["сыр"])["intent"] == "add"
    monkeypatch.setattr(client, "chat", lambda *a, **k: '{"level": "critical"}')
    assert client.classify_question("товар кончился") == "critical"
    monkeypatch.setattr(client, "chat", lambda *a, **k: '{"level": "weird"}')
    assert client.classify_question("вопрос") == "important"


def test_llm_json_bad_types_and_headers(monkeypatch):
    client = LLMClient(api_key="k")
    monkeypatch.setattr(client, "chat", lambda *a, **k: '{"not": "array"}')
    with pytest.raises(LLMError):
        client.parse_wishes([{"message_id": 1, "text": "сыр"}])
    monkeypatch.setattr(client, "chat", lambda *a, **k: '["not-obj"]')
    with pytest.raises(LLMError):
        client.classify_followup("hi", True, [])


def test_oauth_verify_client_and_callback_errors(monkeypatch):
    oa = OAuthManager(OAuthConfig(), get_state=lambda cid: {}, set_state=lambda cid, st: None)
    assert isinstance(oa.verify_client("", ""), dict)
    assert oa.handle_callback({"error": "access_denied", "state": "s"})["ok"] is False
    assert oa.handle_callback({"code": "c", "state": "unknown"})["ok"] is False


def test_bot_num_and_stores_and_manifest_callbacks():
    api = _FakeAPI()
    bot = GroceryBot(token="x", db_path=":memory:", api=api)
    bot.handle_callback({"id": "c1", "data": "num:switch_threshold:6000", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert bot.profile(1)["switch_threshold"] == 6000
    bot.handle_callback({"id": "c2", "data": "menu:reset", "message": {"chat": {"id": 1}, "message_id": 10}})
    bot.handle_callback({"id": "c3", "data": "menu:profile", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert len(api.edited) >= 2


def test_favorite_pick_button_alt_and_cancel():
    api = _FakeAPI()

    class _VV:
        id = "vkusvill"
        name = "ВкусВилл"

        def search(self, query, page=1, limit=10):
            if page > 1:
                return []
            if "сыр" in query.lower():
                return [
                    {"id": "s1", "name": "Сыр Пармезан 200г", "price": 500, "url": "https://vv/s1", "rating": {"average": 4.9, "count": 500}},
                    {"id": "s2", "name": "Сыр Пармезан 150г", "price": 400, "url": "https://vv/s2", "rating": {"average": 4.8, "count": 400}},
                ]
            if "молоко" in query.lower():
                return [
                    {"id": "m1", "name": "Молоко 3.2%", "price": 120, "url": "https://vv/m1", "rating": {"average": 4.9, "count": 300}},
                ]
            return []

    class _LLM:
        def expand_queries(self, wishes):
            return wishes

        def review_cart(self, wishes, cart):
            return {"ok": True, "replacements": []}

    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": _VV()}, api=api, llm=_LLM())
    # Button exists in main menu
    labels = [b["text"] for row in bot.menu_keyboard(1)["inline_keyboard"] for b in row]
    assert "Подобрать любимый продукт" in labels

    # Empty list informs user cleanly
    bot.handle_callback({"id": "c0", "data": "menu:favorite", "message": {"chat": {"id": 1}, "message_id": 10}})
    assert any("пуст" in t for _, t, _ in api.sent)

    # With items: picks most expensive line item (Сыр 500 ₽ > Молоко 120 ₽), sends Замена / Отмена buttons
    bot.state.save_message(1, 1, "u", "молоко")
    bot.state.save_message(1, 2, "u", "сыр")
    bot.handle_callback({"id": "c1", "data": "menu:favorite", "message": {"chat": {"id": 1}, "message_id": 10}})
    fav_msgs = [(t, rm) for _, t, rm in api.sent if rm and "inline_keyboard" in rm]
    assert len(fav_msgs) == 1
    text, rm = fav_msgs[0]
    assert "Сыр Пармезан 200г" in text and "https://vv/s1" in text
    assert [b["text"] for b in rm["inline_keyboard"][0]] == ["Замена", "Отмена"]
    # Progress message was deleted after completion
    assert len(api.deleted) >= 2

    # Press "Замена" -> switches to analog Сыр Пармезан 150г
    bot.handle_callback({"id": "c2", "data": "fav:alt", "message": {"chat": {"id": 1}, "message_id": 50}})
    assert "Сыр Пармезан 150г" in api.edited[-1][2] and "https://vv/s2" in api.edited[-1][2]

    # Press "Замена" again -> falls back to next most expensive item in cart (Молоко 3.2%)
    bot.handle_callback({"id": "c3", "data": "fav:alt", "message": {"chat": {"id": 1}, "message_id": 50}})
    assert "Молоко 3.2%" in api.edited[-1][2]

    # Press "Отмена" -> deletes message and clears pending_fav state
    bot.handle_callback({"id": "c4", "data": "fav:cancel", "message": {"chat": {"id": 1}, "message_id": 50}})
    assert (1, 50) in api.deleted
    assert 1 not in bot.pending_fav


def test_favorite_pick_uses_qty_for_total_line_cost():
    api = _FakeAPI()

    class _VV:
        id = "vkusvill"
        name = "ВкусВилл"

        def search(self, query, page=1, limit=10):
            if page > 1:
                return []
            if "молоко" in query.lower():
                return [{"id": "m1", "name": "Молоко", "price": 100, "url": "https://vv/m1", "rating": {"average": 4.9, "count": 300}}]
            if "сыр" in query.lower():
                return [{"id": "s1", "name": "Сыр", "price": 400, "url": "https://vv/s1", "rating": {"average": 4.9, "count": 300}}]
            return []

    bot = GroceryBot(token="x", db_path=":memory:", providers={"vkusvill": _VV()}, api=api)
    bot.state.save_message(1, 1, "u", "молоко 10 шт")  # 100 * 10 = 1000 ₽
    bot.state.save_message(1, 2, "u", "сыр")           # 400 * 1  = 400 ₽
    txt = bot.run_favorite_pick(1, interactive=True)
    assert txt is not None and "Молоко" in txt and "1000 ₽" in txt
