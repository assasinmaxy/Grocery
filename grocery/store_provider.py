"""StoreProvider interface."""
from __future__ import annotations
from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional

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
