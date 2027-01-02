"""Relevance-aware candidate ranking (no LLM)."""
from __future__ import annotations
import math
import re
from typing import Any, Dict, List, Optional, Tuple
from .rating import rating_score

TOKEN_RE = re.compile(r"[a-zа-яё0-9]+", re.I)

# Keep at least 30% of the ordered quantity in stock after the order
# (if 10 packs are needed, the store must have >= 13).
STOCK_HEADROOM = 0.30

STOPWORDS = {
    "для", "на", "в", "во", "с", "со", "без", "из", "и", "или", "по", "к", "ко",
    "очень", "недорогой", "недорогая", "недорогое", "подешевле", "свежий", "свежая",
    "свежее", "натуральный", "вкусный", "хороший", "обычный", "обычная", "можно",
}

# If the candidate *starts* with one of these words and the user did NOT ask for it,
# heavily penalize so "Мандарины" doesn't pick "Лимонад мандарин",
# "Картофель" doesn't pick "Приправа для картофеля", etc.
NON_PRIMARY_PREFIXES = {
    "приправ", "специ", "лимонад", "напиток", "нектар", "сок", "компот", "морс",
    "корм", "лакомств", "бальзам", "шампунь", "крем", "гель", "мыло", "лепешк",
    "чипс", "сухар", "конфет", "мармелад", "йогурт", "творожок", "десерт",
    "соус", "кетчуп", "майонез", "пюре", "паста", "крупа", "смесь", "набор",
    "колбаск", "сосиск", "ветчин", "котлет", "фарш", "полуфабрик",
    "яйц", "яич",
}

# Lightweight synonyms for common grocery queries (stem -> set of equivalent stems)
_SYNONYMS: Dict[str, Tuple[str, ...]] = {
    "ножк": ("голен", "окороч"),
    "курин": ("цыплен", "куриц"),
    "картофел": ("картошк",),
    "молоко": ("молок",),
}

# Preferred defaults when user didn't specify a variant
_PREFER_FRESH_WORDS = ("свеж", "весов", "охлажден", "курин")
_PENALIZE_CANNED_WORDS = ("в сиропе", "консерв", "маринован", "сушен", "вялен", "сок ", "нектар", "желе", "джем", "варень", "пюре")
# Common Russian adjective endings (when selecting primary noun in a query like "Куриные ножки")
_ADJ_ENDINGS = ("ые", "ие", "ой", "ый", "ий", "ая", "яя", "ое", "ее", "ого", "его")

# Common Russian ending stripping for light stemming (keeps >= 4 chars where possible)
_ENDINGS = (
    "иями", "ями", "ами", "ией", "иям", "иях", "овать", "евать",
    "ого", "его", "ому", "ему", "ыми", "ими", "ая", "яя", "ое", "ее",
    "ые", "ие", "ой", "ей", "ий", "ый", "ом", "ем", "ым", "им",
    "ов", "ев", "ам", "ям", "ах", "ях", "ую", "юю", "ей",
    "а", "я", "о", "е", "ы", "и", "у", "ю", "ь",
)


def _norm_token(tok: str) -> str:
    t = tok.lower().replace("ё", "е")
    if len(t) <= 3 or t.isdigit():
        return t
    for end in _ENDINGS:
        if t.endswith(end) and len(t) - len(end) >= 4:
            return t[: -len(end)]
    return t


def tokenize(text: str) -> List[str]:
    return [t.lower().replace("ё", "е") for t in TOKEN_RE.findall(text or "")]


def _significant_tokens(text: str) -> List[str]:
    toks = tokenize(text)
    sig = [t for t in toks if t not in STOPWORDS and len(t) >= 2]
    return sig or toks


def _tokens_match(q_tok: str, c_tok: str) -> bool:
    if q_tok == c_tok:
        return True
    qs = _norm_token(q_tok)
    cs = _norm_token(c_tok)
    if qs == cs:
        return True
    if len(qs) >= 4 and len(cs) >= 4 and (cs.startswith(qs) or qs.startswith(cs)):
        return True
    for k, vals in _SYNONYMS.items():
        if qs.startswith(k) and any(cs.startswith(v) for v in vals):
            return True
    return False


def _pick_head_index(q_toks: List[str]) -> int:
    """Pick the likely main noun (skip leading adjectives like 'куриные' in 'куриные ножки')."""
    if len(q_toks) <= 1:
        return 0
    for i, t in enumerate(q_toks):
        if not any(t.endswith(e) for e in _ADJ_ENDINGS) or len(t) <= 4:
            return i
    return 0


def _matches_any(q_tok: str, c_toks: List[str]) -> bool:
    return any(_tokens_match(q_tok, ct) for ct in c_toks)


