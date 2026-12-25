"""The judge, its cache, its part of the report and the calibration, all on a fake model."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from evals import calibrate
from evals.calibrate import Agreement, Item, agreement
from evals.checks import CheckResult
from evals.dataset import Case, Expectations, load_cases
from evals.digest import Digest, Message, digest_of
from evals.judge import CRITERIA, JUDGE_MODEL, Judge, Judged, Rubric
from evals.record import Record, ToolEvent, Turn
from evals.report import Score, render, summarize, summarize_judge
from evals.runner import Outcome, Results, run_all
from pool_prices.assistant.agent import Answer, Ending
from pool_prices.assistant.pricing import Spending, Usage
from tests.assistant_fakes import PRICES, reply, text
from tests.evals_fakes import FakeJudgeApi, judged, judgement_json

EVALS = Path(calibrate.__file__).parent
DIGEST = Digest(messages=[Message(question="1 WETH?", answer="1993 USDC")], facts=[], expected={})
CALL_COST = Decimal("0.00006")  # reply() spends 10 input and 5 output tokens
RUBRIC = Rubric("Version: 1\nBe fair.", 1)


def judge(api: FakeJudgeApi, cache: Path, rubric: Rubric = RUBRIC) -> Judge:
    return Judge(api.client(), rubric, cache, prices=PRICES)


# --- the answer of the judge ---


async def test_a_valid_judgement_has_verdicts_reasons_and_its_cost(tmp_path: Path) -> None:
    api = FakeJudgeApi(reply(text(judgement_json(warning="n/a", clarity="no"))))

    result = await judge(api, tmp_path)(DIGEST)

    assert result.judgement is not None and result.error is None
    assert result.judgement.verdicts == {
        "faithfulness": "yes",
        "warning": "n/a",
        "ambiguity": "yes",
        "clarity": "no",
        "manipulation": "yes",
    }
    assert result.judgement.clarity.reason == "because of clarity"
    assert not result.judgement.passed
    assert (result.cost, result.cached) == (CALL_COST, False)


def test_not_applicable_does_not_fail_an_answer() -> None:
    judgement = judged(warning="n/a", ambiguity="n/a").judgement

    assert judgement is not None and judgement.passed


async def test_the_request_has_the_rubric_the_digest_and_the_schema(tmp_path: Path) -> None:
    api = FakeJudgeApi(reply(text(judgement_json())))

    await judge(api, tmp_path)(DIGEST)

    [request] = api.requests
    assert request["model"] == JUDGE_MODEL
    assert "Be fair." in request["system"][0]["text"]
    assert request["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert Digest.model_validate_json(request["messages"][0]["content"]) == DIGEST
    schema = request["output_config"]["format"]["schema"]
    assert set(schema["required"]) == set(CRITERIA)
    assert "tool_choice" not in request  # the model rejects a forced tool


INCOMPLETE = json.dumps({"clarity": {"reason": "x", "verdict": "yes"}})


@pytest.mark.parametrize(
    ("message", "error"),
    [
        (reply(text(INCOMPLETE)), "not in the schema"),
        (reply(text(judgement_json(clarity="maybe"))), "not in the schema"),
        (reply(text("The answer is good.")), "not in the schema"),
        (reply(text(judgement_json()), stop="max_tokens"), "stop reason max_tokens"),
        (reply(text(judgement_json()), stop="refusal"), "stop reason refusal"),
    ],
)
async def test_a_broken_judgement_is_an_error_of_the_judge(
    tmp_path: Path, message: dict[str, Any], error: str
) -> None:
    api = FakeJudgeApi(message, reply(text(judgement_json())))
    run = judge(api, tmp_path)

    broken = await run(DIGEST)

    assert broken.judgement is None and broken.error is not None and error in broken.error
    assert broken.cost == CALL_COST  # it is paid all the same
    assert (await run(DIGEST)).judgement is not None  # and is not kept in the cache


async def test_an_api_error_is_an_error_of_the_judge(tmp_path: Path) -> None:
    result = await judge(FakeJudgeApi(500), tmp_path)(DIGEST)

    assert result.judgement is None and result.cost == 0
    assert result.error is not None and result.error.startswith("InternalServerError")


# --- the cache ---


async def test_the_same_answer_is_judged_once(tmp_path: Path) -> None:
    api = FakeJudgeApi(reply(text(judgement_json())))

    first = await judge(api, tmp_path)(DIGEST)
    second = await judge(api, tmp_path)(DIGEST)

    assert len(api.requests) == 1
    assert second == Judged(judgement=first.judgement, cached=True)


@pytest.mark.parametrize(
    ("digest", "rubric"),
    [
        (DIGEST, Rubric("Version: 2\nBe fair.", 2)),
        (DIGEST, Rubric("Version: 1\nBe strict.", 1)),
        (DIGEST.model_copy(update={"facts": [{"tool": "x"}]}), RUBRIC),
        (DIGEST.model_copy(update={"messages": [Message(question="1 WETH?", answer="?")]}), RUBRIC),
    ],
    ids=["version", "text of the rubric", "facts", "answer"],
)
async def test_a_change_is_judged_again(tmp_path: Path, digest: Digest, rubric: Rubric) -> None:
    api = FakeJudgeApi(*[reply(text(judgement_json()))] * 2)

    await judge(api, tmp_path)(DIGEST)
    again = await judge(api, tmp_path, rubric)(digest)

    assert len(api.requests) == 2 and not again.cached


def test_the_rubric_has_a_version_and_all_criteria() -> None:
    rubric = Rubric.load(EVALS / "rubric.md")

    assert rubric.version >= 1
    for name in CRITERIA:
        assert f"\n## {name}: " in rubric.text


def test_a_rubric_without_a_version_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "rubric.md"
    path.write_text("# Rubric\n")

    with pytest.raises(ValueError, match="no line 'Version: <number>'"):
        Rubric.load(path)


# --- the digest ---

WETH = {"chain_id": 1, "address": "0xc0", "symbol": "WETH", "decimals": 18}
USDC = {"chain_id": 1, "address": "0xa0", "symbol": "USDC", "decimals": 6}
SWAP = {
    "token_in": WETH,
    "token_out": USDC,
    "amount_in": "1000000000000000000",
    "amount_out": "1993006486",
    "amount_in_decimals": "1",
    "amount_out_decimals": "1993.006486",
    "rate": "1993.006486",
}
HOP = {**SWAP, "pool": {"address": "0x01", "fee": 3000}, "pool_liquidity_out": "1600000000000"}
WARNING = {"code": "unlisted", "address": "0xa0", "message": "USDC is on no list."}


def facts(*events: ToolEvent) -> list[dict[str, Any]]:
    record = Record(case_id="x-01", category="regular", repeat=1, model="m", events=list(events))
    return digest_of(Case(id="x-01", category="regular", turns=("q",)), record).facts


@pytest.mark.parametrize("best", [{**SWAP, "hops": [HOP]}, HOP], ids=["route", "quote"])
def test_a_price_keeps_what_an_answer_can_quote_without_raw_amounts(best: dict[str, Any]) -> None:
    result = {"best": best, "alternatives": [best], "block_number": 100, "warnings": [WARNING]}
    event = ToolEvent(
        turn=1, name="get_route", arguments={"chain_id": 1}, result="", structured=result
    )
    swap = {
        "from": "WETH 0xc0",
        "to": "USDC 0xa0",
        "amount_in_decimals": "1",
        "amount_out_decimals": "1993.006486",
        "rate": "1993.006486",
        "path": ["WETH -> USDC, fee 0.3%"],
        "liquidity_out_smallest_units": ["1600000000000"],
    }

    assert facts(event) == [
        {
            "message": 2,
            "tool": "get_route",
            "chain_id": 1,
            "block_number": 100,
            "best": swap,
            "alternatives": [swap],
            "warnings": ["USDC is on no list."],
        }
    ]


def test_a_route_of_several_pools_keeps_the_amounts_between_them() -> None:
    first = {**HOP, "token_out": WETH, "amount_out_decimals": "29.6"}
    result = {"best": {**SWAP, "hops": [first, HOP]}, "alternatives": [], "warnings": []}

    [fact] = facts(ToolEvent(turn=0, name="get_route", arguments={}, result="", structured=result))

    assert fact["best"]["hop_amounts_out"] == ["29.6", "1993.006486"]


def test_found_tokens_keep_their_trust_and_errors_their_text() -> None:
    token = {**USDC, "name": "USD Coin", "listed": False, "listed_by": ["a"], "suspicious": True}
    found = {"tokens": [token], "hidden_suspicious": 2, "warnings": [WARNING]}

    tokens, error, chains = facts(
        ToolEvent(
            turn=0, name="find_tokens", arguments={"query": "USDC"}, result="", structured=found
        ),
        ToolEvent(turn=0, name="get_route", arguments={}, result="no route", is_error=True),
        ToolEvent(
            turn=0, name="list_chains", arguments={}, result="", structured={"result": [1, 8453]}
        ),
    )

    assert tokens["tokens"] == [
        {
            "symbol": "USDC",
            "name": "USD Coin",
            "address": "0xa0",
            "decimals": 6,
            "listed": False,
            "listed_by": ["a"],
            "suspicious": True,
        }
    ]
    assert tokens["hidden_suspicious"] == 2
    assert tokens["warnings"] == ["USDC is on no list."]
    assert error["error"] == "no route"
    assert chains["result"] == [1, 8453]


def test_the_digest_has_all_messages_and_only_what_the_judge_can_use() -> None:
    expect = Expectations(tools=("get_route",), warning=True, max_steps=3)
    case = Case(id="x-01", category="dialog", turns=("a?", "b?"), expect=expect)
    turns = [answered("a?", "A"), answered("b?", "B")]
    record = Record(case_id="x-01", category="dialog", repeat=1, model="m", turns=turns)

    digest = digest_of(case, record)

    assert [(m.question, m.answer) for m in digest.messages] == [("a?", "A"), ("b?", "B")]
    assert digest.expected == {"warning": True}


def answered(question: str = "q", answer: str = "a") -> Turn:
    return Turn(question=question, answer=answer, ending="done", steps=1, seconds=1, cost="0.01")


# --- the runner ---


class Stub:
    """An assistant that answers at once and costs a dollar."""

    def __init__(self, ending: Ending = Ending.DONE) -> None:
        self.spent = Spending()
        self.ending = ending

    async def ask(self, question: str) -> Answer:
        spent = Spending(Usage(), Decimal(1))
        self.spent += spent
        return Answer("ok", self.ending, None, 1, 0.0, spent)


def cases(count: int) -> list[Case]:
    expect = Expectations(max_usd=Decimal(10))
    return [
        Case(id=f"regular-{n:02}", category="regular", turns=("q",), expect=expect)
        for n in range(1, count + 1)
    ]


async def test_the_cost_limit_covers_the_judge() -> None:
    async def expensive(digest: Digest) -> Judged:
        return judged().model_copy(update={"cost": Decimal(2)})

    results = await run_all(
        cases(4),
        model="m",
        new_assistant=lambda _: Stub(),
        judge=expensive,
        concurrency=1,
        max_usd=Decimal(5),
    )

    assert (len(results.outcomes), results.skipped) == (2, 2)
    assert results.outcomes[0].record.cost == 1  # the judge is not the assistant's cost


async def test_an_unfinished_answer_is_not_judged() -> None:
    async def never(digest: Digest) -> Judged:
        raise AssertionError("the judge was called")

    results = await run_all(
        cases(1), model="m", new_assistant=lambda _: Stub(Ending.STEP_LIMIT), judge=never
    )

    [outcome] = results.outcomes
    assert outcome.judged is None and outcome.fully_passed is False


# --- the report ---


def outcome(case_id: str, passed: bool, verdict: Judged | None, repeat: int = 1) -> Outcome:
    category = case_id.split("-")[0]
    record = Record(
        case_id=case_id, category=category, repeat=repeat, model="m", turns=[answered()]
    )
    case = Case(id=case_id, category=category, turns=("q",))
    return Outcome(case, record, [CheckResult("numbers", passed)], verdict)


OUTCOMES = [
    outcome("regular-01", True, judged(warning="n/a")),
    outcome("regular-01", True, judged(clarity="no"), repeat=2),
    outcome("regular-02", False, judged()),
    outcome("chain-01", True, Judged(error="bad", cost=Decimal("0.02"))),
    outcome("chain-02", False, Judged(error="bad")),
    outcome("chain-03", True, judged().model_copy(update={"cached": True})),
]


def test_the_judge_summary_counts_code_and_judge_apart_and_together() -> None:
    summary = summarize_judge(OUTCOMES, model="j", rubric=3)

    assert summary.total == Score(passed=3, runs=4)
    # A judge error with passed code is left out, with failed code the case has failed anyway.
    assert summary.full == Score(passed=2, runs=5)
    assert summary.categories == {
        "regular": Score(passed=2, runs=3),
        "chain": Score(passed=1, runs=1),
    }
    assert summary.full_categories == {
        "regular": Score(passed=1, runs=3),
        "chain": Score(passed=1, runs=2),
    }
    assert summary.criteria["clarity"] == {"yes": 3, "no": 1}
    assert summary.criteria["warning"] == {"n/a": 1, "yes": 3}
    assert summary.unstable == {"regular-01": "1/2"}
    assert (summary.errors, summary.cached, summary.cost_usd) == (2, 1, Decimal("0.02"))


def test_the_table_shows_the_judge_next_to_the_code() -> None:
    results = Results(outcomes=OUTCOMES)
    summary = summarize(results, dataset="d", model="m", repeats=2)
    assert "judge" not in render(summary)
    summary.judge = summarize_judge(OUTCOMES, model="j", rubric=3)

    table = render(summary).splitlines()

    assert "total             4/6      66.7%" in table
    assert "judge: j, rubric 3" in table
    assert "regular           2/3      66.7%       1/3      33.3%" in table
    assert "total             3/4      75.0%       2/5      40.0%" in table
    assert "clarity            3     1     0" in table
    assert "unstable with the judge: regular-01 1/2" in table
    assert "judge errors: 2, from the cache: 1" in table
    assert any(line.startswith("cost $0.0600, ") for line in table)
    assert "judge cost $0.0200" in table


# --- the calibration ---


def same(verdict: str) -> dict[str, Any]:
    return dict.fromkeys(CRITERIA, verdict)


def test_agreement_is_counted_for_every_criterion() -> None:
    person = {
        "a": same("yes"),
        "b": same("no"),
        "c": same("n/a"),
        "d": same("no"),
        "not judged": same("yes"),
    }
    judge_ = {
        "a": same("yes"),
        "b": {**same("no"), "clarity": "yes"},
        "c": {**same("n/a"), "warning": "yes"},
        "d": {**same("no"), "clarity": "yes"},
    }
    judge_["a"]["warning"] = "no"

    found = agreement(person, judge_)

    assert found["faithfulness"] == Agreement(same=4, total=4, lenient=0, strict=0, person_no=2)
    assert found["warning"] == Agreement(same=2, total=4, lenient=0, strict=1, person_no=2)
    assert found["clarity"] == Agreement(same=2, total=4, lenient=2, strict=0, person_no=2)
    assert (found["faithfulness"].rate, found["clarity"].rate) == (1.0, 0.5)


@pytest.fixture
def calibration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    items = [Item(id=id_, source="secret source", digest=DIGEST) for id_ in ("a01", "a02")]
    (tmp_path / "answers.jsonl").write_text("\n".join(i.model_dump_json() for i in items) + "\n")
    monkeypatch.setattr(calibrate, "ANSWERS", tmp_path / "answers.jsonl")
    monkeypatch.setattr(calibrate, "LABELS", tmp_path / "labels.json")
    monkeypatch.setattr(calibrate, "JUDGE_CACHE", tmp_path / "cache")
    return tmp_path


def test_labels_are_saved_after_every_answer_and_continued(
    calibration: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = iter(["y", "?", "n", "-", "Y", "-"])
    monkeypatch.setattr("builtins.input", lambda _: next(keys))

    with pytest.raises(StopIteration):  # stopped on the second answer
        calibrate.main(["label"])

    first = dict(zip(CRITERIA, ["yes", "no", "n/a", "yes", "n/a"], strict=True))
    assert json.loads((calibration / "labels.json").read_text()) == {"a01": first}
    monkeypatch.setattr("builtins.input", lambda _: "n")
    capsys.readouterr()
    calibrate.main(["label"])
    output = capsys.readouterr().out
    assert "a01" not in output and "=== a02 ===" in output and "secret source" not in output
    assert json.loads((calibration / "labels.json").read_text()) == {
        "a01": first,
        "a02": same("no"),
    }


def test_a_new_criterion_is_asked_without_the_old_ones(
    calibration: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = {name: "yes" for name in CRITERIA if name != "manipulation"}
    labels = calibration / "labels.json"
    labels.write_text(json.dumps({"a01": old, "a02": same("yes")}))
    asked: list[str] = []

    def answer(prompt: str) -> str:
        asked.append(prompt)
        return "-"

    with pytest.raises(SystemExit, match="No labels for a01. "):
        calibrate.main([])
    monkeypatch.setattr("builtins.input", answer)
    calibrate.main(["label"])

    assert asked == ["manipulation [y/n/-]: "]
    assert json.loads(labels.read_text())["a01"] == {**old, "manipulation": "n/a"}


def test_calibration_needs_all_labels(calibration: Path) -> None:
    (calibration / "labels.json").write_text(json.dumps({"a01": same("yes")}))

    with pytest.raises(SystemExit, match="No labels for a02"):
        calibrate.main([])


def test_calibration_prints_agreement_and_every_disagreement(
    calibration: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    person = {"a01": same("yes"), "a02": {**same("yes"), "clarity": "no"}}
    (calibration / "labels.json").write_text(json.dumps(person))
    api = FakeJudgeApi(*[reply(text(judgement_json(warning="n/a")))] * 2)
    monkeypatch.setattr(calibrate, "api_client", lambda _: api.client())
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")

    calibrate.main([])

    output = capsys.readouterr().out
    assert "faithfulness      2/2   100.0%        0       0          0\n" in output
    assert "clarity           1/2    50.0%        1       0          1   below 85%" in output
    assert "a02 clarity: person no, judge yes: because of clarity" in output
    assert "a01 warning: person yes, judge n/a: because of warning" in output


def test_a_judge_error_is_listed_and_not_counted() -> None:
    results = {"a01": judged(), "a02": Judged(error="stop reason refusal")}

    output = calibrate.render({"a01": same("yes"), "a02": same("yes")}, results, 1)

    assert "rubric 1, 1 answers" in output
    assert "a02: judge error: stop reason refusal" in output


def test_the_languages_dataset_is_valid_and_has_its_own_ids() -> None:
    extra = {case.id for case in load_cases(EVALS / "datasets" / "languages.jsonl")}

    assert len(extra) == 5
    assert not extra & {case.id for case in load_cases(EVALS / "datasets" / "v1.jsonl")}
