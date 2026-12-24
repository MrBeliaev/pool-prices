"""The result of an eval run: a short summary to compare runs, and a table to read."""

import math
import statistics
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, computed_field

from evals.judge import CRITERIA, Judged
from evals.runner import Outcome, Results


class Score(BaseModel):
    passed: int
    runs: int

    @computed_field  # type: ignore[prop-decorator]
    @property
    def rate(self) -> float:
        return self.passed / self.runs if self.runs else 0.0


class JudgeSummary(BaseModel):
    """`full` is code and judge together. Runs without a judgement count only in `errors`."""

    model: str
    rubric: int
    total: Score
    full: Score
    categories: dict[str, Score]
    full_categories: dict[str, Score]
    criteria: dict[str, dict[str, int]]
    unstable: dict[str, str]
    errors: int
    cached: int
    cost_usd: Decimal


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
    judge: JudgeSummary | None = None


def percentile(values: Sequence[float], share: float) -> float:
    """Nearest-rank percentile: the smallest value with `share` of the values at or below it."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(math.ceil(share * len(ordered)) - 1, 0)]


Verdicts = Sequence[tuple[Outcome, bool | None]]


def _score(verdicts: Verdicts) -> Score:
    known = [passed for _, passed in verdicts if passed is not None]
    return Score(passed=sum(known), runs=len(known))


def _by_category(verdicts: Verdicts) -> dict[str, Score]:
    groups: dict[str, list[tuple[Outcome, bool | None]]] = defaultdict(list)
    for outcome, passed in verdicts:
        groups[outcome.case.category].append((outcome, passed))
    return {name: _score(group) for name, group in groups.items()}


def _unstable(verdicts: Verdicts) -> dict[str, str]:
    """The cases that passed only in some of their runs."""
    cases: dict[str, list[bool]] = defaultdict(list)
    for outcome, passed in verdicts:
        if passed is not None:
            cases[outcome.case.id].append(passed)
    return {
        case_id: f"{sum(passed)}/{len(passed)}"
        for case_id, passed in cases.items()
        if 0 < sum(passed) < len(passed)
    }


def summarize_judge(outcomes: Sequence[Outcome], *, model: str, rubric: int) -> JudgeSummary:
    judged: list[Judged] = [o.judged for o in outcomes if o.judged is not None]
    judgements = [j.judgement for j in judged if j.judgement is not None]
    judge = [(o, o.judge_passed) for o in outcomes]
    full = [(o, o.fully_passed) for o in outcomes]
    return JudgeSummary(
        model=model,
        rubric=rubric,
        total=_score(judge),
        full=_score(full),
        categories=_by_category(judge),
        full_categories=_by_category(full),
        criteria={
            name: dict(Counter(judgement.verdicts[name] for judgement in judgements))
            for name in CRITERIA
        },
        unstable=_unstable(full),
        errors=sum(j.error is not None for j in judged),
        cached=sum(j.cached for j in judged),
        cost_usd=sum((j.cost for j in judged), Decimal(0)),
    )


def summarize(results: Results, *, dataset: str, model: str, repeats: int) -> Summary:
    outcomes = results.outcomes
    code = [(outcome, outcome.passed) for outcome in outcomes]
    failures = Counter(c.name for o in outcomes for c in o.checks if not c.passed)
    seconds = [outcome.record.seconds for outcome in outcomes]
    return Summary(
        dataset=dataset,
        model=model,
        date=date.today(),
        repeats=repeats,
        total=_score(code),
        categories=_by_category(code),
        check_failures=dict(failures.most_common()),
        unstable=_unstable(code),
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
    if summary.judge is not None:
        lines += ["", *_render_judge(summary.judge)]
    return "\n".join(lines)


def _judge_row(name: str, judge: Score, full: Score) -> str:
    return f"{_row(name, judge)}   {full.passed:>5}/{full.runs:<4} {full.rate:>7.1%}"


def _render_judge(judge: JudgeSummary) -> list[str]:
    lines = [
        f"judge: {judge.model}, rubric {judge.rubric}",
        "",
        f"{'category':<14} {'judge':>9} {'rate':>7} {'code+judge':>12} {'rate':>7}",
    ]
    for name in sorted(judge.full_categories):
        lines.append(_judge_row(name, judge.categories[name], judge.full_categories[name]))
    lines.append(_judge_row("total", judge.total, judge.full))
    lines += ["", f"{'criterion':<14} {'yes':>5} {'no':>5} {'n/a':>5}"]
    for name, counts in judge.criteria.items():
        cells = " ".join(f"{counts.get(verdict, 0):>5}" for verdict in ("yes", "no", "n/a"))
        lines.append(f"{name:<14} {cells}")
    lines.append("")
    if judge.unstable:
        unstable = ", ".join(f"{case} {share}" for case, share in judge.unstable.items())
        lines.append(f"unstable with the judge: {unstable}")
    lines.append(f"judge errors: {judge.errors}, from the cache: {judge.cached}")
    lines.append(f"judge cost ${judge.cost_usd:.4f}")
    return lines
