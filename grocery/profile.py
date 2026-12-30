"""Chat profile stored in the chat itself as a document (profile.yaml)."""
from __future__ import annotations
import yaml, json
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional

# Keys that are actually used by the bot. Historical/unused fields (brand blacklist,
# preferred brands, policies, history window, ...) are dropped and stripped on load.
DEFAULT_PROFILE = {
    "chat_id": None,
    "timezone": "Europe/Moscow",
    "stores": ["vkusvill", "lenta"],
    "store_priority": ["vkusvill", "lenta"],
    "switch_threshold": 3000,
    "balance_diff_threshold": 300,
    "balance_min_cart": {"vkusvill": 1200, "lenta": 1200},
    "search_pool_size": 50,
    "question_level": "all",
    "schedule": {"days": ["wed", "sat"], "time": "14:30"},
    "address": None,
    "lenta_banned_stores": [],
    "manifest": [{"item": "365 дней", "level": "forbidden"}],
    "profile_message_id": None,
    "profile_file_id": None,
}

# Legacy fields removed from the profile schema; dropped when an old profile is loaded.
# Note: manifest already carries the "365 дней" stop-list entry, so blacklist_brands was a duplicate.
REMOVED_PROFILE_KEYS = (
    "family_name", "allow_price_swap_for_balance", "triggers", "preferred_brands",
    "blacklist_brands", "excluded_products", "duplicates_policy", "substitution_policy",
    "report_language", "history_window_days", "accounts",
)

def new_profile(chat_id: int | str, **overrides) -> dict:
    p = json.loads(json.dumps(DEFAULT_PROFILE))
    p["chat_id"] = chat_id
    p.update(overrides)
    return p

def to_yaml(profile: dict) -> str:
    clean = {k: v for k, v in (profile or {}).items() if k not in REMOVED_PROFILE_KEYS}
    return yaml.safe_dump(clean, allow_unicode=True, sort_keys=False)

def from_yaml(text: str) -> dict:
    data = yaml.safe_load(text) or {}
    if isinstance(data, dict):
        for k in REMOVED_PROFILE_KEYS:
            data.pop(k, None)
    base = json.loads(json.dumps(DEFAULT_PROFILE))
    base.update(data if isinstance(data, dict) else {})
    return base
