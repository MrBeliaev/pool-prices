from collections.abc import Callable

_listeners: list[Callable[[], None]] = []


def add_listener(listener: Callable[[], None]) -> None:
    _listeners.append(listener)


def remove_listener(listener: Callable[[], None]) -> None:
    if listener in _listeners:
        _listeners.remove(listener)


def record_rpc_call() -> None:
    for listener in tuple(_listeners):
        listener()
