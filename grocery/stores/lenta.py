from __future__ import annotations
import json, math, time, urllib.parse, urllib.request
from typing import List, Dict, Any, Optional, Tuple
from ..store_provider import StoreProvider, clean_product_name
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
    """Geocode a Russian street address via OpenStreetMap Nominatim.

    Nominatim may return the *street* (class=highway) instead of the building for
    address forms like "14 корпус 3", which puts the point hundreds of metres away.
    So we ask for several hits, prefer an actual building/amenity result, and retry
    with a compact building form ("14к3") when only a street came back.
    """
    import re as _re

    def _query(q: str, limit: int = 5):
        url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
            {"q": q, "format": "json", "limit": limit, "addressdetails": 1}
        )
        req = urllib.request.Request(url, headers={"User-Agent": "GroceryTelegramBot/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode()) or []
        except Exception:
            return []

    def _pick(rows):
        def rank(row):
            cls = (row.get("class") or "").lower()
            typ = (row.get("type") or "").lower()
            if cls in ("building", "place") or typ in ("apartments", "house", "residential", "building"):
                return 0
            if cls == "amenity" or typ in ("cafe", "shop", "school", "kindergarten"):
                return 1
            if cls == "highway" or typ in ("tertiary", "secondary", "residential", "primary", "road", "footway"):
                return 3
            return 2
        if not rows:
            return None
        best = min(rows, key=rank)
        if rank(best) >= 3:
            return None  # only a street was found — not precise enough
        return float(best["lat"]), float(best["lon"])

    raw = (address or "").strip()
    if not raw:
        return None
    variants = [raw]
    # "14 корпус 3" / "14 корп. 3" -> "14к3" (compact form Nominatim understands)
    compact = _re.sub(r"(\d+)\s*(?:корпус|корп\.?|к\.)\s*(\d+)", r"\1к\2", raw, flags=_re.I)
    if compact != raw:
        variants.insert(0, compact)
    for q in variants:
        rows = _query(q)
        hit = _pick(rows)
        if hit:
            return hit
    return None

def format_hub_label(hub: Dict[str, Any]) -> str:
    fmt = (hub.get("format") or hub.get("type") or "").lower()
    if fmt == "hypermarket":
        fmt = "hyper"
    elif fmt == "supermarket":
        fmt = "super"
    prefix = FORMAT_LABELS.get(fmt, "Лента")
    addr = (hub.get("address") or "").strip()
    # drop redundant "Москва, " prefix so buttons fit better on mobile
    if addr.lower().startswith("москва,"):
        addr = addr[7:].strip()
    return f"{prefix} {addr}".strip()


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def infer_city(address: str) -> str:
    raw = (address or "").strip()
    if not raw:
        return "Москва"
    first = raw.split(",", 1)[0].strip()
    low = first.lower()
    if low.startswith(("г.", "г ")):
        first = first[2:].strip()
    # If first token looks like a street ("ул.", "пр-т", "ш.", etc.), default to Москва
    if any(low.startswith(p) for p in ("ул", "пр-", "пр.", "просп", "пер", "ш.", "шосс", "бул", "наб", "пл.")):
        return "Москва"
    return first or "Москва"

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
        # Alternative delivery hubs of the same format near the address: Lenta's website
        # may pick any of them, so cart items should be in stock in all of them.
        self.candidate_store_ids: List[int] = []

    def set_location(self, store_id: Optional[int] = None,
                     latitude: Optional[float] = None, longitude: Optional[float] = None):
        self.store_id = store_id
        self.latitude = latitude
        self.longitude = longitude

    def set_candidates(self, ids: List[int]):
        self.candidate_store_ids = [int(i) for i in (ids or []) if i]

    def stock_across_candidates(self, item_id) -> Dict[int, int]:
        """Stock of a product in every candidate hub (unknown -> -1, treated as available)."""
        out: Dict[int, int] = {}
        for sid in self.candidate_store_ids:
            try:
                d = self.client.call_tool("storefront_product_details", {"id": int(item_id), "storeId": int(sid)})
                it = (d.get("data") or {}).get("item") or {}
                out[int(sid)] = int(it.get("stock") or 0)
            except Exception:
                out[int(sid)] = -1
        return out

    def worst_stock(self, item_id) -> int:
        """Min stock across candidates; 0 means the website may show it as out of stock."""
        vals = [v for v in self.stock_across_candidates(item_id).values() if v >= 0]
        return min(vals) if vals else -1

    def _list_stores_by_type(self, city: str, store_type: str, max_pages: int = 15) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        for page in range(1, max_pages + 1):
            try:
                res = self.client.call_tool(
                    "storefront_stores_list",
                    {"city": city, "query": store_type, "page": page},
                )
            except Exception:
                break
            data = res.get("data", res) if isinstance(res, dict) else {}
            items = list(data.get("items") or []) if isinstance(data, dict) else []
            if not items:
                break
            for it in items:
                sid = str(it.get("id") or "")
                if sid and sid not in seen and (it.get("type") or "").lower() == store_type:
                    seen.add(sid)
                    out.append(it)
            total = int(data.get("total") or 0) if isinstance(data, dict) else 0
            if page * 10 >= total:
                break
            if page < max_pages:
                time.sleep(0.08)
        return out

    def _resolve_store_id(self, store_code: str, target_fmt: str) -> Optional[int]:
        try:
            res = self.client.call_tool("storefront_resolve_store", {"storeCode": str(store_code)})
            data = res.get("data", res) if isinstance(res, dict) else {}
            hubs = list(data.get("hubs") or []) if isinstance(data, dict) else []
            for h in hubs:
                if (h.get("format") or "").lower() == target_fmt:
                    sid = h.get("storeId") or h.get("aliasId") or h.get("id")
                    if sid is not None:
                        return int(sid)
        except Exception:
            pass
        try:
            return int(store_code)
        except Exception:
            return None

    def find_stores(self, query: str, city: str = "", limit: int = 20) -> List[Dict[str, Any]]:
        """Find Lenta stores by address / TK code / name.

        storefront_stores_list matches on single tokens (a full "street 116D" query
        returns 0), so we try the full query and then fall back to its tokens,
        ranking results that contain most of the query words in the address.
        """
        import re as _re
        raw = (query or "").strip()
        if not raw:
            return []
        # "ТК293" / "TK 293" -> "293"
        norm = _re.sub(r"^\s*(?:тк|tk)\s*", "", raw, flags=_re.I).strip() or raw
        tokens = [t for t in _re.split(r"[\s,]+", norm) if len(t) >= 2]
        tries: List[str] = [norm]
        for t in tokens:
            if t not in tries:
                tries.append(t)
        collected: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        for q in tries:
            if len(q) < 2:
                continue
            res_items: List[Dict[str, Any]] = []
            for page in range(1, 3):
                args: Dict[str, Any] = {"page": page, "query": q}
                if city:
                    args["city"] = city
                try:
                    res = self.client.call_tool("storefront_stores_list", args)
                except Exception:
                    break
                data = res.get("data", res) if isinstance(res, dict) else {}
                items = list(data.get("items") or []) if isinstance(data, dict) else []
                if not items:
                    break
                res_items.extend(items)
                total = int(data.get("total") or 0) if isinstance(data, dict) else 0
                if page * 10 >= total:
                    break
            for it in res_items:
                code = str(it.get("id") or "")
                if not code or code in collected:
                    continue
                collected[code] = it
                order.append(code)
            if len(collected) >= limit * 2:
                break
        if not collected:
            return []
        def score(it: Dict[str, Any]) -> Tuple[int, int]:
            text = f"{it.get('address') or ''} {it.get('city') or ''} {it.get('name') or ''} {it.get('id') or ''}".lower()
            t_norm = str(it.get("id") or "").lower()
            hits = sum(1 for t in tokens if t.lower() in text)
            # prefer exact TK/code match and multi-token address matches
            exact = 0 if (t_norm and t_norm.lstrip("0") == norm.lower().lstrip("0")) else 1
            return (-hits, exact)
        ordered = sorted(collected.values(), key=score)
        return ordered[:limit]

    def store_from_list_item(self, it: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Resolve a storefront_stores_list item into a hub record usable as Lenta location."""
        code = str(it.get("id") or "")
        if not code:
            return None
        stype = (it.get("type") or "").lower()
        fmt_map = {"hypermarket": "hyper", "supermarket": "super", "hyper": "hyper", "super": "super",
                   "econom": "econom", "mm": "mm", "dy": "dy", "alco": "alco", "zoo": "zoo"}
        fmt = fmt_map.get(stype, stype or "dy")
        try:
            res = self.client.call_tool("storefront_resolve_store", {"storeCode": code})
            data = res.get("data", res) if isinstance(res, dict) else {}
            hubs = list(data.get("hubs") or []) if isinstance(data, dict) else []
            for h in hubs:
                if (h.get("format") or "").lower() == fmt and h.get("distance") in (0, 0.0):
                    sid = h.get("storeId") or h.get("aliasId") or h.get("id")
                    if sid is not None:
                        addr = (h.get("address") or it.get("address") or "").strip()
                        return {
                            "store_id": int(sid),
                            "format": fmt,
                            "address": addr,
                            "distance": None,
                            "label": format_hub_label({"format": fmt, "address": addr}),
                        }
            for h in hubs:
                if (h.get("format") or "").lower() == fmt:
                    sid = h.get("storeId") or h.get("aliasId") or h.get("id")
                    if sid is not None:
                        addr = (h.get("address") or it.get("address") or "").strip()
                        return {
                            "store_id": int(sid),
                            "format": fmt,
                            "address": addr,
                            "distance": h.get("distance"),
                            "label": format_hub_label({"format": fmt, "address": addr}),
                        }
        except Exception:
            pass
        try:
            sid = int(code)
        except Exception:
            return None
        addr = (it.get("address") or "").strip()
        return {
            "store_id": sid,
            "format": fmt,
            "address": addr,
            "distance": None,
            "label": format_hub_label({"format": fmt, "address": addr}),
        }

    def nearest_stores(self, latitude: float, longitude: float, fmt: str = "",
                       limit: int = 4, city: Optional[str] = None) -> List[Dict[str, Any]]:
        """Up to ``limit`` delivery hubs of the wanted format, nearest first.

        ``storefront_resolve_store`` returns only ONE hub per format (the app's zone),
        so we prepend it and then add the nearest stores of that format from the city
        list by straight-line distance. Those are exactly the stores the Lenta website
        may pick for the same address, so cart items must be in stock in all of them.
        """
        want = (fmt or "").strip().lower()
        if want not in ("hyper", "super"):
            want = "super"
        out: List[Dict[str, Any]] = []
        seen: set = set()
        try:
            res = self.client.call_tool(
                "storefront_resolve_store",
                {"latitude": float(latitude), "longitude": float(longitude)},
            )
            data = res.get("data", res) if isinstance(res, dict) else {}
            hubs = list(data.get("hubs") or []) if isinstance(data, dict) else []
            for h in sorted([x for x in hubs if (x.get("format") or "").lower() == want],
                            key=lambda x: x.get("distance") if isinstance(x.get("distance"), (int, float)) else 10**9):
                sid = h.get("storeId") or h.get("aliasId") or h.get("id")
                if sid is None or int(sid) in seen:
                    continue
                seen.add(int(sid))
                addr = (h.get("address") or "").strip()
                out.append({
                    "store_id": int(sid),
                    "format": want,
                    "address": addr,
                    "distance": h.get("distance"),
                    "label": format_hub_label({"format": want, "address": addr}),
                })
                break
        except Exception:
            pass
        try:
            type_name = "hypermarket" if want == "hyper" else "supermarket"
            city_name = (city or "Москва").strip() or "Москва"
            rows = self._list_stores_by_type(city_name, type_name, max_pages=15 if want == "super" else 10)
            scored = []
            for it in rows:
                try:
                    d = haversine_m(float(latitude), float(longitude), float(it["latitude"]), float(it["longitude"]))
                except Exception:
                    continue
                scored.append((d, it))
            scored.sort(key=lambda t: t[0])
            for d, it in scored:
                if len(out) >= limit:
                    break
                code = str(it.get("id") or "")
                if not code:
                    continue
                sid = self._resolve_store_id(code, want)
                if sid is None or int(sid) in seen:
                    continue
                seen.add(int(sid))
                addr = (it.get("address") or "").strip()
                out.append({
                    "store_id": int(sid),
                    "format": want,
                    "address": addr,
                    "distance": round(d),
                    "label": format_hub_label({"format": want, "address": addr}),
                })
        except Exception:
            pass
        return out[:limit]

    def nearest_store(self, latitude: float, longitude: float, fmt: str = "",
                      city: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Pick the delivery hub of the wanted format for the coordinates.

        Mirrors the Lenta app: the user picks a delivery type (Гипер/Супер) for an
        address and Lenta decides the actual store. So we call
        ``storefront_resolve_store(lat, lon)`` and take the hub of that format
        (falling back to the nearest supermarket list lookup).
        """
        want = (fmt or "").strip().lower()
        if want not in ("hyper", "super"):
            want = "super"
        hubs: List[Dict[str, Any]] = []
        try:
            res = self.client.call_tool(
                "storefront_resolve_store",
                {"latitude": float(latitude), "longitude": float(longitude)},
            )
            data = res.get("data", res) if isinstance(res, dict) else {}
            hubs = list(data.get("hubs") or []) if isinstance(data, dict) else []
        except Exception:
            hubs = []
        candidates = [h for h in hubs if (h.get("format") or "").lower() == want]
        candidates.sort(key=lambda h: h.get("distance") if isinstance(h.get("distance"), (int, float)) else 10**9)
        if candidates:
            h = candidates[0]
            sid = h.get("storeId") or h.get("aliasId") or h.get("id")
            if sid is not None:
                addr = (h.get("address") or "").strip()
                return {
                    "store_id": int(sid),
                    "format": want,
                    "address": addr,
                    "distance": h.get("distance"),
                    "label": format_hub_label({"format": want, "address": addr}),
                }
        # Fallback: scan the city store list for the nearest shop of that format
        try:
            type_name = "hypermarket" if want == "hyper" else "supermarket"
            city_name = (city or "Москва").strip() or "Москва"
            rows = self._list_stores_by_type(city_name, type_name, max_pages=15 if want == "super" else 10)
            scored = []
            for it in rows:
                try:
                    d = haversine_m(float(latitude), float(longitude), float(it["latitude"]), float(it["longitude"]))
                except Exception:
                    continue
                scored.append((d, it))
            scored.sort(key=lambda t: t[0])
            for d, it in scored:
                code = str(it.get("id") or "")
                if not code:
                    continue
                sid = self._resolve_store_id(code, want)
                if sid is None:
                    continue
                addr = (it.get("address") or "").strip()
                return {
                    "store_id": int(sid),
                    "format": want,
                    "address": addr,
                    "distance": round(d),
                    "label": format_hub_label({"format": want, "address": addr}),
                }
        except Exception:
            pass
        return None

    def resolve_hubs(self, latitude: float, longitude: float, limit: int = 20,
                     city: Optional[str] = None, super_limit: int = 20, hyper_limit: int = 20) -> List[Dict[str, Any]]:
        """Return the nearest Lenta stores of any food format sorted by distance.

        Default: up to 20 nearest stores (supermarkets + hypermarkets) in order of
        increasing distance. Falls back to `storefront_resolve_store(lat, lon)` if the
        store list is unavailable.
        """
        city_name = (city or "Москва").strip() or "Москва"
        supers = self._list_stores_by_type(city_name, "supermarket", max_pages=15)
        hypers = self._list_stores_by_type(city_name, "hypermarket", max_pages=10)

        if supers or hypers:
            scored = []
            for fmt, rows in (("super", supers), ("hyper", hypers)):
                for it in rows:
                    try:
                        d = haversine_m(float(latitude), float(longitude), float(it["latitude"]), float(it["longitude"]))
                    except Exception:
                        continue
                    scored.append((d, fmt, it))
            scored.sort(key=lambda t: t[0])
            picked = []
            seen_ids = set()
            for d, fmt, it in scored:
                if len(picked) >= limit:
                    break
                code = str(it.get("id") or "")
                if not code or code in seen_ids:
                    continue
                sid = self._resolve_store_id(code, fmt)
                if sid is None or sid in seen_ids:
                    continue
                seen_ids.add(code)
                seen_ids.add(sid)
                addr = (it.get("address") or "").strip()
                picked.append({
                    "store_id": int(sid),
                    "format": fmt,
                    "address": addr,
                    "distance": round(d),
                    "label": format_hub_label({"format": fmt, "address": addr}),
                })
            if picked:
                return picked

        # Fallback: single hub per format from storefront_resolve_store(lat, lon)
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
            stock = it.get("stock")
            if isinstance(stock, (int, float)) and stock <= 0:
                continue  # never consider out-of-stock items at any stage
            out.append({
                "id": it.get("id"),
                "name": clean_product_name(it.get("name")),
                "price": it.get("price"),
                "package": it.get("package"),
                "rating": {"average": it.get("rating"), "count": it.get("ratingCount")},
                "url": it.get("url"),
                "image": it.get("image") or "",
                "available": (stock > 0) if isinstance(stock, (int, float)) else None,
                "store": self.id,
            })
        return out

    def package_weight_grams(self, item_id) -> Optional[float]:
        """Weight of one package in grams (Lenta weighted goods price is per weightGrams)."""
        try:
            d = self.client.call_tool("storefront_product_details", {"id": int(item_id), "storeId": self.store_id} if self.store_id else {"id": int(item_id)})
            it = (d.get("data") or {}).get("item") or {}
            wg = it.get("weightGrams")
            if isinstance(wg, (int, float)) and wg > 0:
                return float(wg)
        except Exception:
            pass
        return None

    def create_cart(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        payload = [{"id": int(i["id"]), "quantity": float(i.get("quantity", i.get("q", 1)))} for i in items]
        res = self.client.call_tool("storefront_cart_link_create", {"items": payload})
        data = res.get("data", res) if isinstance(res, dict) else {}
        return {"url": data.get("url") or data.get("link") or data.get("cart_url"), "raw": res}

    def check_auth(self) -> Dict[str, Any]:
        return {"authorized": True, "account": None, "anonymous": True}
