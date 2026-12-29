"""Configuration from environment."""
from __future__ import annotations
import os
from typing import Optional

def get_token() -> Optional[str]:
    return os.environ.get("TELEGRAM_BOT_TOKEN")

def load_providers():
    from .stores.vkusvill import VkusVillProvider
    from .stores.lenta import LentaProvider
    return {"vkusvill": VkusVillProvider(), "lenta": LentaProvider()}
