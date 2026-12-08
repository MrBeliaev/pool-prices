import asyncio

import pytest

from pool_prices.cache import SingleFlight, TTLCache


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_entries_expire_after_ttl() -> None:
    clock = FakeClock()
    cache: TTLCache[str, int] = TTLCache(ttl=5, clock=clock)
    cache.set("a", 1)
    clock.now = 4.9
    assert cache.get("a") == 1
    clock.now = 5.0
    assert cache.get("a") is None
    assert len(cache) == 0


def test_oldest_entries_are_evicted_over_max_size() -> None:
    cache: TTLCache[str, int] = TTLCache(ttl=100, max_size=2, clock=FakeClock())
    for index, key in enumerate("abc"):
        cache.set(key, index)
    assert (cache.get("a"), cache.get("b"), cache.get("c")) == (None, 1, 2)


def test_zero_ttl_disables_cache_and_bad_arguments_are_rejected() -> None:
    cache: TTLCache[str, int] = TTLCache(ttl=0)
    cache.set("a", 1)
    assert cache.get("a") is None
    with pytest.raises(ValueError):
        TTLCache(ttl=-1)
    with pytest.raises(ValueError):
        TTLCache(ttl=1, max_size=0)


async def test_concurrent_calls_share_one_execution() -> None:
    flight: SingleFlight[str, int] = SingleFlight()
    runs = 0

    async def work() -> int:
        nonlocal runs
        runs += 1
        await asyncio.sleep(0.05)
        return 42

    results = await asyncio.gather(*(flight.do("k", work) for _ in range(100)))

    assert results == [42] * 100 and runs == 1
    assert not flight.is_running("k")
    await flight.do("k", work)
    assert runs == 2


async def test_different_keys_run_independently() -> None:
    flight: SingleFlight[str, str] = SingleFlight()

    async def work(name: str) -> str:
        await asyncio.sleep(0.01)
        return name

    results = await asyncio.gather(
        flight.do("a", lambda: work("a")), flight.do("b", lambda: work("b"))
    )
    assert list(results) == ["a", "b"]


async def test_error_reaches_all_waiters_and_is_not_remembered() -> None:
    flight: SingleFlight[str, int] = SingleFlight()
    attempts = 0

    async def work() -> int:
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0.01)
        if attempts == 1:
            raise RuntimeError("boom")
        return 7

    outcomes = await asyncio.gather(
        *(flight.do("k", work) for _ in range(3)), return_exceptions=True
    )
    assert all(isinstance(o, RuntimeError) for o in outcomes) and attempts == 1
    assert await flight.do("k", work) == 7


async def test_cancelling_one_waiter_does_not_cancel_shared_work() -> None:
    flight: SingleFlight[str, int] = SingleFlight()
    finished = asyncio.Event()

    async def work() -> int:
        await asyncio.sleep(0.05)
        finished.set()
        return 1

    impatient = asyncio.create_task(asyncio.wait_for(flight.do("k", work), timeout=0.01))
    patient = asyncio.create_task(flight.do("k", work))
    with pytest.raises(TimeoutError):
        await impatient
    assert await patient == 1 and finished.is_set()
