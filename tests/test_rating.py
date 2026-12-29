from grocery.rating import rating_score, better_by_rating

def test_bayes():
    s50 = rating_score(5.0, 1)
    s49 = rating_score(4.9, 10)
    assert s49 > s50
    assert abs(s50 - 4.52) < 0.01
    assert abs(s49 - 4.63) < 0.01

def test_better():
    assert better_by_rating({"average": 4.9, "count": 10}, {"average": 5.0, "count": 1}) == 1
