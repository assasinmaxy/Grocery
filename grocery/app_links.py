"""Smart cart/product links that open the store app when installed, else the website.

Telegram opens links in its in-app browser, which is awkward when the store has
an app. We hand the bot a link to our own HTTPS endpoint (`/go`), which tries to
open the native app (Android `intent://` with package + browser fallback, iOS
universal link) and falls back to the original website URL.
"""
from __future__ import annotations
import html
import json
import os
import urllib.parse
from typing import Optional

DEFAULT_PUBLIC_BASE = "https://157-228-141-19.nip.io"

# store_id -> android package name (confirmed from official assetlinks.json)
STORE_APPS = {
    "vkusvill": {"android_package": "ru.vkusvill"},
    "lenta": {"android_package": "com.icemobile.lenta.prod"},
}

ALLOWED_HOSTS = {
    "vkusvill.ru": "vkusvill",
    "www.vkusvill.ru": "vkusvill",
    "lenta.com": "lenta",
    "www.lenta.com": "lenta",
}


def public_base() -> str:
    return (os.environ.get("PUBLIC_BASE_URL") or DEFAULT_PUBLIC_BASE).rstrip("/")


def is_store_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in ALLOWED_HOSTS


def wrap_store_link(store_id: str, url: str, base: Optional[str] = None) -> str:
    """Rewrite an official store link through /go so it can open the app first."""
    if not url or not is_store_url(url):
        return url
    b = (base or public_base()).rstrip("/")
    if not b:
        return url
    payload = urllib.parse.quote(url, safe="")
    return f"{b}/go?store={urllib.parse.quote(store_id)}&u={payload}"


def extract_go_target(store_id: str, raw_u: str) -> Optional[str]:
    """Validate the /go target: only official store hosts are allowed."""
    u = (raw_u or "").strip()
    if not u:
        return None
    parsed = urllib.parse.urlparse(u)
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        return None
    if store_id and ALLOWED_HOSTS[host] != store_id:
        return None
    return u


def _intent_url(target: str, package: str) -> str:
    rest = target.split("://", 1)[1] if "://" in target else target
    # intent://host/path?query#Intent;scheme=https;package=...;S.browser_fallback_url=...;end
    fb = urllib.parse.quote(target, safe="")
    return f"intent://{rest}#Intent;scheme=https;package={package};S.browser_fallback_url={fb};end"


def render_go_page(store_id: str, target: str) -> str:
    """HTML page that opens the store app (intent:// on Android, universal link on iOS)."""
    app = STORE_APPS.get(store_id) or {}
    package = app.get("android_package") or ""
    intent = _intent_url(target, package) if package else ""
    target_js = json.dumps(target)
    intent_js = json.dumps(intent)
    title = "Открываем приложение…"
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<title>{html.escape(title)}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;margin:0;padding:32px 20px;text-align:center;color:#111}}
h2{{font-size:20px;margin:0 0 8px}}
p{{color:#555;font-size:15px;line-height:1.4}}
a.btn{{display:inline-block;margin:10px 6px;padding:12px 20px;border-radius:10px;background:#2a7a3b;color:#fff;text-decoration:none;font-size:16px}}
a.btn.sec{{background:#eee;color:#111}}
</style></head>
<body>
<h2 id="t">{html.escape(title)}</h2>
<p id="hint">Если приложение установлено — оно откроется автоматически. Если нет — откроется сайт магазина.</p>
<p>
<a class="btn" id="appbtn" href="{html.escape(target)}">Открыть в приложении</a>
<a class="btn sec" id="sitebtn" href="{html.escape(target)}">Открыть сайт</a>
</p>
<script>
(function(){{
  var target = {target_js};
  var intent = {intent_js};
  var ua = navigator.userAgent || "";
  var isAndroid = /Android/i.test(ua);
  var isIOS = /iPhone|iPad|iPod/i.test(ua);
  var opened = false;
  function goSite(){{ if(!opened){{ opened = true; window.location.replace(target); }} }}
  if (isAndroid && intent) {{
    var ab = document.getElementById("appbtn");
    if (ab) {{ ab.href = intent; }}
    try {{ window.location.href = intent; }} catch (e) {{}}
    setTimeout(goSite, 1500);
    return;
  }}
  // iOS/desktop: store URLs are universal links — they open the app when installed,
  // otherwise the site loads in the same browser.
  goSite();
}})();
</script>
</body></html>"""
