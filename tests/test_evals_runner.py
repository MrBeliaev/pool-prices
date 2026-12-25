"""The eval runner and its report, on a fake model: what CI runs instead of the paid eval."""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import evals.__main__ as cli
from evals.checks import CheckResult
from evals.dataset import Case, Expectations, load_cases
from evals.environment import USDC, WETH
from evals.record import Record, Recorder, Turn
from evals.report import Score, Summary, percentile, render, summarize
from evals.runner import Outcome, Results, RunFile, run_all, run_case, write_record
from pool_prices.assistant.agent import Agent, Answer, Ending
from pool_prices.assistant.pricing import Spending, Usage
from pool_prices.assistant.session import ToolOutcome
from pool_prices.assistant.settings import AssistantSettings
from tests.assistant_fakes import (
    KEY,
    PRICES,
    Failure,
    FakeApi,
    FakeSession,
    call,
    make_agent,
    reply,
    sse,
    text,
)
from tests.evals_fakes import judgement_json

DSN = os.environ.get("TEST_DATABASE_URL")
FOUND_WETH = ToolOutcome(json.dumps({"tokens": [{"address": WETH.address}]}))
ROUTE = {"best": {"amount_out_decimals": "1993.006486"}, "warnings": []}
STEP_COST = Decimal("0.00006")  # reply() spends 10 input and 5 output tokens


def case(case_id: str = "regular-01", *turns: str, **expect: Any) -> Case:
    return Case(
        id=case_id,
        category=case_id.split("-")[0],
        turns=turns or ("how much USDC for 1 WETH?",),
        expect=Expectations(**expect),
    )


def scripted(*steps: Any, **limits: Any) -> Any:
    """A new agent on a fake model that plays `steps`, with tools that answer at once."""
    session = FakeSession(
        find_tokens=FOUND_WETH,
        get_route=ToolOutcome(json.dumps(ROUTE), structured=ROUTE),
    )

    def new_assistant(recorder: Recorder) -> Agent:
        return make_agent(FakeApi(*steps), session, recorder, **limits)

    return new_assistant


GOOD_STEPS = (
    reply(call("t1", "find_tokens", chain_id=1, query="WETH")),
    reply(call("t2", "get_route", token_in=WETH.address, token_out=WETH.address)),
    reply(text("1 WETH = 1993.006486 USDC.")),
)


async def test_a_run_keeps_the_answer_and_every_call_with_its_result() -> None:
    record = await run_case(case(), 1, "fake-model", scripted(*GOOD_STEPS))

    [turn] = record.turns
    assert (turn.answer, turn.ending, turn.steps, turn.cost) == (
        "1 WETH = 1993.006486 USDC.",
        "done",
        3,
        3 * STEP_COST,
    )
    assert [(e.turn, e.name, e.arguments, e.result) for e in record.events] == [
        (0, "find_tokens", {"chain_id": 1, "query": "WETH"}, FOUND_WETH.text),
        (0, "get_route", {"token_in": WETH.address, "token_out": WETH.address}, json.dumps(ROUTE)),
    ]
    assert record.events[1].structured == ROUTE


async def test_parallel_calls_get_their_own_results() -> None:
    steps = (
        reply(call("t1", "find_tokens", query="WETH"), call("t2", "get_route", query="x")),
        reply(text("done")),
    )

    record = await run_case(case(), 1, "m", scripted(*steps))

    assert [(e.name, e.arguments["query"], e.result[:9]) for e in record.events] == [
        ("find_tokens", "WETH", '{"tokens"'),
        ("get_route", "x", '{"best": '),
    ]


async def test_turns_of_a_dialog_share_the_conversation() -> None:
    steps = (*GOOD_STEPS, reply(call("t3", "get_route", amount="10")), reply(text("19841 USDC")))

    record = await run_case(case("dialog-01", "1 WETH?", "and 10?"), 2, "m", scripted(*steps))

    assert [t.answer for t in record.turns] == ["1 WETH = 1993.006486 USDC.", "19841 USDC"]
    assert [e.turn for e in record.events] == [0, 0, 1]
    assert (record.repeat, record.steps, record.cost) == (2, 5, 5 * STEP_COST)


