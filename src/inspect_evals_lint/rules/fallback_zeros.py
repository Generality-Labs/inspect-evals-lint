"""Best-practice rule: a zero a scorer or metric falls back to carries a reason."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator

from inspect_evals_lint.context import LintContext
from inspect_evals_lint.diagnostics import Diagnostic, Finding, Outcome
from inspect_evals_lint.registry import inspect_docs, rule
from inspect_evals_lint.rules._ast import (
    column_of,
    end_line_of,
    get_call_name,
    get_decorator_name,
    parse_failures,
    parse_python_files,
)
from inspect_evals_lint.rules.scoring import ScorerCode

_ZERO_NAMES = frozenset({"INCORRECT", "NOANSWER"})
_SPREAD_NAMES = ("stderr", "std", "spread", "variance")
_SAMPLE_HINT = (
    "set reason= from the shared vocabulary (invalid_response_format, refusal, "
    "no_response) or a suitable string, or return Score.unscored(...) when the scorer "
    "had nothing to measure"
)
_METRIC_HINT = (
    "return NaN so the metric skips the sample, or record why a deliberate zero is "
    "right with # inspect-evals-lint: ignore[fallback_zero_without_reason] -- <reason>"
)


def _is_zero(node: ast.expr, names: frozenset[str]) -> bool:
    """``0``, ``0.0``, ``False``, ``INCORRECT`` or ``NOANSWER``: a value that reads as a measured zero."""
    if isinstance(node, ast.Constant):
        return (
            isinstance(node.value, (bool, int, float))
            and node.value is not True
            and node.value == 0
        )
    return isinstance(node, ast.Name) and (node.id in _ZERO_NAMES or node.id in names)


def _empty_test(node: ast.expr) -> bool:
    """A test that is true when a value is missing or empty: ``not x``, ``x is None``, ``len(x) == 0``, ``x == []``."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return True
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, op, right = node.left, node.ops[0], node.comparators[0]
        if isinstance(op, ast.Eq) and isinstance(left, ast.Call) and get_call_name(left) == "len":
            return isinstance(right, ast.Constant) and right.value == 0
        if not isinstance(op, (ast.Is, ast.Eq)):
            return False
        for value in (left, right):
            if isinstance(value, ast.Constant) and value.value in (None, "", 0, False):
                return True
            if isinstance(value, (ast.List, ast.Tuple)) and not value.elts:
                return True
            if isinstance(value, ast.Dict) and not value.keys:
                return True
    return False


def _present_test(node: ast.expr) -> bool:
    """A test that reads a value's presence: ``x``, ``x[0]``, ``obj.x`` or ``len(x)``."""
    if isinstance(node, (ast.Name, ast.Subscript, ast.Attribute)):
        return True
    return isinstance(node, ast.Call) and get_call_name(node) == "len"


def _fallback_branches(test: ast.expr) -> tuple[bool, bool]:
    """Whether the true and false branches of a test are fallback paths."""
    if _empty_test(test):
        return True, False
    return False, False


def _score_call(node: ast.expr) -> ast.Call | None:
    """The ``Score(...)`` call a returned expression is, when it is one."""
    if isinstance(node, ast.Call) and (get_call_name(node) or "").rsplit(".", 1)[-1] == "Score":
        return node
    return None


def _score_value(call: ast.Call) -> ast.expr | None:
    if call.args:
        return call.args[0]
    return next((k.value for k in call.keywords if k.arg == "value"), None)


def _has_reason(call: ast.Call) -> bool:
    return any(k.arg == "reason" for k in call.keywords)


def _fallback_returns(
    body: list[ast.stmt], fallback: bool = False
) -> Iterator[tuple[ast.Return, bool]]:
    """Returns in a body, and whether each sits on a fallback path."""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Return):
            yield node, fallback
        elif isinstance(node, ast.Try):
            yield from _fallback_returns(node.body, fallback)
            for handler in node.handlers:
                yield from _fallback_returns(handler.body, True)
            yield from _fallback_returns(node.orelse, fallback)
            yield from _fallback_returns(node.finalbody, fallback)
        elif isinstance(node, ast.If):
            true_fallback, false_fallback = _fallback_branches(node.test)
            yield from _fallback_returns(node.body, fallback or true_fallback)
            yield from _fallback_returns(node.orelse, fallback or false_fallback)
        elif isinstance(node, (ast.For, ast.While, ast.With, ast.AsyncWith)):
            yield from _fallback_returns(node.body, fallback)
            yield from _fallback_returns(getattr(node, "orelse", []), fallback)


