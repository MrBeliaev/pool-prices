"""Runs the cases through the agent: in parallel, within a dollar limit, every run recorded."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel

from evals.checks import CheckResult, evaluate
from evals.dataset import Case
from evals.digest import Digest, digest_of
from evals.judge import Judged
from evals.record import Record, Recorder, Turn
from pool_prices.assistant.agent import Answer, Ending
from pool_prices.assistant.pricing import Spending


class Assistant(Protocol):
    @property
    def spent(self) -> Spending: ...

    async def ask(self, question: str) -> Answer: ...


NewAssistant = Callable[[Recorder], Assistant]
JudgeRun = Callable[[Digest], Awaitable[Judged]]


@dataclass(frozen=True, slots=True)
class Outcome:
    case: Case
    record: Record
    checks: list[CheckResult]
    judged: Judged | None = None

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)

    @property
    def judge_passed(self) -> bool | None:
        """None when there is no judgement: the judge is off, failed, or had no answer to read."""
        if self.judged is None or self.judged.judgement is None:
            return None
        return self.judged.judgement.passed

    @property
    def fully_passed(self) -> bool | None:
        """Both code and judge. None when code passed and there is no judgement."""
        return self.judge_passed if self.passed else False


@dataclass(slots=True)
class Results:
    outcomes: list[Outcome] = field(default_factory=list)
    skipped: int = 0


async def run_case(case: Case, repeat: int, model: str, new_assistant: NewAssistant) -> Record:
    """All turns of a case in one conversation. A turn that did not finish ends the case."""
    recorder = Recorder()
    assistant = new_assistant(recorder)
    record = Record(case_id=case.id, category=case.category, repeat=repeat, model=model)
    for number, question in enumerate(case.turns):
        recorder.start_turn(number)
        spent, started = assistant.spent.cost, time.monotonic()
        try:
            answer = await assistant.ask(question)
        except Exception as error:
            record.turns.append(
                Turn(
                    question=question,
                    answer=recorder.text,
                    ending="error",
                    steps=0,
                    seconds=time.monotonic() - started,
                    cost=assistant.spent.cost - spent,
                    error=f"{type(error).__name__}: {error}",
                )
            )
            break
        record.turns.append(
            Turn(
                question=question,
                answer=answer.text,
                ending=answer.ending,
                steps=answer.steps,
                seconds=answer.seconds,
                cost=answer.spent.cost,
            )
        )
        if answer.ending is not Ending.DONE:
            break
    record.events = recorder.events
    return record


async def run_all(
    cases: Sequence[Case],
    *,
    model: str,
    new_assistant: NewAssistant,
    judge: JudgeRun | None = None,
    repeats: int = 1,
    concurrency: int = 4,
    max_usd: Decimal = Decimal(5),
    on_done: Callable[[Outcome], None] = lambda _: None,
) -> Results:
    """Every case `repeats` times. Once `max_usd` is spent, runs that have not started are
    skipped; the runs in progress finish, so the total can be a little higher. The limit covers
    the assistant and the judge together."""
    results = Results()
    limit = asyncio.Semaphore(concurrency)
    spent = Decimal(0)

    async def run_one(case: Case, repeat: int) -> None:
        nonlocal spent
        async with limit:
            if spent >= max_usd:
                results.skipped += 1
                return
            record = await run_case(case, repeat, model, new_assistant)
            spent += record.cost
            judged = None
            if judge is not None and record.turns[-1].ending == Ending.DONE:
                judged = await judge(digest_of(case, record))
                spent += judged.cost
        outcome = Outcome(case, record, evaluate(record, case.expect), judged)
        results.outcomes.append(outcome)
        on_done(outcome)

    async with asyncio.TaskGroup() as group:
        for repeat in range(1, repeats + 1):
            for case in cases:
                group.create_task(run_one(case, repeat))
    order = {case.id: index for index, case in enumerate(cases)}
    results.outcomes.sort(key=lambda o: (order[o.case.id], o.record.repeat))
    return results


class RunFile(BaseModel):
    passed: bool
    checks: dict[str, str]
    judge: Judged | None = None
    record: Record


def write_record(directory: Path, outcome: Outcome) -> Path:
    """The full run with its checks, to read when a case fails."""
    path = directory / f"{outcome.case.id}.{outcome.record.repeat}.json"
    run = RunFile(
        passed=outcome.passed,
        checks={check.name: check.reason or "ok" for check in outcome.checks},
        judge=outcome.judged,
        record=outcome.record,
    )
    path.write_text(run.model_dump_json(indent=2) + "\n")
    return path
