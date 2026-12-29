from __future__ import annotations
from typing import List, Dict, Any, Optional
from ..store_provider import StoreProvider
from ..mcp_client import MCPClient

class VkusVillProvider(StoreProvider):
    id = "vkusvill"
    name = "ВкусВилл"
    url = "https://mcp.vkusvill.ru/mcp"

    def __init__(self, client: Optional[MCPClient] = None, token: Optional[str] = None):
        self.client = client or MCPClient(self.url)
        self.token = token

    def search(self, query: str, limit: int = 10, page: int = 1, **filters) -> List[Dict[str, Any]]:
        res = self.client.call_tool("vkusvill_products_search", {"q": query, "limit": limit, "page": page, "mode": "full"})
        data = res.get("data", res) if isinstance(res, dict) else {}
        items = data.get("items", []) if isinstance(data, dict) else []
        out = []
        for it in items:
            out.append({
                "id": it.get("id"),
                "name": it.get("name"),
                "price": (it.get("price") or {}).get("current"),
                "unit": it.get("unit"),
                "weight": it.get("weight"),
                "rating": it.get("rating"),
                "url": it.get("url"),
                "store": self.id,
            })
        return out

    def create_cart(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        products = [{"id": int(i["id"]), "q": float(i.get("q", 1))} for i in items]
        res = self.client.call_tool("vkusvill_cart_link_create", {"products": products})
        data = res.get("data", res) if isinstance(res, dict) else {}
        return {"url": data.get("url") or data.get("link") or data.get("cart_url"), "raw": res}

    def set_token(self, token: Optional[str]):
        self.token = token
        if token:
            self.client.headers["Authorization"] = f"Bearer {token}"

    def check_auth(self) -> Dict[str, Any]:
        return {"authorized": bool(self.token), "account": None}