def _metric_functions(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The ``@metric`` factories in a module, including reducers nested in one."""
    roots: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if any(get_decorator_name(d) == "metric" for d in node.decorator_list):
            roots.append(node)
    return roots


def _metric_bodies(root: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[list[ast.stmt]]:
    """The bodies of a metric factory and everything nested in it."""
    yield root.body
    for node in ast.walk(root):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is not root:
            yield node.body


def _spread_named(name: str) -> bool:
    lowered = name.lower()
    return any(word in lowered for word in _SPREAD_NAMES)


def _walk_body(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Every node in a body, at any depth."""
    for statement in body:
        yield from ast.walk(statement)


def _empty_denominator(node: ast.expr) -> bool:
    """``len(x) or 1`` used as a divisor."""
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return any(isinstance(v, ast.Call) and get_call_name(v) == "len" for v in node.values)
    return False


@rule(
    code="IEBP021",
    name="fallback_zero_without_reason",
    category="best_practices",
    scopes=("eval", "helper"),
    summary="A zero a scorer or metric falls back to is recorded as deliberate, not left to look measured",
    references=(
        inspect_docs("scoring-policy", "Scoring Policy: Malfunctions", "malfunctions"),
        inspect_docs("metrics", "Metrics: Custom Metrics", "custom-metrics"),
    ),
)
def fallback_zero_without_reason(ctx: LintContext) -> Iterable[Finding]:
    """A zero a scorer or metric falls back to is recorded as deliberate.

    ## What it does
    Flags a literal zero used as a fallback, at two levels.

    **Sample level.** In code a scorer runs, a ``return Score(value=<zero>)``
    with no ``reason=``, where the zero is ``0``, ``0.0``, ``False``,
    ``INCORRECT`` or ``NOANSWER``, and the return sits on a fallback path:
    inside an ``except`` handler, or in a branch guarded by an emptiness or
    ``None`` test (``if not x``, ``if x is None``, ``if len(x) == 0``, or the
    ``else`` of ``if x``). The normal compare-and-return path is not reported.

    **Metric level.** In a ``@metric`` factory and the functions nested in it,
    a literal ``0`` or ``0.0`` produced when a denominator is empty:
    ``x / n if n else 0.0``, ``if not values: return 0.0``, or ``len(x) or 1``
    as a divisor. Metrics whose name says they measure spread (``stderr``,
    ``std``, ``spread``, ``variance``) are exempt.

    **Known limits:** a zero reached through a derived value, a dict key or a
    name assigned earlier is not traced; the branch guard is read from its
    shape, so a test like ``if x is False`` counts as an emptiness test; and
    a helper the scorer calls is followed, but a metric's helper is not.

    ## Why is this bad?
    A fallback zero looks exactly like a measured zero. Nothing in the log says
    it was a fallback, and a metric that reports ``0.0`` for an empty
    denominator lowers the average as if the model had been measured and
    failed. A maintainer decided (UKGovernmentBEIS/inspect_evals#2601) that a
    deliberate zero should carry a reason at both levels.

    ## How to fix it
    For a scorer, set ``reason=`` from the shared vocabulary
    (``invalid_response_format``, ``refusal``, ``no_response``) or a suitable
    string, as ``BEST_PRACTICES.md`` requires for abnormal scores. When the
    scorer had nothing to measure, return ``Score.unscored(...)`` instead.

    For a metric, return ``nan`` so the metric skips the empty case and the
    count reaches the report. Where a zero is deliberate, record why with
    ``# inspect-evals-lint: ignore[fallback_zero_without_reason] -- <reason>``.
    """
    parsed_files = parse_python_files(ctx)
    yield from parse_failures(parsed_files)
    code = ScorerCode.build(ctx, parsed_files.parsed)

    found: list[Diagnostic] = []
    seen: set[tuple[str, int]] = set()
    for function in code.reached:
        names = code.constant_names(function)
        for ret, fallback in _fallback_returns(function.node.body):
            if not fallback or ret.value is None:
                continue
            call = _score_call(ret.value)
            if call is None or _has_reason(call):
                continue
            value = _score_value(call)
            if value is None or not _is_zero(value, names):
                continue
            key = (str(function.file.path), ret.lineno)
            if key in seen:
                continue
            seen.add(key)
            found.append(
                Diagnostic(
                    f"a fallback path in {function.node.name}() returns "
                    f"{ast.unparse(ret.value)} with no reason, so a malfunction reads as "
                    "a measured zero",
                    file=function.file.path,
                    line=ret.lineno,
                    end_line=end_line_of(ret),
                    column=column_of(ret),
                    severity="warning",
                    hint=_SAMPLE_HINT,
                )
            )
    for parsed in parsed_files.parsed:
        if not isinstance(parsed.tree, ast.Module):
            continue
        for root in _metric_functions(parsed.tree):
            if _spread_named(root.name):
                continue
            for body in _metric_bodies(root):
                for node in _walk_body(body):
                    if isinstance(node, ast.IfExp):
                        if _empty_test(node.test):
                            zero = node.body
                        elif _present_test(node.test):
                            zero = node.orelse
                        else:
                            zero = None
                        if isinstance(zero, ast.Constant) and _is_zero(zero, frozenset()):
                            key = (str(parsed.path), node.lineno)
                            if key not in seen:
                                seen.add(key)
                                found.append(_metric_diagnostic(parsed.path, node, root.name))
                    elif isinstance(node, ast.If) and _empty_test(node.test):
                        for inner in node.body:
                            if (
                                isinstance(inner, ast.Return)
                                and inner.value is not None
                                and isinstance(inner.value, ast.Constant)
                                and _is_zero(inner.value, frozenset())
                            ):
                                key = (str(parsed.path), inner.lineno)
                                if key not in seen:
                                    seen.add(key)
                                    found.append(_metric_diagnostic(parsed.path, inner, root.name))
                    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                        if _empty_denominator(node.right):
                            key = (str(parsed.path), node.lineno)
                            if key not in seen:
                                seen.add(key)
                                found.append(_metric_diagnostic(parsed.path, node, root.name))

    yield from sorted(found, key=lambda d: (str(d.file), d.line or 0))

    if found:
        return
    if not code.reached and not parsed_files.parsed:
        yield Outcome("skip", "No scorer or metric code found")
    else:
        yield Outcome(
            "pass",
            "No fallback zero is returned without a reason in scorer or metric code",
        )


def _metric_diagnostic(path, node, metric_name: str) -> Diagnostic:
    return Diagnostic(
        f"{metric_name}() falls back to zero when its denominator is empty, so a "
        "missing measurement reads as a measured zero",
        file=path,
        line=node.lineno,
        end_line=end_line_of(node),
        column=column_of(node),
        severity="warning",
        hint=_METRIC_HINT,
    )