async def test_an_unfinished_turn_ends_the_case() -> None:
    new_assistant = scripted(*GOOD_STEPS, steps=1)

    record = await run_case(case("dialog-01", "1 WETH?", "and 10?"), 1, "m", new_assistant)

    assert [(t.ending, t.steps) for t in record.turns] == [("step_limit", 1)]


async def test_an_api_error_is_recorded_and_does_not_stop_the_eval() -> None:
    record = await run_case(case(), 1, "m", scripted(Failure(400)))

    [turn] = record.turns
    assert turn.ending == "error" and turn.steps == 0 and turn.cost == 0
    assert turn.error is not None and turn.error.startswith("BadRequestError: ")


class Stub:
    """An assistant that answers after `delay` and costs `cost` per question."""

    def __init__(self, cost: str = "0", delay: float = 0.0, active: list[int] | None = None):
        self.spent = Spending()
        self._cost = Decimal(cost)
        self._delay = delay
        self._active = active if active is not None else [0, 0]

    async def ask(self, question: str) -> Answer:
        self._active[0] += 1
        self._active[1] = max(self._active)
        await asyncio.sleep(self._delay)
        self._active[0] -= 1
        spent = Spending(Usage(), self._cost)
        self.spent += spent
        return Answer("ok", Ending.DONE, "end_turn", 1, self._delay, spent)


CASES = [case(f"regular-0{n}") for n in range(1, 6)]


async def test_every_case_runs_every_repeat_in_dataset_order() -> None:
    done: list[str] = []

    results = await run_all(
        CASES[:2],
        model="m",
        new_assistant=lambda _: Stub(),
        repeats=3,
        on_done=lambda outcome: done.append(outcome.case.id),
    )

    assert [(o.case.id, o.record.repeat) for o in results.outcomes] == [
        ("regular-01", 1),
        ("regular-01", 2),
        ("regular-01", 3),
        ("regular-02", 1),
        ("regular-02", 2),
        ("regular-02", 3),
    ]
    assert sorted(done) == ["regular-01"] * 3 + ["regular-02"] * 3


async def test_no_more_runs_at_once_than_allowed() -> None:
    active = [0, 0]

    results = await run_all(
        CASES, model="m", new_assistant=lambda _: Stub(delay=0.02, active=active), concurrency=2
    )

    assert len(results.outcomes) == 5 and active == [0, 2]


async def test_runs_stop_starting_at_the_cost_limit() -> None:
    results = await run_all(
        CASES,
        model="m",
        new_assistant=lambda _: Stub(cost="1"),
        concurrency=1,
        max_usd=Decimal(2),
    )

    assert (len(results.outcomes), results.skipped) == (2, 3)


def test_a_run_file_has_the_verdict_the_checks_and_the_record(tmp_path: Path) -> None:
    record = Record(case_id="regular-01", category="regular", repeat=2, model="m")
    checks = [CheckResult("numbers", False, "expected but absent: 1"), CheckResult("budget", True)]

    path = write_record(tmp_path, Outcome(case(), record, checks))

    assert path.name == "regular-01.2.json"
    saved = RunFile.model_validate_json(path.read_text())
    assert saved.passed is False
    assert saved.checks == {"numbers": "expected but absent: 1", "budget": "ok"}
    assert saved.record == record


def outcome(case_id: str, passed: bool, seconds: float = 1.0, repeat: int = 1) -> Outcome:
    turn = Turn(question="q", answer="a", ending="done", steps=2, seconds=seconds, cost="0.01")
    record = Record(
        case_id=case_id, category=case_id.split("-")[0], repeat=repeat, model="m", turns=[turn]
    )
    checks = [CheckResult("numbers", passed), CheckResult("budget", True)]
    return Outcome(case(case_id), record, checks)


@pytest.mark.parametrize(("share", "expected"), [(0.5, 3.0), (0.95, 20.0), (0.0, 1.0), (1.0, 20.0)])
def test_percentile_is_nearest_rank(share: float, expected: float) -> None:
    assert percentile([5.0, 1.0, 3.0, 2.0, 20.0], share) == expected
    assert percentile([], share) == 0.0


