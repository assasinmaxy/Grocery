from grocery.stores.vkusvill import VkusVillProvider
from grocery.stores.lenta import LentaProvider


class FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []
    def call_tool(self, name, args=None):
        self.calls.append((name, args))
        return self.payload


def test_vv_search_and_cart():
    payload = {"data": {"items": [{"id": 1, "name": "Молоко", "price": {"current": 90}, "unit": "шт",
                                   "weight": {"value": 1, "unit": "л"}, "rating": {"average": 4.8, "count": 5},
                                   "url": "https://vv/1"}]}}
    c = FakeClient(payload)
    p = VkusVillProvider(client=c)
    res = p.search("молоко", limit=3)
    assert res[0]["id"] == 1 and res[0]["price"] == 90 and res[0]["store"] == "vkusvill"
    assert c.calls[0][0] == "vkusvill_products_search"
    cart = p.create_cart([{"id": 1, "q": 2}])
    assert c.calls[1] == ("vkusvill_cart_link_create", {"products": [{"id": 1, "q": 2.0}]})
    # payload has no data.url -> url None
    assert cart["url"] is None


def test_vv_cart_url():
    c = FakeClient({"data": {"url": "https://vv/basket"}})
    p = VkusVillProvider(client=c)
    assert p.create_cart([{"id": 5, "q": 1}])["url"] == "https://vv/basket"
    assert p.check_auth()["authorized"] is False


def test_lenta_search_default_moscow():
    payload = {"data": {"items": [{"id": 2, "name": "Молоко", "price": 99.9, "package": "950мл",
                                   "rating": 4.9, "ratingCount": 100, "url": "https://l/2"}]}}
    c = FakeClient(payload)
    p = LentaProvider(client=c)
    res = p.search("молоко")
    assert res[0]["id"] == 2 and res[0]["rating"]["count"] == 100
    name, args = c.calls[0]
    assert name == "storefront_products_search"
    assert args["latitude"] == 55.751244 and args["longitude"] == 37.618423


def test_lenta_store_id_and_cart():
    c = FakeClient({"data": {"url": "https://l/basket"}})
    p = LentaProvider(client=c, store_id=1453)
    p.search("хлеб")
    assert c.calls[0][1]["storeId"] == 1453 and "latitude" not in c.calls[0][1]
    p.create_cart([{"id": 7, "quantity": 2}])
    assert c.calls[1] == ("storefront_cart_link_create", {"items": [{"id": 7, "quantity": 2.0}]})
    assert p.check_auth()["authorized"] is True
