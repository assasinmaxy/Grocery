"""Minimal Telegram Bot API client (long polling, send/edit, chat profile file)."""
from __future__ import annotations
import json, os, socket, time, urllib.request, urllib.parse, urllib.error
from typing import Optional, List, Dict

BASE = "https://api.telegram.org"

# Some hosts resolve api.telegram.org to an unreachable IPv6 address and hang.
# Prefer IPv4 for Telegram endpoints (and allow an explicit pinned IP).
_ORIG_GETADDRINFO = socket.getaddrinfo

def _ipv4_first_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if host and "telegram.org" in str(host):
        pinned = os.environ.get("TELEGRAM_API_IP")
        if pinned:
            return [_ORIG_GETADDRINFO(pinned, port, socket.AF_INET, type, proto, flags)[0]]
        res = _ORIG_GETADDRINFO(host, port, socket.AF_INET, type, proto, flags)
        if res:
            return res
    return _ORIG_GETADDRINFO(host, port, family, type, proto, flags)

socket.getaddrinfo = _ipv4_first_getaddrinfo

class TelegramAPI:
    def __init__(self, token: str, base: str = BASE):
        self.token = token
        self.base = base.rstrip("/")

    def _url(self, method: str) -> str:
        return f"{self.base}/bot{self.token}/{method}"

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        url = self._url(method)
        data = None
        headers = {}
        if params:
            data = urllib.parse.urlencode(params).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")
            try:
                return json.loads(body)
            except Exception:
                return {"ok": False, "description": body}

    def call_json(self, method: str, payload: dict, timeout: float = 30.0) -> dict:
        url = self._url(method)
        data = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")
            try:
                return json.loads(body)
            except Exception:
                return {"ok": False, "description": body}

    # high-level helpers
    def get_updates(self, offset: Optional[int] = None, timeout: int = 25) -> List[dict]:
        params = {"timeout": timeout, "allowed_updates": json.dumps(["message", "edited_message", "channel_post", "callback_query"])}
        if offset is not None:
            params["offset"] = offset
        res = self.call("getUpdates", params, timeout=timeout + 10)
        if not res.get("ok"):
            return []
        return res.get("result", [])

    def send_message(self, chat_id, text: str, **kwargs) -> dict:
        payload = {"chat_id": chat_id, "text": text}
        payload.update(kwargs)
        return self.call_json("sendMessage", payload)

    def send_photo(self, chat_id, photo: str, caption: str = "", **kwargs) -> dict:
        payload = {"chat_id": chat_id, "photo": photo}
        if caption:
            payload["caption"] = caption[:1024]
        payload.update(kwargs)
        return self.call_json("sendPhoto", payload)

    def send_document(self, chat_id, filename: str, content: bytes, caption: str | None = None) -> dict:
        # multipart via urllib
        boundary = "----groceryBoundary"
        parts = []
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode())
        if caption:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n".encode())
        parts.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{filename}\"\r\n"
                      "Content-Type: application/octet-stream\r\n\r\n").encode())
        parts.append(content)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(parts)
        req = urllib.request.Request(self._url("sendDocument"), data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")
            try: return json.loads(body)
            except Exception: return {"ok": False, "description": body}

    def set_my_commands(self, commands: List[dict]) -> dict:
        return self.call_json("setMyCommands", {"commands": commands})

    def message_exists(self, chat_id, message_id) -> Optional[bool]:
        """Probe whether a message still exists (empty reaction has no side effects).

        Returns True/False, or None if the probe itself failed (network / not supported).
        """
        try:
            res = self.call_json("setMessageReaction", {
                "chat_id": chat_id, "message_id": int(message_id), "reaction": [],
            })
        except Exception:
            return None
        if not isinstance(res, dict):
            return None
        if res.get("ok"):
            return True
        desc = (res.get("description") or "").lower()
        if "not found" in desc:
            return False
        return None

    def get_chat(self, chat_id) -> dict:
        res = self.call("getChat", {"chat_id": chat_id})
        return res.get("result") or {}

    def pin_chat_message(self, chat_id, message_id: int, disable_notification: bool = True) -> dict:
        return self.call_json("pinChatMessage", {"chat_id": chat_id, "message_id": message_id, "disable_notification": disable_notification})

    def get_file(self, file_id: str) -> dict:
        res = self.call("getFile", {"file_id": file_id})
        return res.get("result") or {}

    def download_file(self, file_path: str, timeout: float = 60.0) -> bytes:
        url = f"{self.base}/file/bot{self.token}/{file_path}"
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read()

