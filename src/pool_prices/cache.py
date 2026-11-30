import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from typing import Protocol


class Clock(Protocol):
    def __call__(self) -> float: ...


class TTLCache[K: Hashable, V]:
    def __init__(self, ttl: float, max_size: int = 1024, clock: Clock = time.monotonic) -> None:
        if ttl < 0 or max_size < 1:
            raise ValueError("ttl must be >= 0 and max_size >= 1")
        self._ttl = ttl
        self._max_size = max_size
        self._clock = clock
        self._items: OrderedDict[K, tuple[float, V]] = OrderedDict()

    def get(self, key: K) -> V | None:
        entry = self._items.get(key)
        if entry is None:
            return None
        expired_at, value = entry
        if self._clock() >= expired_at:
            del self._items[key]
            return None
        return value

    def set(self, key: K, value: V) -> None:
        if self._ttl == 0:  # cache disabled
            return
        self._items[key] = (self._clock() + self._ttl, value)
        self._items.move_to_end(key)
        while len(self._items) > self._max_size:
            self._items.popitem(last=False)

    def __len__(self) -> int:
        return len(self._items)


def _consume_result(task: "asyncio.Task[object]") -> None:
    if not task.cancelled():
        task.exception()


class SingleFlight[K: Hashable, V]:
    def __init__(self) -> None:
        self._inflight: dict[K, asyncio.Task[V]] = {}

    async def do(self, key: K, func: Callable[[], Awaitable[V]]) -> V:
        task = self._inflight.get(key)
        if task is None:

            async def run() -> V:
                return await func()

            task = asyncio.create_task(run())
            self._inflight[key] = task
            task.add_done_callback(lambda _t: self._inflight.pop(key, None))
            task.add_done_callback(_consume_result)

        return await asyncio.shield(task)

    def is_running(self, key: K) -> bool:
        return key in self._inflight