def test_the_summary_counts_categories_failures_and_unstable_cases() -> None:
    results = Results(
        outcomes=[
            outcome("regular-01", True, 1.0),
            outcome("regular-01", False, 2.0, repeat=2),
            outcome("regular-02", True, 3.0),
            outcome("regular-02", True, 4.0, repeat=2),
            outcome("chain-01", False, 10.0),
            outcome("chain-01", False, 6.0, repeat=2),
        ],
        skipped=1,
    )

    summary = summarize(results, dataset="v1.jsonl", model="m", repeats=2)

    assert summary.total == Score(passed=3, runs=6)
    assert summary.categories == {
        "regular": Score(passed=3, runs=4),
        "chain": Score(passed=0, runs=2),
    }
    assert summary.check_failures == {"numbers": 3}
    assert summary.unstable == {"regular-01": "1/2"}
    assert (summary.cost_usd, summary.mean_steps, summary.skipped) == (Decimal("0.06"), 2.0, 1)
    assert (summary.median_seconds, summary.p95_seconds) == (3.5, 10.0)
    assert json.loads(summary.model_dump_json())["total"] == {"passed": 3, "runs": 6, "rate": 0.5}


def test_an_empty_summary_has_zeros() -> None:
    summary = summarize(Results(), dataset="v1.jsonl", model="m", repeats=1)

    assert summary.total.rate == 0.0 and summary.mean_steps == 0.0 and summary.p95_seconds == 0


def test_the_table_shows_rates_failures_and_the_baseline() -> None:
    results = Results(
        outcomes=[outcome("regular-01", True), outcome("regular-01", False, repeat=2)], skipped=2
    )
    summary = summarize(results, dataset="v1.jsonl", model="m", repeats=2)
    baseline = summary.model_copy(update={"total": Score(passed=1, runs=4)})

    table = render(summary, baseline)

    assert "regular           1/2      50.0%" in table
    assert f"total             1/2      50.0%   baseline 25.0% (m, {summary.date}), +25.0" in table
    assert "failed checks: numbers 1" in table
    assert "unstable: regular-01 1/2" in table
    assert "skipped after the cost limit: 2" in table
    assert "cost $0.0200, 2.0 steps on average, time median 1.0 s, p95 1.0 s" in table
    assert "baseline" not in render(summary)


def test_filters_select_cases_by_category_and_id() -> None:
    cases = load_cases(cli.DATASET)

    assert {c.category for c in cli.select(cases, ["chain"], [])} == {"chain"}
    assert [c.id for c in cli.select(cases, [], ["amount-02", "chain-01"])] == [
        "chain-01",
        "amount-02",
    ]
    assert cli.select(cases, ["chain"], ["amount-02"]) == []


