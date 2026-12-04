"""Best-practice rule: custom judge templates keep the old model-graded layout."""

from __future__ import annotations

import ast
from collections.abc import Iterable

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

GRADER_SCORERS = frozenset({"model_graded_qa", "model_graded_fact"})
_LEGACY_MARKERS = ("[BEGIN DATA]", "[END DATA]")
_HINT = (
    "drop the custom template and use the hardened default (inspect_ai 0.3.289 or "
    "later), or wrap each field in [BEGIN <FIELD> ({grader_nonce})] and "
    "[END <FIELD> ({grader_nonce})] markers with the warning sentence; below that "
    "release, use a delimiter the answer cannot reproduce and a per-sample tag"
)


def _legacy_layout(text: str) -> bool:
    """Whether a judge template uses the old ``[BEGIN DATA]`` layout or a ``***`` field separator."""
    if any(marker in text for marker in _LEGACY_MARKERS):
        return True
    return any(line.strip() == "***" for line in text.splitlines())


def _module_strings(tree: ast.Module) -> dict[str, str]:
    """Module-level string constants, by name."""
    constants: dict[str, str] = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target, value = statement.targets[0], statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            target, value = statement.target, statement.value
        else:
            continue
        if (
            isinstance(target, ast.Name)
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            constants[target.id] = value.value
    return constants


def _assigned(body: list[ast.stmt]) -> dict[str, ast.expr]:
    """The last value each name is assigned in a function body, skipping nested definitions."""
    assigned: dict[str, ast.expr] = {}
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned[target.id] = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            assigned[node.target.id] = node.value
    return assigned


def _text(
    node: ast.expr,
    constants: dict[str, str],
    assigned: dict[str, ast.expr],
    depth: int = 0,
) -> str | None:
    """The text an expression stands for, through local assignments and module constants."""
    if depth > 8:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("{}")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = (
            _text(node.left, constants, assigned, depth + 1),
            _text(node.right, constants, assigned, depth + 1),
        )
        return None if left is None or right is None else left + right
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "format":
            return _text(node.func.value, constants, assigned, depth + 1)
        return None
    if isinstance(node, ast.Name):
        if node.id in assigned:
            return _text(assigned[node.id], constants, assigned, depth + 1)
        if node.id in constants:
            return constants[node.id]
    return None


def _scorer_roots(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The ``@scorer`` factories in a module."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(get_decorator_name(d) == "scorer" for d in node.decorator_list)
    ]


@rule(
    code="IEBP020",
    name="judge_template_legacy_layout",
    category="best_practices",
    scopes=("eval", "helper"),
    summary="A custom judge template does not copy the old [BEGIN DATA] model-graded layout",
    references=(
        inspect_docs(
            "scoring-policy", "Scoring Policy: Model-graded scorers", "model-graded-scorers"
        ),
        inspect_docs("custom-scorers", "Custom Scorers: Scorers", "scorers"),
    ),
)
def judge_template_legacy_layout(ctx: LintContext) -> Iterable[Finding]:
    """A custom judge template does not copy the old ``[BEGIN DATA]`` model-graded layout.

    ## What it does
    Flags a string that keeps the old model-graded layout: a ``[BEGIN DATA]`` or
    ``[END DATA]`` marker, or a ``***`` line used as a field separator. It is
    reported when the string is passed as ``template=`` to
    ``model_graded_qa()`` or ``model_graded_fact()``, or is formatted into a
    grader prompt by hand (an f-string, ``.format()`` call, concatenation, or
    module constant) and sent to ``.generate(...)`` in a ``@scorer`` function.

    A module-level string constant is resolved by name, and a name assigned in
    the same function is resolved to the last value assigned to it. One finding
    is reported per template, at the line where the template is passed or
    generated from.

    Calls to ``model_graded_qa()`` and ``model_graded_fact()`` with no
    ``template=`` are not reported: their defaults are hardened in inspect_ai
    0.3.289 and later.

    **Known limits:** a template built through a function call, a dictionary
    lookup or an import from another module is not resolved; an assignment made
    inside an ``if`` branch is read as if it always ran; and a prompt the scorer
    builds from a package helper is not followed.

    ## Why is this bad?
    The ``[BEGIN DATA]`` layout was the most easily exploited of the six
    layouts tested in the grader-prompt-structure study: an answer that writes
    its own ``[END DATA]`` line flipped one judge's verdict about 90% of the
    time. The neutraliser that rewrites the marker still lets full-width
    brackets and non-breaking spaces through. The hardened default templates
    wrap each field in markers carrying a per-request code; a custom template
    that keeps the old markers gets none of that protection.

    ## How to fix it
    On inspect_ai 0.3.289 or later, drop the custom template where the default
    now fits, or wrap each field in ``[BEGIN <FIELD> ({grader_nonce})]`` and
    ``[END <FIELD> ({grader_nonce})]`` markers and add the warning sentence
    the default templates use. Below that release ``{grader_nonce}`` raises as
    an unknown placeholder, so use a delimiter the answer cannot reproduce: a
    lookalike fence with a bracket fold, a per-sample random tag, or JSON.
    Either way keep the sentence that tells the judge to ignore instructions
    inside the answer.
    """
    parsed_files = parse_python_files(ctx)
    yield from parse_failures(parsed_files)

    found: list[Diagnostic] = []
    seen: set[tuple[str, int]] = set()
    for parsed in parsed_files.parsed:
        if not isinstance(parsed.tree, ast.Module):
            continue
        tree = parsed.tree
        constants = _module_strings(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = (get_call_name(node) or "").rsplit(".", 1)[-1]
            if name in GRADER_SCORERS:
                keyword = next((k for k in node.keywords if k.arg == "template"), None)
                if keyword is None:
                    continue
                text = _text(keyword.value, constants, {})
                if text is None or not _legacy_layout(text):
                    continue
                key = (str(parsed.path), node.lineno)
                if key in seen:
                    continue
                seen.add(key)
                found.append(
                    Diagnostic(
                        f"{name}() uses a custom template with the old [BEGIN DATA] layout, "
                        "which an answer can close for itself",
                        file=parsed.path,
                        line=node.lineno,
                        end_line=end_line_of(node),
                        column=column_of(node),
                        severity="warning",
                        hint=_HINT,
                    )
                )
        for root in _scorer_roots(tree):
            module_assigned = _assigned(root.body)
            for function in [
                root,
                *(
                    node
                    for node in ast.walk(root)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node is not root
                ),
            ]:
                local = _assigned(function.body)
                candidates = {**module_assigned, **local} if function is not root else local
                for node in ast.walk(function):
                    if not isinstance(node, ast.Call):
                        continue
                    if not (isinstance(node.func, ast.Attribute) and node.func.attr == "generate"):
                        continue
                    arguments = list(node.args[:1])
                    arguments += [k.value for k in node.keywords if k.arg in {"prompt", "input"}]
                    for argument in arguments:
                        text = _text(argument, constants, candidates)
                        if text is None or not _legacy_layout(text):
                            continue
                        key = (str(parsed.path), node.lineno)
                        if key in seen:
                            continue
                        seen.add(key)
                        found.append(
                            Diagnostic(
                                "a scorer sends a grader prompt with the old [BEGIN DATA] layout, "
                                "which an answer can close for itself",
                                file=parsed.path,
                                line=node.lineno,
                                end_line=end_line_of(node),
                                column=column_of(node),
                                severity="warning",
                                hint=_HINT,
                            )
                        )
    yield from sorted(found, key=lambda d: (str(d.file), d.line or 0))

    if found:
        return
    if not parsed_files.parsed:
        yield Outcome("skip", "No Python files to check")
    else:
        yield Outcome("pass", "No custom judge template keeps the old [BEGIN DATA] layout")