def query_parts(text: str) -> Tuple[str, str]:
    """Split a wish text into (head noun token, modifier phrase).

    Example: 'Молоко 10 пачек северная долина' -> ('молоко', 'северная долина'),
    so the brand phrase can be searched directly when the catalog omits brands
    from product names.
    """
    toks = _significant_tokens(text)
    if not toks:
        return "", ""
    if len(toks) == 1:
        return toks[0], ""
    hidx = _pick_head_index(toks)
    head = toks[hidx]
    rest = [t for t in toks if t != head and not t.isdigit()]
    # drop generic packaging / unit words
    units = {"кг", "г", "гр", "л", "мл", "шт", "упак", "упаковка", "пач", "пачка", "пачек", "бутылк", "бутылка"}
    rest = [t for t in rest if t not in units and not any(t.startswith(u) for u in ("пач", "бутыл", "упак"))]
    return head, " ".join(rest)


def modifier_in_candidates(text: str, candidates: List[Dict[str, Any]]) -> Tuple[bool, str, str]:
    """Return (found, head, modifier): does the wish's brand/modifier phrase appear in candidate names?"""
    head, modifier = query_parts(text)
    if not modifier:
        return True, head, modifier
    mod = [t for t in tokenize(modifier) if len(t) >= 3]
    if not mod:
        return True, head, modifier
    cand_toks = [t for c in candidates for t in tokenize(c.get("name") or "")]
    found = all(any(_tokens_match(mt, ct) for ct in cand_toks) for mt in mod)
    return found, head, modifier


