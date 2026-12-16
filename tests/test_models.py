import json

import pytest
from pydantic import ValidationError

from pool_prices.models import ZERO_ADDRESS, Dex, Pool, Quote, Route, Token

WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
DAI = "0x6B175474E89094C44Da98b954EedeAC495271d0F"
POOL = "0x88e6A0c2dDD26FEEb64F039a2c41296FcB3f5640"
V3_FACTORY = "0x1F98431c8aD98523631AE4a59f267346ea31F984"
V3_QUOTER = "0x61fFE014bA17989E743c5F6cB21bF9697530B21e"
V2_FACTORY = "0x5C69bEe701ef814a2B6a3EDD4B1652CB9cc5aA6f"


@pytest.fixture
def weth() -> Token:
    return Token(chain_id=1, address=WETH, symbol="WETH", decimals=18)


@pytest.fixture
def usdc() -> Token:
    return Token(chain_id=1, address=USDC, symbol="USDC", decimals=6)


@pytest.fixture
def dai() -> Token:
    return Token(chain_id=1, address=DAI, symbol="DAI", decimals=18)


# Token


def test_token_address_is_normalized_to_lowercase(weth: Token) -> None:
    assert weth.address == WETH.lower()


def test_token_rejects_invalid_address() -> None:
    with pytest.raises(ValidationError):
        Token(chain_id=1, address="0x123", symbol="BAD", decimals=18)


def test_token_is_immutable(weth: Token) -> None:
    with pytest.raises(ValidationError):
        weth.symbol = "OTHER"  # type: ignore[misc]


def test_token_is_hashable(weth: Token) -> None:
    assert weth in {weth}


# Dex


def test_dex_v3_has_quoter_and_normalized_addresses() -> None:
    dex = Dex(
        id=1,
        name="Uniswap V3",
        protocol="uniswap_v3",
        chain_id=1,
        factory_address=V3_FACTORY,
        quoter_address=V3_QUOTER,
    )
    assert dex.factory_address == V3_FACTORY.lower()
    assert dex.quoter_address == V3_QUOTER.lower()


def test_dex_v2_has_no_quoter_but_has_default_fee() -> None:
    dex = Dex(
        id=2,
        name="Uniswap V2",
        protocol="uniswap_v2",
        chain_id=1,
        factory_address=V2_FACTORY,
        fee=3_000,
    )
    assert dex.quoter_address is None
    assert dex.fee == 3_000


def test_dex_rejects_unknown_protocol() -> None:
    with pytest.raises(ValidationError):
        Dex(
            id=1,
            name="SushiSwap",
            protocol="sushiswap",
            chain_id=1,
            factory_address=V2_FACTORY,
        )


# Pool


def test_pool_references_dex_by_id(weth: Token, usdc: Token) -> None:
    pool = Pool(address=POOL, dex_id=2, tokens=(weth, usdc), fee=3_000)
    assert pool.dex_id == 2
    assert pool.fee == 3_000


def test_pool_requires_fee(weth: Token, usdc: Token) -> None:
    with pytest.raises(ValidationError):
        Pool(address=POOL, dex_id=1, tokens=(weth, usdc))  # type: ignore[call-arg]


@pytest.mark.parametrize("fee", [-1, 1_000_000])
def test_pool_fee_must_be_in_range(weth: Token, usdc: Token, fee: int) -> None:
    with pytest.raises(ValidationError):
        Pool(address=POOL, dex_id=1, tokens=(weth, usdc), fee=fee)


def test_pool_requires_positive_dex_id(weth: Token, usdc: Token) -> None:
    with pytest.raises(ValidationError):
        Pool(address=POOL, dex_id=0, tokens=(weth, usdc), fee=3_000)


def test_pool_supports_more_than_two_tokens(weth: Token, usdc: Token, dai: Token) -> None:
    pool = Pool(address=POOL, dex_id=1, tokens=(weth, usdc, dai), fee=3_000)
    assert len(pool.tokens) == 3


def test_pool_requires_at_least_two_tokens(weth: Token) -> None:
    with pytest.raises(ValidationError):
        Pool(address=POOL, dex_id=1, tokens=(weth,), fee=3_000)


def test_pool_rejects_duplicate_tokens(weth: Token) -> None:
    with pytest.raises(ValidationError):
        Pool(address=POOL, dex_id=1, tokens=(weth, weth), fee=3_000)


def test_pool_supports_pair(weth: Token, usdc: Token, dai: Token) -> None:
    pool = Pool(address=POOL, dex_id=1, tokens=(weth, usdc), fee=3_000)
    assert pool.supports_pair(weth, usdc)
    assert pool.supports_pair(usdc, weth)
    assert not pool.supports_pair(weth, dai)
    assert not pool.supports_pair(weth, weth)


# Quote


def test_quote_requires_positive_amount_in(weth: Token, usdc: Token) -> None:
    pool = Pool(address=POOL, dex_id=1, tokens=(weth, usdc), fee=500)
    with pytest.raises(ValidationError):
        Quote(
            pool=pool,
            token_in=weth,
            token_out=usdc,
            amount_in=0,
            amount_out=0,
            pool_liquidity_out=0,
        )


def _quote(weth: Token, usdc: Token, **overrides: int) -> Quote:
    pool = Pool(address=POOL, dex_id=1, tokens=(weth, usdc), fee=500)
    values = {"amount_in": 10**18, "amount_out": 3_000 * 10**6, "pool_liquidity_out": 10**12}
    return Quote(pool=pool, token_in=weth, token_out=usdc, **(values | overrides))


