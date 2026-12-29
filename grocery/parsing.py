"""Deterministic parsing of grocery wishes (no LLM)."""
from __future__ import annotations
import re
from dataclasses import dataclass, field, asdict
from typing import List, Optional

DEFAULT_UNITS = {"весовой": "кг", "жидкий": "л", "штучный": "шт"}

PACK_RE = re.compile(r"(?P<value>\d+(?:[.,]\d+)?)\s*(?P<unit>кг|г|гр|л|мл|шт|уп|упак\w*|пач\w*|бут\w*)", re.I)
QTY_RE = re.compile(r"(?P<value>\d+)\s*(?:шт|уп|упак\w*|пач\w*)\b", re.I)
FAT_RE = re.compile(r"(?P<value>\d+(?:[.,]\d+)?)\s*%")
PRICE_RE = re.compile(r"\b(?:до|не\s+дороже|максимум|max)\s*(?P<value>\d+(?:[.,]\d+)?)\s*(?:₽|руб\w*|р\.?)?", re.I)
CHEAP_RE = re.compile(r"\b(?:недорог\w*|подешевл\w*|дешев\w*|бюджетн\w*)\b", re.I)
MULTI_SPLIT_RE = re.compile(r"\s*(?:,|;|\s+и\s+)\s*", re.I)
BRAND_WORDS = {"простоквашино", "домик", "в", "деревне", "савушкин", "первым", "делом", "искренне", "ваш"}

@dataclass
class Wish:
    name: str
    qty: float = 1.0
    unit: str = "шт"
    weight: Optional[float] = None
    weight_unit: Optional[str] = None
    brand: Optional[str] = None
    fat: Optional[float] = None
    max_price: Optional[float] = None
    allow_substitute: bool = True
    only_exact: bool = False
    prefer_cheap: bool = False
    search_query: Optional[str] = None
    multi_product: bool = False
    unclear: bool = False
    text: str = ""
    source_message_id: Optional[int] = None
    author: Optional[str] = None

    def to_dict(self):
        return asdict(self)

def _num(s: str) -> float:
    return float(s.replace(",", "."))

def parse_wish(text: str, source_message_id: int | None = None, author: str | None = None) -> Wish:
    raw = (text or "").strip()
    if not raw:
        return Wish(name="", unclear=True, text=raw, source_message_id=source_message_id, author=author)
    low = raw.lower()
    w = Wish(name=raw, text=raw, source_message_id=source_message_id, author=author)

    # extras
    if re.search(r"\b(?:не\s+дороже|до|максимум|max)\s+\d", low):
        m = PRICE_RE.search(raw)
        if m:
            w.max_price = _num(m.group("value"))
    if CHEAP_RE.search(raw):
        w.prefer_cheap = True
    m = FAT_RE.search(raw)
    if m:
        w.fat = _num(m.group("value"))
    if "можно аналог" in low or "аналог" in low:
        w.allow_substitute = True
    if "только это" in low or "только этот" in low or "без замен" in low:
        w.only_exact = True
        w.allow_substitute = False
    m = PACK_RE.search(raw)
    if m:
        unit = m.group("unit").lower()
        val = _num(m.group("value"))
        if unit in ("кг", "г", "гр"):
            w.weight = val if unit == "кг" else val / 1000.0
            w.weight_unit = "кг"
            w.unit = "кг"
        elif unit in ("л", "мл"):
            w.weight = val if unit == "л" else val / 1000.0
            w.weight_unit = "л"
            w.unit = "л"
        elif unit.startswith("шт") or unit.startswith("уп") or unit.startswith("упак") or unit.startswith("пач") or unit.startswith("бут"):
            w.qty = val
            w.unit = "шт"
    else:
        mq = QTY_RE.search(raw)
        if mq:
            w.qty = float(mq.group("value"))
            w.unit = "шт"

    # brand heuristic: capitalized token before name
    words = [t for t in re.split(r"\s+", raw) if t]
    if words and words[0][:1].isupper() and len(words) > 1:
        w.brand = words[0].strip(",.;")
    # name cleanup: remove quantity/price/fat fragments using word boundaries
    name = raw
    name = PRICE_RE.sub("", name)
    name = PACK_RE.sub("", name)
    name = QTY_RE.sub("", name)
    name = FAT_RE.sub("", name)
    name = CHEAP_RE.sub("", name)
    for phrase in (r"\bможно\s+аналог\b", r"\bтолько\s+это(?:т)?\b", r"\bбез\s+замен\b", r"\bне\s+дороже\b", r"\bдо\b"):
        name = re.sub(phrase, "", name, flags=re.I)
    name = re.sub(r"\s+", " ", name).strip(" ,.;-")
    if w.brand and name.lower().startswith(w.brand.lower()):
        w.name = name
    else:
        # if first capital token was not a brand-like prefix, keep full name
        w.name = name or raw
    if not w.name:
        w.unclear = True
    return w