def mark_brand_candidates(head: str, brand_candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Mark brand-search hits (only those that also match the wish's head noun)."""
    out: List[Dict[str, Any]] = []
    for c in brand_candidates or []:
        toks = tokenize(c.get("name") or "")
        if head and not _matches_any(head, toks):
            continue
        cc = dict(c)
        cc["brand_match"] = True
        out.append(cc)
    return out


def _first_match_pos(q_tok: str, c_toks: List[str]) -> Optional[int]:
    for i, ct in enumerate(c_toks):
        if _tokens_match(q_tok, ct):
            return i
    return None


def _manifest_bucket(name: str, manifest: List[Dict[str, Any]]) -> int:
    nm = (name or "").lower()
    for mm in manifest or []:
        it = (mm.get("item") or "").lower().strip()
        if it and it in nm:
            if mm.get("level") == "boosted":
                return -1
            if mm.get("level") == "forbidden":
                return 2
    return 0


def score_candidate(wish: Any, cand: Dict[str, Any]) -> Tuple[int, int, int, int, float, float]:
    """Return a sortable tuple (lower is better) for a candidate against a Wish."""
    q_text = getattr(wish, "name", "") or ""
    c_name = cand.get("name") or ""
    q_toks = _significant_tokens(q_text)
    c_toks = tokenize(c_name)
    if not q_toks or not c_toks:
        return (5, 0, 0, 0, 0.0, float(cand.get("price") or 1e9))

    # How many query tokens matched in candidate name
    matched = sum(1 for qt in q_toks if _matches_any(qt, c_toks))
    missing = len(q_toks) - matched
    if cand.get("brand_match"):
        # Catalog does not print the brand in the product name, but the brand
        # search confirmed the item belongs to the requested brand.
        matched = len(q_toks)
        missing = 0

    # Position of the primary noun (skip leading adjectives like "куриные" -> "ножки")
    head_idx = _pick_head_index(q_toks)
    head_pos = _first_match_pos(q_toks[head_idx], c_toks)
    head_near_start = head_pos is not None and head_pos <= 3
    first_pos = _first_match_pos(q_toks[0], c_toks)
    if head_pos is None and head_idx != 0 and first_pos is not None and first_pos <= 2:
        # Fallback to first token only if candidate didn't match head noun
        head_near_start = False

    # Check whether the candidate starts with an unwanted category word
    c_head_stem = _norm_token(c_toks[0])
    q_stems = [_norm_token(t) for t in q_toks]
    bad_prefix = 0
    for pref in NON_PRIMARY_PREFIXES:
        if c_head_stem.startswith(pref) or c_toks[0].startswith(pref):
            if not any(qs.startswith(pref) or pref.startswith(qs[:4]) for qs in q_stems if len(qs) >= 3):
                bad_prefix = 1
                break

    # Special penalty for "соус" vs "корм", "сыр" vs "сырок", "виноград" vs "йогурт" etc.
    # Also "без X" modifier: if user wrote "без косточек" and candidate lacks "без", penalize
    q_low = (getattr(wish, "text", "") or q_text).lower()
    c_low = c_name.lower()
    no_modifier_penalty = 0
    if "без косточ" in q_low and "без косточ" not in c_low and "кишмиш" not in c_low:
        no_modifier_penalty = 1
    if "заморожен" in q_low and "заморожен" not in c_low and "с/м" not in c_low and "быстрозам" not in c_low:
        no_modifier_penalty = 1
    # Prefer fresh/whole over canned "в сиропе" / "консерв" unless user asked for canned
    if any(p in c_low for p in _PENALIZE_CANNED_WORDS) and not any(p in q_low for p in ("сироп", "консерв", "маринов", "сушен", "вялен", "варень", "джем")):
        no_modifier_penalty = 1
    # For bare "Яйцо", prefer chicken eggs over quail eggs
    if "яйц" in q_low and "перепел" not in q_low and "перепел" in c_low:
        no_modifier_penalty = 1

    # Also check if query mentions a brand token (e.g. "северная долина") — boost exact phrase match
    # Relevance tier:
    # 0 = all tokens matched, head near start, good prefix
    # 1 = head near start, good prefix (most words matched)
    # 2 = all tokens matched (head further in name)
    # 3 = partial match (head present or >= half tokens)
    # 4 = weak / unrelated match
    if missing == 0 and head_near_start and not bad_prefix:
        tier = 0
    elif head_pos is not None and head_near_start and not bad_prefix and matched >= max(1, len(q_toks) // 2):
        tier = 1
    elif missing == 0 and not bad_prefix:
        tier = 2
    elif not bad_prefix and head_pos is not None:
        tier = 3
    elif not bad_prefix and matched >= max(1, len(q_toks) // 2):
        tier = 3
    else:
        tier = 4

    r = cand.get("rating") or {}
    r_score = rating_score(r.get("average"), r.get("count")) or 0.0
    price = float(cand.get("price") or 1e9)
    prefer_cheap = bool(getattr(wish, "prefer_cheap", False))
    head_pos_sort = head_pos if head_pos is not None else 99

    if prefer_cheap:
        return (tier, no_modifier_penalty, missing, head_pos_sort, price, -r_score)
    return (tier, no_modifier_penalty, missing, head_pos_sort, -r_score, price)


def rank_candidates(
    wish: Any,
    candidates: List[Dict[str, Any]],
    manifest: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Filter forbidden items, rank remaining by manifest + relevance + rating/price.

    Returns (ordered_candidates, best_tier).
    """
    man = manifest or []
    filtered = []
    for c in candidates:
        if c.get("available") is False:
            continue
        if _manifest_bucket(c.get("name") or "", man) == 2:
            continue
        max_price = getattr(wish, "max_price", None)
        if max_price is not None and c.get("price") is not None and float(c["price"]) > float(max_price):
            continue
        # Drop items the store cannot supply in the requested quantity with headroom
        # (promo limits, low stock) — otherwise the site silently trims the cart and our
        # total is wrong. After the order at least STOCK_HEADROOM of the qty must remain.
        stock = c.get("stock")
        if stock is None:
            stock = c.get("available_quantity")
        if isinstance(stock, (int, float)):
            need = _compute_order_qty_raw(wish, c)
            required = math.ceil(need * (1.0 + STOCK_HEADROOM))
            if stock < required:
                continue
        filtered.append(c)
    if not filtered:
        return [], 5
    scored = []
    for c in filtered:
        mb = _manifest_bucket(c.get("name") or "", man)
        sc = score_candidate(wish, c)
        scored.append((mb, sc, c))
    scored.sort(key=lambda t: (t[0], t[1]))
    best_tier = scored[0][1][0]
    return [t[2] for t in scored], best_tier


def compute_order_qty(wish: Any, cand: Dict[str, Any]) -> int:
    """Compute cart quantity from wish qty/weight and candidate package size."""
    q = _compute_order_qty_raw(wish, cand)
    # Never request more than the store actually has: a promo item may be limited
    # to 1-2 pcs and the site silently trims the cart, breaking our total.
    stock = cand.get("stock")
    if stock is None:
        stock = cand.get("available_quantity")
    if isinstance(stock, (int, float)):
        try:
            q = min(q, int(stock))
        except Exception:
            pass
    return max(1, int(q))


def _compute_order_qty_raw(wish: Any, cand: Dict[str, Any]) -> int:
    w_qty = float(getattr(wish, "qty", 1.0) or 1.0)
    w_weight = getattr(wish, "weight", None)
    if w_weight is None or w_qty > 1:
        return max(1, int(round(w_qty)))
    # Lenta weighted products: price is per package of weightGrams grams
    wg = cand.get("weight_grams") or cand.get("weightGrams")
    if isinstance(wg, (int, float)) and wg > 0:
        return max(1, int(round(float(w_weight) / (float(wg) / 1000.0))))
    # Try to parse candidate package size (e.g. '950г', '1кг', '500г', '1л')
    pkg = str(cand.get("package") or "") + " " + str(cand.get("name") or "")
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(кг|г|гр|л|мл)\b", pkg, re.I)
    if m:
        val = float(m.group(1).replace(",", "."))
        unit = m.group(2).lower()
        cand_std = val if unit in ("кг", "л") else val / 1000.0
        if cand_std > 0:
            return max(1, int(round(float(w_weight) / cand_std)))
    # Weight product without explicit package size -> assume 1 kg per unit
    return max(1, int(round(float(w_weight))))
