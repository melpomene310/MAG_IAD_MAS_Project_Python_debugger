from shop.discounts import percentage_discount


def line_total(unit_price: int, quantity: int, percent: int) -> int:
    total = unit_price * quantity
    return total - percentage_discount(unit_price, percent)
