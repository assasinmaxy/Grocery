from __future__ import annotations
from typing import List, Dict, Any, Optional
from ..store_provider import StoreProvider, clean_product_name
from ..mcp_client import MCPClient

def _extract_availability(it: Dict[str, Any]) -> Optional[bool]:
    """Return True/False if VkusVill API reported stock status, else None."""
    # VkusVill returns available_quantity only for authenticated requests.
    for key in ("available_quantity", "availableQuantity"):
        if key in it and it[key] is not None:
            try:
                return float(it[key]) > 0
            except (TypeError, ValueError):
                pass
    for key in ("available", "is_available", "in_stock", "inStock"):
        if key in it:
            v = it[key]
            if isinstance(v, bool):
                return v
            if isinstance(v, str):
                low = v.strip().lower()
                if low in ("false", "0", "no", "нет", "out_of_stock", "unavailable", "нет в наличии"):
                    return False
                if low in ("true", "1", "yes", "да", "in_stock", "available", "в наличии"):
                    return True
    av = it.get("availability")
    if isinstance(av, dict):
        for key in ("available_quantity", "availableQuantity"):
            if key in av and av[key] is not None:
                try:
                    return float(av[key]) > 0
                except (TypeError, ValueError):
                    pass
        for key in ("available", "in_stock", "is_available"):
            if key in av and isinstance(av[key], bool):
                return av[key]
        status = str(av.get("status") or "").lower()
        if status in ("out_of_stock", "unavailable", "none", "absent", "нет в наличии"):
            return False
        if status in ("in_stock", "available", "ok", "в наличии"):
            return True
    elif isinstance(av, str):
        low = av.lower()
        if low in ("out_of_stock", "unavailable", "нет", "нет в наличии"):
            return False
        if low in ("in_stock", "available", "да", "в наличии"):
            return True
    stock = it.get("stock")
    if isinstance(stock, (int, float)):
        return stock > 0
    return None


def _extract_image(it: Dict[str, Any]) -> str:
    imgs = it.get("images") or []
    if isinstance(imgs, list) and imgs:
        first = imgs[0]
        if isinstance(first, dict):
            return str(first.get("medium") or first.get("large") or first.get("small") or "")
        if isinstance(first, str):
            return first
    return str(it.get("image") or "")


class VkusVillProvider(StoreProvider):
    id = "vkusvill"
    name = "ВкусВилл"
    url = "https://mcp.vkusvill.ru/mcp"

    def __init__(self, client: Optional[MCPClient] = None, token: Optional[str] = None):
        self.client = client or MCPClient(self.url)
        self.token = token
        # status reported by the last availability_context ("unknow" = no OAuth -> stock invisible)
        self.last_availability_status: Optional[str] = None
        self.last_personalized: Optional[bool] = None

    def search(self, query: str, limit: int = 10, page: int = 1, **filters) -> List[Dict[str, Any]]:
        res = self.client.call_tool("vkusvill_products_search", {"q": query, "limit": limit, "page": page, "mode": "full"})
        data = res.get("data", res) if isinstance(res, dict) else {}
        items = data.get("items", []) if isinstance(data, dict) else []
        meta = data.get("meta") if isinstance(data, dict) else None
        if isinstance(meta, dict):
            ctx = meta.get("availability_context") or {}
            if isinstance(ctx, dict):
                self.last_availability_status = ctx.get("status")
            self.last_personalized = meta.get("personalized")
        out = []
        for it in items:
            avail = _extract_availability(it)
            if avail is False:
                continue  # never consider out-of-stock items at any stage
            out.append({
                "id": it.get("id"),
                "name": clean_product_name(it.get("name")),
                "price": (it.get("price") or {}).get("current"),
                "unit": it.get("unit"),
                "weight": it.get("weight"),
                "rating": it.get("rating"),
                "url": it.get("url"),
                "image": _extract_image(it),
                "available": avail,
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
        else:
            self.client.headers.pop("Authorization", None)

    def check_auth(self) -> Dict[str, Any]:
        return {"authorized": bool(self.token), "account": None}
