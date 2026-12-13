from shop.cart import total


def test_single_unit():
    assert total([(100, 1, 10)]) == 90


def test_undiscounted_line():
    assert total([(100, 3, 0)]) == 300


def test_discount_with_multiple_units():
    assert total([(100, 3, 10)]) == 270
