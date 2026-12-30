"""What code guarantees about an answer, whatever the model writes."""

import re
from collections.abc import Iterator
from typing import Any

from pool_prices.assistant.session import ToolOutcome

ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
RISK = re.compile(
    r"unverified|unlisted|counterfeit|impersonat"
    r"|(?<!not )(?<!not a )\b(?:suspicious|fake|scam)\b"
    r"|\b(?:not|isn['\u2019]t)\s+(?:verified|listed|the official|on (?:a|the))\b"
    r"|\b(?:no|any)\s+trusted\b"
    r"|ninguna lista|no verificad|sospechos|falsificad"
    r"|keiner\s+(?:\w+\s+)?\w*liste|nicht verifiziert|verd\u00e4chtig|f\u00e4lsch",
    re.IGNORECASE,
)


class Guard:
    """Remembers what the tools said and finds what the final answer hides or invents."""

    def __init__(self) -> None:
        self._known: set[str] = set()
        self._warnings: dict[str, str] = {}

    def reset(self) -> None:
        self._known.clear()
        self._warnings.clear()

    def on_question(self, question: str) -> None:
        """Warnings are for one question, addresses for the whole conversation."""
        self._warnings.clear()
        self._known |= _addresses(question)

    def on_result(self, outcome: ToolOutcome) -> None:
        """An error can repeat an address that the model invented, so it proves nothing."""
        if outcome.is_error:
            return
        for key, value in fields_of(outcome.structured):
            if key == "warnings" and isinstance(value, list):
                self._warnings |= {warning["address"]: warning["message"] for warning in value}
            elif key != "name" and isinstance(value, str) and ADDRESS.fullmatch(value):
                self._known.add(value.lower())

    def notices(self, answer: str) -> list[str]:
        """What to add after the answer."""
        if not answer:
            return []
        found = []
        if not RISK.search(answer):
            found += [f"Warning: {message}" for message in self._warnings.values()]
        found += [
            f"Warning: the address {address} came neither from the tools nor from you. "
            "Do not use it."
            for address in sorted(_addresses(answer) - self._known)
        ]
        return found


def _addresses(text: str) -> set[str]:
    return {address.lower() for address in ADDRESS.findall(text)}


def fields_of(value: Any) -> Iterator[tuple[str, Any]]:
    """Every key and value of a structured result, at any depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield key, item
            yield from fields_of(item)
    elif isinstance(value, list):
        for item in value:
            yield from fields_of(item)
