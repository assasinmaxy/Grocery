"""Optional live smoke test: python3 -m pytest test_live_smoke.py -s (needs network)."""
import pytest
from grocery.stores.vkusvill import VkusVillProvider
from grocery.stores.lenta import LentaProvider

@pytest.mark.skipif(True, reason="live network test; run manually by removing skip")
def test_live_search():
    vv = VkusVillProvider()
    res = vv.search("молоко", limit=3)
    assert res and "id" in res[0]
    ln = LentaProvider()
    res2 = ln.search("молоко")
    assert res2 and "id" in res2[0]
