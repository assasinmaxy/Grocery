from grocery.balance import threshold_choice, exclude_by_priority, find_plan

def test_threshold_default_vv():
    s, bal = threshold_choice({"vkusvill": 3200, "lenta": 2900}, 300)
    # diff 300 -> VV (<=)
    assert s == "vkusvill" and not bal

def test_threshold_over():
    s, bal = threshold_choice({"vkusvill": 3400, "lenta": 2900}, 300)
    assert s == "lenta" and bal

def test_exclude_priority():
    assert exclude_by_priority(["lenta", "vkusvill"], ["vkusvill", "lenta"]) == ["vkusvill", "lenta"]

def test_find_plan():
    costs = {"vkusvill": {"a": 1000, "b": 100}, "lenta": {"a": 900, "b": 200}}
    plan, active, sums = find_plan(["vkusvill", "lenta"], costs, {"vkusvill": 1200, "lenta": 1200}, ["vkusvill", "lenta"])
    # can't reach both thresholds (total = 1500 < 2400) -> exclusion to one store
    assert active in (["vkusvill"], ["lenta"], [])
