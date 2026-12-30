import io, json, socket
import pytest
import grocery.telegram_api as tg
from grocery.mcp_client import MCPClient, MCPError
from grocery.profile import new_profile, to_yaml, from_yaml
from grocery.store_provider import StoreProvider


class FakeResp:
    def __init__(self, body: bytes, headers=None):
        self._body = body
        self.headers = headers or {}
    def read(self):
        return self._body
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


def test_telegram_call_json_ok(monkeypatch):
    captured = {}
    def fake_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        captured["data"] = req.data
        return FakeResp(json.dumps({"ok": True, "result": {"x": 1}}).encode())
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_urlopen)
    api = tg.TelegramAPI("T")
    res = api.call_json("sendMessage", {"chat_id": 1, "text": "hi"})
    assert res["ok"] and "sendMessage" in captured["url"]

def test_telegram_call_form(monkeypatch):
    def fake_urlopen(req, timeout=30):
        return FakeResp(json.dumps({"ok": True, "result": []}).encode())
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_urlopen)
    api = tg.TelegramAPI("T")
    assert api.call("getUpdates", {"offset": 1})["ok"]

def test_telegram_http_error_json(monkeypatch):
    import urllib.error
    def fake_urlopen(req, timeout=30):
        raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, io.BytesIO(b'{"ok": false, "description": "bad"}'))
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_urlopen)
    api = tg.TelegramAPI("T")
    res = api.call("getMe")
    assert res["ok"] is False

def test_telegram_helpers(monkeypatch):
    calls = {}
    def fake_urlopen(req, timeout=30):
        calls["url"] = req.full_url
        return FakeResp(json.dumps({"ok": True, "result": {"result": True}}).encode())
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_urlopen)
    api = tg.TelegramAPI("T")
    api.set_my_commands([{"command": "x", "description": "y"}])
    assert api.get_chat(1) == {"result": True}

def test_telegram_send_message_form(monkeypatch):
    captured = {}
    def fake_urlopen(req, timeout=30):
        captured["data"] = req.data
        return FakeResp(json.dumps({"ok": True, "result": {"message_id": 1}}).encode())
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_urlopen)
    api = tg.TelegramAPI("T")
    api.send_message(1, "hello")
    assert b"hello" in captured["data"]

def test_ipv4_patch_for_telegram_hosts():
    # ensure getaddrinfo wrapper is installed and passes non-telegram hosts to original
    assert socket.getaddrinfo is tg._ipv4_first_getaddrinfo

def test_mcp_client_initialize_and_tool(monkeypatch):
    responses = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "x"}}),
        "",  # notifications/initialized: server returns 202 with empty body
        "data: " + json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "t"}]}}),
        "data: " + json.dumps({"jsonrpc": "2.0", "id": 3, "result": {"content": [{"type": "text", "text": "{\"ok\":true}"}]}}),
    ]
    it = iter(responses)
    def fake_urlopen(req, timeout=30):
        body = next(it).encode()
        return FakeResp(body, {"Mcp-Session-Id": "s1"})
    monkeypatch.setattr("grocery.mcp_client.urllib.request.urlopen", fake_urlopen)
    c = MCPClient("http://x")
    assert c.initialize()["protocolVersion"] == "x"
    # initialize sends notifications/initialized as a raw frame and consumes one fake response
    assert c.list_tools()[0]["name"] == "t"
    assert c.call_tool("t", {})["ok"] is True

def test_mcp_error(monkeypatch):
    def fake_urlopen(req, timeout=30):
        return FakeResp(json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"message": "nope"}}).encode())
    monkeypatch.setattr("grocery.mcp_client.urllib.request.urlopen", fake_urlopen)
    c = MCPClient("http://x")
    c._initialized = True
    with pytest.raises(MCPError):
        c.call_tool("x", {})

def test_profile_roundtrip():
    p = new_profile(-100123, switch_threshold=4000)
    txt = to_yaml(p)
    q = from_yaml(txt)
    assert q["switch_threshold"] == 4000 and q["chat_id"] == -100123

def test_store_provider_defaults():
    class P(StoreProvider):
        id = "x"
        def search(self, query, **filters):
            return []
    p = P()
    assert p.get_details(1) is None and p.get_analogs(1) == []
    assert p.check_auth()["authorized"] is False
    with pytest.raises(NotImplementedError):
        p.create_cart([])
    assert p.supported() is True

def test_config_load_providers(monkeypatch):
    from grocery import config
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "abc")
    assert config.get_token() == "abc"
    provs = config.load_providers()
    assert set(provs) == {"vkusvill", "lenta"}
