from grocery.parsing import parse_wish, parse_messages, dedupe_wishes, split_message_products

def test_simple():
    w = parse_wish("говядина")
    assert w.name == "говядина"
    assert w.qty == 1
    assert w.unit == "шт"

def test_weight_kg():
    w = parse_wish("говядина 2 кг")
    assert w.weight == 2.0 and w.weight_unit == "кг"

def test_milk_liters():
    w = parse_wish("молоко 2.5% 1 л")
    assert w.fat == 2.5 and w.weight == 1.0 and w.weight_unit == "л"

def test_brand_fat_price():
    w = parse_wish("Простоквашино молоко 3.2% до 150₽")
    assert w.brand == "Простоквашино"
    assert w.fat == 3.2
    assert w.max_price == 150

def test_multi_product():
    parts = split_message_products("говядина, молоко, хлеб")
    assert len(parts) == 3

def test_parse_messages_dedupe_max():
    msgs = [{"message_id": 1, "text": "говядина", "author": "a"},
            {"message_id": 2, "text": "говядина", "author": "b"}]
    ws = parse_messages(msgs)
    assert len(ws) == 1

def test_dedupe_max_quantity():
    msgs = [{"message_id": 1, "text": "говядина 2 кг", "author": "a"},
            {"message_id": 2, "text": "говядина", "author": "b"}]
    ws = parse_messages(msgs)
    assert len(ws) == 1 and ws[0].weight == 2.0

def test_only_exact():
    w = parse_wish("сыр только это")
    assert w.only_exact and not w.allow_substitute
