"""Rules for fallback zeros: a deliberate zero carries a reason, at sample and metric level."""

from pathlib import Path

from inspect_evals_lint.rules.fallback_zeros import fallback_zero_without_reason
from tests.conftest import context_for, write


def _run(tmp_path: Path, source: str):
    package = tmp_path / "my_eval"
    write(package / "__init__.py", "")
    write(package / "scorer.py", source)
    return list(fallback_zero_without_reason(context_for(package)))


def _diagnostics(results):
    return [r for r in results if hasattr(r, "status") and hasattr(r, "message")]


class TestSampleLevel:
    def test_zero_in_an_except_handler_warns(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import INCORRECT, Score, scorer

@scorer(metrics=[])
def graded():
    async def score(state, target):
        try:
            return Score(value=extract(state))
        except ValueError:
            return Score(value=INCORRECT)
    return score
""",
        )
        (d,) = _diagnostics(results)
        assert d.status == "warn"
        assert "no reason" in d.message

    def test_zero_in_an_emptiness_branch_warns(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import Score, scorer

@scorer(metrics=[])
def graded():
    async def score(state, target):
        if not state.output.completion:
            return Score(value=0.0)
        return Score(value=1.0)
    return score
""",
        )
        (d,) = _diagnostics(results)
        assert d.status == "warn"

    def test_zero_with_a_reason_passes(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import INCORRECT, Score, scorer

@scorer(metrics=[])
def graded():
    async def score(state, target):
        try:
            return Score(value=extract(state))
        except ValueError:
            return Score(value=INCORRECT, reason="invalid_response_format")
    return score
""",
        )
        assert [r.status for r in results] == ["pass"]

    def test_compare_and_return_is_not_a_fallback(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import INCORRECT, Score, scorer

@scorer(metrics=[])
def graded():
    async def score(state, target):
        if state.output.completion == target.text:
            return Score(value=1.0)
        return Score(value=INCORRECT)
    return score
""",
        )
        assert [r.status for r in results] == ["pass"]


class TestMetricLevel:
    def test_empty_denominator_branch_warns(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import metric

@metric
def empty_mean():
    def inner(scores):
        if not scores:
            return 0.0
        return sum(scores) / len(scores)
    return inner
""",
        )
        (d,) = _diagnostics(results)
        assert d.status == "warn"
        assert "denominator is empty" in d.message

    def test_ternary_fallback_warns(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import metric

@metric
def ratio():
    def inner(scores):
        return scores[0] / scores[1] if scores[1] else 0.0
    return inner
""",
        )
        (d,) = _diagnostics(results)
        assert d.status == "warn"

    def test_len_or_one_divisor_warns(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import metric

@metric
def average():
    def inner(scores):
        return sum(scores) / (len(scores) or 1)
    return inner
""",
        )
        (d,) = _diagnostics(results)
        assert d.status == "warn"

    def test_spread_metric_is_exempt(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import metric

@metric
def stderr_of_scores():
    def inner(scores):
        if not scores:
            return 0.0
        return 1.0
    return inner
""",
        )
        assert [r.status for r in results] == ["pass"]

    def test_normal_metric_passes(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import metric

@metric
def mean_score():
    def inner(scores):
        return sum(scores) / len(scores)
    return inner
""",
        )
        assert [r.status for r in results] == ["pass"]
