"""Grocery Telegram bot — MVP skeleton per TZ v0.7.1."""
from __future__ import annotations
import os, sys, json, time, traceback, threading
from datetime import datetime
from typing import Dict, List, Optional

from .audit_log import AuditLogger
from .telegram_api import TelegramAPI
from .profile import new_profile, to_yaml, from_yaml
from .parsing import parse_messages, dedupe_wishes
from .ranking import rank_candidates, compute_order_qty, modifier_in_candidates, mark_brand_candidates
from .rating import rating_score
from .balance import threshold_choice, find_plan
from .state import State
from .stores.vkusvill import VkusVillProvider
from .stores.lenta import LentaProvider, geocode_address, infer_city
from .llm import LLMClient, LLMError
from .oauth import OAuthConfig, OAuthManager, make_callback_server, DEFAULT_CALLBACK_PORT

# Telegram bot command names are limited to [a-z0-9_] (Latin). Use Russian
# transliteration so the "/" menu looks Russian; Russian-typed aliases work too.
class AuthError(RuntimeError):
    """Raised when a store provider reports an authorization failure (401)."""


COMMANDS = [
    ("menu", "Главное меню"),
]

# Telegram command names can only be Latin [a-z0-9_]; the menu therefore uses
# plain English names with Russian descriptions. Russian words work as typed
# aliases (e.g. /меню, /собирай, /настройки).
ALIASES = {
    "меню": "menu",
    "собирай": "collect",
    "собрать": "collect",
    "настройки": "settings",
    "магазины": "stores",
    "адрес": "address",
    "триггеры": "triggers",
    "порог": "threshold",
    "баланс": "balance",
    "приоритет": "priority",
    "вопросы": "questions",
    "манифест": "manifest",
    "сброс": "reset",
    "профиль": "profile",
    "аккаунты": "accounts",
    "помощь": "help",
    "справка": "help",
}

