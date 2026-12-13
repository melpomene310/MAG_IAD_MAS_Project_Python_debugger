from shop.pricing import line_total


def total(lines: list[tuple[int, int, int]]) -> int:
    return sum(line_total(*line) for line in lines)
