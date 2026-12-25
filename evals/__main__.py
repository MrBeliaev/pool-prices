"""make eval: runs the dataset against the real model in the frozen environment."""

import argparse
import asyncio
import os
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from evals.calibrate import EVALS, JUDGE_CACHE, RUBRIC
from evals.dataset import Case, Category, DatasetError, load_cases
from evals.environment import frozen_environment
from evals.judge import JUDGE_MODEL, Judge, Rubric
from evals.record import Recorder
from evals.report import Summary, render, summarize, summarize_judge
from evals.runner import Outcome, run_all, write_record
from pool_prices.assistant.agent import Agent
from pool_prices.assistant.cli import api_client, limits
from pool_prices.assistant.pricing import ModelPrices, UnknownModelError, prices_of
from pool_prices.assistant.session import open_session, stdio_server
from pool_prices.assistant.settings import AssistantSettings
from pool_prices.observability import configure_logging

DATASET = EVALS / "datasets" / "v1.jsonl"
RUNS = EVALS / "runs"
BASELINE = EVALS / "baseline.json"


class EvalSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EVAL_", env_file=".env", extra="ignore")

    database_url: str


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="make eval", description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--repeats", type=int, default=1, help="runs of every case")
    parser.add_argument("--model", help="default: ASSISTANT_MODEL")
    parser.add_argument("--category", action="append", choices=list(Category), default=[])
    parser.add_argument("--case", action="append", default=[], help="a case id")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--max-usd", type=Decimal, default=Decimal(5), help="for the whole run")
    parser.add_argument("--no-judge", action="store_true", help="only the checks by code")
    parser.add_argument("--save-baseline", action="store_true", help=f"write {BASELINE.name}")
    return parser.parse_args(argv)


def select(cases: list[Case], categories: list[str], ids: list[str]) -> list[Case]:
    return [
        case
        for case in cases
        if (not categories or case.category in categories) and (not ids or case.id in ids)
    ]


def progress(outcome: Outcome) -> str:
    record = outcome.record
    failed = [check.name for check in outcome.checks if not check.passed]
    if outcome.judged is not None and outcome.judged.judgement is not None:
        verdicts = outcome.judged.judgement.verdicts
        failed += [f"judge:{name}" for name, verdict in verdicts.items() if verdict == "no"]
    verdict = f"FAIL {', '.join(failed)}" if failed else "pass"
    if outcome.judged is not None and outcome.judged.error is not None:
        verdict += " (judge error)"
    return (
        f"{outcome.case.id}.{record.repeat}: {verdict} "
        f"({record.steps} steps, {record.seconds:.1f} s, ${record.cost:.4f})"
    )


async def evaluate(
    args: argparse.Namespace,
    settings: AssistantSettings,
    dsn: str,
    cases: list[Case],
    model: str,
    prices: ModelPrices,
) -> Summary:
    rubric = Rubric.load(RUBRIC)
    directory = RUNS / datetime.now().strftime("%Y-%m-%d_%H%M%S")
    directory.mkdir(parents=True)
    with (directory / "server.log").open("w") as server_log:
        async with frozen_environment(dsn) as environment:
            env = {"PATH": os.environ["PATH"], **environment.server_env}
            async with (
                api_client(settings) as client,
                open_session(
                    lambda: stdio_server(env, server_log, cwd=directory),
                    timeout_seconds=settings.tool_timeout_seconds,
                ) as session,
            ):

                def new_assistant(recorder: Recorder) -> Agent:
                    return Agent(
                        client,
                        session,
                        recorder,
                        model=model,
                        prices=prices,
                        limits=limits(settings),
                        prompt_cache=settings.prompt_cache,
                    )

                def done(outcome: Outcome) -> None:
                    write_record(directory, outcome)
                    print(progress(outcome), flush=True)

                judge = Judge(
                    client, rubric, JUDGE_CACHE, prices=prices_of(JUDGE_MODEL, settings.prices)
                )

                results = await run_all(
                    cases,
                    model=model,
                    new_assistant=new_assistant,
                    judge=None if args.no_judge else judge,
                    repeats=args.repeats,
                    concurrency=args.concurrency,
                    max_usd=args.max_usd,
                    on_done=done,
                )
    summary = summarize(results, dataset=args.dataset.name, model=model, repeats=args.repeats)
    if not args.no_judge:
        summary.judge = summarize_judge(results.outcomes, model=JUDGE_MODEL, rubric=rubric.version)
    (directory / "summary.json").write_text(summary.model_dump_json(indent=2) + "\n")
    print(f"\nruns: {directory}")
    return summary


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    configure_logging("WARNING", json_format=False)
    try:
        settings = AssistantSettings()
    except ValidationError:
        sys.exit("Missing or invalid settings: ANTHROPIC_API_KEY or ASSISTANT_*")
    try:
        dsn = EvalSettings().database_url
    except ValidationError:
        sys.exit("Set EVAL_DATABASE_URL: the eval makes its own schema in that database.")
    model = args.model or settings.model
    try:
        prices = prices_of(model, settings.prices)
        cases = select(load_cases(args.dataset), args.category, args.case)
    except (UnknownModelError, DatasetError) as error:
        sys.exit(f"Error: {error}")
    if not cases:
        sys.exit("No cases match the filters.")
    summary = asyncio.run(evaluate(args, settings, dsn, cases, model, prices))
    baseline = Summary.model_validate_json(BASELINE.read_text()) if BASELINE.exists() else None
    if baseline is not None and baseline.dataset != summary.dataset:
        baseline = None
    print(render(summary, baseline))
    if args.save_baseline:
        BASELINE.write_text(summary.model_dump_json(indent=2) + "\n")
        print(f"saved as the baseline: {BASELINE}")


if __name__ == "__main__":
    main()
