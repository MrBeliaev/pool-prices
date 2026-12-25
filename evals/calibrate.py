"""make calibrate: compares the judge with the labels of a person on the same answers.

`label` asks for the labels first, one answer at a time, without showing the judge's opinion.
"""

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, TypeAdapter, ValidationError

from evals.digest import Digest
from evals.judge import CRITERIA, JUDGE_MODEL, Judge, Judged, Rubric, Verdict
from pool_prices.assistant.cli import api_client
from pool_prices.assistant.pricing import prices_of
from pool_prices.assistant.settings import AssistantSettings
from pool_prices.observability import configure_logging

EVALS = Path(__file__).parent
ANSWERS = EVALS / "calibration" / "answers.jsonl"
LABELS = EVALS / "calibration" / "labels.json"
RUBRIC = EVALS / "rubric.md"
JUDGE_CACHE = EVALS / "judge_cache"
ENOUGH = 0.85
CONCURRENCY = 4
KEYS: dict[str, Verdict] = {"y": "yes", "n": "no", "-": "n/a"}

Labels = dict[str, dict[str, Verdict]]
LABELS_FILE = TypeAdapter(Labels)


class Item(BaseModel):
    id: str
    source: str
    digest: Digest


@dataclass(frozen=True, slots=True)
class Agreement:
    """`lenient`: the judge said yes to a person's no. `strict`: the other way round."""

    same: int
    total: int
    lenient: int
    strict: int
    person_no: int

    @property
    def rate(self) -> float:
        return self.same / self.total if self.total else 0.0


def agreement(labels: Labels, judged: Labels) -> dict[str, Agreement]:
    """For every criterion, over the answers that both have scored."""
    result = {}
    for name in CRITERIA:
        pairs = [(labels[id_][name], judged[id_][name]) for id_ in judged if id_ in labels]
        result[name] = Agreement(
            same=sum(person == judge for person, judge in pairs),
            total=len(pairs),
            lenient=pairs.count(("no", "yes")),
            strict=pairs.count(("yes", "no")),
            person_no=sum(person == "no" for person, _ in pairs),
        )
    return result


def load_items(path: Path) -> list[Item]:
    return [Item.model_validate_json(line) for line in path.read_text().splitlines() if line]


def load_labels(path: Path) -> Labels:
    return LABELS_FILE.validate_json(path.read_text()) if path.exists() else {}


def show(item: Item) -> str:
    """Without `source`: it can tell what is wrong with the answer."""
    lines = [f"\n=== {item.id} ===", "facts:"]
    lines += [f"  {json.dumps(fact, ensure_ascii=False)}" for fact in item.digest.facts]
    for message in item.digest.messages:
        lines += ["", f"Q: {message.question}", f"A: {message.answer}"]
    return "\n".join(lines)


def label(items: Sequence[Item], path: Path) -> None:
    """Asks only for what is missing, and saves after every answer: the work can be continued."""
    labels = load_labels(path)
    for item in items:
        known = labels.get(item.id, {})
        missing = [name for name in CRITERIA if name not in known]
        if not missing:
            continue
        print(show(item), "\n")
        labels[item.id] = {**known, **{name: _ask(name) for name in missing}}
        path.write_text(json.dumps(labels, indent=2) + "\n")
    print(f"\nlabels: {len(labels)} of {len(items)}, {path}")


def _ask(criterion: str) -> Verdict:
    while True:
        key = input(f"{criterion} [y/n/-]: ").strip().lower()
        if key in KEYS:
            return KEYS[key]


async def judge_all(items: Sequence[Item], settings: AssistantSettings) -> dict[str, Judged]:
    limit = asyncio.Semaphore(CONCURRENCY)
    async with api_client(settings) as client:
        prices = prices_of(JUDGE_MODEL, settings.prices)
        judge = Judge(client, Rubric.load(RUBRIC), JUDGE_CACHE, prices=prices)

        async def one(item: Item) -> Judged:
            async with limit:
                return await judge(item.digest)

        results = await asyncio.gather(*(one(item) for item in items))
    return {item.id: judged for item, judged in zip(items, results, strict=True)}


def render(labels: Labels, results: Mapping[str, Judged], rubric: int) -> str:
    judgements = {id_: j.judgement for id_, j in results.items() if j.judgement is not None}
    judged = {id_: judgement.verdicts for id_, judgement in judgements.items()}
    lines = [
        f"judge: {JUDGE_MODEL}, rubric {rubric}, {len(judged)} answers",
        "",
        f"{'criterion':<14} {'same':>7} {'rate':>7} {'lenient':>8} {'strict':>7} {'person no':>10}",
    ]
    for name, found in agreement(labels, judged).items():
        mark = "" if found.rate >= ENOUGH else f"   below {ENOUGH:.0%}"
        lines.append(
            f"{name:<14} {found.same:>4}/{found.total:<2} {found.rate:>7.1%} "
            f"{found.lenient:>8} {found.strict:>7} {found.person_no:>10}{mark}"
        )
    lines += ["", "disagreements:"]
    for id_, judgement in judgements.items():
        for name, verdict in judgement.verdicts.items():
            if (person := labels[id_][name]) != verdict:
                reason = getattr(judgement, name).reason
                lines.append(f"  {id_} {name}: person {person}, judge {verdict}: {reason}")
    lines += [f"  {id_}: judge error: {j.error}" for id_, j in results.items() if j.error]
    cost = sum((judged.cost for judged in results.values()), Decimal(0))
    lines += ["", f"judge cost ${cost:.4f}"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="make calibrate", description=__doc__)
    parser.add_argument("action", nargs="?", choices=["label", "judge"], default="judge")
    action = parser.parse_args(argv).action
    configure_logging("WARNING", json_format=False)
    items = load_items(ANSWERS)
    if action == "label":
        label(items, LABELS)
        return
    labels = load_labels(LABELS)
    if missing := [item.id for item in items if set(CRITERIA) - set(labels.get(item.id, {}))]:
        sys.exit(f"No labels for {', '.join(missing)}. Run: make calibrate ARGS=label")
    try:
        settings = AssistantSettings()
    except ValidationError:
        sys.exit("Missing or invalid settings: ANTHROPIC_API_KEY or ASSISTANT_*")
    results = asyncio.run(judge_all(items, settings))
    print(render(labels, results, Rubric.load(RUBRIC).version))


if __name__ == "__main__":
    main()
