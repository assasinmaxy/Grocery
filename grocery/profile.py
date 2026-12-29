"""Chat profile stored in the chat itself as a pinned document (profile.yaml)."""
from __future__ import annotations
import yaml, json
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional

DEFAULT_PROFILE = {
    "chat_id": None,
    "family_name": None,
    "timezone": "Europe/Moscow",
    "stores": ["vkusvill", "lenta"],
    "store_priority": ["vkusvill", "lenta"],
    "switch_threshold": 3000,
    "balance_diff_threshold": 300,
    "balance_min_cart": {"vkusvill": 1200, "lenta": 1200},
    "allow_price_swap_for_balance": False,
    "search_pool_size": 50,
    "question_level": "all",
    "schedule": {"days": ["wed", "sat"], "time": "14:30"},
    "triggers": [],
    "address": None,
    "budget": 5000,
    "manifest": [{"item": "365 дней", "level": "forbidden"}],
    "preferred_brands": [],
    "blacklist_brands": ["365 дней"],
    "excluded_products": [],
    "duplicates_policy": "max",
    "substitution_policy": "allow_analogs",
    "report_language": "ru",
    "history_window_days": 7,
    "profile_message_id": None,
    "profile_file_id": None,
    "accounts": {},
}

def new_profile(chat_id: int | str, **overrides) -> dict:
    p = json.loads(json.dumps(DEFAULT_PROFILE))
    p["chat_id"] = chat_id
    p.update(overrides)
    return p

def to_yaml(profile: dict) -> str:
    return yaml.safe_dump(profile, allow_unicode=True, sort_keys=False)

def from_yaml(text: str) -> dict:
    data = yaml.safe_load(text) or {}
    base = json.loads(json.dumps(DEFAULT_PROFILE))
    base.update(data)
    return base
