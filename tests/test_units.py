import pytest

from pool_prices.units import format_rate, format_units, parse_units

# --- parse_units ---


@pytest.mark.parametrize(
    ("text", "decimals", "expected"),
    [
        ("1", 18, 10**18),
        ("1.5", 6, 1_500_000),
        ("0.000001", 6, 1),
        (" 2.50 ", 6, 2_500_000),
        ("0010", 0, 10),
        ("123456789012345678901234567890", 18, 123456789012345678901234567890 * 10**18),
    ],
)
def test_parse_units(text: str, decimals: int, expected: int) -> None:
    assert parse_units(text, decimals) == expected


@pytest.mark.parametrize(
    "text", ["", "1,5", "1e18", "-1", "+1", ".5", "1.", "1.2.3", "abc", "1 000"]
)
def test_parse_units_rejects_malformed_amounts(text: str) -> None:
    with pytest.raises(ValueError, match="dot, no commas or exponent"):
        parse_units(text, 18)


def test_parse_units_rejects_more_decimals_than_the_token_has() -> None:
    # The model used to replace such an amount with the smallest one and quote it
    with pytest.raises(ValueError, match=r"this token has 6\. Do not change the amount"):
        parse_units("1.0000001", 6)


def test_parse_units_rejects_fraction_for_token_without_decimals() -> None:
    with pytest.raises(ValueError, match="this token has 0"):
        parse_units("1.5", 0)


@pytest.mark.parametrize("text", ["0", "0.000", "00"])
def test_parse_units_rejects_zero(text: str) -> None:
    with pytest.raises(ValueError, match="positive"):
        parse_units(text, 6)


# --- format_units ---


@pytest.mark.parametrize(
    ("amount", "decimals", "expected"),
    [
        (10**18, 18, "1"),
        (1_500_000, 6, "1.5"),
        (1, 6, "0.000001"),
        (0, 6, "0"),
        (42, 0, "42"),
        (1_474_104_543, 6, "1474.104543"),
        (
            2**256 - 1,
            18,
            "115792089237316195423570985008687907853269984665640564039457.584007913129639935",
        ),
    ],
)
def test_format_units(amount: int, decimals: int, expected: str) -> None:
    assert format_units(amount, decimals) == expected


@pytest.mark.parametrize("text", ["1", "1.5", "0.000001", "1474.104543", "1000000"])
def test_format_units_round_trips_parse_units(text: str) -> None:
    assert format_units(parse_units(text, 6), 6) == text


# --- format_rate ---


def test_format_rate_is_token_out_per_one_token_in() -> None:
    # 1 WETH (18 decimals) -> 1474.104543 USDC (6 decimals)
    assert format_rate(10**18, 18, 1_474_104_543, 6) == "1474.104543"


def test_format_rate_in_the_other_direction() -> None:
    # 3000 USDC -> 1 WETH: 1 USDC buys 0.000333... WETH
    assert format_rate(3_000 * 10**6, 6, 10**18, 18) == "0.0003333333333"


def test_format_rate_keeps_the_requested_significant_digits() -> None:
    assert format_rate(3, 0, 1, 0) == "0.3333333333"
    assert format_rate(3, 0, 1, 0, digits=3) == "0.333"


def test_format_rate_has_no_exponent_or_trailing_zeros() -> None:
    assert format_rate(1, 0, 10**30, 0) == "1000000000000000000000000000000"
    assert format_rate(10**30, 0, 1, 0) == "0.000000000000000000000000000001"
    assert format_rate(4, 0, 2, 0) == "0.5"


@pytest.mark.parametrize("decimals", [0, 6, 8, 18])
def test_one_smallest_unit_round_trips(decimals: int) -> None:
    for amount in (1, 10**decimals, 123_456_789 * 10**decimals + 1):
        assert parse_units(format_units(amount, decimals), decimals) == amount


def test_one_smallest_unit_of_an_18_decimals_token() -> None:
    assert format_units(1, 18) == "0.000000000000000001"
    assert parse_units("0.000000000000000001", 18) == 1
