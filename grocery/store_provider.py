"""StoreProvider interface."""
from __future__ import annotations
import html as _html
import re as _re
from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional

_WS_RE = _re.compile(r"\s+")

def clean_product_name(name: Any) -> str:
    """Normalize store product names: decode HTML entities (&nbsp; &amp; ...) and collapse spaces."""
    if name is None:
        return ""
    s = _html.unescape(str(name))
    s = s.replace("\xa0", " ")
    return _WS_RE.sub(" ", s).strip()

class StoreProvider(ABC):
    id: str = ""
    name: str = ""

    @abstractmethod
    def search(self, query: str, **filters) -> List[Dict[str, Any]]:
        ...

    def get_details(self, product_id) -> Optional[Dict[str, Any]]:
        return None

    def get_analogs(self, product_id) -> List[Dict[str, Any]]:
        return []

    def check_auth(self) -> Dict[str, Any]:
        return {"authorized": False, "account": None}

    def create_cart(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        raise NotImplementedError("create_cart is not implemented for this provider")

    def supported(self) -> bool:
        return True
