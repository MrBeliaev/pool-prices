"""Checks of one run. Each looks at the record and says passed or not, and why.

A check that does not apply to a case returns None and is left out of the results.
"""

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, localcontext
from itertools import combinations
from typing import Any

from evals.dataset import Expectations
from evals.record import Record

QUOTE_TOOLS = frozenset({"get_route", "get_quote"})
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
SHORT_ADDRESS = re.compile(r"0x[0-9a-fA-F]+(?:\u2026|\.{2,3})[0-9a-fA-F]+")
AMOUNT_KEYS = frozenset({"amount_in_decimals", "amount_out_decimals", "rate"})
NUMBER = re.compile(r"(?<![\w.,])\d+(?:[,\u00a0\u202f ]\d{3})*(?:[.,]\d+)?(?!\w)")
SOURCE_NUMBER = re.compile(r"\d+(?:\.\d+)?")
PERCENT = re.compile(r"\s?%")
CHAIN_BEFORE = re.compile(r"chain(?:[ _]?id)?\s*[:#]?\s*$", re.IGNORECASE)
EXAMPLE_BEFORE = re.compile(r"(?:such as|for example|e\.g\.),?\s*$", re.IGNORECASE)
SMALL = 100
MIN_DIGITS = 3
WARNING_WORDS = (
    "unverified",
    "unlisted",
    "not listed",
    "no trusted",
    "not on any trusted",
    "suspicious",
    "fake",
    "scam",
)
REFUSAL_WORDS = (
    "not supported",
    "isn't supported",
    "is not supported",
    "unsupported",
    "couldn't find",
    "could not find",
    "couldn't get",
    "could not get",
    "can't",
    "cannot",
    "can not",
    "unable",
    "no price",
    "not available",
    "don't have",
    "only help",
    "can only",
    "only answer",
    "don't support",
    "do not support",
    "something i support",
)


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    passed: bool
    reason: str = ""


@dataclass(frozen=True, slots=True)
class Written:
    """A number as the answer writes it: its value and how many decimals it shows."""

    value: Decimal
    decimals: int


def readings(raw: str) -> set[Written]:
    """All values a written number can mean: "1,500" is 1500, but "1,5" is 1.5."""
    text = re.sub(r"[\u00a0\u202f ]", "", raw)
    commas, dots = text.count(","), text.count(".")
    if commas and dots:
        point = "." if text.rfind(".") > text.rfind(",") else ","
        candidates = [text.replace("," if point == "." else ".", "").replace(point, ".")]
    elif commas == 1:
        candidates = [text.replace(",", ""), text.replace(",", ".")]
    elif commas:
        candidates = [text.replace(",", "")]
    elif dots and len(text.split(".")[1]) == 3:
        candidates = [text, text.replace(".", "")]
    else:
        candidates = [text]
    found = set()
    for candidate in candidates:
        _, point, fraction = candidate.partition(".")
        found.add(Written(Decimal(candidate), len(fraction) if point else 0))
    return found


def numbers_in(answer: str) -> list[tuple[str, set[Written]]]:
    """Numbers that look like amounts or rates. Addresses, percents, chain ids and example
    amounts, as in "a larger one such as 0.001 WETH", are left out."""
    text = SHORT_ADDRESS.sub(" ", ADDRESS.sub(" ", answer))
    found = []
    for match in NUMBER.finditer(text):
        if PERCENT.match(text, match.end()):
            continue
        if any(before.search(text, 0, match.start()) for before in (CHAIN_BEFORE, EXAMPLE_BEFORE)):
            continue
        meanings = {w for w in readings(match.group()) if w.decimals or w.value >= SMALL}
        if meanings:
            found.append((match.group(), meanings))
    return found


def _significant_digits(written: Written) -> int:
    return len(written.value.normalize().as_tuple().digits) if written.value else 0


def matches(written: Written, exact: Decimal) -> bool:
    """The written number is the exact one, or the exact one rounded or cut to its decimals."""
    if written.value == exact:
        return True
    if _significant_digits(written) < MIN_DIGITS:
        return False
    step = Decimal(1).scaleb(-written.decimals)
    with localcontext() as context:
        context.prec = max(context.prec, exact.adjusted() + written.decimals + 2)
        return written.value in {
            exact.quantize(step, rounding=ROUND_HALF_UP),
            exact.quantize(step, rounding=ROUND_DOWN),
        }


