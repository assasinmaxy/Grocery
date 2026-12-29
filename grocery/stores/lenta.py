from __future__ import annotations
import json, urllib.parse, urllib.request
from typing import List, Dict, Any, Optional, Tuple
from ..store_provider import StoreProvider
from ..mcp_client import MCPClient

FORMAT_LABELS = {
    "hyper": "Гипер Лента",
    "super": "Супер Лента",
    "econom": "Эконом Лента",
    "mm": "Мини Лента",
    "dy": "Лента",
    "alco": "Алко Лента",
    "zoo": "Зоо Лента",
}

def geocode_address(address: str, timeout: float = 15.0) -> Optional[Tuple[float, float]]:
    """Geocode a Russian street address via OpenStreetMap Nominatim."""
    q = (address or "").strip()
    if not q:
        return None
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": q, "format": "json", "limit": 1}
    )
    req = urllib.request.Request(url, headers={"User-Agent": "GroceryTelegramBot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            rows = json.loads(r.read().decode())
        if rows:
            return float(rows[0]["lat"]), float(rows[0]["lon"])
    except Exception:
        return None
    return None

def format_hub_label(hub: Dict[str, Any]) -> str:
    fmt = (hub.get("format") or "").lower()
    prefix = FORMAT_LABELS.get(fmt, "Лента")
    addr = (hub.get("address") or "").strip()
    # drop redundant "Москва, " prefix so buttons fit better on mobile
    if addr.lower().startswith("москва,"):
        addr = addr[7:].strip()
    return f"{prefix} {addr}".strip()

class LentaProvider(StoreProvider):
    id = "lenta"
    name = "Лента"
    url = "https://mcp.lenta.com/mcp"

    # Москва по умолчанию, если координаты не заданы в профиле
    DEFAULT_LAT = 55.751244
    DEFAULT_LON = 37.618423

    def __init__(self, client: Optional[MCPClient] = None, store_id: Optional[int] = None,
                 latitude: Optional[float] = None, longitude: Optional[float] = None):
        self.client = client or MCPClient(self.url)
        self.store_id = store_id
        self.latitude = latitude
        self.longitude = longitude

    def set_location(self, store_id: Optional[int] = None,
                     latitude: Optional[float] = None, longitude: Optional[float] = None):
        self.store_id = store_id
        self.latitude = latitude
        self.longitude = longitude

    def resolve_hubs(self, latitude: float, longitude: float, limit: int = 5) -> List[Dict[str, Any]]:
        """Return up to `limit` nearest Lenta delivery hubs sorted by distance."""
        res = self.client.call_tool(
            "storefront_resolve_store",
            {"latitude": float(latitude), "longitude": float(longitude)},
        )
        data = res.get("data", res) if isinstance(res, dict) else {}
        hubs = list(data.get("hubs") or []) if isinstance(data, dict) else []
        food_hubs = [h for h in hubs if (h.get("format") or "").lower() not in ("alco", "zoo")]
        other_hubs = [h for h in hubs if (h.get("format") or "").lower() in ("alco", "zoo")]
        food_hubs.sort(key=lambda h: h.get("distance") or 10**9)
        other_hubs.sort(key=lambda h: h.get("distance") or 10**9)
        chosen = (food_hubs + other_hubs)[:limit]
        out = []
        for h in chosen:
            sid = h.get("storeId") or h.get("aliasId") or h.get("id")
            if sid is None:
                continue
            out.append({
                "store_id": int(sid),
                "format": (h.get("format") or "").lower(),
                "address": (h.get("address") or "").strip(),
                "distance": h.get("distance"),
                "label": format_hub_label(h),
            })
        return out

    def _location(self) -> Dict[str, Any]:
        d = {}
        if self.store_id is not None:
            d["storeId"] = self.store_id
        elif self.latitude is not None and self.longitude is not None:
            d["latitude"] = self.latitude
            d["longitude"] = self.longitude
        else:
            d["latitude"] = self.DEFAULT_LAT
            d["longitude"] = self.DEFAULT_LON
        return d

    def search(self, query: str, page: int = 1, **filters) -> List[Dict[str, Any]]:
        args = {"query": query, "page": page}
        args.update(self._location())
        res = self.client.call_tool("storefront_products_search", args)
        data = res.get("data", res) if isinstance(res, dict) else {}
        items = data.get("items", []) if isinstance(data, dict) else []
        out = []
        for it in items:
            out.append({
                "id": it.get("id"),
                "name": it.get("name"),
                "price": it.get("price"),
                "package": it.get("package"),
                "rating": {"average": it.get("rating"), "count": it.get("ratingCount")},
                "url": it.get("url"),
                "store": self.id,
            })
        return out

    def create_cart(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        payload = [{"id": int(i["id"]), "quantity": float(i.get("quantity", i.get("q", 1)))} for i in items]
        res = self.client.call_tool("storefront_cart_link_create", {"items": payload})
        data = res.get("data", res) if isinstance(res, dict) else {}
        return {"url": data.get("url") or data.get("link") or data.get("cart_url"), "raw": res}

    def check_auth(self) -> Dict[str, Any]:
        return {"authorized": True, "account": None, "anonymous": True}