class GroceryBot:
    def __init__(self, token: Optional[str] = None, db_path: str = "grocery.sqlite",
                 providers: Optional[Dict[str, object]] = None, api: Optional[TelegramAPI] = None,
                 llm: Optional[LLMClient] = None):
        self.api = api or TelegramAPI(token or "")
        self.state = State(db_path)
        self.audit = AuditLogger()
        self.profiles: Dict[int, dict] = {}
        self.providers = providers or {"vkusvill": VkusVillProvider(), "lenta": LentaProvider()}
        self.llm: Optional[LLMClient] = llm if llm is not None else (LLMClient() if os.environ.get("LLM_API_KEY") else None)
        self.oauth = OAuthManager(OAuthConfig(),
                                  get_state=lambda cid: (self.profile(cid).get("oauth") or {}),
                                  set_state=self._set_oauth_state)
        self._oauth_server = None
        self.llm_calls = 0
        self._offset = None
        self._me = None
        self.pending: Dict[int, dict] = {}
        self.pending_questions: Dict[int, Dict[str, dict]] = {}
        self.pending_finalize: Dict[int, dict] = {}
        self.pending_fav: Dict[int, dict] = {}
        self.last_cart: Dict[int, dict] = {}
        self.setup_state: Dict[int, dict] = {}
        self._last_sched: Dict[int, str] = {}
        self._last_preflight: Dict[int, str] = {}
        self._last_menu_msg: Dict[int, int] = {}
        self._cart_msg_ids: Dict[int, List[int]] = {}
        self._rebuild_msg_ids: Dict[int, List[int]] = {}
        self._profile_lock = threading.RLock()

    # ---------- profile ----------
    def profile(self, chat_id: int) -> dict:
        if chat_id not in self.profiles:
            loaded = self.load_profile(chat_id)
            self.profiles[chat_id] = loaded or new_profile(chat_id)
        return self.profiles[chat_id]

    def load_profile(self, chat_id: int) -> Optional[dict]:
        """Read profile.yaml from the chat (PII stays in chat; index kept in local SQLite).

        The profile document is NOT pinned any more, so we remember its file_id in
        local SQLite; fall back to a pinned document for old chats.
        """
        try:
            ref = self.state.get_profile_ref(chat_id)
            if ref and ref.get("file_id"):
                info = self.api.get_file(ref["file_id"])
                fp = info.get("file_path")
                if fp:
                    content = self.api.download_file(fp)
                    data = from_yaml(content.decode("utf-8"))
                    data["chat_id"] = chat_id
                    data["profile_message_id"] = ref.get("message_id")
                    data["profile_file_id"] = ref["file_id"]
                    if ref.get("message_id"):
                        self.state.add_profile_doc(chat_id, ref["message_id"], ref["file_id"])
                    return data
            chat = self.api.get_chat(chat_id)
            pinned = chat.get("pinned_message") or {}
            doc = pinned.get("document") or {}
            file_id = doc.get("file_id")
            if not file_id:
                return None
            info = self.api.get_file(file_id)
            fp = info.get("file_path")
            if not fp:
                return None
            content = self.api.download_file(fp)
            data = from_yaml(content.decode("utf-8"))
            data["chat_id"] = chat_id
            data["profile_message_id"] = pinned.get("message_id")
            data["profile_file_id"] = file_id
            self.state.set_profile_ref(chat_id, pinned.get("message_id"), file_id)
            if pinned.get("message_id"):
                self.state.add_profile_doc(chat_id, pinned.get("message_id"), file_id)
            return data
        except Exception:
            return None

    def _restore_profile_document(self, chat_id: int, msg: dict, doc: dict):
        """Accept a resent/forwarded profile.yaml document and remember it as the chat profile."""
        try:
            file_id = doc.get("file_id")
            if not file_id:
                return
            info = self.api.get_file(file_id)
            fp = info.get("file_path")
            if not fp:
                return
            content = self.api.download_file(fp)
            data = from_yaml(content.decode("utf-8"))
            data["chat_id"] = chat_id
            msg_id = msg.get("message_id")
            data["profile_message_id"] = msg_id
            data["profile_file_id"] = file_id
            self.profiles[chat_id] = data
            # Keep a single profile.yaml in chat: remove previously sent bot documents
            prev = set()
            ref_old = self.state.get_profile_ref(chat_id)
            if ref_old and ref_old.get("message_id"):
                prev.add(ref_old["message_id"])
            for doc in self.state.list_profile_docs(chat_id):
                if doc.get("message_id"):
                    prev.add(doc["message_id"])
            for old_pid in prev:
                if old_pid and old_pid != msg_id:
                    self._delete_message(chat_id, old_pid)
                    self.state.remove_profile_doc(chat_id, old_pid)
            self.state.set_profile_ref(chat_id, msg_id, file_id)
            if msg_id:
                self.state.add_profile_doc(chat_id, msg_id, file_id)
            self.send(chat_id, "Профиль восстановлен из profile.yaml.")
        except Exception:
            traceback.print_exc()

    def save_profile(self, chat_id: int, profile: dict):
        self.profiles[chat_id] = profile
        # store in chat as document (profile.yaml) — never pinned, always a single file
        with self._profile_lock:
            try:
                content = to_yaml(profile).encode("utf-8")
                res = self.api.send_document(chat_id, "profile.yaml", content,
                                             caption="Профиль чата (обновлён). Не удалять!")
                if res.get("ok"):
                    mid = res["result"]["message_id"]
                    fid = res["result"].get("document", {}).get("file_id")
                    # Delete every previously sent profile.yaml (tracked in SQLite + current ref)
                    stale = set()
                    old_pid = profile.get("profile_message_id")
                    if old_pid:
                        stale.add(old_pid)
                    ref_old = self.state.get_profile_ref(chat_id)
                    if ref_old and ref_old.get("message_id"):
                        stale.add(ref_old["message_id"])
                    for doc in self.state.list_profile_docs(chat_id):
                        if doc.get("message_id"):
                            stale.add(doc["message_id"])
                    for stale_pid in stale:
                        if stale_pid and stale_pid != mid:
                            self._delete_message(chat_id, stale_pid)
                            self.state.remove_profile_doc(chat_id, stale_pid)
                    profile["profile_message_id"] = mid
                    profile["profile_file_id"] = fid
                    if fid:
                        self.state.set_profile_ref(chat_id, mid, fid)
                        self.state.add_profile_doc(chat_id, mid, fid)
            except Exception:
                traceback.print_exc()

    # ---------- commands ----------
    def handle_update(self, upd: dict):
        if "callback_query" in upd:
            return self.handle_callback(upd["callback_query"])
        msg = upd.get("message") or upd.get("edited_message")
        if not msg:
            return
        if (msg.get("from") or {}).get("is_bot"):
            return
        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        text = msg.get("text") or msg.get("caption") or ""
        is_edit = "edited_message" in upd
        author = (msg.get("from") or {}).get("username") or str((msg.get("from") or {}).get("id"))
        in_setup = bool(self.setup_state.get(chat_id))
        doc = msg.get("document") or {}
        if doc and (doc.get("file_name") or "").endswith("profile.yaml"):
            self._restore_profile_document(chat_id, msg, doc)
            return
        if chat.get("type") in ("group", "supergroup") and not in_setup:
            if not text.startswith("/") and text.strip():
                if not is_edit:
                    self.state.save_message(chat_id, msg["message_id"], author, text)
                    try:
                        self.state.add_msg_id(chat_id, msg["message_id"])
                    except Exception:
                        pass
                else:
                    self.state.save_message(chat_id, msg["message_id"], author, text, edited=True)
        if not text:
            return
        if text.startswith("/"):
            if self.setup_state.get(chat_id):
                self._cleanup_setup(chat_id)
            self.cmd(chat_id, msg, text)
        elif self.setup_state.get(chat_id):
            self.handle_setup_step(chat_id, msg, text)
        elif chat.get("type") in ("group", "supergroup"):
            if self.handle_followup(chat_id, text, msg):
                return
            self.maybe_trigger(chat_id, text, msg)
        else:
            self.maybe_trigger(chat_id, text, msg)

    def handle_followup(self, chat_id: int, text: str, msg: dict) -> bool:
        """After a cart is published: classify user message (new list / add / refine)."""
        lc = self.last_cart.get(chat_id)
        if not lc or "собирай" in text.lower():
            return False
        low = text.lower()
        intent = None
        if "добавь" in low or "добавить" in low:
            intent = "add"
        elif any(k in low for k in ("убери", "удал", "замени", "измени", "поменяй")):
            intent = "refine"
        elif self.llm:
            from .parsing import parse_wish
            pw = parse_wish(text)
            if pw.unclear or len(text.split()) > 4 or "?" in text:
                try:
                    self.llm_calls += 1
                    cls = self.llm.classify_followup(text, True, [w.get("name") for w in lc["wishes"]])
                    intent = cls.get("intent")
                    if cls.get("products"):
                        text = ", ".join(cls["products"])
                except Exception:
                    traceback.print_exc()
        if intent in (None, "question"):
            intent = "new_list"
        if intent == "add":
            # keep previous products and append new ones, then rebuild
            for w in parse_messages([{"message_id": msg.get("message_id"), "text": text, "author": "u"}]):
                if not any(x.get("name", "").lower() == w.name.lower() for x in lc["wishes"]):
                    lc["wishes"].append(w.to_dict())
            self.send(chat_id, "Добавляю в корзину…")
            self._rerun_with_wishes(chat_id, lc["wishes"])
            return True
        if intent == "refine":
            self.send(chat_id, "Уточняю корзину…")
            self.state.save_message(chat_id, msg.get("message_id"), "u", text)
            self.run_purchase(chat_id, trigger="refine")
            return True
        # new_list: old list is forgotten, current message starts a new list
        self.state.clear_messages(chat_id)
        self.state.save_message(chat_id, msg.get("message_id"), "u", text)
        self.last_cart.pop(chat_id, None)
        self.send(chat_id, "Начинаю новый список продуктов.")
        return True

    def _rerun_with_wishes(self, chat_id: int, wishes_dicts: List[dict]):
        from .parsing import Wish
        ws = [Wish(**{k: v for k, v in d.items() if k in Wish.__dataclass_fields__}) for d in wishes_dicts]
        self._run_with_wishes(chat_id, ws, trigger="add")

    def _run_with_wishes(self, chat_id: int, wishes, trigger: str = "command"):
        # Store wishes as chat messages so run_purchase picks them up. Keep the ORIGINAL
        # text ("Картофель 3 кг", "Молоко 10 пачек") — otherwise weight/qty is lost on rebuild.
        self.state.clear_messages(chat_id)
        for i, w in enumerate(wishes):
            text = (getattr(w, "text", None) or getattr(w, "name", "") or "").strip()
            self.state.save_message(chat_id, 900000 + i, "u", text)
        self.run_purchase(chat_id, trigger=trigger)

    def cmd(self, chat_id: int, msg: dict, text: str):
        parts = text.strip().split()
        raw_cmd = parts[0].lstrip("/").split("@")[0].lower()
        cmd = ALIASES.get(raw_cmd, raw_cmd)
        arg = " ".join(parts[1:]).strip()
        msg_id = msg.get("message_id")
        if cmd in ("start", "menu"):
            if msg_id:
                self._delete_message(chat_id, msg_id)
            self.show_menu(chat_id)
        elif cmd == "help":
            self.show_help(chat_id)
        elif cmd == "profile":
            self.show_profile(chat_id)
        elif cmd == "collect":
            self.run_purchase(chat_id, trigger="command")
        elif cmd == "stores":
            self.cmd_stores(chat_id, arg)
        elif cmd == "address":
            self.cmd_address(chat_id, arg)
        elif cmd == "threshold":
            self.cmd_set_number(chat_id, "switch_threshold", arg, "Порог разделения корзин, ₽")
        elif cmd == "balance":
            self.cmd_balance(chat_id, arg)
        elif cmd == "priority":
            self.cmd_priority(chat_id, arg)
        elif cmd == "questions":
            self.cmd_questions(chat_id, arg)
        elif cmd == "manifest":
            self.cmd_manifest(chat_id, arg)
        elif cmd == "reset":
            self.state.clear_messages(chat_id)
            self.show_info(chat_id, "Список продуктов очищен. Накопленные пожелания удалены, настройки и аккаунты сохранены.")
        elif cmd == "settings":
            self.show_settings(chat_id)
        elif cmd == "triggers":
            self.cmd_triggers(chat_id, arg)
        elif cmd == "accounts":
            self.cmd_accounts(chat_id, arg)
        elif cmd == "accounts_vkusvill_set":
            self.cmd_vkusvill_setup(chat_id)
        else:
            self.show_menu(chat_id)

    # ---------- helpers & UI ----------
    def send(self, chat_id: int, text: str, **kwargs):
        res = self.api.send_message(chat_id, text, **kwargs)
        try:
            mid = (res or {}).get("result", {}).get("message_id") if isinstance(res, dict) else None
            if mid:
                self.state.add_msg_id(chat_id, mid)
        except Exception:
            pass
        return res

    def _delete_message(self, chat_id: int, message_id):
        if not message_id:
            return
        try:
            self.api.call_json("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except Exception:
            pass

    def _render(self, chat_id: int, text: str, kb: dict | None = None, edit_message_id: int | None = None, is_menu: bool = True):
        target_mid = edit_message_id or (self._last_menu_msg.get(chat_id) if is_menu else None)
        if target_mid:
            payload = {"chat_id": chat_id, "message_id": target_mid, "text": text}
            if kb is not None:
                payload["reply_markup"] = kb
            try:
                res = self.api.call_json("editMessageText", payload)
                if isinstance(res, dict):
                    if res.get("ok"):
                        if is_menu:
                            self._last_menu_msg[chat_id] = target_mid
                        return res
                    desc = (res.get("description") or "").lower()
                    if "message is not modified" in desc:
                        if is_menu:
                            self._last_menu_msg[chat_id] = target_mid
                        return {"ok": True, "result": {"message_id": target_mid}}
            except Exception:
                pass
            # edit failed for another reason -> delete old menu so we never stack duplicates
            if is_menu:
                self._delete_message(chat_id, target_mid)
                if self._last_menu_msg.get(chat_id) == target_mid:
                    self._last_menu_msg.pop(chat_id, None)
        elif is_menu:
            old_mid = self._last_menu_msg.pop(chat_id, None)
            if old_mid:
                self._delete_message(chat_id, old_mid)
        res = self.send(chat_id, text, reply_markup=kb) if kb is not None else self.send(chat_id, text)
        if is_menu and isinstance(res, dict) and res.get("ok"):
            new_mid = (res.get("result") or {}).get("message_id")
            if new_mid:
                self._last_menu_msg[chat_id] = new_mid
        return res

    @staticmethod
    def _back_row(target: str = "menu:main") -> list:
        return [{"text": "Назад", "callback_data": target}]

    def menu_keyboard(self, chat_id: int):
        rows = [
            [{"text": "Собрать сейчас", "callback_data": "menu:collect"}],
            [{"text": "Подобрать любимый продукт", "callback_data": "menu:favorite"}],
            [{"text": "Манифест предпочтений", "callback_data": "menu:manifest"}],
            [{"text": "Настройки", "callback_data": "menu:settings"}],
            [{"text": "Очистить список продуктов", "callback_data": "menu:reset"}],
            [{"text": "Справка", "callback_data": "menu:help"}],
        ]
        return {"inline_keyboard": rows}

    def show_menu(self, chat_id: int, edit_message_id: int | None = None):
        # Keep the main menu title only (details live in Настройки).
        return self._render(chat_id, "Главное меню", self.menu_keyboard(chat_id), edit_message_id)

    def show_info(self, chat_id: int, text: str, edit_message_id: int | None = None, back: str = "menu:main"):
        kb = {"inline_keyboard": [self._back_row(back)]}
        return self._render(chat_id, text, kb, edit_message_id)

    def help_text(self) -> str:
        return (
            "Инструкция по меню бота\n\n"
            "Сбор продуктов:\n"
            "- Пишите продукты в чат по одному в сообщении (например: говядина).\n"
            "- Кнопка «Собрать сейчас» (или слово Собирай) сразу собирает корзины и присылает ссылки.\n"
            "- «Подобрать любимый продукт» — автоматически собирает корзину только во ВкусВилле, "
            "проверяет её через ИИ и присылает ссылку на самую дорогую позицию с кнопками «Замена» и «Отмена».\n"
            "- «Манифест предпочтений» — просмотр, добавление и удаление приоритетных и запрещённых продуктов.\n"
            "- «Очистить список продуктов» удаляет только накопленные пожелания; настройки и аккаунты сохраняются.\n\n"
            "Раздел «Настройки»:\n"
            "- Настройки магазинов — включить/выключить магазины, аккаунт ВкусВилла (ключи и вход) и доставка Ленты (адрес и формат: Гипер или Супер Лента).\n"
            "- Приоритет магазинов — выбрать основной магазин.\n"

            "- Порог разделения корзин — сумма, выше которой заказ может делиться между магазинами.\n"
            "- Разница для разделения — минимальная разница между корзинами, чтобы имело смысл делить заказ.\n"
            "- Минимум корзины при разделении — нижняя граница суммы для каждого магазина.\n"
            "- Расписание — дни и время автоматической сборки.\n"
            "- Уровень вопросов — сколько уточнений задавать (все, важные, критичные)."
        )

    def show_help(self, chat_id: int, edit_message_id: int | None = None):
        return self.show_info(chat_id, self.help_text(), edit_message_id)

    def settings_text(self, chat_id: int) -> str:
        p = self.profile(chat_id)
        sch = p.get("schedule") or {}
        stores_s = ", ".join(self.providers[s].name if s in self.providers else s for s in p["stores"])
        prio_s = ", ".join(self.providers[s].name if s in self.providers else s for s in p["store_priority"])
        bm_s = ", ".join(
            f"{self.providers[k].name if k in self.providers else k} {v:g} ₽"
            for k, v in p["balance_min_cart"].items()
        )
        ql_map = {"all": "все", "important": "важные", "critical": "критичные"}
        ql_s = ql_map.get(p.get("question_level", "all"), p.get("question_level", "all"))
        return (
            "Настройки чата\n"
            f"Магазины: {stores_s}\n"
            f"Приоритет: {prio_s}\n"
            f"Разделение на несколько корзин от: {p['switch_threshold']:g} ₽\n"
            f"Разница для разделения: {p['balance_diff_threshold']:g} ₽\n"
            f"Минимум корзины при разделении: {bm_s}\n"
            f"Расписание: {', '.join(sch.get('days') or [])} в {sch.get('time')}\n"
            f"Вопросы: {ql_s}\n"
            f"Манифест: {len(p.get('manifest') or [])} записей\n"
            f"Адрес: {p.get('address') or 'не задан'}"
        )

    def settings_keyboard(self, chat_id: int):
        rows = [
            [{"text": "Настройки магазинов", "callback_data": "menu:shops"}],
            [{"text": "Приоритет магазинов", "callback_data": "menu:priority"}],
            [{"text": "Порог разделения корзин", "callback_data": "menu:threshold"}],
            [{"text": "Разница для разделения", "callback_data": "menu:diff"}],
            [{"text": "Минимум корзины при разделении", "callback_data": "menu:balance"}],
            [{"text": "Расписание", "callback_data": "menu:triggers"}],
            [{"text": "Уровень вопросов", "callback_data": "menu:questions"}],
            self._back_row("menu:main"),
        ]
        return {"inline_keyboard": rows}

    def show_settings(self, chat_id: int, edit_message_id: int | None = None):
        return self._render(chat_id, self.settings_text(chat_id), self.settings_keyboard(chat_id), edit_message_id)

    def show_profile(self, chat_id: int, edit_message_id: int | None = None):
        return self.show_settings(chat_id, edit_message_id)

    # ---------- unified store settings ----------
    def show_shops(self, chat_id: int, edit_message_id: int | None = None):
        """Combined store settings: enabled stores + per-store sections (VkusVill, Lenta)."""
        p = self.profile(chat_id)
        vv_on = "включён" if "vkusvill" in p.get("stores", []) else "выключен"
        vv_acc = "вход выполнен" if self.oauth.is_authorized(chat_id) else "вход не выполнен"
        fmt = (p.get("lenta_format") or "super").lower()
        fmt_label = "Гипер Лента" if fmt == "hyper" else "Супер Лента"
        addr = p.get("address") or "не задан"
        rows = []
        for s in self.providers:
            rows.append([{"text": f"{'[x]' if s in p['stores'] else '[ ]'} {self.providers[s].name}",
                          "callback_data": f"store:{s}"}])
        rows.append([{"text": "ВкусВилл: аккаунт", "callback_data": "menu:shop_vv"}])
        rows.append([{"text": "Лента: адрес и формат доставки", "callback_data": "menu:shop_lenta"}])
        rows.append(self._back_row("menu:settings"))
        text = (
            "Настройки магазинов\n"
            f"ВкусВилл: {vv_on}, {vv_acc}\n"
            f"Лента: {fmt_label}, адрес — {addr}"
        )
        return self._render(chat_id, text, {"inline_keyboard": rows}, edit_message_id)

    def show_shop_vv(self, chat_id: int, edit_message_id: int | None = None):
        return self.show_accounts(chat_id, edit_message_id)

    def show_shop_lenta(self, chat_id: int, edit_message_id: int | None = None):
        return self.show_address(chat_id, edit_message_id)

    # ---------- submenus ----------
    def show_stores(self, chat_id: int, edit_message_id: int | None = None):
        p = self.profile(chat_id)
        rows = [
            [{"text": f"{'[x]' if s in p['stores'] else '[ ]'} {self.providers[s].name}", "callback_data": f"store:{s}"}]
            for s in self.providers
        ]
        rows.append(self._back_row("menu:settings"))
        return self._render(chat_id, "Выберите магазины для закупки:", {"inline_keyboard": rows}, edit_message_id)

    def cmd_stores(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if arg:
            stores = [s.strip().lower() for s in arg.replace(",", " ").split() if s.strip() in self.providers]
            if stores:
                p["stores"] = stores
                self.save_profile(chat_id, p)
                self.show_stores(chat_id)
                return
        self.show_stores(chat_id)

    def show_priority(self, chat_id: int, edit_message_id: int | None = None):
        p = self.profile(chat_id)
        cur = ", ".join(self.providers[s].name if s in self.providers else s for s in p["store_priority"])
        rows = []
        for s in self.providers:
            rows.append([{"text": f"Сначала {self.providers[s].name}", "callback_data": f"prio:{s}"}])
        rows.append(self._back_row("menu:settings"))
        return self._render(chat_id, f"Текущий приоритет: {cur}\nВыберите основной магазин:", {"inline_keyboard": rows}, edit_message_id)

    def show_threshold(self, chat_id: int, edit_message_id: int | None = None):
        p = self.profile(chat_id)
        rows = [
            [{"text": "2000 ₽", "callback_data": "num:switch_threshold:2000"},
             {"text": "3000 ₽", "callback_data": "num:switch_threshold:3000"},
             {"text": "5000 ₽", "callback_data": "num:switch_threshold:5000"}],
            [{"text": "Ввести своё значение", "callback_data": "ask:threshold"}],
            self._back_row("menu:settings"),
        ]
        return self._render(
            chat_id,
            f"Порог разделения на несколько корзин: {p['switch_threshold']:g} ₽\n"
            "До этой суммы собирается одна корзина, выше — возможна балансировка по магазинам.",
            {"inline_keyboard": rows},
            edit_message_id,
        )

    def show_diff(self, chat_id: int, edit_message_id: int | None = None):
        p = self.profile(chat_id)
        rows = [
            [{"text": "200 ₽", "callback_data": "num:balance_diff_threshold:200"},
             {"text": "300 ₽", "callback_data": "num:balance_diff_threshold:300"},
             {"text": "500 ₽", "callback_data": "num:balance_diff_threshold:500"}],
            [{"text": "Ввести своё значение", "callback_data": "ask:diff"}],
            self._back_row("menu:settings"),
        ]
        return self._render(
            chat_id,
            f"Разница сумм для разделения корзин: {p['balance_diff_threshold']:g} ₽\n"
            "Если разница между полными корзинами меньше или равна порогу, выбирается основной магазин.",
            {"inline_keyboard": rows},
            edit_message_id,
        )

    LENTA_MIN_ORDER = 1700.0

    @classmethod
    def _effective_min_cart(cls, min_cart: dict) -> dict:
        """Balancing minimums with Lenta's 1700 RUB minimum order applied."""
        out = dict(min_cart or {})
        try:
            if float(out.get("lenta", 0)) < cls.LENTA_MIN_ORDER:
                out["lenta"] = cls.LENTA_MIN_ORDER
        except (TypeError, ValueError):
            out["lenta"] = cls.LENTA_MIN_ORDER
        return out

    @staticmethod
    def _default_min_cart(sid: str) -> float:
        """Default minimum cart for balancing mode (Lenta has a 1700 RUB minimum order)."""
        return 1700.0 if sid == "lenta" else 1200.0

    def show_balance(self, chat_id: int, edit_message_id: int | None = None):
        p = self.profile(chat_id)
        bm = p["balance_min_cart"]
        lines = ["Минимальная стоимость корзины в режиме балансировки:"]
        rows = []
        for sid, prov in self.providers.items():
            lines.append(f"- {prov.name}: {bm.get(sid, self._default_min_cart(sid)):g} ₽")
            rows.append([{"text": f"Изменить для {prov.name}", "callback_data": f"ask:balance:{sid}"}])
        rows.append(self._back_row("menu:settings"))
        return self._render(chat_id, "\n".join(lines), {"inline_keyboard": rows}, edit_message_id)

    def show_triggers(self, chat_id: int, edit_message_id: int | None = None):
        p = self.profile(chat_id)
        sch = p.get("schedule") or {}
        hours = (p.get("loved_product_preflight") or {}).get("hours_before", 24)
        text = (
            f"Расписание автосборки: {', '.join(sch.get('days') or [])} в {sch.get('time')}\n"
            f"Напоминание про любимый продукт: за {hours} ч"
        )
        rows = [
            [{"text": "Ср и Сб 14:30", "callback_data": "sched:wed,sat:14:30"}],
            [{"text": "Пн и Чт 18:00", "callback_data": "sched:mon,thu:18:00"}],
            [{"text": "Ввести своё расписание", "callback_data": "ask:schedule"}],
            self._back_row("menu:settings"),
        ]
        return self._render(chat_id, text, {"inline_keyboard": rows}, edit_message_id)

    def show_questions(self, chat_id: int, edit_message_id: int | None = None):
        p = self.profile(chat_id)
        cur = p.get("question_level", "all")
        opts = [("all", "Все вопросы"), ("important", "Только важные"), ("critical", "Только критичные")]
        rows = [
            [{"text": f"{'[x] ' if k == cur else ''}{label}", "callback_data": f"qlevel:{k}"}]
            for k, label in opts
        ]
        rows.append(self._back_row("menu:settings"))
        return self._render(chat_id, f"Уровень уточняющих вопросов: {cur}", {"inline_keyboard": rows}, edit_message_id)

    def manifest_text(self, chat_id: int) -> str:
        p = self.profile(chat_id)
        items = p.get("manifest") or []
        can = [m["item"] for m in items if m.get("level") == "boosted"]
        cannot = [m["item"] for m in items if m.get("level") == "forbidden"]
        ok = [m["item"] for m in items if m.get("level") not in ("boosted", "forbidden")]
        return (
            "Манифест предпочтений:\n"
            f"Можно: {', '.join(can) if can else '—'}\n"
            f"Нельзя: {', '.join(cannot) if cannot else '—'}\n"
            f"Подходит: {', '.join(ok) if ok else '—'}"
        )

    def set_manifest_item(self, chat_id: int, item: str, level: str):
        """Add or move an item to `level`, removing any previous entry with the same name."""
        name = (item or "").strip()
        if not name:
            return
        p = self.profile(chat_id)
        items = p.setdefault("manifest", [])
        low = name.lower()
        p["manifest"] = [m for m in items if (m.get("item") or "").strip().lower() != low]
        p["manifest"].append({"item": name, "level": level})
        self.save_profile(chat_id, p)

    def show_manifest(self, chat_id: int, edit_message_id: int | None = None):
        rows = [
            [{"text": "Посмотреть манифест", "callback_data": "man:view"}],
            [{"text": "Добавить в Можно", "callback_data": "ask:manifest_boost"}],
            [{"text": "Добавить в Нельзя", "callback_data": "ask:manifest_forbid"}],
            [{"text": "Удалить поштучно", "callback_data": "man:edit"}],
            [{"text": "Очистить манифест", "callback_data": "man:reset"}],
            self._back_row("menu:main"),
        ]
        return self._render(chat_id, self.manifest_text(chat_id), {"inline_keyboard": rows}, edit_message_id)

    def show_manifest_edit(self, chat_id: int, edit_message_id: int | None = None, page: int = 0):
        p = self.profile(chat_id)
        items = p.get("manifest") or []
        if not items:
            return self.show_info(chat_id, "Манифест пуст — удалять нечего.", edit_message_id=edit_message_id, back="menu:manifest")
        lvl_ru = {"boosted": "можно", "forbidden": "нельзя", "normal": "подходит"}
        per_page = 12
        start = max(0, page) * per_page
        chunk = items[start:start + per_page]
        rows = [
            [{"text": f"Удалить: {m.get('item')} ({lvl_ru.get(m.get('level'), 'подходит')})",
              "callback_data": f"man:del:{start + i}"}]
            for i, m in enumerate(chunk)
        ]
        nav = []
        if page > 0:
            nav.append({"text": "Предыдущие", "callback_data": f"man:edit:{page - 1}"})
        if start + per_page < len(items):
            nav.append({"text": "Следующие", "callback_data": f"man:edit:{page + 1}"})
        if nav:
            rows.append(nav)
        rows.append(self._back_row("menu:manifest"))
        return self._render(chat_id, "Нажмите на пункт, чтобы удалить его:", {"inline_keyboard": rows}, edit_message_id)

    def show_address(self, chat_id: int, edit_message_id: int | None = None):
        p = self.profile(chat_id)
        cur = p.get("address") or "не задан"
        fmt = (p.get("lenta_format") or "super").lower()
        fmt_label = "Гипер Лента" if fmt == "hyper" else "Супер Лента"
        banned = p.get("lenta_banned_stores") or []
        hub = p.get("lenta_active_hub") or {}
        hub_line = ""
        if hub.get("label") and hub.get("address"):
            hub_line = f"Магазин: {hub.get('label')} ({hub.get('address')})\n"
        rows = [
            [{"text": "Ввести адрес доставки", "callback_data": "ask:address"}],
            [{"text": f"{'[x]' if fmt == 'hyper' else '[ ]'} Гипер Лента", "callback_data": "lenta_fmt:hyper"},
             {"text": f"{'[x]' if fmt == 'super' else '[ ]'} Супер Лента", "callback_data": "lenta_fmt:super"}],
            [{"text": f"Стоп-лист магазинов ({len(banned)}/5)", "callback_data": "lenta_ban:show"}],
            self._back_row("menu:shops"),
        ]
        text = (
            f"Лента — доставка\n"
            f"Адрес доставки: {cur}\n"
            f"Формат магазина: {fmt_label}\n"
            + hub_line +
            "Конкретный магазин Лента выбирает сама при оформлении."
        )
        return self._render(chat_id, text, {"inline_keyboard": rows}, edit_message_id)

    # ---------- Lenta banned stores (stop-list) ----------
    LENTA_BAN_MAX = 5

    def _add_lenta_banned(self, chat_id: int, p: dict, hub: dict):
        """Add a Lenta store to the chat stop-list (max 5, oldest evicted first)."""
        items = list(p.get("lenta_banned_stores") or [])
        sid = hub.get("store_id")
        items = [x for x in items if x.get("store_id") != sid]  # re-add moves it to the end
        items.append({"store_id": sid, "name": hub.get("name") or hub.get("label") or "",
                      "address": hub.get("address") or "", "ts": time.time()})
        warn = ""
        while len(items) > self.LENTA_BAN_MAX:
            old = items.pop(0)
            warn = f"Стоп-лист превысил {self.LENTA_BAN_MAX} магазинов — исключён самый давний: {old.get('name') or old.get('store_id')}."
            self.audit.log("lenta_ban_evict", {"store_id": old.get("store_id"), "name": old.get("name")}, chat_id=chat_id)
        p["lenta_banned_stores"] = items
        self.audit.log("lenta_ban_add", {"store_id": sid, "name": hub.get("name")}, chat_id=chat_id)
        if warn:
            self.send(chat_id, warn)
        return warn

    def _remove_lenta_banned(self, chat_id: int, p: dict, sid):
        items = [x for x in (p.get("lenta_banned_stores") or []) if str(x.get("store_id")) != str(sid)]
        p["lenta_banned_stores"] = items
        p.pop("lenta_active_hub", None)
        p.pop("lenta_store_id", None)
        self.save_profile(chat_id, p)
        self.audit.log("lenta_ban_remove", {"store_id": sid}, chat_id=chat_id)

    def show_lenta_banned(self, chat_id: int, edit_message_id: int | None = None):
        p = self.profile(chat_id)
        items = p.get("lenta_banned_stores") or []
        rows = []
        for it in items:
            label = (it.get("name") or f"Магазин {it.get('store_id')}")[:40]
            addr = (it.get("address") or "").strip()
            text = f"{label} — {addr}" if addr else label
            rows.append([{"text": text[:64], "callback_data": f"lenta_ban:del:{it.get('store_id')}"}])
        rows.append(self._back_row("menu:shop_lenta"))
        if not items:
            body = "Стоп-лист магазинов Ленты пуст.\nМагазин попадает сюда, если в его корзине нашлись отсутствующие товары."
        else:
            body = "Стоп-лист магазинов Ленты (нажмите на магазин, чтобы удалить из стоп-листа):"
        return self._render(chat_id, body, {"inline_keyboard": rows}, edit_message_id)

    LENTA_STOCK_ASK_LIMIT = 5

    def _ask_lenta_stock_check(self, chat_id: int, links, wishes_dicts: list):
        """After sending a Lenta cart link ask whether every item was in stock."""
        if not any(sid == "lenta" for sid, _u, _t in (links or [])):
            return
        pr = self.profile(chat_id)
        hub_id = (pr.get("lenta_active_hub") or {}).get("store_id")
        if pr.get("lenta_stock_ok_hub") == hub_id and int(pr.get("lenta_stock_ok_count") or 0) >= self.LENTA_STOCK_ASK_LIMIT:
            return  # this hub already confirmed "all in stock" 5 times
        kb = {"inline_keyboard": [[
            {"text": "Всё в наличии", "callback_data": "lenta_check:ok"},
            {"text": "Есть отсутствующие", "callback_data": "lenta_check:missing"},
        ]]}
        self.pending[chat_id] = {"kind": "lenta_check", "wishes": list(wishes_dicts or [])}
        self.send(chat_id, "В корзине Ленты всё есть в наличии или часть товаров отмечена как «закончился»?", reply_markup=kb)

    def _rebuild_after_ban(self, chat_id: int, wishes: list):
        """Re-run the purchase with the banned hub (falls back to the next nearest store)."""
        from .parsing import Wish
        ws = [Wish(**{k: v for k, v in d.items() if k in Wish.__dataclass_fields__}) for d in (wishes or [])]
        if not ws:
            self.send(chat_id, "Список продуктов пуст — нечего пересобирать.")
            return
        self._run_with_wishes(chat_id, ws, trigger="rebuild")

    def _ack_callback(self, cq: dict):
        """Best-effort answerCallbackQuery: a network error here must never break the handler."""
        try:
            self.api.call_json("answerCallbackQuery", {"callback_query_id": cq.get("id")})
        except Exception:
            pass

    # ---------- callbacks ----------
    def handle_callback(self, cq: dict):
        # Always acknowledge first (stops Telegram's loading spinner), ignoring a transient
        # network failure — otherwise the whole callback would be lost and the button would
        # appear "dead" until the user re-enters the menu.
        self._ack_callback(cq)
        data = cq.get("data", "")
        chat_id = cq["message"]["chat"]["id"]
        mid = cq["message"]["message_id"]
        if data.startswith("fav:"):
            action = data.split(":", 1)[1]
            self._handle_favorite_action(chat_id, mid, action)
            return
        if data.startswith("q:"):
            # q:<qid>:<yes|no|alt>
            parts = data.split(":")
            if len(parts) >= 3:
                self._handle_question_action(chat_id, mid, parts[1], parts[2])
            return
        if data.startswith("acc:"):
            action = data.split(":", 1)[1]
            if action == "vk_keys":
                self.cmd_vkusvill_setup(chat_id, back_message_id=mid)
            elif action == "vk_login":
                self._vk_start_login(chat_id, edit_message_id=mid)
            elif action == "vk_logout":
                p = self.profile(chat_id)
                oa = p.get("oauth") or {}
                oa.pop("tokens", None)
                p["oauth"] = oa
                self.save_profile(chat_id, p)
                self.show_accounts(chat_id, mid)
            elif action == "vk_help":
                self.show_info(chat_id, self.accounts_help_text(), edit_message_id=mid, back="menu:shop_vv")
            elif action == "refresh":
                self.show_accounts(chat_id, mid)
            return
        if data.startswith("menu:"):
            action = data.split(":", 1)[1]
            if action in ("main", "back"):
                self._cleanup_setup(chat_id)
                self.show_menu(chat_id, edit_message_id=mid)
            elif action in ("collect", "sobiray"):
                self._delete_message(chat_id, mid)
                self._last_menu_msg.pop(chat_id, None)
                self.run_purchase(chat_id, trigger="command")
            elif action == "favorite":
                self._delete_message(chat_id, mid)
                self._last_menu_msg.pop(chat_id, None)
                self.run_favorite_pick(chat_id)
            elif action in ("shops", "shop_vv", "accounts", "shop_lenta", "address", "adres"):
                if action == "shop_vv":
                    self.show_shop_vv(chat_id, mid)
                elif action in ("shop_lenta", "address", "adres"):
                    self.show_shop_lenta(chat_id, mid)
                else:
                    self.show_shops(chat_id, mid)
            elif action in ("stores", "magaziny"):
                self.show_stores(chat_id, mid)
            elif action in ("priority", "prioritet"):
                self.show_priority(chat_id, mid)
            elif action in ("threshold", "porog"):
                self.show_threshold(chat_id, mid)
            elif action == "diff":
                self.show_diff(chat_id, mid)
            elif action in ("balance", "balans"):
                self.show_balance(chat_id, mid)
            elif action in ("triggers", "triggery"):
                self.show_triggers(chat_id, mid)
            elif action in ("questions", "voprosy"):
                self.show_questions(chat_id, mid)
            elif action == "manifest":
                self.show_manifest(chat_id, mid)
            elif action in ("settings",):
                self.show_settings(chat_id, mid)
            elif action in ("reset", "sbros"):
                kb = {"inline_keyboard": [[
                    {"text": "Удалить", "callback_data": "reset:confirm"},
                    {"text": "Назад", "callback_data": "menu:main"},
                ]]}
                self._render(
                    chat_id,
                    "Очистить список продуктов?\n\n"
                    "В чате будут удалены почти все сообщения (сообщения с продуктами, ссылки на корзины, "
                    "вопросы и ответы бота). Останется только файл конфигурации profile.yaml (не удалять!).",
                    kb, mid)

            elif action in ("profile", "profil"):
                self.show_settings(chat_id, mid)
            elif action in ("help", "pomoshch"):
                self.show_help(chat_id, mid)
            return
        if data.startswith("prio:"):
            first = data.split(":", 1)[1]
            p = self.profile(chat_id)
            rest = [s for s in self.providers if s != first]
            p["store_priority"] = [first] + rest
            self.save_profile(chat_id, p)
            self.show_priority(chat_id, mid)
            return
        if data.startswith("num:"):
            _, key, val_s = data.split(":", 2)
            p = self.profile(chat_id)
            p[key] = float(val_s)
            self.save_profile(chat_id, p)
            if key == "balance_diff_threshold":
                self.show_diff(chat_id, mid)
            else:
                self.show_threshold(chat_id, mid)
            return
        if data.startswith("sched:"):
            _, days_s, hm = data.split(":", 2)
            p = self.profile(chat_id)
            p["schedule"] = {"days": days_s.split(","), "time": hm}
            self.save_profile(chat_id, p)
            self.show_triggers(chat_id, mid)
            return
        if data.startswith("qlevel:"):
            lvl = data.split(":", 1)[1]
            p = self.profile(chat_id)
            p["question_level"] = lvl
            self.save_profile(chat_id, p)
            self.show_questions(chat_id, mid)
            return
        if data == "man:view":
            self.show_info(chat_id, self.manifest_text(chat_id), edit_message_id=mid, back="menu:manifest")
            return
        if data == "man:edit" or data.startswith("man:edit:"):
            page = int(data.split(":", 2)[2]) if data.count(":") == 2 else 0
            self.show_manifest_edit(chat_id, edit_message_id=mid, page=page)
            return
        if data.startswith("man:del:"):
            idx = int(data.split(":", 2)[2])
            p = self.profile(chat_id)
            items = p.get("manifest") or []
            if 0 <= idx < len(items):
                items.pop(idx)
                p["manifest"] = items
                self.save_profile(chat_id, p)
            if items:
                self.show_manifest_edit(chat_id, edit_message_id=mid, page=0)
            else:
                self.show_manifest(chat_id, mid)
            return
        if data == "man:reset":
            p = self.profile(chat_id)
            p["manifest"] = []
            self.save_profile(chat_id, p)
            self.show_manifest(chat_id, mid)
            return
        if data.startswith("lenta_fmt:"):
            fmt = data.split(":", 1)[1].strip().lower()
            if fmt not in ("hyper", "super"):
                fmt = "super"
            p = self.profile(chat_id)
            p["lenta_format"] = fmt
            p.pop("lenta_store_id", None)
            p.pop("lenta_hub_name", None)
            self.save_profile(chat_id, p)
            self.show_address(chat_id, edit_message_id=mid)
            return
        if data.startswith("lenta_check:"):
            act = data.split(":", 1)[1].strip()
            pend = self.pending.pop(chat_id, None) or {}
            self._delete_message(chat_id, mid)
            if act == "ok":
                self.audit.log("lenta_stock_ok", {}, chat_id=chat_id)
                # Count confirmations per hub; stop asking after LENTA_STOCK_ASK_LIMIT of them.
                pr = self.profile(chat_id)
                hub_id = (pr.get("lenta_active_hub") or {}).get("store_id")
                if pr.get("lenta_stock_ok_hub") != hub_id:
                    pr["lenta_stock_ok_hub"] = hub_id
                    pr["lenta_stock_ok_count"] = 0
                pr["lenta_stock_ok_count"] = int(pr.get("lenta_stock_ok_count") or 0) + 1
                self.save_profile(chat_id, pr)
                return
            # "Есть отсутствующие" -> ban current hub and rebuild the cart with another one
            p = self.profile(chat_id)
            hub = p.get("lenta_active_hub") or {}
            sid = hub.get("store_id")
            if sid is None:
                sid = self.providers.get("lenta").store_id if self.providers.get("lenta") else None
            if sid is not None:
                self._add_lenta_banned(chat_id, p, {"store_id": int(sid),
                                                    "name": hub.get("label") or f"Магазин {sid}",
                                                    "address": hub.get("address") or ""})
            p.pop("lenta_store_id", None)
            p.pop("lenta_active_hub", None)
            self.save_profile(chat_id, p)
            wishes = pend.get("wishes") or []
            # Remove the previous iteration's cart link message and question so the
            # chat only keeps the fresh rebuild output.
            for old_mid in self._cart_msg_ids.pop(chat_id, []) or []:
                self._delete_message(chat_id, old_mid)
            res = self.send(chat_id, "Понял. Этот магазин добавлен в стоп-лист — собираю корзину заново с другим гипером…")
            note_mid = None
            if isinstance(res, dict):
                note_mid = (res.get("result") or {}).get("message_id")
            self._rebuild_after_ban(chat_id, wishes)
            if note_mid:
                self._delete_message(chat_id, note_mid)
            return
        if data.startswith("lenta_ban:"):
            act = data.split(":", 1)[1].strip()
            p = self.profile(chat_id)
            if act == "show":
                self.show_lenta_banned(chat_id, edit_message_id=mid)
                return
            if act.startswith("del:"):
                sid = act.split(":", 1)[1]
                self._remove_lenta_banned(chat_id, p, sid)
                self.show_lenta_banned(chat_id, edit_message_id=mid)
                return
            return
        if data == "reset:confirm":
            self._delete_message(chat_id, mid)
            # keep the profile.yaml document alive
            keep = set()
            ref = self.state.get_profile_ref(chat_id)
            if ref and ref.get("message_id"):
                keep.add(int(ref["message_id"]))
            for d in self.state.list_profile_docs(chat_id):
                if d.get("message_id"):
                    keep.add(int(d["message_id"]))
            prof_pid = self.profile(chat_id).get("profile_message_id")
            if prof_pid:
                keep.add(int(prof_pid))
            # delete every tracked message (bot + user, all authors) except the profile file
            todo = list(self.state.get_msg_ids(chat_id))
            for m_id in self.state.get_user_message_ids(chat_id):
                if m_id not in todo:
                    todo.append(m_id)
            deleted = 0
            for m_id in todo:
                if not m_id or m_id in keep or int(m_id) >= 900000:
                    continue
                self._delete_message(chat_id, m_id)
                deleted += 1
            self.state.clear_messages(chat_id)
            self.state.clear_msg_ids(chat_id)
            self.audit.log("reset_confirmed", {"deleted": deleted}, chat_id=chat_id)
            self.show_info(chat_id, "Список продуктов очищен. Почти все сообщения удалены, конфигурация сохранена.")
            return
        if data.startswith("ask:"):
            self._start_input_prompt(chat_id, data.split(":", 1)[1], menu_message_id=mid)
            return
        if data.startswith("choose:"):
            sid = data.split(":", 1)[1]
            pend = self.pending.pop(chat_id, None)
            self._delete_message(chat_id, mid)
            if pend and sid in pend["picks"]:
                try:
                    cart = self.providers[sid].create_cart(pend["picks"][sid])
                    links, warnings = [], []
                    if cart.get("url"):
                        links.append((sid, cart["url"], pend["totals"][sid]))
                    else:
                        warnings.append(f"{self.providers[sid].name}: корзина не создана")
                    self.send_run(chat_id, links, warnings, pend.get("mode", "A"), pend.get("S", 0), pend.get("trigger", "choose"))
                    self._ask_lenta_stock_check(chat_id, links, pend.get("wishes") or [])
                except Exception as e:
                    self.send(chat_id, f"Ошибка создания корзины: {e}")
            return
        if data.startswith("auth:"):
            _, action, bad = data.split(":", 2)
            self.pending.pop(chat_id, None)
            self._delete_message(chat_id, mid)
            if action == "wait":
                self.send(chat_id, "Хорошо, повторю запуск через 1 час.")
                self.schedule_retry(chat_id, 3600)
            else:
                p = self.profile(chat_id)
                p["stores"] = [s for s in p["stores"] if s != bad] or list(p["stores"])
                self.profiles[chat_id] = p
                self.run_purchase(chat_id, trigger="auth_continue")
            return
        if data.startswith("store:"):
            s = data.split(":", 1)[1]
            p = self.profile(chat_id)
            if s in p["stores"]:
                if len(p["stores"]) > 1:
                    p["stores"].remove(s)
            elif s in self.providers:
                p["stores"].append(s)
            p["store_priority"] = list(p["stores"])
            self.save_profile(chat_id, p)
            self.show_stores(chat_id, mid)

    # ---------- interactive text prompts (no "/" commands) ----------
    def _cleanup_setup(self, chat_id: int):
        st = self.setup_state.pop(chat_id, None) or {}
        for k in ("msg1", "msg2", "prompt_msg"):
            if st.get(k):
                self._delete_message(chat_id, st[k])

    def _start_input_prompt(self, chat_id: int, kind: str, menu_message_id: int | None = None):
        self._cleanup_setup(chat_id)
        prompts = {
            "address": ("Пришлите адрес доставки отдельным сообщением (например: Москва, ул. Ленина, 1).", "menu:shop_lenta"),
            "threshold": ("Пришлите порог разделения на несколько корзин в рублях отдельным сообщением (например: 3500).", "menu:threshold"),
            "diff": ("Пришлите разницу сумм для разделения корзин в рублях отдельным сообщением (например: 300).", "menu:diff"),
            "schedule": ("Пришлите дни и время отдельным сообщением (например: wed,sat 15:00).", "menu:triggers"),
            "manifest_boost": ("Напишите название продукта или бренда для повышенного приоритета отдельным сообщением.", "menu:manifest"),
            "manifest_forbid": ("Напишите название продукта или бренда, который не нужно брать, отдельным сообщением.", "menu:manifest"),
        }
        if kind.startswith("balance:"):
            sid = kind.split(":", 1)[1]
            name = self.providers[sid].name if sid in self.providers else sid
            text = f"Пришлите минимальную стоимость корзины для {name} в рублях отдельным сообщением (например: 1500)."
            back = "menu:balance"
        else:
            text, back = prompts.get(kind, ("Пришлите значение отдельным сообщением.", "menu:main"))
        kb = {"inline_keyboard": [[{"text": "Отмена", "callback_data": back}]]}
        res = self._render(chat_id, text, kb, edit_message_id=None, is_menu=False)
        pmid = (res or {}).get("result", {}).get("message_id")
        self.setup_state[chat_id] = {"step": f"input:{kind}", "prompt_msg": pmid, "menu_msg": menu_message_id}

    def cmd_address(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if arg:
            p["address"] = arg
            p.pop("lenta_lat", None)
            p.pop("lenta_lon", None)
            p.pop("lenta_store_id", None)
            p.pop("lenta_hub_name", None)
            p.pop("lenta_active_hub", None)
            p["lenta_banned_stores"] = []
            coords = geocode_address(arg)
            if coords:
                p["lenta_lat"], p["lenta_lon"] = coords
            self.save_profile(chat_id, p)
        self.show_address(chat_id)

    def cmd_set_number(self, chat_id: int, key: str, arg: str, label: str):
        p = self.profile(chat_id)
        if arg:
            try:
                p[key] = float(arg.replace(",", "."))
                self.save_profile(chat_id, p)
            except ValueError:
                pass
        self.show_threshold(chat_id)

    def cmd_balance(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if arg:
            toks = arg.replace(",", " ").split()
            i = 0
            while i + 1 < len(toks):
                if toks[i] in self.providers:
                    try:
                        p["balance_min_cart"][toks[i]] = float(toks[i + 1])
                    except ValueError:
                        pass
                    i += 2
                else:
                    i += 1
            self.save_profile(chat_id, p)
        self.show_balance(chat_id)

    def cmd_priority(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if arg:
            order = [s.strip().lower() for s in arg.replace(",", " ").split() if s.strip() in self.providers]
            if order:
                p["store_priority"] = order
                self.save_profile(chat_id, p)
        self.show_priority(chat_id)

    def cmd_questions(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        arg = arg.strip().lower()
        if arg in ("all", "important", "critical"):
            p["question_level"] = arg
            self.save_profile(chat_id, p)
        self.show_questions(chat_id)

    def cmd_accounts(self, chat_id: int, arg: str):
        parts = (arg or "").strip().lower().split()
        if parts and parts[0] in ("help", "помощь", "справка", "?"):
            self.show_info(chat_id, self.accounts_help_text(), back="menu:shop_vv")
            return
        if parts and parts[0] in ("set", "задать", "секрет", "secrets"):
            toks0 = (arg or "").strip().split(None, 2)
            key = toks0[1].lower() if len(toks0) > 1 else ""
            val = toks0[2].strip() if len(toks0) > 2 else ""
            if key in ("vkusvill", "вкусвилл", "вв", "vv"):
                toks = val.split()
                if len(toks) >= 2:
                    cid, csec = toks[0], toks[1]
                    redir = toks[2] if len(toks) > 2 else "https://157-228-141-19.nip.io/callback"
                    scope = " ".join(toks[3:]) if len(toks) > 3 else ""
                    self.oauth.set_client(chat_id, cid, csec, redir, scope)
            self.show_accounts(chat_id)
            return
        if parts and parts[0] in ("code", "код"):
            raw = (arg or "").strip()
            raw = raw.split(None, 1)[1] if " " in raw else ""
            res = self._oauth_accept_code(chat_id, raw)
            self.show_info(chat_id, res, back="menu:shop_vv")
            return
        if parts and parts[0] in ("connect", "подключить"):
            store = parts[1] if len(parts) > 1 else ""
            if store in ("vkusvill", "вкусвилл", "вв", "vv") and self.oauth.chat_config(chat_id).configured:
                self._vk_start_login(chat_id)
                return
            if store in ("lenta", "лента"):
                self.show_info(chat_id, "Лента работает анонимно — авторизация не требуется.", back="menu:shop_lenta")
                return
        self.show_accounts(chat_id)

    def accounts_keyboard(self, chat_id: int):
        p = self.profile(chat_id)
        oa = p.get("oauth") or {}
        has_keys = bool(oa.get("client_id") and oa.get("client_secret"))
        authorized = self.oauth.is_authorized(chat_id)
        rows = []
        if not has_keys:
            rows.append([{"text": "Ввести ключи ВкусВилл", "callback_data": "acc:vk_keys"}])
        elif authorized:
            rows.append([{"text": "Отключить ВкусВилл", "callback_data": "acc:vk_logout"}])
        else:
            rows.append([{"text": "Войти в ВкусВилл", "callback_data": "acc:vk_login"}])
            rows.append([{"text": "Заменить ключи", "callback_data": "acc:vk_keys"}])
        rows.append([{"text": "Как подключить", "callback_data": "acc:vk_help"},
                     ])
        rows.append([{"text": "Обновить", "callback_data": "acc:refresh"}])
        rows.append(self._back_row("menu:shops"))
        return {"inline_keyboard": rows}

    def accounts_status_text(self, chat_id: int) -> str:
        p = self.profile(chat_id)
        oa = p.get("oauth") or {}
        lines = ["ВкусВилл — аккаунт:"]
        if oa.get("client_id") and oa.get("client_secret"):
            lines.append("• ВкусВилл: ключи сохранены (в этом чате), "
                         f"вход {'выполнен' if self.oauth.is_authorized(chat_id) else 'не выполнен'}")
        else:
            lines.append("• ВкусВилл: ключи не заданы")
        lines.append("• Лента: работает анонимно, авторизация не нужна")
        return "\n".join(lines)

    def show_accounts(self, chat_id: int, edit_message_id: int | None = None):
        return self._render(chat_id, self.accounts_status_text(chat_id),
                            self.accounts_keyboard(chat_id), edit_message_id)

    def _vk_start_login(self, chat_id: int, edit_message_id: int | None = None):
        try:
            started = self.oauth.start_auth(chat_id)
        except Exception as e:
            self.show_info(chat_id, f"Не удалось начать вход: {e}", edit_message_id=edit_message_id, back="menu:shop_vv")
            return
        kb = {"inline_keyboard": [
            [{"text": "Войти во ВкусВилл", "url": started["url"]}],
            [{"text": "Обновить статус", "callback_data": "acc:refresh"}],
            self._back_row("menu:shop_vv"),
        ]}
        self._render(
            chat_id,
            "Нажмите кнопку и войдите в аккаунт ВкусВилл. После входа вернитесь в чат и нажмите «Обновить статус».",
            kb, edit_message_id=edit_message_id,
        )

    def cmd_vkusvill_setup(self, chat_id: int, back_message_id: int | None = None):
        """Start the step-by-step OAuth credentials dialog (client_id, then secret)."""
        self._cleanup_setup(chat_id)
        kb = {"inline_keyboard": [[{"text": "Отмена", "callback_data": "menu:shop_vv"}]]}
        res = self._render(
            chat_id,
            "Шаг 1 из 2. Пришлите client_id отдельным сообщением.\n\n"
            "Где взять: зарегистрируйте OAuth-клиент на https://vkusvill.ru/oauth/registration/ "
            "(Redirect URI: https://157-228-141-19.nip.io/callback). "
            "client_id и client_secret придут на почту, которую вы указывали при регистрации.",
            kb,
            is_menu=False,
        )
        mid = (res or {}).get("result", {}).get("message_id")
        self.setup_state[chat_id] = {"step": "client_id", "msg1": mid, "menu_msg": back_message_id}

    def handle_setup_step(self, chat_id: int, msg: dict, text: str):
        st = self.setup_state.get(chat_id) or {}
        step = st.get("step")
        value = (text or "").strip()
        user_mid = msg.get("message_id")

        if step == "client_id":
            self._delete_message(chat_id, st.get("msg1"))
            self._delete_message(chat_id, user_mid)
            st["client_id"] = value
            st["step"] = "secret"
            kb = {"inline_keyboard": [[{"text": "Отмена", "callback_data": "menu:shop_vv"}]]}
            res = self._render(
                chat_id,
                "Шаг 2 из 2. Пришлите client_secret отдельным сообщением.\n"
                "Он находится в том же письме от ВкусВилла.",
                kb,
                is_menu=False,
            )
            st["msg2"] = (res or {}).get("result", {}).get("message_id")
            self.setup_state[chat_id] = st
            return

        if step == "secret":
            cid = st.get("client_id", "")
            csec = value
            self._delete_message(chat_id, user_mid)
            self._delete_message(chat_id, st.get("msg2"))
            menu_mid = st.get("menu_msg")
            res = self.oauth.verify_client(cid, csec)
            self.setup_state.pop(chat_id, None)
            if res.get("ok"):
                self.oauth.set_client(chat_id, cid, csec)
                self.show_accounts(chat_id, edit_message_id=menu_mid)
            else:
                kb = {"inline_keyboard": [
                    [{"text": "Повторить ввод ключей", "callback_data": "acc:vk_keys"}],
                    self._back_row("menu:shop_vv"),
                ]}
                self._render(chat_id, f"Ключи не подошли ({res.get('error')}). Проверьте client_id и client_secret.", kb)
            return

        if step and step.startswith("input:"):
            kind = step.split(":", 1)[1]
            self._delete_message(chat_id, user_mid)
            self._delete_message(chat_id, st.get("prompt_msg"))
            menu_mid = st.get("menu_msg")
            self.setup_state.pop(chat_id, None)
            p = self.profile(chat_id)
            if kind == "address":
                p["address"] = value
                p.pop("lenta_lat", None)
                p.pop("lenta_lon", None)
                p.pop("lenta_store_id", None)
                p.pop("lenta_hub_name", None)
                p.pop("lenta_active_hub", None)
                p["lenta_banned_stores"] = []
                coords = geocode_address(value)
                if coords:
                    p["lenta_lat"], p["lenta_lon"] = coords
                self.save_profile(chat_id, p)
                self.show_address(chat_id, edit_message_id=menu_mid)
            elif kind == "threshold":
                try:
                    p["switch_threshold"] = float(value.replace(",", "."))
                    self.save_profile(chat_id, p)
                except ValueError:
                    pass
                self.show_threshold(chat_id, edit_message_id=menu_mid)
            elif kind == "diff":
                try:
                    p["balance_diff_threshold"] = float(value.replace(",", "."))
                    self.save_profile(chat_id, p)
                except ValueError:
                    pass
                self.show_diff(chat_id, edit_message_id=menu_mid)
            elif kind.startswith("balance:"):
                sid = kind.split(":", 1)[1]
                try:
                    p["balance_min_cart"][sid] = float(value.replace(",", "."))
                    self.save_profile(chat_id, p)
                except ValueError:
                    pass
                self.show_balance(chat_id, edit_message_id=menu_mid)
            elif kind == "schedule":
                self.cmd_triggers(chat_id, value)
                if menu_mid:
                    self.show_triggers(chat_id, edit_message_id=menu_mid)
            elif kind == "manifest_boost":
                self.set_manifest_item(chat_id, value, "boosted")
                self.show_manifest(chat_id, edit_message_id=menu_mid)
            elif kind == "manifest_forbid":
                self.set_manifest_item(chat_id, value, "forbidden")
                self.show_manifest(chat_id, edit_message_id=menu_mid)
            return

        self.setup_state.pop(chat_id, None)

    def _set_oauth_state(self, chat_id: int, state: dict):
        """Persist OAuth secrets/tokens in the CHAT profile (Telegram, pinned file)."""
        p = self.profile(chat_id)
        p["oauth"] = state
        self.save_profile(chat_id, p)

    def _oauth_accept_code(self, chat_id: int, raw: str) -> str:
        """Fallback for OAuth: accept either the whole redirect URL or 'code state' pair."""
        import urllib.parse as up
        raw = (raw or "").strip()
        if not raw:
            return "Пришлите ссылку из адресной строки после входа во ВкусВилл."
        if raw.startswith("http"):
            q = {k: v[0] for k, v in up.parse_qs(up.urlparse(raw).query).items()}
            code, state = q.get("code", ""), q.get("state", "")
        else:
            toks = raw.split()
            code = toks[0] if toks else ""
            state = toks[1] if len(toks) > 1 else ""
        res = self.oauth.handle_callback({"code": code, "state": state})
        if res.get("ok"):
            self._delete_message(chat_id, self.setup_state.get(chat_id, {}).get("prompt_msg"))
            return "Аккаунт ВкусВилл подключён."
        return f"Не удалось завершить вход ({res.get('error')}). Откройте меню Аккаунты и попробуйте войти снова."

    def accounts_help_text(self) -> str:
        return (
            "Как подключить ВкусВилл (3 шага):\n"
            "1. Зарегистрируйте OAuth-клиент на https://vkusvill.ru/oauth/registration/ — "
            "в поле Redirect URI впишите https://157-228-141-19.nip.io/callback.\n"
            "   client_id и client_secret придут на почту, указанную при регистрации.\n"
            "2. Нажмите «Ввести ключи ВкусВилл» и пришлите отдельными сообщениями client_id, затем client_secret.\n"
            "3. Нажмите «Войти в ВкусВилл» и подтвердите вход.\n\n"
            "Лента работает анонимно — авторизация не нужна.\n"
            "Без входа во ВкусВилл доступны поиск и корзина; вход добавляет наличие по адресу и скидки."
        )

    def cmd_triggers(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if arg and arg.strip().lower() != "show":
            toks = arg.split()
            days = None
            tm = None
            for t in toks:
                low = t.lower()
                if "," in low or low in ("wed", "sat", "mon", "tue", "thu", "fri", "sun"):
                    days = [d.strip()[:3] for d in low.replace(";", ",").split(",") if d.strip()]
                elif ":" in low:
                    try:
                        hh, mm = low.split(":")[:2]
                        if 0 <= int(hh) < 24 and 0 <= int(mm) < 60:
                            tm = f"{int(hh):02d}:{int(mm):02d}"
                    except ValueError:
                        pass
            if days:
                p.setdefault("schedule", {})["days"] = days
            if tm:
                p.setdefault("schedule", {})["time"] = tm
            self.save_profile(chat_id, p)
        if not arg or arg.strip().lower() == "show":
            self.show_triggers(chat_id)

    def cmd_manifest(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if arg:
            low = arg.lower()
            if low.startswith("+"):
                self.set_manifest_item(chat_id, arg[1:].strip(), "boosted")
            elif low.startswith("-"):
                self.set_manifest_item(chat_id, arg[1:].strip(), "forbidden")
            elif low == "reset":
                p["manifest"] = []
                self.save_profile(chat_id, p)
        self.show_manifest(chat_id)

    def maybe_trigger(self, chat_id: int, text: str, msg: dict):
        if "собирай" in text.lower():
            self.run_purchase(chat_id, trigger="command")

    # ---------- purchase pipeline ----------
    def _search_pool(self, prov, query: str, pool: int):
        """Load candidates page by page until the pool size is reached or the store runs out."""
        out, seen = [], set()
        for page in range(1, max(1, (pool + 9) // 10) + 1):
            chunk = prov.search(query, limit=10, page=page)
            if not chunk:
                break
            for c in chunk:
                cid = c.get("id")
                if cid in seen:
                    continue
                seen.add(cid)
                out.append(c)
            if len(out) >= pool:
                break
        return out[:pool] if pool > 0 else out

    def _llm_parse(self, msgs: List[dict]):
        """LLM batch parse of the message buffer; falls back to deterministic parser."""
        if not self.llm:
            return None
        try:
            payload = [{"message_id": m.get("message_id"), "author": m.get("author"), "text": m.get("text")} for m in msgs]
            self.llm_calls += 1
            rows = self.llm.parse_wishes(payload)
            from .parsing import Wish
            raw_by_mid = {m.get("message_id"): (m.get("text") or "") for m in msgs}
            wishes = []
            for r in rows:
                w = Wish(
                    name=(r.get("name") or "").strip(),
                    qty=float(r.get("qty") or 1),
                    unit=(r.get("unit") or "шт"),
                    weight=r.get("weight") if r.get("weight") is not None else r.get("qty") if (r.get("unit") in ("кг", "л")) else None,
                    weight_unit=r.get("weight_unit") or (r.get("unit") if r.get("unit") in ("кг", "л") else None),
                    brand=r.get("brand"), fat=r.get("fat"), max_price=r.get("max_price"),
                    allow_substitute=True if r.get("allow_substitute") is None else bool(r.get("allow_substitute")),
                    only_exact=bool(r.get("only_exact")),
                    source_message_id=r.get("source_message_id"),
                    author=None,
                    # keep the ORIGINAL chat text (with "3 кг"/"10 пачек") so the
                    # weight/quantity is never lost on later rebuilds
                    text=(raw_by_mid.get(r.get("source_message_id")) or (r.get("name") or "")).strip(),
                )
                if w.weight is not None and w.weight_unit is None:
                    w.weight_unit = "кг"
                if w.weight is None and w.qty <= 1:
                    # fall back to the deterministic parser for "3 кг" / "10 пачек"
                    try:
                        from .parsing import parse_wish
                        d = parse_wish(w.text or w.name)
                        if d.weight is not None:
                            w.weight, w.weight_unit, w.unit = d.weight, d.weight_unit, d.unit
                        if d.qty > 1:
                            w.qty = d.qty
                    except Exception:
                        pass
                if not w.name:
                    continue
                wishes.append(w)
            return wishes or None
        except Exception:
            traceback.print_exc()
            return None

    def _apply_chat_token(self, chat_id: int):
        """Use the chat's VV OAuth token and chosen Lenta hub (if configured) for this run."""
        prov = self.providers.get("vkusvill")
        if prov and hasattr(prov, "set_token"):
            tok = self.oauth.load_tokens(chat_id)
            token = tok.get("access_token") if tok else None
            if tok and tok.get("refresh_token"):
                saved_at = tok.get("saved_at") or 0
                expires_in = tok.get("expires_in") or 0
                if expires_in and saved_at and time.time() > (float(saved_at) + float(expires_in) - 300):
                    try:
                        refreshed = self.oauth.refresh(chat_id)
                        if refreshed:
                            token = refreshed
                    except Exception:
                        traceback.print_exc()
            prov.set_token(token)
        lenta = self.providers.get("lenta")
        if lenta and hasattr(lenta, "set_location"):
            p = self.profile(chat_id)
            lat, lon = p.get("lenta_lat"), p.get("lenta_lon")
            fmt = (p.get("lenta_format") or "super").lower()
            store_id = p.get("lenta_store_id")
            # No manual store pick anymore: resolve the nearest store of the chosen
            # format for the delivery address (Lenta decides the actual store itself).
            ban_ids = [b.get("store_id") for b in (p.get("lenta_banned_stores") or []) if b.get("store_id")]
            if store_id is None and lat is not None and lon is not None and hasattr(lenta, "nearest_store"):
                try:
                    hub = lenta.nearest_store(lat, lon, fmt=fmt, city=infer_city(p.get("address") or ""),
                                              banned_ids=ban_ids)
                    if hub:
                        store_id = hub.get("store_id")
                        p["lenta_active_hub"] = hub
                except Exception:
                    traceback.print_exc()
            lenta.set_location(store_id=store_id, latitude=lat, longitude=lon)

    def _update_progress(self, chat_id: int, progress_mid: Optional[int], text: str) -> Optional[int]:
        """Update a single transient progress message (no LLM)."""
        if progress_mid is None:
            try:
                res = self.api.call_json("sendMessage", {"chat_id": chat_id, "text": text})
                if isinstance(res, dict):
                    msg = res.get("result") if isinstance(res.get("result"), dict) else res
                    mid = msg.get("message_id")
                    if mid:
                        return int(mid)
            except Exception:
                return None
            return None
        try:
            self.api.call_json("editMessageText", {"chat_id": chat_id, "message_id": progress_mid, "text": text})
        except Exception:
            pass
        return progress_mid

    def _prune_deleted_messages(self, chat_id: int, msgs: List[dict]) -> List[dict]:
        """Drop wishes whose original chat message was deleted by the user.

        Telegram has no direct API to check a message, so we use a harmless empty
        reaction probe (`setMessageReaction` with reaction=[]) — it returns
        "message to react not found" for deleted messages. Synthetic ids (>= 900000)
        used for rebuilds are skipped.
        """
        if not msgs or not hasattr(self.api, "message_exists"):
            return msgs
        alive: List[dict] = []
        checked = 0
        for m in msgs:
            mid = m.get("message_id")
            if not isinstance(mid, int) or mid >= 900000 or mid <= 0 or checked >= 40:
                alive.append(m)
                continue
            checked += 1
            try:
                exists = self.api.message_exists(chat_id, mid)
            except Exception:
                exists = None
            if exists is False:
                try:
                    self.state.mark_message_deleted(chat_id, mid)
                except Exception:
                    pass
                self.audit.log("wish_message_deleted", {"message_id": mid, "text": m.get("text")}, chat_id=chat_id)
                continue
            alive.append(m)
        return alive

    @staticmethod
    def _looks_like_address(text: str, address: str = "") -> bool:
        """Heuristic: a chat message is a delivery address, not a product wish."""
        low = (text or "").strip().lower()
        if not low:
            return False
        addr = (address or "").strip().lower()
        if addr and (low == addr or low in addr or addr in low):
            return True
        words = low.split()
        addr_words = ("проезд", "улица", "ул.", "переулок", "шоссе", "проспект", "пр-т", "бульвар",
                      "набережная", "дом", "д.", "корпус", "корп.", "к.", "кв.", "строение", "стр.")
        if any(w in low for w in addr_words) and any(ch.isdigit() for ch in low):
            return True
        # "Москва Ильменский проезд 14к3" — city + 3+ tokens with digits
        if len(words) >= 3 and any(ch.isdigit() for ch in low) and low.split()[0] in ("москва", "санкт-петербург"):
            return True
        return False

    def run_purchase(self, chat_id: int, trigger: str = "command"):
        self._apply_chat_token(chat_id)
        self.llm_calls = 0
        llm_warnings: List[str] = []
        p = self.profile(chat_id)
        msgs = self._prune_deleted_messages(chat_id, self.state.get_messages(chat_id))
        if not msgs:
            return  # no messages — silence
        progress_mid = self._update_progress(chat_id, None, "Сборка корзины: разбор списка...")
        try:
            return self._run_purchase_inner(chat_id, trigger, p, msgs, progress_mid, llm_warnings)
        finally:
            if progress_mid is not None:
                self._delete_message(chat_id, progress_mid)

    def _run_purchase_inner(self, chat_id: int, trigger: str, p: dict, msgs: list,
                            progress_mid: Optional[int], llm_warnings: List[str]):
        det_wishes = parse_messages(msgs)
        complex_msgs = [
            m for m in msgs
            if len((m.get("text") or "").split()) > 5 or "?" in (m.get("text") or "")
        ]
        unclear_ids = {w.source_message_id for w in det_wishes if w.unclear}
        need_llm_msgs = [
            m for m in msgs
            if m.get("message_id") in unclear_ids or m in complex_msgs
        ]
        used_llm_parse = False
        if need_llm_msgs and self.llm:
            llm_wishes = self._llm_parse(need_llm_msgs)
            if llm_wishes:
                used_llm_parse = True
                llm_ids = {m.get("message_id") for m in need_llm_msgs}
                clean_det = [w for w in det_wishes if w.source_message_id not in llm_ids and not w.unclear]
                wishes = dedupe_wishes(clean_det + llm_wishes)
            else:
                wishes = [w for w in det_wishes if not w.unclear]
        else:
            wishes = [w for w in det_wishes if not w.unclear]
        if wishes and p.get("address"):
            data_w = [w for w in wishes if not self._looks_like_address(w.text or w.name, p.get("address") or "")]
            if len(data_w) != len(wishes):
                skipped = [w.text or w.name for w in wishes if w not in data_w]
                self.audit.log("wish_address_skipped", {"skipped": skipped}, chat_id=chat_id)
                wishes = data_w
        if not wishes:
            return
        self.audit.log("run_start", {"trigger": trigger, "wishes": [w.text or w.name for w in wishes], "stores": p["stores"]}, chat_id=chat_id)
        # expand search queries with LLM (1 batch call, fresh context)
        if self.llm and wishes and hasattr(self.llm, "expand_queries"):
            self._update_progress(chat_id, progress_mid, "Сборка корзины: уточнение поисковых запросов...")
            try:
                self.llm_calls += 1
                raw_names = [w.text or w.name for w in wishes]
                expanded = self.llm.expand_queries(raw_names)
                self.audit.log("llm_expand", {"input": raw_names, "output": expanded}, chat_id=chat_id)
                for w, q in zip(wishes, expanded):
                    if q and isinstance(q, str) and q.strip():
                        w.search_query = q.strip()
            except Exception as e:
                self.audit.log("llm_expand_error", {"error": str(e)}, chat_id=chat_id)
                traceback.print_exc()

        stores = p["stores"]
        totals: Dict[str, float] = {}
        picks: Dict[str, List[dict]] = {}
        missing: Dict[str, List[str]] = {}
        auth_failed: List[str] = []
        alternatives_by_key: Dict[str, List[dict]] = {}
        wish_map: Dict[str, Dict[str, Any]] = {
            self._wish_key(w): {"wish": w, "stores": {}} for w in wishes
        }
        pool = int(p.get("search_pool_size") or 50)
        for sid in stores:
            prov = self.providers.get(sid)
            if not prov:
                continue
            items = []
            total = 0.0
            miss = []
            # Collect top-15 ranked candidates per wish for batch LLM selection
            candidates_by_key: Dict[str, Tuple[Any, List[dict], int]] = {}
            for idx_w, w in enumerate(wishes, 1):
                search_q = getattr(w, "search_query", None) or w.name
                self._update_progress(
                    chat_id, progress_mid,
                    f"Сборка корзины: поиск в {prov.name} ({idx_w}/{len(wishes)}) — {w.name}"
                )
                try:
                    res = self._search_pool(prov, search_q, pool)
                    if not res and search_q != w.name:
                        res = self._search_pool(prov, w.name, pool)
                except Exception as e:
                    if "401" in str(e):
                        auth_failed.append(sid)
                        miss.append(w.name)
                        continue
                    res = []
                if not res:
                    miss.append(w.name)
                    continue
                # If user named a brand/modifier (e.g. "северная долина") that VkusVill does not
                # put into product names, search the catalog by the brand phrase itself.
                mod_found, head_tok, modifier = modifier_in_candidates(w.text or w.name, res)
                if not mod_found and modifier:
                    try:
                        brand_res = self._search_pool(prov, modifier, pool)
                    except Exception:
                        brand_res = []
                    marked = mark_brand_candidates(head_tok, brand_res)
                    if marked:
                        res = res + marked
                ordered, best_tier = rank_candidates(w, res, p.get("manifest") or [])
                if not ordered:
                    miss.append(w.name)
                    continue
                wkey = self._wish_key(w)
                # TEMP: pass the whole ranked pool (up to search_pool_size) to the LLM
                candidates_by_key[wkey] = (w, ordered[:max(pool, 15)], best_tier)

            # Batch LLM selection: send wishes in chunks of 5 to keep each request small
            llm_choices: Dict[str, Optional[int]] = {}
            if self.llm and candidates_by_key and hasattr(self.llm, "choose_candidates_batch"):
                batch_payload = [
                    {
                        "key": wk,
                        "wish": w_obj.text or w_obj.name,
                        "store": sid,
                        "candidates": [{"name": c.get("name"), "price": c.get("price")} for c in cands],
                    }
                    for wk, (w_obj, cands, _bt) in candidates_by_key.items()
                ]
                chunk_size = 5
                for i in range(0, len(batch_payload), chunk_size):
                    chunk = batch_payload[i:i + chunk_size]
                    try:
                        self.llm_calls += 1
                        part = self.llm.choose_candidates_batch(chunk) or {}
                        llm_choices.update(part)
                        self.audit.log("llm_choose_batch", {"store": sid, "batch": i // chunk_size + 1,
                                                            "choices": part}, chat_id=chat_id)
                    except Exception:
                        traceback.print_exc()

            for w in wishes:
                wkey = self._wish_key(w)
                if wkey not in candidates_by_key:
                    continue
                w_obj, cands, best_tier = candidates_by_key[wkey]
                chosen_idx = 0
                match_pct = None
                if wkey in llm_choices:
                    ch = llm_choices[wkey]
                    if isinstance(ch, dict):
                        idx_val = ch.get("index")
                        match_pct = ch.get("match_pct")
                    else:
                        idx_val = ch
                    if idx_val is None or (match_pct is not None and match_pct < 40):
                        # LLM said none of the top candidates match (or match_pct < 40%) -> mark missing for cross-store fallback
                        miss.append(w_obj.name)
                        continue
                    chosen_idx = int(idx_val)
                best = cands[chosen_idx]
                price = best.get("price") or 0
                best_w = self._with_lenta_weight(sid, best)
                q = compute_order_qty(w_obj, best_w)
                desired_q = compute_order_qty(w_obj, best_w if best_w.get("stock") is None else {**best_w, "stock": None})
                shortage = bool(desired_q > q)
                item_rec = {
                    "id": best["id"], "q": q, "name": best.get("name"), "price": price,
                    "url": best.get("url"), "image": best.get("image") or "",
                    "key": wkey, "tier": best_tier, "store": sid,
                    "match_pct": match_pct,
                    "shortage_notice": shortage,
                    "wish_name": w_obj.name, "wish_text": w_obj.text or w_obj.name,
                }
                items.append(item_rec)
                wish_map[wkey]["stores"][sid] = item_rec
                alt_list = [
                    {"id": c["id"], "name": c.get("name"), "price": c.get("price") or 0,
                     "url": c.get("url"), "image": c.get("image") or "", "store": sid}
                    for i_c, c in enumerate(cands) if i_c != chosen_idx
                ][:15]
                if alt_list and wkey not in alternatives_by_key:
                    alternatives_by_key[wkey] = alt_list
                total += price * q
            if items:
                totals[sid] = total
                picks[sid] = items
            missing[sid] = miss

        # Cross-store fallback: if a wish is missing in one store, copy/link best match from another store
        # (recorded in wish_map, no infinite loop).
        if len(stores) > 1:
            for wkey, entry in wish_map.items():
                found_stores = list(entry["stores"].keys())
                if not found_stores:
                    continue
                donor_sid = found_stores[0]
                for target_sid in stores:
                    if target_sid in entry["stores"] or target_sid not in self.providers or target_sid in auth_failed:
                        continue
                    self.audit.log("cross_store_fallback", {
                        "wish": entry["wish"].name, "missing_in": target_sid, "donor_store": donor_sid,
                        "donor_item": entry["stores"][donor_sid].get("name"),
                    }, chat_id=chat_id)

        # For each replacement query, use LLM match_pct scoring if available so we never
        # blindly swap milk for butter just because the brand words overlap.
        llm_unresolved_keys: set = set()
        if self.llm and picks and hasattr(self.llm, "review_cart"):
            for sid in list(picks.keys()):
                prov = self.providers.get(sid)
                if not prov:
                    continue
                wish_list = [w.text or w.name for w in wishes]
                ok = False
                last_bad: Dict[str, str] = {}
                tried_queries: Dict[str, set] = {}
                for it_num in range(1, 11):
                    self._update_progress(
                        chat_id, progress_mid,
                        f"Сборка корзины: проверка {prov.name} (итерация {it_num}/10)..."
                    )
                    try:
                        self.llm_calls += 1
                        cart_view = [
                            {"index": i + 1, "wish": it.get("wish_text") or it.get("wish_name"), "name": it.get("name"), "qty": it.get("q"), "price": it.get("price")}
                            for i, it in enumerate(picks[sid])
                        ]
                        review = self.llm.review_cart(wish_list, cart_view)
                    except Exception:
                        traceback.print_exc()
                        ok = True
                        break
                    if review.get("ok"):
                        self.audit.log("llm_review", {"store": sid, "iter": it_num, "ok": True, "cart": cart_view}, chat_id=chat_id)
                        ok = True
                        break
                    repls = review.get("replacements") or []
                    self.audit.log("llm_review", {"store": sid, "iter": it_num, "ok": False, "replacements": repls, "cart": cart_view}, chat_id=chat_id)
                    if not repls:
                        ok = True
                        break
                    last_bad = {}
                    replaced_any = False
                    for r in repls:
                        idx = r.get("index")
                        new_q = (r.get("query") or "").strip()
                        if not isinstance(idx, int) or idx < 1 or idx > len(picks[sid]) or not new_q:
                            continue
                        cur_it = picks[sid][idx - 1]
                        wkey = cur_it["key"]
                        last_bad[wkey] = r.get("reason") or "не соответствует запросу"
                        norm_q = new_q.lower()
                        seen_q = tried_queries.setdefault(wkey, set())
                        if norm_q in seen_q:
                            # Anti-loop guard: never repeat the same search query for the same wish
                            self.audit.log("replace_skip_repeat", {"store": sid, "iter": it_num, "index": idx, "query": new_q}, chat_id=chat_id)
                            continue
                        seen_q.add(norm_q)
                        w_match = next((w for w in wishes if self._wish_key(w) == wkey), None)
                        try:
                            cands = self._search_pool(prov, new_q, pool)
                        except Exception:
                            cands = []
                        # Also search by the brand/modifier phrase when the query names a brand
                        # the catalog hides from product titles (e.g. "северная долина").
                        mod_src = cur_it.get("wish_text") or cur_it.get("wish_name") or ""
                        mf, head_tok, modifier = modifier_in_candidates(mod_src, cands)
                        if not mf and modifier:
                            try:
                                bres = self._search_pool(prov, modifier, pool)
                            except Exception:
                                bres = []
                            marked = mark_brand_candidates(head_tok, bres)
                            cands = (cands or []) + marked
                        if not cands:
                            self.audit.log("replace_miss", {"store": sid, "iter": it_num, "index": idx, "old": cur_it.get("name"), "query": new_q, "reason": r.get("reason")}, chat_id=chat_id)
                            continue
                        if w_match is not None:
                            old_name = w_match.name
                            w_match.name = new_q
                            ordered, best_tier = rank_candidates(w_match, cands, p.get("manifest") or [])
                            w_match.name = old_name
                        else:
                            ordered, best_tier = cands, 0
                        if not ordered:
                            continue
                        best = ordered[0]
                        repl_pct = None
                        if hasattr(self.llm, "choose_candidates_batch"):
                            try:
                                self.llm_calls += 1
                                pick_map = self.llm.choose_candidates_batch([{
                                    "key": wkey,
                                    "wish": cur_it.get("wish_text") or cur_it.get("wish_name"),
                                    "store": sid,
                                    "candidates": [{"name": c.get("name"), "price": c.get("price")} for c in ordered[:10]],
                                }]) or {}
                                ch = pick_map.get(wkey)
                                if isinstance(ch, dict):
                                    if ch.get("index") is None or ch.get("match_pct", 0) < 40:
                                        self.audit.log("replace_rejected_low_pct", {
                                            "store": sid, "iter": it_num, "index": idx,
                                            "query": new_q, "match_pct": ch.get("match_pct", 0), "reason": ch.get("reason"),
                                        }, chat_id=chat_id)
                                        continue
                                    best = ordered[int(ch["index"])]
                                    repl_pct = ch.get("match_pct")
                                elif isinstance(ch, int) and 0 <= ch < len(ordered):
                                    best = ordered[ch]
                            except Exception:
                                pass
                        if best["id"] != cur_it["id"]:
                            price = best.get("price") or 0
                            q_amt = compute_order_qty(w_match, best) if w_match else cur_it["q"]
                            self.audit.log("replace_applied", {
                                "store": sid, "iter": it_num, "index": idx,
                                "wish": cur_it.get("wish_text") or cur_it.get("wish_name"),
                                "old_name": cur_it.get("name"), "old_price": cur_it.get("price"),
                                "query": new_q, "reason": r.get("reason"), "match_pct": repl_pct,
                                "new_name": best.get("name"), "new_price": price, "new_tier": best_tier,
                            }, chat_id=chat_id)
                            new_rec = {
                                **cur_it,
                                "id": best["id"],
                                "name": best.get("name"),
                                "price": price,
                                "q": q_amt,
                                "url": best.get("url"),
                                "image": best.get("image") or "",
                                "match_pct": repl_pct,
                                "tier": best_tier,
                            }
                            picks[sid][idx - 1] = new_rec
                            if wkey in wish_map:
                                wish_map[wkey]["stores"][sid] = new_rec
                            if len(ordered) > 1:
                                alternatives_by_key[wkey] = [
                                    {"id": c["id"], "name": c.get("name"), "price": c.get("price") or 0,
                                     "url": c.get("url"), "image": c.get("image") or "", "store": sid}
                                    for c in ordered[1:16]
                                ]
                            replaced_any = True
                    totals[sid] = sum((it.get("price") or 0) * (it.get("q") or 1) for it in picks[sid])
                    if not replaced_any:
                        break
                if not ok and last_bad:
                    llm_unresolved_keys.update(last_bad.keys())
                    for k in last_bad:
                        for it in picks[sid]:
                            if it["key"] == k and it.get("tier", 0) < 3:
                                it["tier"] = 3

        self._update_progress(chat_id, progress_mid, "Сборка корзины: расчёт корзин...")
        need_cart_check = (
            used_llm_parse
            or any(bool(v) for v in missing.values())
        )
        if self.llm and self.llm_calls <= 20 and picks and need_cart_check:
            try:
                self.llm_calls += 1
                all_items = [{"name": it.get("name"), "store": sid} for sid, its in picks.items() for it in its]
                llm_warnings = list(llm_warnings) + (self.llm.check_cart([w.name for w in wishes], all_items) or [])
            except Exception:
                traceback.print_exc()

        # 401 on one store: ask whether to continue with others or wait 1 hour
        if auth_failed and len(auth_failed) == 1 and len(stores) > 1:
            bad = auth_failed[0]
            self.pending[chat_id] = {"kind": "auth", "bad": bad, "trigger": trigger}
            kb = {"inline_keyboard": [[
                {"text": f"Продолжить с {self.providers[stores[1]].name if stores[0]==bad else self.providers[bad].name}",
                 "callback_data": f"auth:continue:{bad}"},
                {"text": "Подождать 1 час и повторить", "callback_data": f"auth:wait:{bad}"}]]}
            self.send(chat_id, f"ВкусВилл: ошибка авторизации (401). Продолжить с другим магазином или подождать 1 час и повторить?",
                      reply_markup=kb)
            return

        if not totals:
            self.send(chat_id, "Не удалось подобрать товары ни в одном магазине.")
            return
        missing_all = all(bool(missing.get(s)) for s in stores if s in totals)
        # mode selection
        S = min(totals.values())
        usable = [sid for sid in totals if picks.get(sid)]
        if missing_all and S <= p["switch_threshold"] and len(usable) > 1:
            lines = ["Полной корзины нет ни в одном магазине:"]
            for sid in totals:
                if missing.get(sid):
                    lines.append(f"{self.providers[sid].name}: не нашлось — {', '.join(missing[sid])}")
            kb = {"inline_keyboard": [[{"text": self.providers[sid].name, "callback_data": f"choose:{sid}"} for sid in totals]]}
            self.pending[chat_id] = {"kind": "choose", "trigger": trigger, "picks": picks, "totals": totals,
                                     "mode": "A", "S": S, "missing": missing,
                                     "wishes": [w.to_dict() if hasattr(w, "to_dict") else dict(w.__dict__) for w in wishes]}
            self.send(chat_id, "\n".join(lines) + "\nВыберите магазин:", reply_markup=kb)
            return
        if S <= p["switch_threshold"]:
            chosen, balanced = threshold_choice(totals, p.get("balance_diff_threshold", 300), default_store="vkusvill")
            mode = "A"
            plan_stores = [chosen] if chosen in totals else list(totals)[:1]
        else:
            vals = sorted(totals.values())
            diff = vals[-1] - vals[0] if len(vals) > 1 else 0
            if diff <= p.get("balance_diff_threshold", 300):
                mode = "B"
                plan_stores = ["vkusvill"] if "vkusvill" in totals else list(totals)[:1]
            else:
                mode = "B"
                plan_stores = list(totals.keys())
        q_warnings = self.build_questions(chat_id, wishes, picks)
        q_items = self.build_question_items(chat_id, wishes, picks, alternatives_by_key)
        warnings = list(llm_warnings) + q_warnings
        # Warn when VkusVill cannot report stock (no OAuth): items may be out of stock
        vv_prov = self.providers.get("vkusvill")
        if ("vkusvill" in picks and vv_prov is not None
                and getattr(vv_prov, "last_personalized", None) is False
                and getattr(vv_prov, "last_availability_status", None) not in ("resolved", None)):
            warnings.append("ВкусВилл: наличие не проверено — войдите в аккаунт в Настройки → Аккаунты магазинов.")
        self._update_progress(chat_id, progress_mid, "Сборка корзины: формирование ссылок...")
        shortages: List[str] = []
        for sid, its in picks.items():
            for it in its:
                if it.get("shortage_notice"):
                    shortages.append(f"{it.get('name')}: в магазине всего {it.get('q')} шт.")
        self.pending_finalize[chat_id] = {
            "picks": picks,
            "wishes": wishes,
            "warnings": warnings,
            "shortages": shortages,
            "llm_warnings": list(llm_warnings),
            "trigger": trigger,
            "pending_qids": set(),
        }
        # Only defer cart link creation when the LLM review explicitly left unresolved items
        # (so routine/stub searches never block the user from receiving their cart links).
        blocking_q_items = [q for q in q_items if q.get("key") in llm_unresolved_keys]
        if blocking_q_items:
            qids = self._send_question_cards(chat_id, blocking_q_items)
            self.pending_finalize[chat_id]["pending_qids"] = set(qids)
            return
        if q_items:
            self._send_question_cards(chat_id, q_items)
        self._finalize_purchase(chat_id)

    def _finalize_purchase(self, chat_id: int):
        """Compute mode/balancing and create real cart share links from current picks."""
        ctx = self.pending_finalize.pop(chat_id, None)
        if not ctx:
            return
        p = self.profile(chat_id)
        picks: Dict[str, List[dict]] = {sid: list(items) for sid, items in (ctx.get("picks") or {}).items() if items}
        wishes = ctx.get("wishes") or []
        warnings = list(ctx.get("warnings") or [])
        trigger = ctx.get("trigger") or "command"
        # Avoid double-counting: each wish key appears at most once per store cart
        for sid in list(picks.keys()):
            deduped, seen_keys = [], set()
            for it in picks[sid]:
                wk = it.get("key")
                if wk and wk in seen_keys:
                    continue
                if wk:
                    seen_keys.add(wk)
                deduped.append(it)
            picks[sid] = deduped
        totals = {sid: sum((it.get("price") or 0) * (it.get("q") or 1) for it in items) for sid, items in picks.items() if items}
        if not totals:
            self.send(chat_id, "После правок корзина пуста.")
            self.last_cart[chat_id] = {"items": [], "wishes": [w.to_dict() if hasattr(w, "to_dict") else dict(w.__dict__) for w in wishes]}
            return
        S = min(totals.values())
        if S <= p["switch_threshold"]:
            chosen, _balanced = threshold_choice(totals, p.get("balance_diff_threshold", 300), default_store="vkusvill")
            mode = "A"
            plan_stores = [chosen] if chosen in totals else list(totals)[:1]
        else:
            # Always balance across stores when expected total > switch_threshold
            mode = "B"
            plan_stores = list(totals.keys())
        links = []
        if mode == "A":
            sid = plan_stores[0]
            try:
                cart = self.providers[sid].create_cart(picks[sid])
                if cart.get("url"):
                    links.append((sid, cart["url"], totals[sid]))
                else:
                    warnings.append(f"{self.providers[sid].name}: корзина не создана")
            except Exception as e:
                warnings.append(f"{self.providers[sid].name}: ошибка корзины ({e})")
        else:
            if len(plan_stores) == 1:
                sid = plan_stores[0]
                cart = self.providers[sid].create_cart(picks[sid])
                if cart.get("url"):
                    links.append((sid, cart["url"], totals[sid]))
            else:
                costs = {sid: {str(it.get("key")): it["price"] * it["q"] for it in picks[sid]} for sid in plan_stores}
                plan, active, sums = find_plan(plan_stores, costs, self._effective_min_cart(p["balance_min_cart"]), p["store_priority"])
                if plan is None:
                    sid = min(totals, key=lambda s: totals[s])
                    for other in plan_stores:
                        if other != sid:
                            warnings.append(f"{self.providers[other].name}: исключён (не набрал порог корзины)")
                    cart = self.providers[sid].create_cart(picks[sid])
                    if cart.get("url"):
                        links.append((sid, cart["url"], totals[sid]))
                else:
                    by_store = {s: [] for s in active}
                    for sid in plan_stores:
                        for it in picks[sid]:
                            k = str(it.get("key"))
                            if plan.get(k) == sid:
                                by_store[sid].append(it)
                    excluded = [s for s in plan_stores if s not in active]
                    for sid in excluded:
                        warnings.append(f"{self.providers[sid].name}: исключён (не набрал порог корзины)")
                    for sid in active:
                        try:
                            cart = self.providers[sid].create_cart(by_store[sid])
                            if cart.get("url"):
                                links.append((sid, cart["url"], sums.get(sid, 0)))
                        except Exception as e:
                            warnings.append(f"{self.providers[sid].name}: ошибка корзины ({e})")
        # Show only what is missing from the cart; replacement notes are noise for the user.
        warnings = [w for w in warnings if not self._is_substitution_warning(str(w))]
        missing_names: List[str] = []
        for w in wishes:
            wk = self._wish_key(w)
            if not any(it.get("key") == wk for items in picks.values() for it in items):
                nm = (w.name or w.text or "").strip()
                if nm and nm not in missing_names:
                    missing_names.append(nm)
        if missing_names:
            # llm check now returns just the missing item names -> fold them into one line
            low_missing = " ".join(missing_names).lower()
            warnings = [w for w in warnings
                        if not (str(w).strip().lower() in low_missing and len(str(w).strip()) <= 60)]
            warnings.append("Нет в корзине: " + ", ".join(missing_names) + ".")
        for sn in (ctx.get("shortages") or []):
            if sn not in warnings:
                warnings.append(sn)
        self.audit.log("run_finalized", {
            "mode": mode, "total": S, "links": [{"store": s, "url": u, "sum": t} for s, u, t in links],
            "warnings": warnings,
            "picks": {s: [{"name": it.get("name"), "q": it.get("q"), "price": it.get("price")} for it in its] for s, its in picks.items()},
        }, chat_id=chat_id)
        self.send_run(chat_id, links, warnings, mode, S, trigger)
        self.update_manifest(chat_id, wishes)
        self.last_cart[chat_id] = {"items": [{"name": it.get("name"), "key": it.get("key"), "id": it.get("id"),
                                               "q": it.get("q"), "price": it.get("price")} for sid in picks for it in picks[sid]],
                                    "wishes": [w.to_dict() if hasattr(w, "to_dict") else dict(w.__dict__) for w in wishes]}
        self._ask_lenta_stock_check(
            chat_id, links,
            [w.to_dict() if hasattr(w, "to_dict") else dict(w.__dict__) for w in wishes])

    def build_question_items(self, chat_id: int, wishes, picks, alternatives_by_key: Optional[Dict[str, List[dict]]] = None) -> List[dict]:
        """Build structured clarification cards for inline Да / Нет / Замена buttons."""
        p = self.profile(chat_id)
        level = p.get("question_level", "all")
        alts_map = alternatives_by_key or {}
        items_out: List[dict] = []
        for w in wishes:
            wkey = self._wish_key(w)
            candidates = []
            for sid, items in picks.items():
                for it in items:
                    if it.get("key") == wkey:
                        candidates.append(it)
            if not candidates:
                continue
            it = candidates[0]
            tier = it.get("tier", 0)
            q_level = None
            reason = None
            if tier >= 3:
                q_level = "important"
                reason = "не нашли точного совпадения"
            elif w.fat is None and "жирн" in (it.get("name") or "").lower():
                q_level = "all"
                reason = "в магазине есть варианты жирности"
            if not q_level or not self._question_allowed(level, q_level):
                continue
            price = it.get("price") or 0
            sid = it.get("store")
            sname = self.providers[sid].name if sid in self.providers else (sid or "")
            store_line = f"Магазин: {sname}\n" if sname else ""
            q_text = (
                f"Вы просили: «{w.text or w.name}»\n"
                f"{store_line}"
                f"Выбрали: {it.get('name')} ({price:.0f} ₽)\n"
                f"Причина вопроса: {reason}. Подходит?"
            )
            items_out.append({
                "key": wkey,
                "wish_name": w.name,
                "chosen_name": it.get("name"),
                "chosen_id": it.get("id"),
                "store": it.get("store"),
                "image": it.get("image") or "",
                "text": q_text,
                "alternatives": alts_map.get(wkey, []),
            })
        return items_out

    def _send_card_with_photo(self, chat_id: int, text: str, image: str = "", reply_markup: dict | None = None):
        """Send a card with a product photo when available; fall back to text."""
        if image and hasattr(self.api, "send_photo"):
            try:
                res = self.api.send_photo(chat_id, image, caption=text, reply_markup=reply_markup)
                if isinstance(res, dict) and res.get("ok"):
                    return res, True
            except Exception:
                pass
        return self.send(chat_id, text, reply_markup=reply_markup), False

    def _edit_card_with_photo(self, chat_id: int, message_id: int, text: str, image: str = "",
                              has_photo: bool = False, reply_markup: dict | None = None):
        """Update a clarification card, swapping photo when possible."""
        if image and has_photo:
            payload = {
                "chat_id": chat_id,
                "message_id": message_id,
                "media": {"type": "photo", "media": image, "caption": text[:1024]},
            }
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup
            try:
                res = self.api.call_json("editMessageMedia", payload)
                if isinstance(res, dict) and res.get("ok"):
                    return True
            except Exception:
                pass
        if has_photo:
            payload = {"chat_id": chat_id, "message_id": message_id, "caption": text[:1024]}
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup
            try:
                res = self.api.call_json("editMessageCaption", payload)
                if isinstance(res, dict) and res.get("ok"):
                    return True
            except Exception:
                pass
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        self.api.call_json("editMessageText", payload)
        return False

    def _send_question_cards(self, chat_id: int, q_items: List[dict]) -> List[str]:
        """Send one message per clarification question with Да / Убрать / Замена buttons."""
        qids: List[str] = []
        if not q_items:
            return qids
        store = self.pending_questions.setdefault(chat_id, {})
        for idx, q in enumerate(q_items):
            qid = f"{int(time.time()) % 100000}_{idx}"
            rec = dict(q)
            kb = {"inline_keyboard": [[
                {"text": "Да", "callback_data": f"q:{qid}:yes"},
                {"text": "Убрать", "callback_data": f"q:{qid}:no"},
                {"text": "Замена", "callback_data": f"q:{qid}:alt"},
            ]]}
            _res, used_photo = self._send_card_with_photo(chat_id, q["text"], q.get("image") or "", reply_markup=kb)
            rec["has_photo"] = used_photo
            store[qid] = rec
            qids.append(qid)
        return qids

    def _maybe_finalize_after_question(self, chat_id: int, qid: str):
        ctx = self.pending_finalize.get(chat_id)
        if not ctx:
            return
        pq = ctx.get("pending_qids")
        if isinstance(pq, set):
            pq.discard(qid)
            if not pq:
                self._finalize_purchase(chat_id)

    def _handle_question_action(self, chat_id: int, message_id: int, qid: str, action: str):
        store = self.pending_questions.get(chat_id) or {}
        q = store.get(qid)
        if not q:
            self._delete_message(chat_id, message_id)
            return
        ctx = self.pending_finalize.get(chat_id)
        if action == "yes":
            self.set_manifest_item(chat_id, q["chosen_name"], "normal")
            self.audit.log("question_yes", {"wish": q.get("wish_name"), "chosen": q.get("chosen_name"), "store": q.get("store")}, chat_id=chat_id)
            # Answered card is technical — remove it from the chat instead of leaving
            # "Подтверждено: ..." messages behind.
            self._delete_message(chat_id, message_id)
            store.pop(qid, None)
            self._maybe_finalize_after_question(chat_id, qid)
        elif action == "no":
            # Remove this item only from the store this card refers to (keep valid match in other stores!)
            wkey = q.get("key")
            target_store = q.get("store")
            if ctx and isinstance(ctx.get("picks"), dict):
                if target_store and target_store in ctx["picks"]:
                    ctx["picks"][target_store] = [it for it in ctx["picks"][target_store] if it.get("key") != wkey]
                else:
                    for sid in list(ctx["picks"].keys()):
                        ctx["picks"][sid] = [it for it in ctx["picks"][sid] if it.get("key") != wkey]
            lc = self.last_cart.get(chat_id)
            if lc and isinstance(lc.get("items"), list):
                lc["items"] = [
                    it for it in lc["items"]
                    if not (it.get("key") == wkey and (not target_store or it.get("store") == target_store))
                ]
            self.audit.log("question_remove", {"wish": q.get("wish_name"), "removed": q.get("chosen_name"), "key": wkey, "store": target_store}, chat_id=chat_id)
            self._delete_message(chat_id, message_id)
            store.pop(qid, None)
            self._maybe_finalize_after_question(chat_id, qid)
        elif action == "alt":
            alts = q.get("alternatives") or []
            if not alts:
                # All alternatives exhausted -> remove this item from target store so it doesn't sneak into the cart!
                wkey = q.get("key")
                target_store = q.get("store")
                if ctx and isinstance(ctx.get("picks"), dict):
                    if target_store and target_store in ctx["picks"]:
                        ctx["picks"][target_store] = [it for it in ctx["picks"][target_store] if it.get("key") != wkey]
                    else:
                        for sid in list(ctx["picks"].keys()):
                            ctx["picks"][sid] = [it for it in ctx["picks"][sid] if it.get("key") != wkey]
                lc = self.last_cart.get(chat_id)
                if lc and isinstance(lc.get("items"), list):
                    lc["items"] = [
                        it for it in lc["items"]
                        if not (it.get("key") == wkey and (not target_store or it.get("store") == target_store))
                    ]
                self.audit.log("question_alt_empty", {"wish": q.get("wish_name"), "store": target_store, "removed": True}, chat_id=chat_id)
                self._delete_message(chat_id, message_id)
                store.pop(qid, None)
                self._maybe_finalize_after_question(chat_id, qid)
                return
            nxt = alts.pop(0)
            old_name = q.get("chosen_name")
            q["chosen_name"] = nxt["name"]
            q["chosen_id"] = nxt["id"]
            q["image"] = nxt.get("image") or ""
            # Apply the replacement directly into pending_finalize picks for that store!
            target_store = nxt.get("store") or q.get("store")
            wkey = q.get("key")
            if ctx and isinstance(ctx.get("picks"), dict) and target_store in ctx["picks"]:
                for idx_i, it in enumerate(ctx["picks"][target_store]):
                    if it.get("key") == wkey:
                        ctx["picks"][target_store][idx_i] = {
                            **it,
                            "id": nxt["id"],
                            "name": nxt["name"],
                            "price": nxt.get("price", it.get("price", 0)),
                            "url": nxt.get("url", it.get("url")),
                            "image": nxt.get("image") or it.get("image") or "",
                        }
                        break
            self.audit.log("question_alt", {"wish": q.get("wish_name"), "old": old_name, "new": nxt["name"], "store": target_store}, chat_id=chat_id)
            q["text"] = (
                f"Вы просили: «{q['wish_name']}»\n"
                f"Замена: {nxt['name']} ({nxt.get('price', 0):.0f} ₽). Подходит?"
            )
            kb = {"inline_keyboard": [[
                {"text": "Да", "callback_data": f"q:{qid}:yes"},
                {"text": "Убрать", "callback_data": f"q:{qid}:no"},
                {"text": "Замена", "callback_data": f"q:{qid}:alt"},
            ]]}
            if not q.get("has_photo") and q.get("image"):
                # Initial message was text-only; replace with a photo message for the alternative
                self._delete_message(chat_id, message_id)
                _res, used_photo = self._send_card_with_photo(chat_id, q["text"], q["image"], reply_markup=kb)
                q["has_photo"] = used_photo
            else:
                self._edit_card_with_photo(
                    chat_id, message_id, q["text"],
                    image=q.get("image") or "",
                    has_photo=bool(q.get("has_photo")),
                    reply_markup=kb,
                )

    def build_questions(self, chat_id: int, wishes, picks) -> List[str]:
        """Return short clarification lines according to profile question_level.

        Only warns about low-relevance substitutions (tier >= 3) or missing fat
        preference — does NOT treat having candidates in 2 stores as a substitution.
        The hint line is always appended LAST in italics by send_run().
        """
        p = self.profile(chat_id)
        level = p.get("question_level", "all")
        out: List[str] = []
        hint = False
        for w in wishes:
            candidates = []
            for sid, items in picks.items():
                for it in items:
                    if it.get("key") == self._wish_key(w):
                        candidates.append(it)
            if not candidates:
                continue
            it = candidates[0]
            q = []
            tier = it.get("tier", 0)
            if w.fat is None and "жирн" in (it.get("name") or "").lower():
                q.append(("all", f"«{w.name}» → {it.get('name')}: есть варианты жирности."))
            if tier >= 3:
                q.append(("important", f"«{w.name}» → {it.get('name')}: не нашли точного совпадения."))
            if not q:
                continue
            for lvl, text in q[:2]:
                if self._question_allowed(level, lvl):
                    out.append(text)
            if level == "all":
                hint = True
        if hint:
            out.append("Количество вопросов можно уменьшить в Настройках.")
        return out

    def _with_lenta_weight(self, sid: str, cand: dict) -> dict:
        """Attach package weight (grams) for Lenta weighted goods so quantity is computed right."""
        if sid != "lenta":
            return cand
        prov = self.providers.get("lenta")
        if prov is not None and hasattr(prov, "package_weight_grams") and cand.get("weight_grams") is None:
            try:
                wg = prov.package_weight_grams(cand.get("id"))
                if wg:
                    cand = {**cand, "weight_grams": wg}
            except Exception:
                pass
        return cand

    @staticmethod
    def _question_allowed(level: str, qlevel: str) -> bool:
        order = {"all": 0, "important": 1, "critical": 2}
        if level not in order or qlevel not in order:
            return False
        return order[level] <= order[qlevel]

    @staticmethod
    def _wish_key(w) -> str:
        return "|".join([(w.name or "").lower(), str(w.weight), str(w.weight_unit), (w.brand or "").lower(),
                         str(w.fat), str(w.max_price)])

    @staticmethod
    def _is_substitution_warning(text: str) -> bool:
        """True for "X replaced by Y" style notes that should not be shown in the cart message."""
        low = (text or "").lower()
        return ("замен" in low) or ("вместо" in low) or ("не нашли точного совпадения" in low)

    def update_manifest(self, chat_id: int, wishes):
        p = self.profile(chat_id)
        addr = (p.get("address") or "").strip().lower()
        for w in wishes:
            nm = (w.name or "").strip()
            low = nm.lower()
            if not nm:
                continue
            # Never store the delivery address (or look-alike garbage) as a product preference
            if addr and (low in addr or addr in low or any(k in low for k in ("проезд", "улица", "корпус", "д.", "к.") ) and any(ch.isdigit() for ch in low)):
                continue
            if not any(m["item"].lower() == low for m in p["manifest"]):
                p["manifest"].append({"item": nm, "level": "normal"})
        self.profiles[chat_id] = p

    def send_run(self, chat_id, links, warnings, mode, total, trigger):
        import html as _html
        from .app_links import wrap_store_link
        # Always keep the settings hint as the very last line in italics.
        hint_text = "Количество вопросов можно уменьшить в Настройках."
        w_list = [w for w in (warnings or []) if str(w).strip() != hint_text]
        has_hint = any(str(w).strip() == hint_text for w in (warnings or []))
        lines = []
        if links:
            for sid, url, t in links:
                smart = wrap_store_link(sid, url)
                lines.append(_html.escape(f"{self.providers[sid].name}: {t:.0f} ₽ — {smart}"))
                if sid == "lenta":
                    prof = self.profile(chat_id)
                    fmt = (prof.get("lenta_format") or "super").lower()
                    fmt_label = "Гипер Лента" if fmt == "hyper" else "Супер Лента"
                    addr = (prof.get("address") or "").strip()
                    hub = prof.get("lenta_active_hub") or {}
                    hub_addr = (hub.get("address") or "").strip()
                    if hub_addr:
                        lines.append(_html.escape(f"Доставка: {fmt_label}, {addr}. Магазин: {hub_addr}."))
                    elif addr:
                        lines.append(_html.escape(f"Доставка: {fmt_label}, {addr}."))
                    else:
                        lines.append(_html.escape("Адрес доставки не задан — укажите его в Настройках."))
        if w_list:
            if lines:
                lines.append("")
            lines.extend(_html.escape(str(w)) for w in w_list)
        if not lines:
            lines = ["Корзина не создана."]
        if has_hint:
            lines.append("")
            lines.append(f"<i>{hint_text}</i>")
        text = "\n".join(lines)
        res = None
        try:
            res = self.send(chat_id, text, parse_mode="HTML")
        except TypeError:
            res = self.send(chat_id, text)
        mid = None
        if isinstance(res, dict):
            mid = (res.get("result") or {}).get("message_id")
        if mid:
            self._cart_msg_ids.setdefault(chat_id, []).append(mid)
        saved_warnings = list(w_list) + ([hint_text] if has_hint else [])
        self.state.add_run(chat_id, trigger, "done", mode, total, [l[1] for l in links], saved_warnings)

    # ---------- main loop ----------
    def _now_for_chat(self, p: dict, now: Optional[datetime] = None) -> datetime:
        if now is not None:
            return now
        from datetime import datetime as dt
        tz_name = p.get("timezone") or "Europe/Moscow"
        try:
            from zoneinfo import ZoneInfo
            return dt.now(ZoneInfo(tz_name)).replace(tzinfo=None)
        except Exception:
            return dt.now()

    def check_schedule(self, now: Optional[datetime] = None):
        chat_ids = set(self.profiles.keys()) | set(self.state.chat_ids())
        for chat_id in chat_ids:
            p = self.profile(chat_id)
            cnow = self._now_for_chat(p, now)
            day = cnow.strftime("%a").lower()[:3]
            hm = cnow.strftime("%H:%M")
            sch = p.get("schedule") or {}
            if day in (sch.get("days") or []) and sch.get("time") == hm:
                key = f"{cnow.date()}:{hm}"
                if self._last_sched.get(chat_id) == key:
                    continue
                self._last_sched[chat_id] = key
                self.run_purchase(chat_id, trigger="schedule")

    def _format_favorite_card(self, best: dict) -> str:
        from .app_links import wrap_store_link
        price = float(best.get("price") or 0)
        qty = int(best.get("q") or 1)
        total = price * qty
        url = best.get("url") or ""
        return (
            f"Самый дорогой товар в корзине ВкусВилла:\n"
            f"{best.get('name')} — {price:g} ₽ × {qty} = {total:g} ₽\n"
            f"Назначьте его любимым: {wrap_store_link(best.get('store') or 'vkusvill', url)}"
        )

    def _favorite_keyboard(self) -> dict:
        return {"inline_keyboard": [[
            {"text": "Замена", "callback_data": "fav:alt"},
            {"text": "Отмена", "callback_data": "fav:cancel"},
        ]]}

    def run_favorite_pick(self, chat_id: int, run_date: str = "", interactive: bool = True):
        """Collect VV-only cart automatically (with LLM expand + review, no user questions),
        find the most expensive line item, and send a link with Замена / Отмена buttons."""
        self._apply_chat_token(chat_id)
        p = self.profile(chat_id)
        msgs = self._prune_deleted_messages(chat_id, self.state.get_messages(chat_id))
        if not msgs:
            if interactive:
                self.send(chat_id, "Список продуктов пуст.")
            return None
        wishes = [w for w in parse_messages(msgs) if not w.unclear
                  and not self._looks_like_address(w.text or w.name, p.get("address") or "")]
        prov = self.providers.get("vkusvill")
        if not prov or not wishes:
            if run_date:
                self.state.add_preflight(chat_id, "", None, "no_wishes", run_date=run_date)
            if interactive:
                self.send(chat_id, "Не удалось подобрать любимый продукт во ВкусВилле.")
            return None
        progress_mid = self._update_progress(chat_id, None, "Подбор любимого продукта: уточнение запросов...") if interactive else None
        try:
            if self.llm and wishes and hasattr(self.llm, "expand_queries"):
                try:
                    expanded = self.llm.expand_queries([w.text or w.name for w in wishes])
                    self.audit.log("fav_expand", {"output": expanded}, chat_id=chat_id)
                    for w, q in zip(wishes, expanded):
                        if q and isinstance(q, str) and q.strip():
                            w.search_query = q.strip()
                except Exception:
                    traceback.print_exc()
            vv_items = []
            alternatives_by_key: Dict[str, List[dict]] = {}
            pool = int(p.get("search_pool_size") or 50)
            for idx_w, w in enumerate(wishes, 1):
                if progress_mid is not None:
                    self._update_progress(chat_id, progress_mid, f"Подбор любимого продукта: поиск ({idx_w}/{len(wishes)}) — {w.name}")
                search_q = getattr(w, "search_query", None) or w.name
                try:
                    res = self._search_pool(prov, search_q, pool)
                    if not res and search_q != w.name:
                        res = self._search_pool(prov, w.name, pool)
                except Exception:
                    res = []
                if not res:
                    continue
                ordered, best_tier = rank_candidates(w, res, p.get("manifest") or [])
                if not ordered:
                    continue
                top = ordered[0]
                q_amt = compute_order_qty(w, top)
                wkey = self._wish_key(w)
                vv_items.append({
                    "id": top.get("id"),
                    "name": top.get("name"),
                    "price": top.get("price") or 0,
                    "url": top.get("url") or "",
                    "q": q_amt,
                    "key": wkey,
                    "wish_name": w.name,
                    "wish_text": w.text or w.name,
                    "tier": best_tier,
                })
                if len(ordered) > 1:
                    alternatives_by_key[wkey] = [
                        {"id": c.get("id"), "name": c.get("name"), "price": c.get("price") or 0, "url": c.get("url") or "", "q": q_amt, "key": wkey}
                        for c in ordered[1:6]
                    ]
            if self.llm and vv_items and hasattr(self.llm, "review_cart"):
                wish_list = [w.text or w.name for w in wishes]
                for it_num in range(1, 6):
                    if progress_mid is not None:
                        self._update_progress(chat_id, progress_mid, f"Подбор любимого продукта: проверка ИИ ({it_num}/5)...")
                    try:
                        cart_view = [
                            {"index": i + 1, "wish": it["wish_text"], "name": it["name"], "qty": it["q"], "price": it["price"]}
                            for i, it in enumerate(vv_items)
                        ]
                        review = self.llm.review_cart(wish_list, cart_view)
                        self.audit.log("fav_review", {"iter": it_num, "review": review}, chat_id=chat_id)
                    except Exception:
                        break
                    if review.get("ok"):
                        break
                    repls = review.get("replacements") or []
                    if not repls:
                        break
                    replaced_any = False
                    for r in repls:
                        idx = r.get("index")
                        new_q = (r.get("query") or "").strip()
                        if not isinstance(idx, int) or idx < 1 or idx > len(vv_items) or not new_q:
                            continue
                        cur = vv_items[idx - 1]
                        try:
                            cands = self._search_pool(prov, new_q, pool)
                        except Exception:
                            cands = []
                        # Also search by the brand/modifier phrase when the query names a brand
                        # the catalog hides from product titles (e.g. "северная долина").
                        mod_src = cur.get("wish_text") or cur.get("wish_name") or ""
                        mf, head_tok, modifier = modifier_in_candidates(mod_src, cands)
                        if not mf and modifier:
                            try:
                                bres = self._search_pool(prov, modifier, pool)
                            except Exception:
                                bres = []
                            marked = mark_brand_candidates(head_tok, bres)
                            cands = (cands or []) + marked
                        if not cands:
                            continue
                        w_match = next((w for w in wishes if self._wish_key(w) == cur["key"]), None)
                        if w_match is not None:
                            old_n = w_match.name
                            w_match.name = new_q
                            ordered, best_tier = rank_candidates(w_match, cands, p.get("manifest") or [])
                            w_match.name = old_n
                        else:
                            ordered, best_tier = cands, 0
                        if ordered and ordered[0].get("id") != cur["id"]:
                            top = ordered[0]
                            q_amt = compute_order_qty(w_match, top) if w_match else cur["q"]
                            vv_items[idx - 1] = {
                                **cur,
                                "id": top.get("id"),
                                "name": top.get("name"),
                                "price": top.get("price") or 0,
                                "url": top.get("url") or "",
                                "q": q_amt,
                                "tier": best_tier,
                            }
                            if len(ordered) > 1:
                                alternatives_by_key[cur["key"]] = [
                                    {"id": c.get("id"), "name": c.get("name"), "price": c.get("price") or 0, "url": c.get("url") or "", "q": q_amt, "key": cur["key"]}
                                    for c in ordered[1:6]
                                ]
                            replaced_any = True
                    if not replaced_any:
                        break
            best, best_cost = None, -1.0
            for it in vv_items:
                cost = (it.get("price") or 0) * (it.get("q") or 1)
                if cost > best_cost:
                    best, best_cost = it, cost
            if not best:
                if run_date:
                    self.state.add_preflight(chat_id, "", None, "not_found", run_date=run_date)
                if interactive:
                    self.send(chat_id, "Не удалось подобрать товары во ВкусВилле.")
                return None
            # API has no 'set favorite' tool -> ask in chat with link and Замена / Отмена buttons
            text = self._format_favorite_card(best)
            if interactive:
                res = self.send(chat_id, text, reply_markup=self._favorite_keyboard())
                mid = (res or {}).get("result", {}).get("message_id") if isinstance(res, dict) else None
                self.pending_fav[chat_id] = {
                    "items": vv_items,
                    "best": best,
                    "alternatives": list(alternatives_by_key.get(best["key"], [])),
                    "alternatives_by_key": alternatives_by_key,
                    "message_id": mid,
                }
            else:
                self.send(chat_id, text, reply_markup=self._favorite_keyboard())
            self.state.add_preflight(chat_id, str(best.get("id")), best.get("name"), "link_sent", run_date=run_date)
            self.audit.log("fav_sent", {"best": best.get("name"), "cost": best_cost, "url": best.get("url")}, chat_id=chat_id)
            return text
        finally:
            if progress_mid is not None:
                self._delete_message(chat_id, progress_mid)

    def _handle_favorite_action(self, chat_id: int, message_id: int, action: str):
        st = self.pending_fav.get(chat_id)
        if action == "cancel":
            self.pending_fav.pop(chat_id, None)
            self._delete_message(chat_id, message_id)
            self.audit.log("fav_cancelled", {}, chat_id=chat_id)
            return
        if action == "alt":
            if not st:
                self._delete_message(chat_id, message_id)
                return
            alts = st.get("alternatives") or []
            if not alts:
                # Fall back to next most expensive item in the assembled VV cart
                cur_best = st.get("best") or {}
                seen_ids = st.setdefault("seen_ids", set())
                seen_ids.add(cur_best.get("id"))
                rest = [it for it in (st.get("items") or []) if it.get("id") not in seen_ids and it.get("key") != cur_best.get("key")]
                if not rest:
                    self.api.call_json("editMessageText", {
                        "chat_id": chat_id,
                        "message_id": message_id,
                        "text": "Других аналогов для любимого продукта не нашлось.",
                    })
                    self.pending_fav.pop(chat_id, None)
                    return
                rest.sort(key=lambda x: -((x.get("price") or 0) * (x.get("q") or 1)))
                nxt = rest[0]
                st["items"] = rest
                st["alternatives"] = list((st.get("alternatives_by_key") or {}).get(nxt["key"], []))
            else:
                nxt = alts.pop(0)
                st.setdefault("seen_keys", set()).add(nxt.get("key"))
            st["best"] = nxt
            self.audit.log("fav_alt", {"new": nxt.get("name"), "price": nxt.get("price")}, chat_id=chat_id)
            self.api.call_json("editMessageText", {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": self._format_favorite_card(nxt),
                "reply_markup": self._favorite_keyboard(),
            })

    def run_preflight(self, chat_id: int, now: Optional[datetime] = None, run_date: str = ""):
        """24h before scheduled run: try to make the most expensive VV product 'favorite'."""
        p = self.profile(chat_id)
        pre = p.get("loved_product_preflight") or {}
        if not pre.get("enabled", True):
            return None
        return self.run_favorite_pick(chat_id, run_date=run_date, interactive=False)

    def schedule_retry(self, chat_id: int, delay_seconds: int):
        """Delayed re-run (used after 401 'wait 1 hour'). Uses a daemon timer thread."""
        import threading

        def _later():
            self.run_purchase(chat_id, trigger="retry")

        t = threading.Timer(delay_seconds, _later)
        t.daemon = True
        t.start()
        return t

    def check_reminders(self, now: Optional[datetime] = None):
        """Send a reminder 2 hours before the scheduled purchase to fill the product list."""
        from datetime import timedelta
        for chat_id in set(self.profiles.keys()) | set(self.state.chat_ids()):
            p = self.profile(chat_id)
            cnow = self._now_for_chat(p, now)
            sch = p.get("schedule") or {}
            days = set(sch.get("days") or [])
            hm = sch.get("time") or ""
            if not days or not hm:
                continue
            try:
                hh, mm = [int(x) for x in hm.split(":")[:2]]
            except ValueError:
                continue
            try:
                lead_hours = float((p.get("remind_before_hours") if p.get("remind_before_hours") is not None else 2))
            except (TypeError, ValueError):
                lead_hours = 2.0
            for delta_days in range(0, 8):
                d = cnow + timedelta(days=delta_days)
                if d.strftime("%a").lower()[:3] not in days:
                    continue
                run_at = d.replace(hour=hh, minute=mm, second=0, microsecond=0)
                diff_h = (run_at - cnow).total_seconds() / 3600.0
                if 0 < diff_h <= lead_hours:
                    run_date = str(run_at.date())
                    if not self.state.mark_reminder(chat_id, run_date, "before_order"):
                        break
                    has_items = bool(self.state.get_messages(chat_id))
                    text = (
                        f"Напоминание: через {int(round(diff_h))} ч плановая закупка ({run_at.strftime('%H:%M')}). "
                        + ("Проверьте список продуктов — допишите недостающее в чат."
                           if has_items else
                           "Список продуктов пока пуст — напишите продукты в чат.")
                    )
                    self.audit.log("reminder_sent", {"run_date": run_date, "hours": round(diff_h, 2), "has_items": has_items}, chat_id=chat_id)
                    self.send(chat_id, text)
                break

    def check_preflight(self, now: Optional[datetime] = None):
        """Fire preflight when the next scheduled run is <= hours_before away."""
        from datetime import timedelta
        for chat_id in set(self.profiles.keys()) | set(self.state.chat_ids()):
            p = self.profile(chat_id)
            cnow = self._now_for_chat(p, now)
            sch = p.get("schedule") or {}
            days = set(sch.get("days") or [])
            hm = sch.get("time") or "14:30"
            if not days or not hm:
                continue
            try:
                hh, mm = [int(x) for x in hm.split(":")[:2]]
            except ValueError:
                continue
            hours = int((p.get("loved_product_preflight") or {}).get("hours_before", 24))
            for delta_days in range(0, 8):
                d = cnow + timedelta(days=delta_days)
                if d.strftime("%a").lower()[:3] in days:
                    run_at = d.replace(hour=hh, minute=mm, second=0, microsecond=0)
                    diff = (run_at - cnow).total_seconds() / 3600.0
                    if 0 <= diff <= hours:
                        run_date = str(run_at.date())
                        if self._last_preflight.get(chat_id) == run_date or self.state.has_preflight(chat_id, run_date):
                            break
                        self._last_preflight[chat_id] = run_date
                        self.run_preflight(chat_id, cnow, run_date=run_date)
                    break

    def poll_forever(self):
        last_sched_check = 0.0
        while True:
            try:
                now_ts = time.time()
                if now_ts - last_sched_check >= 30:
                    last_sched_check = now_ts
                    try:
                        self.check_schedule()
                        self.check_reminders()
                        self.check_preflight()
                    except Exception:
                        traceback.print_exc()
                ups = self.api.get_updates(offset=self._offset, timeout=25)
                for u in ups:
                    self._offset = u["update_id"] + 1
                    try:
                        self.handle_update(u)
                    except Exception:
                        traceback.print_exc()
            except KeyboardInterrupt:
                raise
            except Exception:
                traceback.print_exc()
                time.sleep(3)


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        print("TELEGRAM_BOT_TOKEN не задан", file=sys.stderr)
        sys.exit(2)
    bot = GroceryBot(token, db_path=os.environ.get("GROCERY_DB", "grocery.sqlite"))
    try:
        bot.api.set_my_commands([{"command": c, "description": d} for c, d in COMMANDS])
    except Exception as e:
        print(f"set_my_commands failed (continuing): {e}", file=sys.stderr, flush=True)
    # OAuth callback listener (always on, so the registered Redirect URI is live)
    if os.environ.get("VKUSVILL_CALLBACK_DISABLE", "") not in ("1", "true", "yes"):
        port = int(os.environ.get("VKUSVILL_CALLBACK_PORT", str(DEFAULT_CALLBACK_PORT)))
        try:
            bot._oauth_server = make_callback_server(bot.oauth, port=port)
            print(f"OAuth callback listening on 0.0.0.0:{port}/callback", flush=True)
        except Exception as e:
            print(f"OAuth callback server failed: {e}", file=sys.stderr, flush=True)
    bot.poll_forever()

if __name__ == "__main__":
    main()