def split_message_products(text: str) -> List[str]:
    """Return product chunks if a message looks like several products, else [text]."""
    raw = (text or "").strip()
    if not raw:
        return []
    parts = [p.strip(" .,;") for p in MULTI_SPLIT_RE.split(raw) if p.strip(" .,;")]
    # filter out conjunctions split artifacts
    if len(parts) > 1 and all(len(p) > 1 for p in parts):
        return parts
    return [raw]

def parse_messages(messages: List[dict]) -> List[Wish]:
    """Parse buffered chat messages into wishes. Duplicates follow policy=max."""
    wishes: List[Wish] = []
    for msg in messages:
        text = msg.get("text", "")
        parts = split_message_products(text)
        multi = len(parts) > 1
        for part in parts:
            w = parse_wish(part, source_message_id=msg.get("message_id"), author=msg.get("author"))
            w.multi_product = multi
            wishes.append(w)
    return dedupe_wishes(wishes)

IDENTITY_KEYS = ("name", "weight", "weight_unit", "brand", "fat", "max_price", "only_exact", "allow_substitute")

def _key(w: Wish):
    return (
        (w.name or "").strip().lower(),
        round(w.weight, 3) if w.weight is not None else None,
        w.weight_unit,
        (w.brand or "").lower() or None,
        w.fat,
        w.max_price,
        w.only_exact,
        w.allow_substitute,
    )

def dedupe_wishes(wishes: List[Wish], policy: str = "max") -> List[Wish]:
    """Group by product+characteristics (name/brand/fat/price/flags).
    Weight/quantity is the order amount, not an identity trait:
      - two messages "говядина" -> 1 item;
      - "говядина 2 кг" + "говядина" -> 1 item with weight 2;
      - two *explicit but different* weights ("2 кг" and "500 г") -> separate positions.
    """
    def base_key(w: Wish):
        return (
            (w.name or "").strip().lower(),
            (w.brand or "").lower() or None,
            w.fat,
            w.max_price,
            w.only_exact,
            w.allow_substitute,
        )

    def has_explicit_weight(w: Wish) -> bool:
        return w.weight is not None

    # First pass: group by base key, separating explicit-but-different weights
    buckets: List[dict] = []
    for w in wishes:
        placed = False
        for b in buckets:
            if b["key"] != base_key(w):
                continue
            weights = {x.weight for x in b["items"] if has_explicit_weight(x)}
            if has_explicit_weight(w) and weights and w.weight not in weights:
                continue  # explicit and different -> separate position
            b["items"].append(w)
            placed = True
            break
        if not placed:
            buckets.append({"key": base_key(w), "items": [w]})

    out: List[Wish] = []
    for b in buckets:
        items = b["items"]
        base = items[0]
        total_qty = 0.0
        max_weight = None
        explicit_weight = False
        for w in items:
            if policy == "sum":
                total_qty += (w.qty or 0)
            else:
                total_qty = max(total_qty, w.qty or 0)
            if w.weight is not None:
                explicit_weight = True
                max_weight = w.weight if max_weight is None else max(max_weight, w.weight)
        if explicit_weight:
            base.weight = max_weight
            base.weight_unit = base.weight_unit or "кг"
        base.qty = total_qty or 1.0
        if not base.source_message_id:
            base.source_message_id = items[0].source_message_id
        out.append(base)
    return out