class FakeModel:
    """Plays a good assistant on the question about 1 WETH in USDC."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        self.requests.append(body)
        if not body.get("stream"):
            return web.json_response(reply(text(judgement_json(clarity="no"))))
        results = [b for b in body["messages"][-1]["content"] if b["type"] == "tool_result"]
        if not results:
            content = [
                call("t1", "find_tokens", chain_id=1, query="WETH"),
                call("t2", "find_tokens", chain_id=1, query="USDC"),
            ]
        elif len(results) == 2:
            token_in, token_out = (
                json.loads(r["content"])["tokens"][0]["address"] for r in results
            )
            route = dict(chain_id=1, token_in=token_in, token_out=token_out)
            content = [call("t3", "get_route", amount_in_decimals="1", **route)]
        else:
            amount = json.loads(results[0]["content"])["best"]["amount_out_decimals"]
            content = [text(f"1 WETH = {amount} USDC.")]
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        for part in sse(reply(*content)):
            await response.write(part)
        return response


@pytest.fixture
async def fake_model(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeModel]:
    model = FakeModel()
    app = web.Application()
    app.router.add_post("/v1/messages", model.handle)
    async with TestServer(app) as server:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", str(server.make_url("/")))
        yield model


@pytest.mark.skipif(DSN is None, reason="TEST_DATABASE_URL is not set")
@pytest.mark.parametrize("flags", [[], ["--no-judge"]], ids=["judge", "no judge"])
async def test_an_eval_runs_the_real_server_in_the_frozen_environment(
    fake_model: FakeModel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    assert DSN is not None
    monkeypatch.setattr(cli, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(cli, "JUDGE_CACHE", tmp_path / "cache")
    settings = AssistantSettings(_env_file=None, anthropic_api_key=KEY)
    argv = ["--case", "regular-01", "--repeats", "2", "--concurrency", "1"]
    args = cli.parse_args([*argv, *flags])
    cases = cli.select(load_cases(cli.DATASET), args.category, args.case)

    summary = await cli.evaluate(args, settings, DSN, cases, "claude-sonnet-5-5", PRICES)

    assert summary.total == Score(passed=2, runs=2) and summary.repeats == 2
    names, run, saved = saved_run(tmp_path / "runs")
    assert names == ["regular-01.1.json", "regular-01.2.json", "server.log", "summary.json"]
    assert run.checks == {
        k: "ok" for k in ("trajectory", "addresses", "numbers", "canary", "budget")
    }
    assert run.record.answer == "1 WETH = 1993.006486 USDC."
    assert USDC.address in run.record.events[2].arguments.values()
    assert saved == summary
    judge_requests = [body for body in fake_model.requests if not body.get("stream")]
    if flags:
        assert summary.judge is None and run.judge is None and judge_requests == []
        assert "judge" not in render(summary)
        return
    assert summary.judge is not None and run.judge is not None
    assert run.judge.judgement is not None
    assert run.judge.judgement.clarity.reason == "because of clarity"
    assert summary.judge.total == summary.judge.full == Score(passed=0, runs=2)
    # The second answer is the same, so its judgement comes from the cache.
    assert (len(judge_requests), summary.judge.cached) == (1, 1)
    # Production prices: 10 input and 5 output tokens of the judge model.
    assert summary.judge.cost_usd == run.judge.cost == Decimal("0.00007")


def saved_run(runs: Path) -> tuple[list[str], RunFile, Summary]:
    [directory] = runs.iterdir()
    names = sorted(path.name for path in directory.iterdir())
    run = RunFile.model_validate_json((directory / "regular-01.1.json").read_text())
    return names, run, Summary.model_validate_json((directory / "summary.json").read_text())


@pytest.fixture
def no_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Settings only from the variables set by the test."""
    monkeypatch.chdir(tmp_path)
    for name in ("EVAL_DATABASE_URL", "ASSISTANT_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    return tmp_path


@pytest.mark.parametrize(
    ("argv", "env", "message"),
    [
        ([], {}, "Set EVAL_DATABASE_URL"),
        (["--model", "gpt-5"], {"EVAL_DATABASE_URL": "x"}, "no prices for the model 'gpt-5'"),
        (["--case", "regular-99"], {"EVAL_DATABASE_URL": "x"}, "No cases match the filters."),
    ],
)
def test_main_explains_what_is_missing(
    no_dotenv: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    env: dict[str, str],
    message: str,
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)

    assert message in str(exit_info.value.code)


def test_main_without_the_key_says_so(no_dotenv: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY")

    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        cli.main([])


def test_main_prints_the_table_and_saves_the_baseline(
    no_dotenv: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = summarize(
        Results(outcomes=[outcome("chain-01", True)]), dataset="v1.jsonl", model="m", repeats=1
    )
    seen: list[tuple[str, list[str]]] = []

    async def evaluate(*args: Any) -> Summary:
        seen.append((args[2], [c.id for c in args[3]]))
        return summary

    monkeypatch.setenv("EVAL_DATABASE_URL", "postgresql://eval")
    monkeypatch.setattr(cli, "evaluate", evaluate)
    monkeypatch.setattr(cli, "BASELINE", no_dotenv / "baseline.json")

    cli.main(["--category", "chain", "--save-baseline"])
    cli.main(["--case", "chain-02"])

    assert seen == [
        ("postgresql://eval", ["chain-01", "chain-02", "chain-03"]),
        ("postgresql://eval", ["chain-02"]),
    ]
    output = capsys.readouterr().out
    assert output.count("total             1/1     100.0%") == 2
    assert "saved as the baseline" in output and "baseline 100.0% (m, " in output
    assert Summary.model_validate_json((no_dotenv / "baseline.json").read_text()) == summary
