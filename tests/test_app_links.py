"""Tests for smart store links that open the app instead of the in-app browser."""
import urllib.error
import urllib.request

import pytest

from grocery.app_links import (
    extract_go_target,
    is_store_url,
    public_base,
    render_go_page,
    wrap_store_link,
)
from grocery.bot import GroceryBot
from grocery.oauth import OAuthConfig, OAuthManager, make_callback_server


class _API:
    def __init__(self):
        self.sent = []

    def call_json(self, method, params=None):
        return {"ok": True}

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)
        return {"ok": True, "result": {"message_id": 1}}


def test_is_store_url_and_wrap_store_link(monkeypatch):
    assert is_store_url("https://vkusvill.ru/mobile?basket&share=1")
    assert is_store_url("https://lenta.com/basket/?share_id=abc")
    assert not is_store_url("https://example.com/cart")
    assert not is_store_url("")

    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    assert public_base() == "https://157-228-141-19.nip.io"

    wrapped = wrap_store_link("lenta", "https://lenta.com/basket/?share_id=abc&utm_source=link")
    assert wrapped.startswith("https://157-228-141-19.nip.io/go?store=lenta&u=")
    # original URL survives encoding round-trip
    from urllib.parse import parse_qs, urlparse
    q = parse_qs(urlparse(wrapped).query)
    assert q["store"] == ["lenta"]
    assert q["u"] == ["https://lenta.com/basket/?share_id=abc&utm_source=link"]

    # unknown host / empty URL are returned untouched
    assert wrap_store_link("lenta", "https://mirror.example/basket") == "https://mirror.example/basket"
    assert wrap_store_link("lenta", "") == ""

    monkeypatch.setenv("PUBLIC_BASE_URL", "https://bot.example/")
    assert wrap_store_link("vkusvill", "https://vkusvill.ru/x").startswith("https://bot.example/go?")


def test_extract_go_target_validation():
    assert extract_go_target("vkusvill", "https://vkusvill.ru/mobile?basket&share=1")
    assert extract_go_target("lenta", "https://www.lenta.com/basket/?share_id=1")
    assert extract_go_target("lenta", "javascript:alert(1)") is None
    assert extract_go_target("lenta", "https://evil.com/basket") is None
    assert extract_go_target("lenta", "https://vkusvill.ru/mobile") is None  # store/host mismatch
    assert extract_go_target("lenta", "") is None


def test_render_go_page_contains_intent_and_fallback():
    html = render_go_page("lenta", "https://lenta.com/basket/?share_id=1&x=2")
    assert "intent://lenta.com/basket/?share_id=1&amp;x=2#Intent;scheme=https;package=com.icemobile.lenta.prod" in html or \
        "intent://lenta.com/basket/?share_id=1&x=2#Intent;scheme=https;package=com.icemobile.lenta.prod" in html
    assert "browser_fallback_url=" in html
    assert "https://lenta.com/basket/?share_id=1&amp;x=2" in html
    assert "Открыть в приложении" in html and "Открыть сайт" in html
    # VkusVill package from official assetlinks.json
    vv = render_go_page("vkusvill", "https://vkusvill.ru/mobile?basket&share=256592")
    assert "package=ru.vkusvill" in vv


def test_go_endpoint_serves_page_and_rejects_bad_target():
    m = OAuthManager(OAuthConfig(client_id="cid", client_secret="sec", redirect_uri="https://x/callback"),
                     get_state=lambda cid: {}, set_state=lambda cid, st: None)
    srv = make_callback_server(m, port=0, host="127.0.0.1")
    port = srv.server_address[1]
    try:
        url = f"http://127.0.0.1:{port}/go?store=vkusvill&u=https%3A%2F%2Fvkusvill.ru%2Fmobile%3Fbasket%26share%3D1"
        body = urllib.request.urlopen(url, timeout=5).read().decode("utf-8")
        assert "package=ru.vkusvill" in body

        bad = f"http://127.0.0.1:{port}/go?store=lenta&u=https%3A%2F%2Fevil.com%2F"
        try:
            urllib.request.urlopen(bad, timeout=5)
            code = 200
        except urllib.error.HTTPError as e:
            code = e.code
        assert code == 400
    finally:
        srv.shutdown()


def test_send_run_wraps_store_links_through_go():
    class _P:
        name = "Лента"

    api = _API()
    bot = GroceryBot(token="x", db_path=":memory:", providers={"lenta": _P()}, api=api)
    bot.send_run(1, [("lenta", "https://lenta.com/basket/?share_id=1c383f69&utm_source=link", 1643.0)], [], "B", 1643.0, "command")
    text = api.sent[-1]
    assert "Лента: 1643 ₽" in text
    assert "/go?store=lenta&amp;u=https%3A%2F%2Flenta.com%2Fbasket%2F%3Fshare_id%3D1c383f69%26utm_source%3Dlink" in text
