"""Store comparison, A/B modes, balancing with per-store minimum thresholds and priority exclusions."""
from __future__ import annotations
from typing import List, Dict, Optional, Tuple
from itertools import product


def threshold_choice(totals: Dict[str, float], threshold: float = 300.0, default_store: str = "vkusvill") -> Tuple[str, bool]:
    """For single-cart mode (or when balancing is off):
    If difference between min and other <= threshold -> default_store (VV);
    If difference > threshold -> pick Lenta (the cheaper one when > threshold; per owner answer).
    """
    if not totals:
        return default_store, False
    if len(totals) == 1:
        return next(iter(totals)), False
    items = sorted(totals.items(), key=lambda kv: kv[1])
    cheapest, cheap_val = items[0]
    second_val = items[1][1]
    diff = second_val - cheap_val
    if diff <= threshold:
        return default_store, False
    # > threshold: choose Lenta if present and cheaper; else cheapest
    if "lenta" in totals:
        return "lenta", True
    return cheapest, True


def exclude_by_priority(stores: List[str], priority: List[str]) -> List[str]:
    """Stores sorted by priority ascending (most preferred first)."""
    rank = {s: i for i, s in enumerate(priority)}
    return sorted(stores, key=lambda s: rank.get(s, 999))


def find_plan(
    stores: List[str],
    costs: Dict[str, Dict[str, float]],
    min_cart: Dict[str, float],
    priority: List[str],
):
    """Try to assign positions (keys of costs[store]) to stores minimizing sum subject to min_cart.
    Returns (plan, active_stores) where plan is {position: store}.
    If impossible, exclude least-priority store and retry.
    """
    active = list(stores)
    while active:
        positions = list(costs.get(active[0], {}).keys()) if active else []
        best = None
        for combo in product(active, repeat=len(positions)):
            assign = dict(zip(positions, combo))
            sums = {s: 0.0 for s in active}
            ok = True
            for p, s in assign.items():
                c = costs[s].get(p, float("inf"))
                if c == float("inf"):
                    ok = False
                    break
                sums[s] += c
            if not ok:
                continue
            if any(sums[s] < min_cart.get(s, 0.0) for s in active):
                continue
            total = sum(sums.values())
            if best is None or total < best[0]:
                best = (total, assign, sums)
        if best is not None and len(active) > 1:
            # balanced plan found
            return best[1], active, best[2]
        if best is not None and len(active) == 1:
            return best[1], active, best[2]
        # exclude least-priority store
        if len(active) == 1:
            break
        ordered = exclude_by_priority(active, priority)
        active = ordered[:-1]  # drop least priority
    # single store fallback: choose cheapest full
    return None, active, {}
