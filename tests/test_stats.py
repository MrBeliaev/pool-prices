import asyncio
from collections.abc import Iterator

import pytest

from pool_prices.chain import stats


@pytest.fixture
def seen() -> Iterator[list[str]]:
    labels: list[str] = []
    stats.add_listener(labels.append)
    try:
        yield labels
    finally:
        stats.remove_listener(labels.append)


def test_call_outside_any_scope_is_unknown(seen: list[str]) -> None:
    stats.record_rpc_call()

    assert seen == ["unknown"]


def test_scope_attributes_calls_to_its_chain(seen: list[str]) -> None:
    with stats.chain_scope(8453):
        stats.record_rpc_call()
        stats.record_rpc_call()

    assert seen == ["8453", "8453"]


def test_scope_is_restored_on_exit_and_scopes_nest(seen: list[str]) -> None:
    with stats.chain_scope(1):
        with stats.chain_scope(10):
            stats.record_rpc_call()
        stats.record_rpc_call()
    stats.record_rpc_call()

    assert seen == ["10", "1", "unknown"]


def test_scope_is_restored_when_body_raises(seen: list[str]) -> None:
    with pytest.raises(RuntimeError), stats.chain_scope(1):
        raise RuntimeError("boom")
    stats.record_rpc_call()

    assert seen == ["unknown"]


def test_explicit_chain_id_wins_over_scope(seen: list[str]) -> None:
    with stats.chain_scope(1):
        stats.record_rpc_call(8453)

    assert seen == ["8453"]


async def test_scope_propagates_into_gathered_and_created_tasks(seen: list[str]) -> None:
    async def call() -> None:
        await asyncio.sleep(0)
        stats.record_rpc_call()

    with stats.chain_scope(8453):
        await asyncio.gather(call(), call())
        await asyncio.create_task(call())

    assert seen == ["8453", "8453", "8453"]


async def test_concurrent_scopes_do_not_mix(seen: list[str]) -> None:
    async def request(chain_id: int) -> None:
        with stats.chain_scope(chain_id):
            for _ in range(3):
                await asyncio.sleep(0.01)
                stats.record_rpc_call()

    await asyncio.gather(request(1), request(8453))

    assert sorted(seen) == ["1"] * 3 + ["8453"] * 3


def test_every_listener_is_notified_and_removed_ones_are_not(seen: list[str]) -> None:
    other: list[str] = []
    stats.add_listener(other.append)
    stats.record_rpc_call(1)
    stats.remove_listener(other.append)
    stats.remove_listener(other.append)  # second removal is a no-op
    stats.record_rpc_call(1)

    assert (seen, other) == (["1", "1"], ["1"])
