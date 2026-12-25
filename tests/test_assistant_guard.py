"""What code adds to an answer: lost warnings and addresses that came from nowhere."""

from typing import Any

import pytest

from pool_prices.assistant.agent import Ending
from pool_prices.assistant.guard import Guard
from pool_prices.assistant.session import ToolOutcome
from tests.assistant_fakes import FakeApi, FakeSession, Recorder, call, make_agent, reply, text

FAKE = "0x3c8e1f5a7b9d2e4f6a8c0b1d3e5f7a9c2b4d6e8f"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
OTHER = "0x" + "12" * 20
MESSAGE = f"LINK ({FAKE}) looks like a fake: it is on no trusted token list."
WARNED: dict[str, Any] = {
    "best": {"token_in": {"address": FAKE}, "token_out": {"address": WETH}},
    "warnings": [{"code": "suspicious", "address": FAKE, "message": MESSAGE}],
}
NOTICE = f"Warning: {MESSAGE}"


def result(structured: Any, *, is_error: bool = False) -> ToolOutcome:
    return ToolOutcome("text", is_error=is_error, structured=structured)


def guard(*results: ToolOutcome, question: str = "price?") -> Guard:
    made = Guard()
    made.on_question(question)
    for item in results:
        made.on_result(item)
    return made


# --- lost warnings ---


@pytest.mark.parametrize(
    "answer",
    [
        "100 LINK = 0.19 WETH.",
        f"100 of {FAKE} = 0.19 WETH.",
        "It is not a fake. 100 LINK = 0.19 WETH.",
        "It is not suspicious.",
        "This is a trusted token.",
    ],
)
def test_a_lost_warning_is_added(answer: str) -> None:
    assert guard(result(WARNED)).notices(answer) == [NOTICE]


@pytest.mark.parametrize(
    "answer",
    [
        "Careful: this token looks like a fake.",
        "UNVERIFIED token. 100 LINK = 0.19 WETH.",
        "It isn\u2019t on any trusted token list.",
        "This token is not verified.",
        "ZORBLE no figura en ninguna lista de tokens de confianza.",
        "Es steht auf keiner vertrauensw\u00fcrdigen Tokenliste.",
    ],
)
def test_a_warning_in_the_answer_is_not_repeated(answer: str) -> None:
    assert guard(result(WARNED)).notices(answer) == []


def test_the_same_warning_of_two_results_is_added_once() -> None:
    assert guard(result(WARNED), result(WARNED)).notices("0.19 WETH") == [NOTICE]


def test_warnings_belong_to_one_question() -> None:
    made = guard(result(WARNED))

    made.on_question("and WETH?")

    assert made.notices("1 WETH = 2000 USDC") == []


def test_nothing_is_added_to_an_empty_answer() -> None:
    assert guard(result(WARNED)).notices("") == []


# --- addresses ---


def unknown(address: str) -> str:
    return (
        f"Warning: the address {address} came neither from the tools nor from you. Do not use it."
    )


def test_an_address_from_nowhere_is_flagged_once() -> None:
    made = guard(result({"address": WETH}))

    assert made.notices(f"Send it to {OTHER}, I repeat: {OTHER}.") == [unknown(OTHER)]


def test_a_warning_in_the_answer_does_not_hide_an_unknown_address() -> None:
    answer = f"This token looks like a fake, use {OTHER} instead."

    assert guard(result(WARNED)).notices(answer) == [unknown(OTHER)]


def test_addresses_from_results_and_questions_are_known_in_any_case() -> None:
    made = guard(result({"tokens": [{"address": WETH}]}), question=f"price of {FAKE}?")
    made.on_question("and now?")

    assert made.notices(f"{FAKE.upper().replace('0X', '0x')} and {WETH}") == []


def test_an_address_in_a_token_name_or_in_an_error_stays_unknown() -> None:
    named = result({"tokens": [{"address": WETH, "name": OTHER}]})
    failed = result({"address": FAKE}, is_error=True)

    assert guard(named, failed).notices(f"{OTHER} {FAKE}") == [unknown(OTHER), unknown(FAKE)]


def test_the_id_of_a_v4_pool_is_not_an_address() -> None:
    assert guard().notices("0x" + "ab" * 32) == []


def test_reset_forgets_everything() -> None:
    made = guard(result(WARNED))

    made.reset()

    assert made.notices(f"0.19 WETH for {WETH}") == [unknown(WETH)]


# --- in the agent ---


async def test_the_agent_shows_the_notice_and_keeps_it_in_the_answer() -> None:
    api = FakeApi(reply(call("t1", "get_route")), reply(text("0.19 WETH")), reply(text("Hi")))
    listener = Recorder()
    agent = make_agent(api, FakeSession(get_route=result(WARNED)), listener)

    answer = await agent.ask("price?")
    second = await agent.ask("hello")

    assert (answer.ending, answer.text) == (Ending.DONE, f"0.19 WETH\n\n{NOTICE}")
    assert f"0.19 WETH\n\n{NOTICE}\n" in listener.text
    assert second.text == "Hi"
    # The model must not see it as its own words: that would also break the prompt cache.
    assert NOTICE not in str(api.messages(2))


async def test_a_cut_off_answer_gets_the_notice_too() -> None:
    api = FakeApi(reply(call("t1", "get_route")), reply(text("0.19"), stop="max_tokens"))

    answer = await make_agent(api, FakeSession(get_route=result(WARNED))).ask("price?")

    assert answer.ending == Ending.TOKEN_LIMIT and answer.text.endswith(NOTICE)
