from __future__ import annotations
from typing import List, Dict, Any, Optional
from ..store_provider import StoreProvider
from ..mcp_client import MCPClient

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
