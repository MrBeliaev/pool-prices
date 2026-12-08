from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar

Listener = Callable[[str], None]

_listeners: list[Listener] = []
_current_chain: ContextVar[str] = ContextVar("rpc_chain", default="unknown")


def add_listener(listener: Listener) -> None:
    _listeners.append(listener)


def remove_listener(listener: Listener) -> None:
    if listener in _listeners:
        _listeners.remove(listener)


@contextmanager
def chain_scope(chain_id: int) -> Generator[None]:
    token = _current_chain.set(str(chain_id))
    try:
        yield
    finally:
        _current_chain.reset(token)


def record_rpc_call(chain_id: int | None = None) -> None:
    chain = str(chain_id) if chain_id is not None else _current_chain.get()
    for listener in tuple(_listeners):
        listener(chain)