def test_quote_accepts_amounts_beyond_int64(weth: Token, usdc: Token) -> None:
    quote = _quote(weth, usdc, amount_in=10**19)  # exceeds BIGINT and int64
    assert quote.amount_in == 10**19


def test_quote_rejects_amount_above_uint256(weth: Token, usdc: Token) -> None:
    with pytest.raises(ValidationError):
        _quote(weth, usdc, amount_out=2**256)


def test_quote_rejects_negative_amount(weth: Token, usdc: Token) -> None:
    with pytest.raises(ValidationError):
        _quote(weth, usdc, pool_liquidity_out=-1)


def test_quote_amounts_are_strings_in_json_but_ints_in_python(weth: Token, usdc: Token) -> None:
    quote = _quote(weth, usdc, amount_in=10**18)

    assert quote.model_dump()["amount_in"] == 10**18
    assert json.loads(quote.model_dump_json())["amount_in"] == "1000000000000000000"


# V4 and Routes


V4_ID = "0x" + "ab" * 32


def _tokens() -> tuple[Token, Token]:
    return (
        Token(chain_id=1, address="0x" + "1" * 40, symbol="AAA", decimals=18),
        Token(chain_id=1, address="0x" + "2" * 40, symbol="BBB", decimals=6),
    )


def test_v4_pool_requires_tick_spacing_and_hooks() -> None:
    tokens = _tokens()
    pool = Pool(
        address=V4_ID, dex_id=1, tokens=tokens, fee=500, tick_spacing=10, hooks=ZERO_ADDRESS
    )
    assert pool.is_v4
    with pytest.raises(ValidationError, match="v4 pool requires"):
        Pool(address=V4_ID, dex_id=1, tokens=tokens, fee=500)
    with pytest.raises(ValidationError, match="v4 pool requires"):
        Pool(address=V4_ID, dex_id=1, tokens=tokens, fee=500, tick_spacing=10)


def test_non_v4_pool_must_not_have_v4_params() -> None:
    tokens = _tokens()
    assert not Pool(address="0x" + "3" * 40, dex_id=1, tokens=tokens, fee=3000).is_v4
    with pytest.raises(ValidationError, match="only for v4"):
        Pool(address="0x" + "3" * 40, dex_id=1, tokens=tokens, fee=3000, tick_spacing=10)


def test_pool_address_must_be_20_or_32_bytes() -> None:
    with pytest.raises(ValidationError):
        Pool(address="0x" + "1" * 50, dex_id=1, tokens=_tokens(), fee=3000)


def _hop(token_in: Token, token_out: Token, amount_in: int, amount_out: int, n: int) -> Quote:
    pool = Pool(address=f"0x{n:040x}", dex_id=1, tokens=(token_in, token_out), fee=3000)
    return Quote(
        pool=pool, token_in=token_in, token_out=token_out,
        amount_in=amount_in, amount_out=amount_out, pool_liquidity_out=10**30,
    )  # fmt: skip


def test_route_exposes_ends_and_validates_chain() -> None:
    a, b = _tokens()
    c = Token(chain_id=1, address="0x" + "4" * 40, symbol="CCC", decimals=8)
    first, second = _hop(a, b, 100, 50, 1), _hop(b, c, 50, 7, 2)

    route = Route(hops=(first, second))

    assert (route.token_in, route.token_out) == (a, c)
    assert (route.amount_in, route.amount_out) == (100, 7)
    with pytest.raises(ValidationError, match="share tokens"):
        Route(hops=(first, _hop(a, c, 50, 7, 3)))
    with pytest.raises(ValidationError, match="whole amount"):
        Route(hops=(first, _hop(b, c, 49, 7, 4)))
    with pytest.raises(ValidationError):
        Route(hops=())


# Human-readable amounts


def test_quote_shows_amounts_in_token_units_and_rate(weth: Token, usdc: Token) -> None:
    quote = _quote(weth, usdc, amount_in=10**18, amount_out=1_474_104_543)

    assert quote.amount_in_decimals == "1"
    assert quote.amount_out_decimals == "1474.104543"
    assert quote.rate == "1474.104543"


def test_human_amounts_are_in_json_next_to_raw_amounts(weth: Token, usdc: Token) -> None:
    quote = _quote(weth, usdc, amount_in=15 * 10**17, amount_out=4_500_000_000)

    data = json.loads(quote.model_dump_json())

    assert data["amount_in"] == "1500000000000000000"
    assert data["amount_in_decimals"] == "1.5"
    assert data["amount_out_decimals"] == "4500"
    assert data["rate"] == "3000"


def test_human_amounts_are_documented_as_strings_in_serialization_schema() -> None:
    properties = Quote.model_json_schema(mode="serialization")["properties"]

    for name in ("amount_in_decimals", "amount_out_decimals", "rate"):
        assert properties[name]["type"] == "string", name
        assert properties[name]["readOnly"] is True, name


def test_human_amounts_are_not_accepted_as_input(weth: Token, usdc: Token) -> None:
    quote = _quote(weth, usdc)

    again = Quote.model_validate(quote.model_dump())

    assert again == quote


def test_route_shows_amounts_of_its_ends() -> None:
    a, b = _tokens()  # 18 and 6 decimals
    c = Token(chain_id=1, address="0x" + "4" * 40, symbol="CCC", decimals=8)
    route = Route(hops=(_hop(a, b, 2 * 10**18, 5_000_000, 1), _hop(b, c, 5_000_000, 25 * 10**6, 2)))

    data = route.model_dump()

    assert data["amount_in_decimals"] == "2"
    assert data["amount_out_decimals"] == "0.25"
    assert data["rate"] == "0.125"
    assert data["hops"][1]["rate"] == "0.05"
