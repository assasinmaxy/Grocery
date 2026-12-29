"""Grocery Telegram bot — MVP skeleton per TZ v0.7.1."""
from __future__ import annotations
import os, sys, json, time, traceback
from datetime import datetime
from typing import Dict, List, Optional

from .telegram_api import TelegramAPI
from .profile import new_profile, to_yaml, from_yaml
from .parsing import parse_messages
from .rating import rating_score
from .balance import threshold_choice, find_plan
from .state import State
from .stores.vkusvill import VkusVillProvider
from .stores.lenta import LentaProvider
from .llm import LLMClient, LLMError
from .oauth import OAuthConfig, OAuthManager, make_callback_server, DEFAULT_CALLBACK_PORT

# Telegram bot command names are limited to [a-z0-9_] (Latin). Use Russian
# transliteration so the "/" menu looks Russian; Russian-typed aliases work too.
class AuthError(RuntimeError):
    """Raised when a store provider reports an authorization failure (401)."""


COMMANDS = [
    ("menu", "Меню — кнопки"),
    ("collect", "Собрать корзины сейчас"),
    ("settings", "Настройки чата"),
    ("stores", "Магазины для закупки"),
    ("address", "Адрес доставки"),
    ("triggers", "Триггеры запуска"),
    ("budget", "Бюджет"),
    ("threshold", "Порог режима A/B"),
    ("balance", "Порог балансировки по магазинам"),
    ("priority", "Приоритет магазинов"),
    ("questions", "Уровень уточняющих вопросов"),
    ("manifest", "Манифест предпочтений"),
    ("reset", "Сбросить список продуктов"),
    ("profile", "Показать профиль чата"),
    ("accounts", "Аккаунты и подключение магазинов"),
    ("help", "Справка"),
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
    "бюджет": "budget",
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
        self.last_cart: Dict[int, dict] = {}
        self.setup_state: Dict[int, dict] = {}

    # ---------- profile ----------
    def profile(self, chat_id: int) -> dict:
        if chat_id not in self.profiles:
            loaded = self.load_profile(chat_id)
            self.profiles[chat_id] = loaded or new_profile(chat_id)
        return self.profiles[chat_id]

    def load_profile(self, chat_id: int) -> Optional[dict]:
        """Read profile.yaml from the pinned profile message in the chat (PII stays in chat)."""
        try:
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
            return data
        except Exception:
            return None

    def save_profile(self, chat_id: int, profile: dict):
        self.profiles[chat_id] = profile
        # store in chat as document (profile.yaml)
        try:
            content = to_yaml(profile).encode("utf-8")
            res = self.api.send_document(chat_id, "profile.yaml", content, caption="Профиль чата (обновлён)")
            if res.get("ok"):
                profile["profile_message_id"] = res["result"]["message_id"]
                profile["profile_file_id"] = res["result"].get("document", {}).get("file_id")
                try:
                    self.api.pin_chat_message(chat_id, profile["profile_message_id"])
                except Exception:
                    pass
        except Exception:
            traceback.print_exc()

    # ---------- commands ----------
    def handle_update(self, upd: dict):
        if "callback_query" in upd:
            return self.handle_callback(upd["callback_query"])
        msg = upd.get("message") or upd.get("edited_message")
        if not msg:
            return
        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        text = msg.get("text") or msg.get("caption") or ""
        is_edit = "edited_message" in upd
        is_delete = False
        author = (msg.get("from") or {}).get("username") or str((msg.get("from") or {}).get("id"))
        in_setup = bool(self.setup_state.get(chat_id))
        if chat.get("type") in ("group", "supergroup") and not in_setup:
            if not text.startswith("/"):
                if not is_edit:
                    self.state.save_message(chat_id, msg["message_id"], author, text)
                else:
                    self.state.save_message(chat_id, msg["message_id"], author, text, edited=True)
        if not text:
            return
        if text.startswith("/"):
            if self.setup_state.get(chat_id):
                self.setup_state.pop(chat_id, None)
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
        # store wishes as messages so run_purchase picks them up
        self.state.clear_messages(chat_id)
        for i, w in enumerate(wishes):
            self.state.save_message(chat_id, 900000 + i, "u", w.name)
        self.run_purchase(chat_id, trigger=trigger)

    def cmd(self, chat_id: int, msg: dict, text: str):
        parts = text.strip().split()
        raw_cmd = parts[0].lstrip("/").split("@")[0].lower()
        cmd = ALIASES.get(raw_cmd, raw_cmd)
        arg = " ".join(parts[1:]).strip()
        if cmd in ("start", "help"):
            self.send(chat_id, self.help_text())
        elif cmd == "menu":
            self.show_menu(chat_id, msg)
        elif cmd == "profile":
            self.send(chat_id, "```\n" + to_yaml(self.profile(chat_id))[:3500] + "\n```")
        elif cmd == "collect":
            self.run_purchase(chat_id, trigger="command")
        elif cmd == "stores":
            self.cmd_stores(chat_id, arg)
        elif cmd == "address":
            self.cmd_address(chat_id, arg)
        elif cmd == "budget":
            self.cmd_set_number(chat_id, "budget", arg, "Бюджет, ₽")
        elif cmd == "threshold":
            self.cmd_set_number(chat_id, "switch_threshold", arg, "Порог режима A/B, ₽")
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
            self.send(chat_id, "Список продуктов сброшен. Со старой корзиной больше не работаем.")
        elif cmd == "settings":
            self.send(chat_id, self.settings_text(chat_id))
        elif cmd == "triggers":
            self.cmd_triggers(chat_id, arg)
        elif cmd == "accounts":
            self.cmd_accounts(chat_id, arg)
        elif cmd == "accounts_vkusvill_set":
            self.cmd_vkusvill_setup(chat_id)
        else:
            self.send(chat_id, "Неизвестная команда. /help")

    # ---------- helpers ----------
    def send(self, chat_id: int, text: str, **kwargs):
        return self.api.send_message(chat_id, text, **kwargs)

    def menu_keyboard(self, chat_id: int):
        p = self.profile(chat_id)
        rows = [
            [{"text": "🛒 Собрать сейчас", "callback_data": "menu:sobiray"}],
            [{"text": "🏬 Магазины", "callback_data": "menu:magaziny"},
             {"text": "⚖️ Приоритет магазинов", "callback_data": "menu:prioritet"}],
            [{"text": "💰 Бюджет", "callback_data": "menu:byudzhet"},
             {"text": "🎯 Порог A/B", "callback_data": "menu:porog"}],
            [{"text": "📏 Порог балансировки", "callback_data": "menu:balans"}],
            [{"text": "⏰ Расписание", "callback_data": "menu:triggery"},
             {"text": "❓ Вопросы", "callback_data": "menu:voprosy"}],
            [{"text": "📋 Манифест предпочтений", "callback_data": "menu:manifest"}],
            [{"text": "📍 Адрес", "callback_data": "menu:adres"},
             {"text": "👤 Аккаунты", "callback_data": "menu:accounts"}],
            [{"text": "♻️ Сбросить список", "callback_data": "menu:sbros"},
             {"text": "📄 Профиль", "callback_data": "menu:profil"}],
            [{"text": "❔ Справка", "callback_data": "menu:pomoshch"}],
        ]
        return {"inline_keyboard": rows}

    def show_menu(self, chat_id: int, msg: dict | None = None):
        p = self.profile(chat_id)
        text = ("Меню Grocery\n"
                f"Магазины: {', '.join(p['stores'])}\n"
                f"Бюджет: {p['budget']} ₽  Порог A/B: {p['switch_threshold']} ₽\n"
                "Выберите раздел:")
        return self.send(chat_id, text, reply_markup=self.menu_keyboard(chat_id))

    def help_text(self) -> str:
        lines = ["Я собираю продукты в ВкусВилле и Ленте по вашим сообщениям.",
                 "Пишите по одному продукту в сообщении, например: «говядина».",
                 "Запуск: среда/суббота 14:30 или команда /collect (слово «Собирай»).",
                 "Меню кнопками: /menu. По-русски тоже можно: /меню, /собирай, /настройки, /магазины, /адрес …",
                 "", "Команды:"]
        lines += [f"/{c} — {d}" for c, d in COMMANDS]
        return "\n".join(lines)

    def settings_text(self, chat_id: int) -> str:
        p = self.profile(chat_id)
        return (f"Чат {chat_id}\nМагазины: {', '.join(p['stores'])}\n"
                f"Приоритет: {', '.join(p['store_priority'])}\n"
                f"Порог A/B: {p['switch_threshold']} ₽; разница для баланс: {p['balance_diff_threshold']} ₽\n"
                f"Пороги корзин: {p['balance_min_cart']}\n"
                f"Бюджет: {p['budget']} ₽\nУровень вопросов: {p['question_level']}\n"
                f"Адрес: {p.get('address') or '—'}")

    def cmd_stores(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if arg:
            stores = [s.strip().lower() for s in arg.replace(",", " ").split() if s.strip() in self.providers]
            if stores:
                p["stores"] = stores
                self.save_profile(chat_id, p)
                self.send(chat_id, f"Магазины: {', '.join(stores)}")
                return
            self.send(chat_id, "Нет таких магазинов. Доступны: " + ", ".join(self.providers))
            return
        kb = {"inline_keyboard": [[{"text": f"{'✅' if s in p['stores'] else '⬜'} {self.providers[s].name}", "callback_data": f"store:{s}"}] for s in self.providers]}
        self.send(chat_id, "Выберите магазины:", reply_markup=kb)

    def handle_callback(self, cq: dict):
        data = cq.get("data", "")
        chat_id = cq["message"]["chat"]["id"]
        if data.startswith("acc:"):
            action = data.split(":", 1)[1]
            self.api.call_json("answerCallbackQuery", {"callback_query_id": cq["id"]})
            mid = cq["message"]["message_id"]
            if action == "vk_keys":
                self.cmd_vkusvill_setup(chat_id)
            elif action == "vk_login":
                self._vk_start_login(chat_id)
            elif action == "vk_logout":
                p = self.profile(chat_id)
                oa = p.get("oauth") or {}
                oa.pop("tokens", None)
                p["oauth"] = oa
                self.save_profile(chat_id, p)
                self.show_accounts(chat_id, mid)
            elif action == "vk_help":
                self.send(chat_id, self.accounts_help_text())
            elif action == "refresh":
                self.show_accounts(chat_id, mid)
            return
        if data.startswith("menu:"):
            action = data.split(":", 1)[1]
            self.api.call_json("answerCallbackQuery", {"callback_query_id": cq["id"]})
            if action == "sobiray":
                self.run_purchase(chat_id, trigger="command")
            elif action == "magaziny":
                self.cmd_stores(chat_id, "")
            elif action == "prioritet":
                self.cmd_priority(chat_id, "")
            elif action == "byudzhet":
                self.send(chat_id, f"Бюджет: {self.profile(chat_id)['budget']} ₽. Изменить: /byudzhet 7000")
            elif action == "porog":
                self.send(chat_id, f"Порог A/B: {self.profile(chat_id)['switch_threshold']} ₽. Изменить: /porog 3500")
            elif action == "balans":
                self.cmd_balance(chat_id, "")
            elif action == "triggery":
                self.cmd_triggers(chat_id, "show")
            elif action == "voprosy":
                self.send(chat_id, f"Уровень вопросов: {self.profile(chat_id)['question_level']}. "
                                   "Изменить: /voprosy all | important | critical")
            elif action == "manifest":
                self.cmd_manifest(chat_id, "")
            elif action == "adres":
                self.send(chat_id, f"Адрес: {self.profile(chat_id).get('address') or '—'}. Изменить: /adres Москва, ул. …")
            elif action == "accounts":
                self.cmd_accounts(chat_id, "")
            elif action == "sbros":
                self.state.clear_messages(chat_id)
                self.send(chat_id, "Список продуктов сброшен. Со старой корзиной больше не работаем.")
            elif action == "profil":
                self.send(chat_id, "```\n" + to_yaml(self.profile(chat_id))[:3500] + "\n```")
            elif action == "pomoshch":
                self.send(chat_id, self.help_text())
            return
        if data.startswith("choose:"):
            sid = data.split(":", 1)[1]
            pend = self.pending.pop(chat_id, None)
            self.api.call_json("answerCallbackQuery", {"callback_query_id": cq["id"]})
            if pend and sid in pend["picks"]:
                try:
                    cart = self.providers[sid].create_cart(pend["picks"][sid])
                    links, warnings = [], []
                    if cart.get("url"):
                        links.append((sid, cart["url"], pend["totals"][sid]))
                    else:
                        warnings.append(f"{self.providers[sid].name}: корзина не создана")
                    self.send_run(chat_id, links, warnings, pend.get("mode", "A"), pend.get("S", 0), pend.get("trigger", "choose"))
                except Exception as e:
                    self.send(chat_id, f"Ошибка создания корзины: {e}")
            return
        if data.startswith("auth:"):
            _, action, bad = data.split(":", 2)
            self.pending.pop(chat_id, None)
            self.api.call_json("answerCallbackQuery", {"callback_query_id": cq["id"]})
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
            kb = {"inline_keyboard": [[{"text": f"{'✅' if s in p['stores'] else '⬜'} {self.providers[s].name}", "callback_data": f"store:{s}"}] for s in self.providers]}
            self.api.call_json("answerCallbackQuery", {"callback_query_id": cq["id"]})
            try:
                self.api.call_json("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": cq["message"]["message_id"], "reply_markup": kb})
            except Exception:
                pass

    def cmd_address(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if arg:
            p["address"] = arg
            self.save_profile(chat_id, p)
            self.send(chat_id, "Адрес сохранён.")
        else:
            self.send(chat_id, "Напишите: /address Москва, ул. ..., д. ...")

    def cmd_set_number(self, chat_id: int, key: str, arg: str, label: str):
        p = self.profile(chat_id)
        try:
            val = float(arg.replace(",", "."))
            p[key] = val
            self.save_profile(chat_id, p)
            self.send(chat_id, f"{label}: {val:g}")
        except ValueError:
            self.send(chat_id, f"Текущее значение {label}: {p[key]}. Напишите число, например: /{ 'budget' if key=='budget' else 'threshold'} 3000")

    def cmd_balance(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if not arg:
            self.send(chat_id, "Пороги: " + ", ".join(f"{k}: {v} ₽" for k, v in p["balance_min_cart"].items()) +
                       "\nИзменить: /balance vkusvill 1200 lenta 1200")
            return
        toks = arg.replace(",", " ").split()
        changed = []
        i = 0
        while i + 1 < len(toks) + 1:
            if i + 1 < len(toks) and toks[i] in self.providers:
                try:
                    p["balance_min_cart"][toks[i]] = float(toks[i + 1])
                    changed.append(toks[i])
                except ValueError:
                    pass
                i += 2
            else:
                i += 1
        self.save_profile(chat_id, p)
        self.send(chat_id, "Пороги: " + ", ".join(f"{k}: {v} ₽" for k, v in p["balance_min_cart"].items()))

    def cmd_priority(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if arg:
            order = [s.strip().lower() for s in arg.replace(",", " ").split() if s.strip() in self.providers]
            if order:
                p["store_priority"] = order
                self.save_profile(chat_id, p)
        self.send(chat_id, "Приоритет: " + ", ".join(p["store_priority"]))

    def cmd_questions(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        arg = arg.strip().lower()
        if arg in ("all", "important", "critical"):
            p["question_level"] = arg
            self.save_profile(chat_id, p)
        self.send(chat_id, f"Уровень вопросов: {p['question_level']} (all/important/critical)")

    def cmd_accounts(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        acc = p.setdefault("accounts", {})
        parts = (arg or "").strip().lower().split()

        if parts and parts[0] in ("help", "помощь", "справка", "?"):
            self.send(chat_id, self.accounts_help_text())
            return

        if parts and parts[0] in ("set", "задать", "секрет", "secrets"):
            toks0 = (arg or "").strip().split(None, 2)   # ["set", "<store>", "<rest>"]
            key = toks0[1].lower() if len(toks0) > 1 else ""
            val = toks0[2].strip() if len(toks0) > 2 else ""
            if key in ("vkusvill", "вкусвилл", "вв", "vv"):
                toks = val.split()
                if len(toks) < 2:
                    self.send(chat_id, "Напишите: /accounts set vkusvill <client_id> <client_secret> [redirect_uri]")
                    return
                cid, csec = toks[0], toks[1]
                redir = toks[2] if len(toks) > 2 else "http://157.228.141.19:8080/callback"
                scope = " ".join(toks[3:]) if len(toks) > 3 else ""
                self.oauth.set_client(chat_id, cid, csec, redir, scope)
                self.send(chat_id, "Секреты ВкусВилл сохранены в профиле чата (закреплённый файл в Telegram).\n"
                                   "Теперь: /accounts connect vkusvill")
                return
            self.send(chat_id, "Укажите магазин: /accounts set vkusvill <client_id> <client_secret> [redirect_uri]")
            return

        if parts and parts[0] in ("code", "код"):
            raw = (arg or "").strip()
            raw = raw.split(None, 1)[1] if " " in raw else ""
            res = self._oauth_accept_code(chat_id, raw)
            self.send(chat_id, res)
            return

        if parts and parts[0] in ("connect", "подключить"):
            store = parts[1] if len(parts) > 1 else ""
            if store in ("vkusvill", "вкусвилл", "вв", "vv"):
                if self.oauth.chat_config(chat_id).configured:
                    try:
                        started = self.oauth.start_auth(chat_id)
                        self.send(
                            chat_id,
                            "ВкусВилл — вход по OAuth:\n"
                            "1. Откройте ссылку и войдите в аккаунт ВкусВилл (подтвердите доступ).\n"
                            "2. После входа откроется страница «Готово» — вернитесь в чат.\n\n"
                            f"{started['url']}\n\n"
                            "Ссылка действует несколько минут и только для этого чата. "
                            "Если открыть её не в том аккаунте — просто повторите /accounts connect vkusvill.",
                        )
                    except Exception as e:
                        self.send(chat_id, f"Не удалось начать OAuth-вход: {e}")
                    return
                if acc.get("vkusvill"):
                    self.send(chat_id, "ВкусВилл: аккаунт уже отмечен как подключённый. Статус: /accounts")
                else:
                    self.show_accounts(chat_id)
                return
                return
            if store in ("lenta", "лента"):
                self.send(
                    chat_id,
                    "Лента — авторизация не требуется.\n"
                    "Поиск товаров, цены, рейтинг, остатки и создание ссылки на корзину работают анонимно.\n"
                    "Токен mct_... нужен только для чтения профиля пользователя (для закупки он не обязателен).\n\n"
                    "Подробная справка: /accounts help",
                )
                return
            self.send(
                chat_id,
                "Укажите магазин:\n"
                "• /accounts connect vkusvill — подключение ВкусВилла\n"
                "• /accounts set vkusvill <client_id> <client_secret> — сохранить OAuth-секреты в этот чат\n"
                "• /accounts connect lenta — статус авторизации Ленты\n"
                "• /accounts help — подробная справка",
            )
            return

        if parts and parts[0] not in ("status", "статус"):
            self.send(
                chat_id,
                "Неизвестная подкоманда. Доступно:\n"
                "• /accounts — статус аккаунтов\n"
                "• /accounts help — как пройти авторизацию\n"
                "• /accounts set vkusvill <client_id> <client_secret> — сохранить секреты в чат\n"
                "• /accounts connect vkusvill — подключение ВкусВилла\n"
                "• /accounts connect lenta — информация по Ленте",
            )
            return

        self.show_accounts(chat_id)
        return

        oa = p.get("oauth") or {}
        sec_line = ("секреты (client_id/secret): сохранены в этом чате и в Telegram"
                    if oa.get("client_id") and oa.get("client_secret") else
                    "секреты (client_id/secret): не заданы — /accounts set vkusvill <client_id> <client_secret>")
        lines = ["Статус аккаунтов магазинов:", f"• ВкусВилл: {sec_line}"]
        for sid, prov in self.providers.items():
            status = prov.check_auth() if hasattr(prov, "check_auth") else {"authorized": False}
            if sid == "vkusvill":
                status = {"authorized": self.oauth.is_authorized(chat_id)}
            has = bool(acc.get(sid))
            if sid == "lenta" and status.get("anonymous"):
                lines.append(f"• {prov.name}: авторизация не нужна (работает анонимно)")
            else:
                lines.append(
                    f"• {prov.name}: аккаунт {'есть' if has else 'не подключён'}, "
                    f"авторизация {'да' if status.get('authorized') else 'нет'}"
                )
        lines += [
            "",
            "Команды:",
            "• /accounts help — пошаговая инструкция по авторизации",
            "• /accounts set vkusvill <client_id> <client_secret> — сохранить секреты в этот чат",
            "• /accounts_vkusvill_set — пошагово ввести client_id и client_secret",
            "• /accounts connect vkusvill — как подключить ВкусВилл",
            "• /accounts connect lenta — нужна ли авторизация в Ленте",
        ]
        self.send(chat_id, "\n".join(lines))

    def accounts_keyboard(self, chat_id: int):
        p = self.profile(chat_id)
        oa = p.get("oauth") or {}
        has_keys = bool(oa.get("client_id") and oa.get("client_secret"))
        authorized = self.oauth.is_authorized(chat_id)
        rows = []
        if not has_keys:
            rows.append([{"text": "🔑 Ввести ключи ВкусВитл", "callback_data": "acc:vk_keys"}])
        if authorized:
            rows.append([{"text": "♻️ Отключить ВкусВилл", "callback_data": "acc:vk_logout"}])
        elif has_keys:
            rows.append([{"text": "🔗 Войти в ВкусВилл", "callback_data": "acc:vk_login"}])
            rows.append([{"text": "🔑 Заменить ключи", "callback_data": "acc:vk_keys"}])
        rows.append([{"text": "❓ Как это сделать", "callback_data": "acc:vk_help"}])
        rows.append([{"text": "🔄 Обновить", "callback_data": "acc:refresh"}])
        return {"inline_keyboard": rows}

    def accounts_status_text(self, chat_id: int) -> str:
        p = self.profile(chat_id)
        oa = p.get("oauth") or {}
        lines = ["Аккаунты магазинов:"]
        if oa.get("client_id") and oa.get("client_secret"):
            lines.append("• ВкусВилл: ключи сохранены (в этом чате), "
                         f"вход {'выполнен' if self.oauth.is_authorized(chat_id) else 'не выполнен'}")
        else:
            lines.append("• ВкусВилл: ключи не заданы")
        lines.append("• Лента: работает анонимно, авторизация не нужна")
        return "\n".join(lines)

    def show_accounts(self, chat_id: int, edit_message_id: int | None = None):
        text = self.accounts_status_text(chat_id)
        kb = self.accounts_keyboard(chat_id)
        if edit_message_id:
            try:
                self.api.call_json("editMessageText", {"chat_id": chat_id, "message_id": edit_message_id,
                                                       "text": text, "reply_markup": kb})
                return
            except Exception:
                pass
        self.send(chat_id, text, reply_markup=kb)

    def _delete_message(self, chat_id: int, message_id):
        try:
            self.api.call_json("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except Exception:
            pass

    def _vk_start_login(self, chat_id: int):
        try:
            started = self.oauth.start_auth(chat_id)
        except Exception as e:
            self.send(chat_id, f"Не удалось начать вход: {e}")
            return
        kb = {"inline_keyboard": [[{"text": "🔗 Войти во ВкусВилл", "url": started["url"]}]]}
        self.send(chat_id, "Нажмите кнопку и войдите в аккаунт ВкусВилл. После входа откроется "
                           "страница «Готово» — вернитесь в чат и нажмите «Обновить».", reply_markup=kb)

    def cmd_vkusvill_setup(self, chat_id: int):
        """Start the step-by-step OAuth credentials dialog (client_id, then secret)."""
        self.setup_state[chat_id] = {"step": "client_id"}
        self.send(
            chat_id,
            "Шаг 1 из 2. Пришлите client_id одним сообщением.\n\n"
            "Где взять: зарегистрируйте OAuth-клиент на https://vkusvill.ru/oauth/registration/ "
            "(Redirect URI: http://157.228.141.19:8080/callback) — client_id и client_secret "
            "придут на почту, которую вы указывали при регистрации.",
        )

    def handle_setup_step(self, chat_id: int, msg: dict, text: str):
        st = self.setup_state.get(chat_id) or {}
        step = st.get("step")
        value = (text or "").strip()
        if step == "client_id":
            st["client_id"] = value
            st["step"] = "secret"
            self.setup_state[chat_id] = st
            self.send(
                chat_id,
                "Шаг 2 из 2. Теперь пришлите client_secret отдельным сообщением.\n"
                "(Он тоже в письме от ВкусВилла.)",
            )
            return
        if step == "secret":
            cid = st.get("client_id", "")
            csec = value
            # remove the user's secret message to keep the chat cleaner
            self._delete_message(chat_id, msg.get("message_id"))
            res = self.oauth.verify_client(cid, csec)
            self.setup_state.pop(chat_id, None)
            if res.get("ok"):
                self.oauth.set_client(chat_id, cid, csec)
                self.send(chat_id, "Креды подошли — сохранил их в профиле этого чата (в Telegram).\n"
                                   "Теперь: /accounts connect vkusvill")
            else:
                self.send(chat_id, f"Креды не подошли ({res.get('error')}). Проверьте client_id и client_secret "
                                   "и повторите: /accounts_vkusvill_set")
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
            return ("Пришлите ссылку целиком после входа: /accounts code <полный URL из адресной строки> "
                    "или /accounts code <code> <state>")
        if raw.startswith("http"):
            q = {k: v[0] for k, v in up.parse_qs(up.urlparse(raw).query).items()}
            code, state = q.get("code", ""), q.get("state", "")
        else:
            toks = raw.split()
            code = toks[0] if toks else ""
            state = toks[1] if len(toks) > 1 else ""
        res = self.oauth.handle_callback({"code": code, "state": state})
        if res.get("ok"):
            return "Аккаунт ВкусВилл подключён. Проверить: /accounts"
        return f"Не удалось завершить вход: {res.get('error')}. Попробуйте /accounts connect vkusvill заново."

    def accounts_help_text(self) -> str:
        return (
            "Как подключить ВкусВилл (3 шага):\n"
            "1. Зарегистрируйте OAuth-клиент на https://vkusvill.ru/oauth/registration/ — "
            "в поле Redirect URI впишите http://157.228.141.19:8080/callback.\n"
            "   client_id и client_secret придут на почту, указанную при регистрации.\n"
            "2. В /accounts нажмите «🔑 Ввести ключи ВкусВилл» и пришлите по очереди client_id, потом secret. "
            "Бот проверит их и сохранит в этот чат (в Telegram).\n"
            "3. Нажмите «🔗 Войти в ВкусВилл» и войдите в аккаунт.\n\n"
            "Лента работает анонимно — авторизация не нужна.\n"
            "Без входа во ВкусВилл доступны поиск и корзина; вход добавляет наличие по адресу и скидки."
        )

    def cmd_triggers(self, chat_id: int, arg: str):
        """Configure schedule: /triggers wed,sat 15:00  |  /triggers show"""
        p = self.profile(chat_id)
        if not arg or arg.strip().lower() == "show":
            sch = p.get("schedule") or {}
            self.send(chat_id, f"Расписание: {','.join(sch.get('days') or [])} в {sch.get('time')}. "
                               f"Команда: /collect. Предполёт: за {p.get('loved_product_preflight', {}).get('hours_before', 24)} ч. "
                               f"Изменить: /triggers wed,sat 15:00")
            return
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
        sch = p.get("schedule") or {}
        self.send(chat_id, f"Расписание: {','.join(sch.get('days') or [])} в {sch.get('time')}")

    def cmd_manifest(self, chat_id: int, arg: str):
        p = self.profile(chat_id)
        if arg:
            low = arg.lower()
            if low.startswith("+"):
                p["manifest"].append({"item": arg[1:].strip(), "level": "boosted"})
            elif low.startswith("-"):
                p["manifest"].append({"item": arg[1:].strip(), "level": "forbidden"})
            elif low == "reset":
                p["manifest"] = []
            self.save_profile(chat_id, p)
        items = p["manifest"]
        if not items:
            self.send(chat_id, "Манифест пуст. /manifest +говядина — повышенный приоритет; /manifest -сыр — не брать.")
        else:
            self.send(chat_id, "\n".join(f"{m['level']}: {m['item']}" for m in items))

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
                    text=(r.get("name") or ""),
                )
                if w.weight is not None and w.weight_unit is None:
                    w.weight_unit = "кг"
                if not w.name:
                    continue
                wishes.append(w)
            return wishes or None
        except Exception:
            traceback.print_exc()
            return None

    def _apply_chat_token(self, chat_id: int):
        """Use the chat's VV OAuth token (if connected) for this run."""
        prov = self.providers.get("vkusvill")
        if not prov or not hasattr(prov, "set_token"):
            return
        tok = self.oauth.load_tokens(chat_id)
        token = tok.get("access_token") if tok else None
        if token:
            prov.set_token(token)

    def run_purchase(self, chat_id: int, trigger: str = "command"):
        self._apply_chat_token(chat_id)
        self.llm_calls = 0
        llm_warnings: List[str] = []
        p = self.profile(chat_id)
        msgs = self.state.get_messages(chat_id)
        if not msgs:
            return  # no messages — silence
        wishes = self._llm_parse(msgs)
        if not wishes:
            wishes = parse_messages(msgs)
        if not wishes:
            return
        stores = p["stores"]
        # build full carts per store: pick cheapest matching product per wish
        totals: Dict[str, float] = {}
        picks: Dict[str, List[dict]] = {}
        missing: Dict[str, List[str]] = {}
        auth_failed: List[str] = []
        for sid in stores:
            prov = self.providers.get(sid)
            if not prov:
                continue
            items = []
            total = 0.0
            miss = []
            pool = int(p.get("search_pool_size") or 50)
            for w in wishes:
                try:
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
                # rank: manifest boost -> rating score -> price
                def _manboost(c):
                    nm = (c.get("name") or "").lower()
                    for mm in p.get("manifest") or []:
                        it = (mm.get("item") or "").lower()
                        if it and it in nm:
                            if mm.get("level") == "boosted":
                                return -1
                            if mm.get("level") == "forbidden":
                                return 2
                    return 0
                def key(c):
                    r = c.get("rating") or {}
                    sc = rating_score(r.get("average"), r.get("count")) or 0
                    return (_manboost(c), -sc, c.get("price") or 1e9)
                res = [c for c in res if _manboost(c) != 2]
                if not res:
                    miss.append(w.name)
                    continue
                ordered = sorted(res, key=key)
                # if top-2 are close (score diff < 0.05 and price diff small) ask LLM
                best = ordered[0]
                if self.llm and len(ordered) > 1 and w.brand is None and len(ordered[0].get("name") or "") and (w.fat is None):
                    r0 = ordered[0].get("rating") or {}
                    r1 = ordered[1].get("rating") or {}
                    s0 = rating_score(r0.get("average"), r0.get("count")) or 0
                    s1 = rating_score(r1.get("average"), r1.get("count")) or 0
                    if abs(s0 - s1) < 0.05:
                        try:
                            self.llm_calls += 1
                            idx = self.llm.choose_candidate(w.name, ordered[:5])
                            if idx is not None and idx < len(ordered):
                                best = ordered[idx]
                        except Exception:
                            traceback.print_exc()
                price = best.get("price") or 0
                qty = w.qty or 1
                q = qty if w.weight is None else max(1, round(qty))
                items.append({"id": best["id"], "q": q, "name": best.get("name"), "price": price,
                              "url": best.get("url"), "key": self._wish_key(w)})
                total += price * q
            if items:
                totals[sid] = total
                picks[sid] = items
            missing[sid] = miss

        if self.llm and self.llm_calls <= 20 and picks:
            try:
                self.llm_calls += 1
                all_items = [{"name": it.get("name"), "store": sid} for sid, its in picks.items() for it in its]
                llm_warnings = self.llm.check_cart([w.name for w in wishes], all_items) or []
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
        if missing_all and S <= p["switch_threshold"]:
            lines = ["Полной корзины нет ни в одном магазине:"]
            for sid in totals:
                if missing.get(sid):
                    lines.append(f"{self.providers[sid].name}: не нашлось — {', '.join(missing[sid])}")
            kb = {"inline_keyboard": [[{"text": self.providers[sid].name, "callback_data": f"choose:{sid}"} for sid in totals]]}
            self.pending[chat_id] = {"kind": "choose", "trigger": trigger, "picks": picks, "totals": totals,
                                     "mode": "A", "S": S, "missing": missing}
            self.send(chat_id, "\n".join(lines) + "\nВыберите магазин:", reply_markup=kb)
            return
        if S <= p["switch_threshold"]:
            chosen, balanced = threshold_choice(totals, p.get("balance_diff_threshold", 300), default_store="vkusvill")
            mode = "A"
            plan_stores = [chosen] if chosen in totals else list(totals)[:1]
        else:
            # mode B: balance only if diff > threshold
            vals = sorted(totals.values())
            diff = vals[-1] - vals[0] if len(vals) > 1 else 0
            if diff <= p.get("balance_diff_threshold", 300):
                mode = "B"
                plan_stores = ["vkusvill"] if "vkusvill" in totals else list(totals)[:1]
            else:
                mode = "B"
                plan_stores = list(totals.keys())
        # clarification questions by level (max 2 per product, may be 0)
        q_warnings = self.build_questions(chat_id, wishes, picks)
        warnings = list(llm_warnings) + q_warnings
        # create wallets/carts via providers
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
            # simplest: if both stores, split by cheapest item (unless diff<=threshold or impossible)
            if len(plan_stores) == 1:
                sid = plan_stores[0]
                cart = self.providers[sid].create_cart(picks[sid])
                if cart.get("url"):
                    links.append((sid, cart["url"], totals[sid]))
            else:
                costs = {sid: {str(it.get("key")): it["price"] * it["q"] for it in picks[sid]} for sid in plan_stores}
                plan, active, sums = find_plan(plan_stores, costs, p["balance_min_cart"], p["store_priority"])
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
        self.send_run(chat_id, links, warnings, mode, S, trigger)
        self.update_manifest(chat_id, wishes)
        self.last_cart[chat_id] = {"items": [{"name": it.get("name"), "key": it.get("key"), "id": it.get("id"),
                                               "q": it.get("q"), "price": it.get("price")} for sid in picks for it in picks[sid]],
                                    "wishes": [w.to_dict() if hasattr(w, "to_dict") else dict(w.__dict__) for w in wishes]}

    def build_questions(self, chat_id: int, wishes, picks) -> List[str]:
        """Return short clarification lines according to profile question_level.

        Rules: level 'all' -> max 2 questions per product (may be 0 if nothing ambiguous);
        'important' -> only important; 'critical' -> only critical.
        Uses LLM classification when available; otherwise deterministic heuristics.
        """
        p = self.profile(chat_id)
        level = p.get("question_level", "all")
        out: List[str] = []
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
            # heuristic signals
            if w.weight is None and (it.get("name") or "").lower().find("кг") == -1 and it.get("price", 0) > 0:
                pass
            if w.fat is None and "жирн" in (it.get("name") or "").lower():
                q.append(("all", f"{w.name}: в магазине есть варианты жирности — брать тот, что выбрали?"))
            if len(candidates) > 1:
                q.append(("important", f"{w.name}: подобрали аналог/другой товар — подходит?"))
            if not q:
                continue
            for lvl, text in q[:2]:
                if self._question_allowed(level, lvl):
                    out.append(text)
            if level == "all":
                out.append("Количество вопросов можно уменьшить в настройках: /voprosy")
        # dedupe the hint line
        seen, res = set(), []
        for line in out:
            if line in seen and line.startswith("Количество вопросов"):
                continue
            seen.add(line)
            res.append(line)
        return res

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

    def update_manifest(self, chat_id: int, wishes):
        p = self.profile(chat_id)
        for w in wishes:
            if not any(m["item"].lower() == w.name.lower() for m in p["manifest"]):
                p["manifest"].append({"item": w.name, "level": "normal"})
        self.profiles[chat_id] = p

    def send_run(self, chat_id, links, warnings, mode, total, trigger):
        # llm call count is logged via run warnings/state
        if self.llm_calls:
            warnings = list(warnings) if isinstance(warnings, list) else warnings
        lines = []
        if links:
            for sid, url, t in links:
                lines.append(f"{self.providers[sid].name}: {t:.0f} ₽ — {url}")
        if warnings:
            lines += ["", *warnings]
        if not lines:
            lines = ["Корзина не создана."]
        text = "\n".join(lines)
        self.send(chat_id, text)
        self.state.add_run(chat_id, trigger, "done", mode, total, [l[1] for l in links], warnings)

    # ---------- main loop ----------
    def check_schedule(self, now: Optional[datetime] = None):
        from datetime import datetime as dt
        now = now or dt.now()
        day = now.strftime("%a").lower()[:3]
        hm = now.strftime("%H:%M")
        chat_ids = set(self.profiles.keys()) | set(self.state.chat_ids())
        for chat_id in chat_ids:
            p = self.profile(chat_id)
            sch = p.get("schedule") or {}
            if day in (sch.get("days") or []) and sch.get("time") == hm:
                key = f"{chat_id}:{now.date()}:{hm}"
                if getattr(self, "_last_sched", None) == key:
                    continue
                self._last_sched = key
                self.run_purchase(chat_id, trigger="schedule")

    def run_preflight(self, chat_id: int, now: Optional[datetime] = None):
        """24h before scheduled run: try to make the most expensive VV product 'favorite'."""
        p = self.profile(chat_id)
        pre = p.get("loved_product_preflight") or {}
        if not pre.get("enabled", True):
            return None
        msgs = self.state.get_messages(chat_id)
        if not msgs:
            return None  # silence
        wishes = self._llm_parse(msgs) or parse_messages(msgs)
        prov = self.providers.get("vkusvill")
        if not prov or not wishes:
            return None
        best, best_cost = None, -1.0
        for w in wishes:
            try:
                res = self._search_pool(prov, w.name, int(p.get("search_pool_size") or 50))
            except Exception:
                res = []
            if not res:
                continue
            top = sorted(res, key=lambda c: -(c.get("price") or 0))[0]
            cost = (top.get("price") or 0) * (w.qty or 1)
            if cost > best_cost:
                best, best_cost = top, cost
        if not best:
            return None
        # API has no 'set favorite' tool (checked 2026-12-29) -> ask in chat with a link
        url = best.get("url") or ""
        text = f"Самый дорогой товар в предполагаемой корзине ВкусВилла: {best.get('name')}. Назначьте его любимым: {url}"
        self.send(chat_id, text)
        self.state.add_preflight(chat_id, str(best.get("id")), best.get("name"), "link_sent")
        return text

    def schedule_retry(self, chat_id: int, delay_seconds: int):
        """Delayed re-run (used after 401 'wait 1 hour'). Uses a daemon timer thread."""
        import threading

        def _later():
            self.run_purchase(chat_id, trigger="retry")

        t = threading.Timer(delay_seconds, _later)
        t.daemon = True
        t.start()
        return t

    def check_preflight(self, now: Optional[datetime] = None):
        """Fire preflight when the next scheduled run is <= hours_before away."""
        from datetime import timedelta
        now = now or datetime.now()
        for chat_id in set(self.profiles.keys()) | set(self.state.chat_ids()):
            p = self.profile(chat_id)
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
                d = now + timedelta(days=delta_days)
                if d.strftime("%a").lower()[:3] in days:
                    run_at = d.replace(hour=hh, minute=mm, second=0, microsecond=0)
                    diff = (run_at - now).total_seconds() / 3600.0
                    if 0 <= diff <= hours:
                        key = f"{chat_id}:{run_at.date()}"
                        if getattr(self, "_last_preflight", None) == key:
                            continue
                        self._last_preflight = key
                        self.run_preflight(chat_id, now)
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
