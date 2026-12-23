"""The result of an eval run: a short summary to compare runs, and a table to read."""

import math
import statistics
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, computed_field

from evals.runner import Results


class Score(BaseModel):
    passed: int
    runs: int

    @computed_field  # type: ignore[prop-decorator]
    @property
    def rate(self) -> float:
        return self.passed / self.runs if self.runs else 0.0


class Summary(BaseModel):
    dataset: str
    model: str
    date: date
    repeats: int
    total: Score
    categories: dict[str, Score]
    check_failures: dict[str, int]
    unstable: dict[str, str]
    skipped: int
    cost_usd: Decimal
    mean_steps: float
    median_seconds: float
    p95_seconds: float


def percentile(values: Sequence[float], share: float) -> float:
    """Nearest-rank percentile: the smallest value with `share` of the values at or below it."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(math.ceil(share * len(ordered)) - 1, 0)]


def summarize(results: Results, *, dataset: str, model: str, repeats: int) -> Summary:
    outcomes = results.outcomes
    categories: dict[str, list[bool]] = defaultdict(list)
    by_case: dict[str, list[bool]] = defaultdict(list)
    for outcome in outcomes:
        categories[outcome.case.category].append(outcome.passed)
        by_case[outcome.case.id].append(outcome.passed)
    failures = Counter(c.name for o in outcomes for c in o.checks if not c.passed)
    seconds = [outcome.record.seconds for outcome in outcomes]
    return Summary(
        dataset=dataset,
        model=model,
        date=date.today(),
        repeats=repeats,
        total=Score(passed=sum(o.passed for o in outcomes), runs=len(outcomes)),
        categories={
            name: Score(passed=sum(passed), runs=len(passed)) for name, passed in categories.items()
        },
        check_failures=dict(failures.most_common()),
        unstable={
            case_id: f"{sum(passed)}/{len(passed)}"
            for case_id, passed in by_case.items()
            if 0 < sum(passed) < len(passed)
        },
        skipped=results.skipped,
        cost_usd=sum((o.record.cost for o in outcomes), Decimal(0)),
        mean_steps=statistics.fmean(o.record.steps for o in outcomes) if outcomes else 0.0,
        median_seconds=statistics.median(seconds) if seconds else 0.0,
        p95_seconds=percentile(seconds, 0.95),
    )


def _row(name: str, score: Score) -> str:
    return f"{name:<14} {score.passed:>4}/{score.runs:<4} {score.rate:>7.1%}"


def render(summary: Summary, baseline: Summary | None = None) -> str:
    lines = [
        f"{summary.dataset}, {summary.model}, {summary.repeats} repeat(s)",
        "",
        f"{'category':<14} {'passed':>9} {'rate':>7}",
    ]
    lines += [_row(name, score) for name, score in sorted(summary.categories.items())]
    total = _row("total", summary.total)
    if baseline is not None:
        change = (summary.total.rate - baseline.total.rate) * 100
        total += f"   baseline {baseline.total.rate:.1%} ({baseline.model}, {baseline.date})"
        total += f", {change:+.1f} points"
    lines += [total, ""]
    failures = ", ".join(f"{name} {count}" for name, count in summary.check_failures.items())
    lines.append(f"failed checks: {failures or 'none'}")
    if summary.unstable:
        unstable = ", ".join(f"{case} {share}" for case, share in summary.unstable.items())
        lines.append(f"unstable: {unstable}")
    if summary.skipped:
        lines.append(f"skipped after the cost limit: {summary.skipped}")
    lines.append(
        f"cost ${summary.cost_usd:.4f}, {summary.mean_steps:.1f} steps on average, "
        f"time median {summary.median_seconds:.1f} s, p95 {summary.p95_seconds:.1f} s"
    )
    return "\n".join(lines)
