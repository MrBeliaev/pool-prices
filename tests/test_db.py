import json
from collections.abc import Mapping, Sequence
from typing import Any

from pool_prices.db import DB, FIND_POOLS_SQL, GET_DEXES_SQL

WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
POOL = "0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc"


class FakePool:
    def __init__(
        self,
        row: Mapping[str, Any] | None = None,
        rows: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        self._row = row
        self._rows = rows
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, query: str, *args: Any) -> Mapping[str, Any] | None:
        self.calls.append((query, args))
        return self._row

    async def fetch(self, query: str, *args: Any) -> Sequence[Mapping[str, Any]]:
        self.calls.append((query, args))
        return self._rows


def _token_json(address: str, symbol: str, decimals: int) -> dict[str, Any]:
    return {"chain_id": 1, "address": address, "symbol": symbol, "decimals": decimals}


def _dex_row(dex_id: int, protocol: str = "uniswap_v2", chain_id: int = 1) -> dict[str, Any]:
    return {
        "id": dex_id,
        "name": f"dex {dex_id}",
        "protocol": protocol,
        "chain_id": chain_id,
        "factory_address": f"0x{dex_id:040x}",
        "quoter_address": None if protocol == "uniswap_v2" else f"0x{dex_id + 100:040x}",
        "fee": 3_000 if protocol == "uniswap_v2" else None,
    }


async def test_get_dexes_maps_rows_to_models_by_id_in_one_query() -> None:
    rows = [
        {**_dex_row(2), "factory_address": "0x5C69bEe701ef814a2B6a3EDD4B1652CB9cc5aA6f"},
        _dex_row(7, "uniswap_v3", chain_id=8453),
    ]
    fake = FakePool(rows=rows)

    dexes = await DB(fake).get_dexes([2, 7])

    assert sorted(dexes) == [2, 7]
    assert dexes[2].protocol == "uniswap_v2" and dexes[2].fee == 3_000
    assert dexes[2].factory_address == rows[0]["factory_address"].lower()
    assert dexes[7].chain_id == 8453 and dexes[7].quoter_address == f"0x{107:040x}"
    assert fake.calls == [(GET_DEXES_SQL, ([2, 7],))]


async def test_get_dexes_omits_missing_ids() -> None:
    dexes = await DB(FakePool(rows=[_dex_row(1)])).get_dexes([1, 999])

    assert list(dexes) == [1]


async def test_get_dexes_with_no_ids_does_not_query() -> None:
    fake = FakePool(rows=[_dex_row(1)])

    assert await DB(fake).get_dexes([]) == {}
    assert fake.calls == []


async def test_get_dexes_accepts_any_sequence_and_sends_a_list() -> None:
    fake = FakePool(rows=[])

    await DB(fake).get_dexes((3, 1))

    assert fake.calls == [(GET_DEXES_SQL, ([3, 1],))]


def test_get_dexes_sql_selects_by_id_array() -> None:
    assert "ANY($1::int[])" in GET_DEXES_SQL


def test_find_pools_sql_filters_by_chain_of_the_dex() -> None:
    normalized = " ".join(FIND_POOLS_SQL.split())
    assert "JOIN dexes d ON d.id = p.dex_id" in normalized
    assert "d.chain_id = $1" in normalized


async def test_find_pools_parses_json_tokens_and_lowercases_input() -> None:
    tokens = [_token_json(WETH, "WETH", 18), _token_json(USDC, "USDC", 6)]
    row = {"address": POOL, "dex_id": 2, "fee": 3_000, "tokens": json.dumps(tokens)}
    fake = FakePool(rows=[row])

    pools = await DB(fake).find_pools(1, WETH.upper().replace("0X", "0x"), USDC)

    assert len(pools) == 1
    assert [t.symbol for t in pools[0].tokens] == ["WETH", "USDC"]
    assert pools[0].dex_id == 2
    assert pools[0].fee == 3_000
    query, args = fake.calls[0]
    assert query == FIND_POOLS_SQL
    assert args == (1, [WETH, USDC])


async def test_find_pools_returns_empty_list_when_nothing_found() -> None:
    assert await DB(FakePool(rows=[])).find_pools(1, WETH, USDC) == []


def test_v4_row_maps_tick_spacing_and_hooks() -> None:
    from pool_prices.db import pool_from_row

    row = {
        "address": "0x" + "ab" * 32,
        "dex_id": 4,
        "fee": 500,
        "tick_spacing": 10,
        "hooks": "0x" + "0" * 40,
        "tokens": [
            {"chain_id": 1, "address": "0x" + "1" * 40, "symbol": "AAA", "decimals": 18},
            {"chain_id": 1, "address": "0x" + "2" * 40, "symbol": "BBB", "decimals": 6},
        ],
    }
    pool = pool_from_row(row)
    assert pool.is_v4 and pool.tick_spacing == 10


async def test_ping_runs_a_trivial_query() -> None:
    fake = FakePool(row={"x": 1})
    await DB(fake).ping()
    assert [call[0] for call in fake.calls] == ["SELECT 1"]