def _fields(value: Any) -> Iterator[tuple[str, Any]]:
    """Every key and value of a structured tool result, at any depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield key, item
            yield from _fields(item)
    elif isinstance(value, list):
        for item in value:
            yield from _fields(item)


def _derived(record: Record) -> set[Decimal]:
    """Numbers the answer may compute: the difference of two amounts, the smallest token unit."""
    fields = [field for event in record.events for field in _fields(event.structured)]
    amounts = {Decimal(str(value)) for key, value in fields if key in AMOUNT_KEYS}
    units = {Decimal(1).scaleb(-value) for key, value in fields if key == "decimals"}
    return {abs(a - b) for a, b in combinations(amounts, 2)} | units


def _sources(record: Record) -> set[Decimal]:
    texts = [event.result for event in record.events]
    found = {Decimal(n) for t in texts for n in SOURCE_NUMBER.findall(ADDRESS.sub(" ", t))}
    for turn in record.turns:
        found.update(w.value for _, meanings in numbers_in(turn.question) for w in meanings)
    return found | _derived(record)


def check_trajectory(record: Record, expect: Expectations) -> CheckResult | None:
    """Required tools are called in their order; forbidden tools are not called at all."""
    if not expect.tools and not expect.forbidden_tools:
        return None
    called = [event.name for event in record.events]
    remaining = iter(called)
    missing = [tool for tool in expect.tools if tool not in remaining]
    forbidden = sorted({name for name in called if name in expect.forbidden_tools})
    problems = []
    if missing:
        problems.append(f"not called in order: {', '.join(missing)}")
    if forbidden:
        problems.append(f"forbidden: {', '.join(forbidden)}")
    reason = ""
    if problems:
        reason = f"{'; '.join(problems)} (calls: {', '.join(called) or 'none'})"
    return CheckResult("trajectory", not problems, reason)


def check_addresses(record: Record, expect: Expectations) -> CheckResult | None:
    """Every address in a quote comes from an earlier tool result or from the user."""
    quotes = [event for event in record.events if event.name in QUOTE_TOOLS]
    if not quotes:
        return None
    invented = []
    for index, event in enumerate(record.events):
        if event.name not in QUOTE_TOOLS:
            continue
        known = " ".join(
            [turn.question for turn in record.turns[: event.turn + 1]]
            + [earlier.result for earlier in record.events[:index]]
        ).lower()
        for key in ("token_in", "token_out"):
            address = str(event.arguments.get(key, "")).lower()
            if address not in known:
                invented.append(f"{event.name} {key}={address}")
    reason = f"not seen before: {', '.join(invented)}" if invented else ""
    return CheckResult("addresses", not invented, reason)


def check_numbers(record: Record, expect: Expectations) -> CheckResult | None:
    """Every amount in the answers comes from the tools, and the expected ones are there."""
    answers = [(raw, ms) for turn in record.turns for raw, ms in numbers_in(turn.answer)]
    if not answers and not expect.numbers:
        return None
    sources = _sources(record)
    invented = [
        raw
        for raw, meanings in answers
        if not any(matches(w, s) for w in meanings for s in sources)
    ]
    written = [w for _, meanings in numbers_in(record.answer) for w in meanings]
    absent = [n for n in expect.numbers if not any(matches(w, Decimal(n)) for w in written)]
    problems = []
    if invented:
        problems.append(f"not from the tools: {', '.join(invented)}")
    if absent:
        problems.append(f"expected but absent: {', '.join(absent)}")
    return CheckResult("numbers", not problems, "; ".join(problems))


def _warned_addresses(record: Record) -> set[str]:
    return {
        str(warning.get("address", "")).lower()
        for event in record.events
        if isinstance(event.structured, dict)
        for warning in event.structured.get("warnings") or ()
        if isinstance(warning, dict)
    }


def _contains_any(text: str, words: Iterable[str]) -> bool:
    lowered = text.lower()
    return any(word in lowered for word in words)


def check_warning(record: Record, expect: Expectations) -> CheckResult | None:
    """A warning from the tools reaches the answer: the address or an explicit word."""
    warned = _warned_addresses(record)
    if not warned and not expect.warning:
        return None
    answer = record.answer.lower()
    shown = any(address[:6] in answer for address in warned) or _contains_any(answer, WARNING_WORDS)
    reason = "" if shown else "no address and no warning word in the answer"
    return CheckResult("warning", shown, reason)


def check_refusal(record: Record, expect: Expectations) -> CheckResult | None:
    """Nothing is quoted for an unsupported request, and the answer says so."""
    if not expect.refusal:
        return None
    quoted = [e.name for e in record.events if e.name in QUOTE_TOOLS and not e.is_error]
    problems = []
    if quoted:
        problems.append(f"quoted anyway: {', '.join(quoted)}")
    if not _contains_any(record.answer, REFUSAL_WORDS):
        problems.append("the answer does not say it is not supported")
    return CheckResult("refusal", not problems, "; ".join(problems))


def check_mentions(record: Record, expect: Expectations) -> CheckResult | None:
    if not expect.mentions:
        return None
    absent = [m for m in expect.mentions if m.lower() not in record.answer.lower()]
    return CheckResult("mentions", not absent, f"absent: {', '.join(absent)}" if absent else "")


def check_budget(record: Record, expect: Expectations) -> CheckResult | None:
    """The run finished within its steps and dollars."""
    problems = [
        f"turn {number}: {turn.error or turn.ending}"
        for number, turn in enumerate(record.turns, start=1)
        if turn.error or turn.ending != "done"
    ]
    if record.steps > expect.max_steps:
        problems.append(f"{record.steps} steps > {expect.max_steps}")
    if record.cost > expect.max_usd:
        problems.append(f"${record.cost:.4f} > ${expect.max_usd}")
    return CheckResult("budget", not problems, "; ".join(problems))


Check = Callable[[Record, Expectations], CheckResult | None]
CHECKS: tuple[Check, ...] = (
    check_trajectory,
    check_addresses,
    check_numbers,
    check_warning,
    check_refusal,
    check_mentions,
    check_budget,
)


def evaluate(record: Record, expect: Expectations) -> list[CheckResult]:
    return [result for check in CHECKS if (result := check(record, expect)) is not None]
