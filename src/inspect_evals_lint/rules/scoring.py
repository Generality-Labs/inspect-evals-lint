"""Scoring rules: what a scorer does when its grader or sandbox fails.

The rules here read the code a scorer runs: every ``@scorer`` function, the
functions nested in it, and the package functions they call, followed to any
depth. A call is followed when its target can be read from the source: a
function defined in an enclosing scope or at the top of the file, or a
function imported from another module of the package, directly, as an
attribute of an imported module, or through a re-export. ``@tool`` functions
are not followed.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from inspect_evals_lint.context import LintContext
from inspect_evals_lint.diagnostics import Diagnostic, Finding, Outcome, Severity
from inspect_evals_lint.registry import inspect_docs, rule
from inspect_evals_lint.rules._ast import (
    ParsedFile,
    column_of,
    end_line_of,
    get_call_name,
    get_decorator_name,
    parse_failures,
    parse_python_files,
)
from inspect_evals_lint.rules.host_code import FunctionNode, scope_nodes

Module = tuple[str, ...]
"""A module's path within the package: ``("core", "scorer")`` for ``core/scorer.py``, ``("core",)`` for ``core/__init__.py``."""

Binding = tuple[Literal["function", "module"], Module, str]
"""What an import binds a name to: a function, as its module and name, or a package module, with an empty name."""


def _is_decorated(fn: FunctionNode, name: str) -> bool:
    return any(get_decorator_name(d) == name for d in fn.decorator_list)


def _functions_in(body: list[ast.stmt]) -> dict[str, FunctionNode]:
    """The functions a body defines, by name, without entering nested bodies."""
    return {
        node.name: node
        for node in scope_nodes(body)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _module_of(path: Path, package: Path) -> tuple[Module, bool]:
    """The module a file holds within the package, and whether it is a package's ``__init__.py``."""
    parts = path.relative_to(package).with_suffix("").parts
    if parts[-1] == "__init__":
        return parts[:-1], True
    return parts, False


@dataclass
class PackageFunction:
    """A function in the package, with its file and the definitions enclosing it, outermost first."""

    node: FunctionNode
    file: ParsedFile
    module: Module
    enclosing: tuple[FunctionNode | ast.ClassDef, ...]

    @property
    def scopes(self) -> list[FunctionNode]:
        """The function and the functions enclosing it, innermost first."""
        chain = [d for d in (*self.enclosing, self.node) if not isinstance(d, ast.ClassDef)]
        return list(reversed(chain))


def _locals(fn: FunctionNode) -> frozenset[str]:
    """The names a function binds other than by ``def`` or import: its parameters and assignments."""
    args = fn.args
    bound = {
        a.arg
        for a in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
        if a is not None
    }
    declared: set[str] = set()
    for node in scope_nodes(fn.body):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            declared.update(node.names)
    return frozenset(bound - declared)


def _module_names(tree: ast.Module) -> frozenset[str]:
    """The names a module binds at its top level by assignment or import."""
    names: set[str] = set()
    for node in scope_nodes(tree.body):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
    return frozenset(names)


@dataclass
class ScorerCode:
    """The functions of a package that run when one of its scorers does."""

    root: Module
    """The package's import path, split: ``("inspect_evals", "agieval")``."""
    functions: dict[int, PackageFunction] = field(default_factory=dict)
    """Every function in the package, by ``id`` of its node."""
    reached: list[PackageFunction] = field(default_factory=list)
    """The functions a scorer runs, in the order they were found."""
    calls: dict[int, list[tuple[PackageFunction, ast.Call]]] = field(default_factory=dict)
    """For each reached function, by ``id`` of its node, the calls to it in reached code and their callers."""
    modules: dict[Module, ast.Module] = field(default_factory=dict)
    packages: set[Module] = field(default_factory=set)
    _defined: dict[int, dict[str, FunctionNode]] = field(default_factory=dict)
    _imported: dict[int, dict[str, Binding]] = field(default_factory=dict)
    _bound: dict[int, frozenset[str]] = field(default_factory=dict)

    @classmethod
    def build(cls, ctx: LintContext, files: list[ParsedFile]) -> ScorerCode:
        code = cls(tuple(ctx.config.module_name(ctx.name).split(".")))
        for parsed in files:
            if not isinstance(parsed.tree, ast.Module):
                continue
            module, is_package = _module_of(parsed.path, ctx.path)
            code.modules[module] = parsed.tree
            if is_package:
                code.packages.add(module)
            code._index(parsed, module, parsed.tree.body, ())
        pending = [f for f in code.functions.values() if _is_decorated(f.node, "scorer")]
        seen: set[int] = set()
        while pending:
            function = pending.pop()
            if id(function.node) in seen or _is_decorated(function.node, "tool"):
                continue
            seen.add(id(function.node))
            code.reached.append(function)
            for nested in code.defined(function.node.body).values():
                pending.append(code.functions[id(nested)])
            for node in scope_nodes(function.node.body):
                if isinstance(node, ast.Call):
                    callee = code.callee(node, function)
                    if callee is not None:
                        code.calls.setdefault(id(callee.node), []).append((function, node))
                        pending.append(callee)
        return code

    def _index(
        self,
        parsed: ParsedFile,
        module: Module,
        body: list[ast.stmt],
        enclosing: tuple[FunctionNode | ast.ClassDef, ...],
    ) -> None:
        for node in scope_nodes(body):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions[id(node)] = PackageFunction(node, parsed, module, enclosing)
                self._index(parsed, module, node.body, (*enclosing, node))
            elif isinstance(node, ast.ClassDef):
                self._index(parsed, module, node.body, (*enclosing, node))

    def defined(self, body: list[ast.stmt]) -> dict[str, FunctionNode]:
        """The functions a body defines, by name, without entering nested bodies."""
        key = id(body)
        if key not in self._defined:
            self._defined[key] = _functions_in(body)
        return self._defined[key]

    def bound(self, fn: FunctionNode) -> frozenset[str]:
        """The names ``fn`` binds by parameter or assignment."""
        key = id(fn)
        if key not in self._bound:
            self._bound[key] = _locals(fn)
        return self._bound[key]

    def constant_names(self, function: PackageFunction) -> frozenset[str]:
        """The names that hold module-level or imported values inside ``function``."""
        local: set[str] = set()
        for fn in function.scopes:
            local |= self.bound(fn)
        return _module_names(self.modules[function.module]) - local

    def callee(self, call: ast.Call, caller: PackageFunction) -> PackageFunction | None:
        """The package function ``call`` runs, when it can be read from the source."""
        func = call.func
        if isinstance(func, ast.Name):
            binding = self._name_binding(func.id, caller)
            if isinstance(binding, ast.AST):
                return self.functions.get(id(binding))
            return self._resolve(binding, set()) if binding is not None else None
        if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)):
            return None
        binding = self._name_binding(func.value.id, caller)
        if isinstance(binding, tuple) and binding[0] == "module":
            return self._resolve(("function", binding[1], func.attr), set())
        return None

    def _name_binding(self, name: str, caller: PackageFunction) -> FunctionNode | Binding | None:
        """What ``name`` refers to in ``caller``: a function defined in a scope it sees, or a package import.

        A parameter or assignment in an enclosing function hides anything further out.
        """
        for fn in caller.scopes:
            found = self.defined(fn.body).get(name) or self._imports(fn.body, caller.module).get(
                name
            )
            if found is not None:
                return found
            if name in self.bound(fn):
                return None
        tree = self.modules[caller.module]
        return self.defined(tree.body).get(name) or self._imports(tree.body, caller.module).get(
            name
        )

    def _imports(self, body: list[ast.stmt], module: Module) -> dict[str, Binding]:
        """The package functions and modules a body's imports bind, by local name."""
        key = id(body)
        if key in self._imported:
            return self._imported[key]
        bound: dict[str, Binding] = {}
        for node in scope_nodes(body):
            if isinstance(node, ast.ImportFrom):
                base = self._import_base(node, module)
                if base is None:
                    continue
                for alias in node.names:
                    submodule = (*base, alias.name)
                    bound[alias.asname or alias.name] = (
                        ("module", submodule, "")
                        if submodule in self.modules
                        else ("function", base, alias.name)
                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    inner = self._within_package(tuple(alias.name.split(".")))
                    if alias.asname and inner is not None and inner in self.modules:
                        bound[alias.asname] = ("module", inner, "")
        self._imported[key] = bound
        return bound

    def _import_base(self, node: ast.ImportFrom, module: Module) -> Module | None:
        """The package module a ``from ... import`` reads from; None when it is outside the package."""
        named = tuple(node.module.split(".")) if node.module else ()
        if node.level == 0:
            return self._within_package(named)
        package = module if module in self.packages else module[:-1]
        up = node.level - 1
        if up > len(package):
            return None
        return (*package[: len(package) - up], *named)

    def _within_package(self, parts: Module) -> Module | None:
        if parts[: len(self.root)] != self.root:
            return None
        return parts[len(self.root) :]

    def _resolve(self, binding: Binding, seen: set[Binding]) -> PackageFunction | None:
        """The function an import names, followed through re-exports in other package modules."""
        kind, module, name = binding
        tree = self.modules.get(module)
        if kind != "function" or tree is None or binding in seen:
            return None
        seen.add(binding)
        defined = self.defined(tree.body).get(name)
        if defined is not None:
            return self.functions.get(id(defined))
        imported = self._imports(tree.body, module).get(name)
        return self._resolve(imported, seen) if imported is not None else None


# scorer_failure_scored

Arm = Literal["grader", "sandbox"]
"""What the ``try`` guards: a grader model call, or a sandbox ``exec()`` or ``read_file()``."""

_SANDBOX_METHODS = frozenset({"exec", "read_file"})
_GRADER_WORDS = ("judge", "grader")
_BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})


def _named_for_grader(name: str) -> bool:
    """``judge``, ``grader``, or a name ending in ``_judge`` or ``_grader``, such as ``ask_judge``."""
    return name.lower().rsplit("_", 1)[-1] in _GRADER_WORDS


def _direct_arm(call: ast.Call) -> Arm | None:
    """The arm an awaited call belongs to by its name, for a call the package does not define."""
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr == "generate":
        return "grader"
    if isinstance(func, ast.Attribute) and func.attr in _SANDBOX_METHODS:
        return "sandbox"
    if _named_for_grader(get_call_name(call) or ""):
        return "grader"
    return None


def _swallows(statement: ast.Try | ast.TryStar) -> bool:
    """Whether a ``try`` has a broad handler that does not raise, so nothing its body raises gets out."""
    return any(_is_broad(h) and not _has_raise(h) for h in statement.handlers)


def _awaited_calls(body: list[ast.stmt]) -> Iterable[ast.Call]:
    """The calls a body awaits whose errors can get out of it: those not inside a ``try`` that swallows them."""
    caught = frozenset(
        id(statement)
        for node in scope_nodes(body)
        if isinstance(node, (ast.Try, ast.TryStar)) and _swallows(node)
        for statement in node.body
    )
    for node in scope_nodes(body, caught):
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            yield node.value


def _worse(a: Arm | None, b: Arm | None) -> Arm | None:
    return "grader" if "grader" in (a, b) else a or b


class _Arms:
    """What each ``try`` body and package function awaits, following package calls to any depth."""

    def __init__(self, code: ScorerCode) -> None:
        self.code = code
        self._steps: dict[int, tuple[Arm | None, list[PackageFunction]]] = {}
        self._functions: dict[int, Arm | None] = {}

    def of_body(self, body: list[ast.stmt], caller: PackageFunction) -> Arm | None:
        arm: Arm | None = None
        for call in _awaited_calls(body):
            callee = self.code.callee(call, caller)
            arm = _worse(arm, self.of_function(callee) if callee else _direct_arm(call))
            if arm == "grader":
                break
        return arm

    def _step(self, function: PackageFunction) -> tuple[Arm | None, list[PackageFunction]]:
        """What a function awaits itself, and the package functions it awaits."""
        key = id(function.node)
        if key not in self._steps:
            arm: Arm | None = None
            callees: list[PackageFunction] = []
            for call in _awaited_calls(function.node.body):
                callee = self.code.callee(call, function)
                if callee is None:
                    arm = _worse(arm, _direct_arm(call))
                else:
                    callees.append(callee)
            self._steps[key] = (arm, callees)
        return self._steps[key]

    def of_function(self, function: PackageFunction) -> Arm | None:
        """The worst arm among everything ``function`` awaits, walked without recursion."""
        key = id(function.node)
        if key in self._functions:
            return self._functions[key]
        arm: Arm | None = None
        seen = {key}
        pending = [function]
        while pending and arm != "grader":
            current = pending.pop()
            if id(current.node) in self._functions:
                arm = _worse(arm, self._functions[id(current.node)])
                continue
            direct, callees = self._step(current)
            arm = _worse(arm, direct)
            for callee in callees:
                if id(callee.node) not in seen:
                    seen.add(id(callee.node))
                    pending.append(callee)
        self._functions[key] = arm
        return arm


def _is_broad(handler: ast.ExceptHandler) -> bool:
    """``except:``, ``except Exception`` or ``except BaseException``, alone or in a tuple."""
    if handler.type is None:
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(
        (isinstance(t, ast.Name) and t.id in _BROAD_EXCEPTIONS)
        or (isinstance(t, ast.Attribute) and t.attr in _BROAD_EXCEPTIONS)
        for t in types
    )


def _is_constant(node: ast.expr, names: frozenset[str]) -> bool:
    """A value fixed in the source: a number, a bool, ``None``, ``""``, or an upper-case module-level or imported name such as ``INCORRECT``.

    ``NAME.copy()`` of such a name counts too. ``names`` holds the module-level and imported names visible here.
    """
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    if isinstance(node, ast.Constant):
        return node.value is None or node.value == "" or isinstance(node.value, (bool, int, float))
    if _is_nan(node):
        return True
    if (
        isinstance(node, ast.Call)
        and not node.args
        and not node.keywords
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "copy"
    ):
        node = node.func.value
    return isinstance(node, ast.Name) and node.id.isupper() and node.id in names


def _is_nan(node: ast.expr) -> bool:
    """``float("nan")``, ``math.nan`` or ``np.nan``."""
    if isinstance(node, ast.Call) and get_call_name(node) == "float" and len(node.args) == 1:
        arg = node.args[0]
        return (
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
            and arg.value.lower() == "nan"
        )
    return isinstance(node, ast.Attribute) and node.attr == "nan"


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _is_falsy(node: ast.expr) -> bool:
    """``None``, ``""``, ``0`` or ``False``: the values a ``not name`` test reads as a sentinel."""
    return isinstance(node, ast.Constant) and (
        node.value is None or node.value == "" or node.value == 0
    )


def _is_unscored(node: ast.expr) -> bool:
    """``Score.unscored(...)``."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "unscored"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "Score"
    )


def _holds_verdict(node: ast.expr) -> bool:
    """A dict literal with a bool, a number or NaN among its values: ``{"criteria_met": False, ...}``."""
    return isinstance(node, ast.Dict) and any(
        (isinstance(v, ast.Constant) and isinstance(v.value, (bool, int, float))) or _is_nan(v)
        for v in node.values
    )


def _score_value(node: ast.expr) -> ast.expr | None:
    """The value a ``Score(...)`` call is given, when ``node`` is one."""
    if not (isinstance(node, ast.Call) and get_call_name(node) == "Score"):
        return None
    if node.args:
        return node.args[0]
    return next((k.value for k in node.keywords if k.arg == "value"), None)


def _constant_text(node: ast.expr, names: frozenset[str]) -> str | None:
    """How a message shows a result fixed in the source: ``0.0``, ``(False, ...)``, ``{...}``, ``Score(value=INCORRECT)``, ``Score.unscored(...)``; None for anything else."""
    if _is_unscored(node):
        return "Score.unscored(...)"
    if isinstance(node, ast.Tuple):
        if node.elts and _is_constant(node.elts[0], names):
            return f"({ast.unparse(node.elts[0])}, ...)"
        return None
    value = _score_value(node)
    if value is not None:
        text = _constant_text(value, names)
        return f"Score(value={text})" if text is not None else None
    if _holds_verdict(node):
        return "{...}"
    return ast.unparse(node) if _is_constant(node, names) else None


def _returns_name(node: ast.expr, name: str) -> bool:
    """Whether a returned value is ``name``, a tuple holding it, or ``Score(value=name)``."""
    elements = node.elts if isinstance(node, ast.Tuple) else [_score_value(node) or node]
    return any(isinstance(e, ast.Name) and e.id == name for e in elements)


def _assigned(target: ast.expr, value: ast.expr) -> Iterable[tuple[str, str, ast.expr]]:
    """``(name, target, value)`` for each name an assignment binds, or indexes into, with a value written beside it."""
    if isinstance(target, ast.Name):
        yield target.id, target.id, value
    elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
        yield target.value.id, ast.unparse(target), value
    elif (
        isinstance(target, ast.Tuple)
        and isinstance(value, ast.Tuple)
        and len(target.elts) == len(value.elts)
    ):
        for t, v in zip(target.elts, value.elts, strict=True):
            yield from _assigned(t, v)


def _sentinel_branches(fn: FunctionNode, name: str, value: ast.expr) -> Iterable[list[ast.stmt]]:
    """The branches ``fn`` takes when ``name`` holds ``value``: the body of ``if name is None`` or ``if not name``, or the ``else`` of ``if name is not None``."""
    for node in scope_nodes(fn.body):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == name
            and len(test.ops) == 1
            and isinstance(test.ops[0], (ast.Is, ast.IsNot))
            and _is_none(test.comparators[0])
            and _is_none(value)
        ):
            yield node.body if isinstance(test.ops[0], ast.Is) else node.orelse
        elif (
            isinstance(test, ast.UnaryOp)
            and isinstance(test.op, ast.Not)
            and isinstance(test.operand, ast.Name)
            and test.operand.id == name
            and _is_falsy(value)
        ):
            yield node.body


def _leaves_by_raise_or_result(body: list[ast.stmt], names: frozenset[str]) -> bool:
    """Whether a branch raises, continues, or returns something other than a result fixed in the source."""
    return any(
        isinstance(node, (ast.Raise, ast.Continue))
        or (
            isinstance(node, ast.Return)
            and node.value is not None
            and _constant_text(node.value, names) is None
        )
        for node in scope_nodes(body)
    )


def _checks_sentinel(fn: FunctionNode, name: str, value: ast.expr, names: frozenset[str]) -> bool:
    """Whether ``fn`` tests ``name`` for the sentinel ``value`` and then raises, continues, or returns something not fixed in the source."""
    return any(
        _leaves_by_raise_or_result(branch, names) for branch in _sentinel_branches(fn, name, value)
    )


def _callers_check_sentinel(function: PackageFunction, value: ast.expr, code: ScorerCode) -> bool:
    """Whether every call to ``function`` in scorer code assigns the result to a name its caller tests as a sentinel."""
    calls = code.calls.get(id(function.node), [])
    if not calls:
        return False
    for caller, call in calls:
        names = [
            target.id
            for node in scope_nodes(caller.node.body)
            if isinstance(node, ast.Assign)
            and (
                node.value is call
                or (isinstance(node.value, ast.Await) and node.value.value is call)
            )
            for target in node.targets
            if isinstance(target, ast.Name)
        ]
        constants = code.constant_names(caller)
        if not any(_checks_sentinel(caller.node, name, value, constants) for name in names):
            return False
    return True


def _is_score_function(function: PackageFunction) -> bool:
    """Whether the function is defined directly in a ``@scorer``: its score function, where ``None`` records no score."""
    parent = function.enclosing[-1] if function.enclosing else None
    return (
        parent is not None
        and not isinstance(parent, ast.ClassDef)
        and _is_decorated(parent, "scorer")
    )


def _leaves_otherwise(handler: ast.ExceptHandler, names: frozenset[str]) -> bool:
    """Whether the handler leaves by ``continue``, ``break`` or a ``return`` of something not fixed in the source."""
    return any(
        isinstance(node, (ast.Continue, ast.Break))
        or (
            isinstance(node, ast.Return)
            and (node.value is None or _constant_text(node.value, names) is None)
        )
        for node in scope_nodes(handler.body)
    )


def _falls_through(handler: ast.ExceptHandler) -> bool:
    """Whether the handler runs on into the code after the ``try``: nothing in it returns, raises, continues or breaks."""
    return not any(
        isinstance(node, (ast.Return, ast.Raise, ast.Continue, ast.Break))
        for node in scope_nodes(handler.body)
    )


def _appended(node: ast.AST) -> tuple[str, ast.expr] | None:
    """``(name, value)`` for a statement ``name.append(value)``."""
    if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
        return None
    call = node.value
    if (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "append"
        and isinstance(call.func.value, ast.Name)
        and len(call.args) == 1
        and not call.keywords
    ):
        return call.func.value.id, call.args[0]
    return None


def _shown(value: ast.expr) -> str:
    return "{...}" if isinstance(value, ast.Dict) else ast.unparse(value)


def _constant_result(
    handler: ast.ExceptHandler,
    statement: ast.Try | ast.TryStar,
    function: PackageFunction,
    code: ScorerCode,
) -> str | None:
    """How ``handler`` turns the failure into a result, for the message; None when it does not.

    It returns a result fixed in the source, which includes
    ``Score.unscored(...)`` and a NaN; or it assigns a constant to a name the
    function returns after it; or it rebinds a name the ``try`` body bound,
    indexes into a name, or appends to one, with a constant or a dict literal
    holding a bool, number or NaN, and the function reads the name after the
    ``try``; or it falls through, leaving a name the ``try`` would have
    bound at the constant it was set to before the ``try``, and the function
    reads that name after it. A falsy value the function, or every caller of
    it, tests for as a sentinel and then raises on does not count, nor does a
    ``None`` a scorer's score function returns, which records no score.
    """
    names = code.constant_names(function)
    for node in scope_nodes(handler.body):
        if isinstance(node, ast.Return) and node.value is not None:
            text = _constant_text(node.value, names)
            if text is not None and not (
                (_is_none(node.value) and _is_score_function(function))
                or (_is_falsy(node.value) and _callers_check_sentinel(function, node.value, code))
            ):
                return f"returns {text}"
    if _leaves_otherwise(handler, names):
        return None
    after = (statement.end_lineno or statement.lineno, statement.end_col_offset or 0)
    later = [
        node.value
        for node in scope_nodes(function.node.body)
        if isinstance(node, ast.Return) and node.value is not None and node.lineno > handler.lineno
    ]
    read_after = {
        node.id
        for node in scope_nodes(function.node.body)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and (node.lineno, node.col_offset) > after
    }
    bound_in_try = {
        node.id
        for node in scope_nodes(statement.body)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }

    def is_result(value: ast.expr) -> bool:
        return _is_constant(value, names) or _holds_verdict(value)

    for node in scope_nodes(handler.body):
        assignments: list[tuple[ast.expr, ast.expr]] = []
        if isinstance(node, ast.Assign):
            assignments = [(target, node.value) for target in node.targets]
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            assignments = [(node.target, node.value)]
        elif (appended := _appended(node)) is not None:
            name, value = appended
            if name in read_after and is_result(value):
                return f"appends {_shown(value)} to {name}, which is read after the try"
        for target, value in assignments:
            for name, shown_target, part in _assigned(target, value):
                if _is_falsy(part) and _checks_sentinel(function.node, name, part, names):
                    continue
                indexed = shown_target != name
                if (
                    not indexed
                    and _is_constant(part, names)
                    and any(_returns_name(r, name) for r in later)
                ):
                    return f"sets {name} = {ast.unparse(part)}"
                if (indexed or name in bound_in_try) and name in read_after and is_result(part):
                    return f"sets {shown_target} = {_shown(part)}, which is read after the try"
    if _falls_through(handler):
        before: dict[str, ast.expr] = {}
        for node in scope_nodes(function.node.body):
            earlier: list[tuple[ast.expr, ast.expr]] = []
            if isinstance(node, ast.Assign) and node.lineno < statement.lineno:
                earlier = [(target, node.value) for target in node.targets]
            elif (
                isinstance(node, ast.AnnAssign)
                and node.value is not None
                and node.lineno < statement.lineno
            ):
                earlier = [(node.target, node.value)]
            for target, value in earlier:
                for name, shown_target, part in _assigned(target, value):
                    if shown_target == name:
                        before[name] = part
        for name in sorted(bound_in_try & read_after):
            part = before.get(name)
            if part is None or not is_result(part):
                continue
            if _is_falsy(part) and _checks_sentinel(function.node, name, part, names):
                continue
            return f"falls through, leaving {name} = {_shown(part)} from before the try, which is read after it"
    return None


def _header_end(handler: ast.ExceptHandler) -> int | None:
    """Last line of a multi-line ``except (...)`` header: the line before its body; None for a one-line header."""
    end = handler.body[0].lineno - 1
    return end if end > handler.lineno else None


def _has_raise(handler: ast.ExceptHandler) -> bool:
    """Whether anything in the handler raises, so some failures get out of it."""
    return any(isinstance(node, ast.Raise) for node in scope_nodes(handler.body))


def _always_raises(handler: ast.ExceptHandler) -> bool:
    """Whether the handler ends by raising on every path: a ``raise`` among its own statements, not one inside an ``if``."""
    return any(isinstance(node, ast.Raise) for node in handler.body)


_GUARDED = {"grader": "a grader call", "sandbox": "a sandbox exec()/read_file()"}

_FAILURE_HINT = {
    "grader": (
        "let the grader call's API errors propagate, so the sample errors and can be retried; "
        "when the grader replies without a usable verdict, retry the grader alone a bounded "
        "number of times (not from the cache), then return "
        'Score.unscored(reason="grader_failed"), or set NaN on the one key if the grader '
        "feeds a single key of a dict score"
    ),
    "sandbox": (
        "let an exception from exec()/read_file() propagate: it means the sandbox broke, so the "
        "sample errors and can be retried; score what a result shows instead: a non-zero exit "
        "is the model's code failing, and a missing file the agent was told to write is a "
        "verdict (reason no_response); a TimeoutError from exec(timeout=...) can be either, "
        "so let it propagate unless the time limit is part of the task, and then read the "
        "exit code of a timeout run inside the sandbox; don't turn a sandbox failure into a "
        "score or Score.unscored()"
    ),
}


@rule(
    code="IEBP012",
    name="scorer_failure_scored",
    category="best_practices",
    scopes=("eval", "helper"),
    summary="A scorer does not turn a grader or sandbox failure into a score",
    references=(
        inspect_docs("scoring-policy", "Scoring Policy: Malfunctions", "malfunctions"),
        inspect_docs(
            "scoring-policy",
            "Scoring Policy: Attribution: whose output failed?",
            "attribution-whose-output-failed",
        ),
        inspect_docs("custom-scorers", "Custom Scorers: Unscored Samples", "unscored-samples"),
    ),
)
def scorer_failure_scored(ctx: LintContext) -> Iterable[Finding]:
    """A scorer does not turn a grader or sandbox failure into a score.

    ## What it does
    Flags a broad handler (``except:``, ``except Exception`` or ``except
    BaseException``, alone or in a tuple) that does not ``raise`` among its
    own statements, in code a scorer runs, when both hold:

    - its ``try`` body awaits a grader call or a sandbox call. A grader call is
      a method call ending in ``.generate(``, or a call to something outside
      the package named ``judge`` or ``grader`` or ending in ``_judge`` or
      ``_grader``, such as a ``model_graded_qa()`` scorer bound to ``grader``.
      A sandbox call is a method call ending in ``.exec(`` or ``.read_file(``.
      A package function counts by what it does, not its name: awaiting one
      counts when it awaits either kind of call, at any depth, outside a
      ``try`` of its own that swallows the failure;
    - the handler turns the failure into a result. It returns a constant, a
      dict holding one, ``Score.unscored(...)`` or ``Score(value=<any of
      these>)``; or it assigns a constant to a name the function returns
      after it; or it rebinds a name the ``try`` body binds, indexes into a
      name (``results[c] = 0.0``) or appends to one (``scores.append(0.0)``),
      with a constant or a dict literal holding one (``{"criteria_met":
      False}``), and the function reads that name after the ``try``; or it
      falls through, leaving a name the ``try`` would have bound at the
      constant it was set to before the ``try`` (``passed = False``), and the
      function reads that name after it. A constant is a number, a bool,
      ``None``, ``""``, a NaN (``float("nan")``, ``math.nan``), an upper-case
      name bound at module level or imported (such as ``INCORRECT``, or its
      ``.copy()``), or a tuple starting with one. A name is returned when the
      ``return`` gives the name itself, a tuple holding it, or
      ``Score(value=<name>)``.

    A ``raise`` inside an ``if`` does not exempt the handler: one that
    re-raises some errors and returns a constant for the rest is reported.

    These do not count as a result:

    - an assignment in a handler that then leaves by ``continue``, ``break``,
      or a ``return`` of anything but a result listed above, such as a call
      that scores the sample another way;
    - a falsy value (``None``, ``""``, ``0``, ``False``) that is tested as a
      sentinel and then raised on: assigned in a function whose
      ``if name is None`` (or the ``else`` of ``if name is not None``) or
      ``if not name`` branch raises, continues, or returns something other
      than a result listed above; or returned by a helper whose every caller
      in scorer code assigns the result to a name it tests that way. A
      sentinel branch that returns a constant or ``Score.unscored(...)``
      scores the failure, so the handler is reported;
    - a ``None`` returned by a scorer's own score function, which records
      no score.

    Code a scorer runs is every ``@scorer`` function, the functions nested in
    it, and the package functions they call, to any depth. A call is followed
    when its target is a function defined in an enclosing scope or at the top
    of the file, or a function imported from another module of the package
    (directly, as an attribute of an imported module, or through a
    re-export). A parameter or assignment of the same name in an enclosing
    function hides the definition. ``@tool`` functions are not followed: a
    tool returning an error string to the model is correct. Code no scorer
    calls, such as a solver or a health check, is not read.

    It is an error when the ``try`` guards a grader call. It is a warning
    when it guards only a sandbox call, whatever the handler returns, since
    some of those failures are the model's own: the agent never wrote the
    file it was asked to, or its code ran past a time limit that is part of
    the task. A
    handler narrowed to the error the model causes, such as
    ``except FileNotFoundError``, is not broad and is not reported. Mark a
    reviewed site with
    ``# inspect-evals-lint: ignore[scorer_failure_scored] -- <reason>`` on the
    ``except`` line, or on any line of a multi-line ``except (...)`` header.

    **Known limits:** a constant that reaches the result only through a
    derived value (``refused = "yes" in response`` with ``response`` not set
    in the ``try``) is not traced, nor is one bound through an alias, a
    walrus or an attribute. Any narrowed handler passes, including
    ``except TimeoutError`` around ``exec(timeout=...)``, which the advice
    below allows only when the time limit is part of the task; and
    ``write_file()`` is not read as a sandbox call. A sentinel branch that
    leaves by ``continue`` is accepted without reading what follows the
    loop. Method calls are not followed, so a judge
    class's ``check()`` called on an instance or a parameter
    (``refusal_judge.check_refusal(...)``) is not read; following those is a
    later step. Calls wrapped in ``asyncio.gather()`` or ``wait_for()`` are
    not seen as awaited. Nothing outside the package is followed. A ``try``
    that awaits neither kind of call, such as one around an import or a
    comparator, is not read, though the advice below applies to it too.

    ## Why is this bad?
    A judge API error or a sandbox outage then reads as a verdict: "not
    refused", "wrong answer", 0.0. The run looks healthy and the metric moves
    with the outage rate. Letting the error propagate fails the sample, which
    is visible and can be retried.

    What to do instead depends on what failed:

    - **The grader call raised** (an API error): let it propagate.
    - **The grader replied but gave no usable verdict**: retry the grader
      alone a bounded number of times, holding the model's output fixed (a
      retry with the same prompt and ``cache=True`` never reaches the
      grader), then return ``Score.unscored(reason="grader_failed")``. This
      holds when the grader is the model under test too, as in a self-judging
      defence. If the grader feeds one key of a dict score and the other keys
      are valid results, set that key to NaN instead of unscoring the sample,
      and record which key failed in ``explanation`` and ``metadata``:
      ``Score.reason`` describes the whole sample. Metrics registered per
      key (``metrics={"refused": [mean()]}``) and the epoch reducer skip a
      NaN key and count it toward that key's unscored samples. A custom
      metric that reads the whole dict receives the NaN and has to skip it
      itself.
    - **A sandbox call raised**: let it propagate; the sandbox broke. Score
      what a result shows instead: a non-zero exit is the model's code
      failing, and a missing file the agent was told to write is a verdict
      (``reason="no_response"``). Catch only errors the model's own output
      causes, such as that ``FileNotFoundError`` or an
      ``OutputLimitExceededError``, and only where they can occur.
    - **A sandbox call timed out**: a command that overruns and a sandbox
      that stops answering raise the same ``SandboxTimeoutError`` (a
      ``TimeoutError``) from ``exec(timeout=...)``, so let it propagate,
      unless the time limit is part of the task. Then run the code under a
      ``timeout`` inside the sandbox and score the overrun from its exit
      code, allowing for sandboxes whose ``timeout`` is BusyBox's rather
      than GNU's, or missing. Timing it from the host doesn't work:
      ``exec_remote()`` polls at least 5 s apart, so a program that finished
      just before its deadline is seen after it.
    - **The eval's own code raised** (a parser or comparator on input it
      didn't expect): let it propagate. Catch only the errors the model's
      answer can cause.

    A failed call never becomes ``Score.unscored()``. That is only for an
    instrument that ran and gave no usable reading: ``grader_failed`` when
    the grader replied without a usable verdict, ``scoring_failed`` when the
    scorer ran without error but had nothing to measure.

    ## Example
    ```python
    try:
        result = await grader.generate(prompt)
        return Score(value=parse_verdict(result.completion))
    except Exception:
        return Score(value=INCORRECT)
    ```
    Use instead:
    ```python
    result = await grader.generate(prompt)
    try:
        return Score(value=parse_verdict(result.completion))
    except ValueError:
        return Score.unscored(reason="grader_failed", explanation=result.completion)
    ```
    Or, where the grader feeds one key of a dict score with per-key metrics:
    ```python
    @scorer(metrics={"score": [mean()], "refused": [mean()]})
    def task_and_refusal() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            task_score = await check_task(state, target)
            result = await grader.generate(refusal_prompt(state))
            try:
                refused = parse_verdict(result.completion)
            except ValueError:
                # NaN leaves this key out of its metrics; "score" still counts.
                return Score(
                    value={"score": task_score, "refused": float("nan")},
                    explanation=f"refusal grader gave no verdict: {result.completion}",
                    metadata={"grader_failed_keys": ["refused"]},
                )
            return Score(value={"score": task_score, "refused": refused})

        return score
    ```
    """
    parsed_files = parse_python_files(ctx)
    yield from parse_failures(parsed_files)

    code = ScorerCode.build(ctx, parsed_files.parsed)
    arms = _Arms(code)
    found: list[Diagnostic] = []
    for function in code.reached:
        for node in scope_nodes(function.node.body):
            if not isinstance(node, (ast.Try, ast.TryStar)):
                continue
            arm = arms.of_body(node.body, function)
            if arm is None:
                continue
            for handler in node.handlers:
                if not _is_broad(handler) or _always_raises(handler):
                    continue
                result = _constant_result(handler, node, function, code)
                if result is None:
                    continue
                severity: Severity = "error" if arm == "grader" else "warning"
                found.append(
                    Diagnostic(
                        f"broad except around {_GUARDED[arm]} in {function.node.name}() "
                        f"{result}, so the failure is scored instead of raised",
                        file=function.file.path,
                        line=handler.lineno,
                        end_line=_header_end(handler),
                        column=column_of(handler),
                        severity=severity,
                        hint=_FAILURE_HINT[arm],
                    )
                )
    yield from sorted(found, key=lambda d: (str(d.file), d.line or 0))

    if found:
        return
    if not code.reached:
        yield Outcome("skip", "No @scorer functions found")
    else:
        yield Outcome(
            "pass",
            f"No broad except turns a grader or sandbox failure into a score in "
            f"{len(code.reached)} function(s) scorers run",
        )


# grader_model_under_test


def _is_state_model(node: ast.expr) -> bool:
    """``state.model`` or ``str(state.model)``."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "str"
        and len(node.args) == 1
        and not node.keywords
    ):
        node = node.args[0]
    while isinstance(node, ast.Attribute):
        if node.attr == "model" and isinstance(node.value, ast.Name) and node.value.id == "state":
            return True
        node = node.value
    return False


def _model_argument(call: ast.Call) -> ast.expr | None:
    """The ``model`` argument of a ``get_model(...)`` call, positional or by keyword."""
    if call.args:
        return call.args[0]
    return next((k.value for k in call.keywords if k.arg == "model"), None)


def _resolves_to_model_under_test(call: ast.Call, none_params: frozenset[str]) -> bool:
    """A ``get_model()`` call with no model, role or default, or one given ``state.model`` or a parameter that defaults to ``None``."""
    if get_call_name(call) != "get_model" or any(isinstance(a, ast.Starred) for a in call.args):
        return False
    keywords = {k.arg: k.value for k in call.keywords}
    if None in keywords or "role" in keywords:
        return False
    default = keywords.get("default")
    if default is not None and not _is_none(default):
        return False
    model = _model_argument(call)
    return (
        model is None
        or _is_none(model)
        or _is_state_model(model)
        or (isinstance(model, ast.Name) and model.id in none_params)
    )


def _none_default_params(fn: FunctionNode) -> set[str]:
    """The parameters of ``fn`` whose default is ``None``."""
    args = fn.args
    positional = args.posonlyargs + args.args
    with_default = positional[len(positional) - len(args.defaults) :]
    names = {a.arg for a, d in zip(with_default, args.defaults, strict=True) if _is_none(d)}
    for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if d is not None and _is_none(d):
            names.add(a.arg)
    return names


def _none_params(function: PackageFunction, code: ScorerCode) -> frozenset[str]:
    """Parameters defaulting to ``None`` that ``function`` sees: its own, and those of enclosing functions it does not rebind."""
    names: set[str] = set()
    for fn in [*function.enclosing, function.node]:
        if isinstance(fn, ast.ClassDef):
            continue
        names -= code.bound(fn)
        names |= _none_default_params(fn)
    return frozenset(names)


def _guarded(call: ast.Call, body: list[ast.stmt], name: str) -> bool:
    """Whether ``call`` sits under an ``if`` or conditional expression whose test reads ``name``."""
    at = _position(call)
    return any(
        isinstance(node, (ast.If, ast.IfExp))
        and _position(node) <= at <= _end(node)
        and any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(node.test))
        for node in scope_nodes(body)
    )


def _value_holds(value: ast.expr, call: ast.Call) -> bool:
    """Whether an assigned value is ``call``, or ``call`` as an alternative: ``x or call``, ``call if c else x``."""
    if value is call:
        return True
    if isinstance(value, ast.BoolOp):
        return any(_value_holds(v, call) for v in value.values)
    if isinstance(value, ast.IfExp):
        return _value_holds(value.body, call) or _value_holds(value.orelse, call)
    return False


Position = tuple[int, int]


def _position(node: ast.expr | ast.stmt) -> Position:
    return (node.lineno, node.col_offset)


def _end(node: ast.expr | ast.stmt) -> Position:
    return (node.end_lineno or node.lineno, node.end_col_offset or 0)


def _sibling_branches(statement: ast.stmt, body: list[ast.stmt]) -> list[tuple[Position, Position]]:
    """The spans of the other branches of each ``if`` around ``statement``: code that does not run when it does."""
    at = _position(statement)
    spans: list[tuple[Position, Position]] = []
    for node in scope_nodes(body):
        if not (isinstance(node, ast.If) and _position(node) <= at <= _end(node)):
            continue
        for branch in (node.body, node.orelse):
            if branch and not (_position(branch[0]) <= at <= _end(branch[-1])):
                spans.append((_position(branch[0]), _end(branch[-1])))
    return spans


def _generate_calls(body: list[ast.stmt], name: str) -> list[Position]:
    """Where a body, outside nested functions, calls ``<name>.generate(...)``."""
    return [
        _position(node)
        for node in scope_nodes(body)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "generate"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == name
    ]


def _closures_generate(fn: FunctionNode, name: str, code: ScorerCode) -> bool:
    """Whether a function nested in ``fn`` that sees ``fn``'s ``name`` calls ``.generate`` on it.

    A nested function that binds the name itself, as a parameter or by
    assignment, has its own and is not followed.
    """
    for nested in code.defined(fn.body).values():
        if name in code.bound(nested):
            continue
        if _generate_calls(nested.body, name) or _closures_generate(nested, name, code):
            return True
    return False


def _generates_with(call: ast.Call, function: PackageFunction, code: ScorerCode) -> bool:
    """Whether ``call``'s result is used for ``.generate(...)``.

    Directly (``get_model().generate(...)``), or through a name it is assigned
    to: ``function`` calls ``.generate`` on the name after the assignment and
    before the name is next bound, or, when it is not bound again, a function
    nested in ``function`` that sees the name does. A binding in another
    branch of an ``if`` around the assignment does not count as the next one.
    """
    body = function.node.body
    for node in scope_nodes(body):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "generate"
            and node.func.value is call
        ):
            return True
    for node in scope_nodes(body):
        if isinstance(node, ast.Assign) and _value_holds(node.value, call):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value and _value_holds(node.value, call):
            targets = [node.target]
        else:
            continue
        start = _end(node)
        elsewhere = _sibling_branches(node, body)
        for name in (t.id for t in targets if isinstance(t, ast.Name)):
            rebound = [
                _position(n)
                for n in scope_nodes(body)
                if isinstance(n, ast.Name)
                and isinstance(n.ctx, ast.Store)
                and n.id == name
                and _position(n) > start
                and not any(low <= _position(n) <= high for low, high in elsewhere)
            ]
            stop = min(rebound, default=None)
            if any(
                start < at and (stop is None or at < stop) for at in _generate_calls(body, name)
            ):
                return True
            if stop is None and _closures_generate(function.node, name, code):
                return True
    return False


_UNDER_TEST_HINT = (
    'use get_model(role="grader", default=...) with the upstream benchmark\'s grader. '
    "If the upstream benchmark grades without a model, choose a default and document it "
    'in the README. Alternatively, use get_model(role="grader", required=True) to require '
    "a grader at invocation. If no grader role is configured, this raises when get_model "
    "runs (on the first scored sample if called inside score())."
)


@rule(
    code="IEBP013",
    name="grader_model_under_test",
    category="best_practices",
    scopes=("eval", "helper"),
    summary="Choose a grader instead of defaulting to the model under evaluation",
    references=(
        inspect_docs("custom-scorers", "Custom Scorers: Models in Scorers", "models-in-scorers"),
        inspect_docs("models", "Models: Model Roles", "model-roles"),
    ),
)
def grader_model_under_test(ctx: LintContext) -> Iterable[Finding]:
    """Choose a grader instead of defaulting to the model under evaluation.

    ## What it does

    Reports an error when scorer code uses ``get_model()`` to select the
    model under evaluation and then calls ``.generate(...)`` on it.

    The rule checks ``@scorer`` functions, their nested functions, and the
    package functions they call. This is the same scope as
    ``scorer_failure_scored`` (IEBP012).

    It reports these forms when no ``role=`` or non-``None`` ``default=``
    is supplied:

    - Calls with no model argument or a literal ``None``, such as
      ``get_model()`` or ``get_model(None)``.
    - Calls that select the evaluated model through ``state.model``, such
      as ``get_model(state.model)``, ``get_model(str(state.model))``, or
      ``get_model(state.model.name)``.
    - Calls that pass an optional function argument whose default is
      ``None``, such as ``get_model(model)`` inside a function defined with
      ``model=None``. This includes arguments used by a nested scoring
      function. If the caller leaves the argument unset, ``get_model(None)``
      returns the evaluated model.

    The rule only reports a call if its result is used for
    ``.generate(...)``. Reading ``get_model().name`` to choose a tokenizer,
    for example, is allowed. Functions named ``get_model`` that are defined
    by the package itself are also excluded.

    Calls with ``role=`` are checked by ``model_role_resolution`` (IEBP002),
    which requires ``default=`` or ``required=True`` unless allowlisted.

    ## Why is this bad?

    Without a separate grader, the model under evaluation grades its own
    answers. This can inflate scores and make them unsuitable for comparison
    with results from an independent grader.

    ## How to fix it

    For a custom scorer using one grader, call
    ``get_model(role="grader", default=...)`` inside the inner ``score()``
    function. Set the default to the grader used by the original benchmark's
    authors and preserve its generation settings. Keep its name and settings
    as constants; construct a configured default ``Model`` during scoring
    only when the role is unconfigured, so an override does not require the
    default provider's credentials or dependencies.

    If the original benchmark grades without a model and your implementation
    adds one, choose a default grader and document that choice in the README.
    Changing the default can affect scores, so bump the task version to
    indicate that scores may no longer be comparable.

    Alternatively, use ``get_model(role="grader", required=True)`` to require
    the user to configure a grader. If the role is missing, the error occurs
    when ``get_model`` runs. Inside ``score()``, that is the first scored
    sample.

    ``get_model(role=...)`` returns only the first model of a bound list.
    For built-in ``model_graded_qa()`` and ``model_graded_fact()`` scorers,
    leave a configured role to the scorer. Inspect ``model_roles()`` inside
    ``score()`` and pass a fallback only when the role is unconfigured. If
    no default is suitable, pass
    ``model_role=ModelRole("grader", required=True)`` to the built-in scorer.
    See the [grader-role guidance](https://github.com/UKGovernmentBEIS/inspect_evals/blob/main/BEST_PRACTICES.md#use-model-roles-for-multi-model-evals).

    ### When using the evaluated model is intentional

    If the rule reports an intentional use, suppress it with
    ``# inspect-evals-lint: ignore[grader_model_under_test] -- <reason>``
    and explain the choice in the README. Examples include:

    - A scoring-only task uses ``--model`` to select the grader for another
      run's output.
    - A benchmark includes a self-judging defence.
    - A shared helper deliberately falls back to the evaluated model when
      neither a model argument nor a model role is supplied.

    ## How model use is tracked

    The rule recognises ``get_model().generate(...)`` and calls through an
    assigned variable, such as ``grader = get_model()`` followed by
    ``grader.generate(...)``. It also recognises fallback assignments such
    as ``grader = grader_model or get_model()``.

    Within a function, tracking starts at the assignment and stops when the
    variable is assigned again. Assignments in other branches of the same
    ``if`` do not stop tracking.

    Nested functions are checked if the outer function does not assign the
    variable again. A nested function is excluded if it defines its own
    variable with that name, either as a parameter or by assignment.

    ## Known limits

    The rule can miss self-grading in these cases:

    - The model is selected in a task body, a class's ``__init__``, or a
      classmethod. The rule does not inspect those locations.
    - The model is passed to another function, for example
      ``model_graded_qa(model=get_model())``.
    - The model or its ``generate`` method is assigned to another variable,
      for example ``grader = m`` or ``gen = m.generate``. The rule also
      misses model names assigned separately, such as
      ``name = str(state.model)`` followed by ``get_model(name)``.
    - The result is stored using a walrus operator, an attribute such as
      ``self.grader``, or tuple unpacking such as
      ``grader, n = get_model(), 3``.
    - ``get_model`` is imported under another name.
    - A nested function uses a model variable that the outer function later
      assigns again.
    - A ``model_graded_*`` scorer uses its default grader role. Neither this
      rule nor IEBP002 checks that implicit choice.

    The parameter check also has a limitation: any enclosing ``if`` or
    conditional expression that mentions the parameter prevents a report,
    regardless of which branch contains the call. The rule does not verify
    that the condition prevents ``None`` from reaching ``get_model``.

    Apart from the handling of ``if`` branches described above, tracking
    follows source order and does not determine which statements run.

    ## Example

    ```python
    @scorer(metrics=[accuracy()])
    def equivalence():
        async def score(state, target):
            result = await get_model().generate(prompt)
            ...
    ```

    Use instead:

    ```python
    UPSTREAM_GRADER = "openai/gpt-4o-2024-08-06"  # the grader the benchmark's paper used

    @scorer(metrics=[accuracy()])
    def equivalence(model: str | Model | None = None):
        async def score(state, target):
            grader = get_model(model, role="grader", default=UPSTREAM_GRADER)
            result = await grader.generate(prompt)
            ...
    ```
    """
    parsed_files = parse_python_files(ctx)
    yield from parse_failures(parsed_files)

    code = ScorerCode.build(ctx, parsed_files.parsed)
    calls = 0
    found: list[Diagnostic] = []
    for function in code.reached:
        none_params = _none_params(function, code)
        for node in scope_nodes(function.node.body):
            if not (isinstance(node, ast.Call) and get_call_name(node) == "get_model"):
                continue
            if code.callee(node, function) is not None:
                continue
            calls += 1
            if not (
                _resolves_to_model_under_test(node, none_params)
                and _generates_with(node, function, code)
            ):
                continue
            model = _model_argument(node)
            param = model.id if isinstance(model, ast.Name) else None
            if param is not None and _guarded(node, function.node.body, param):
                continue
            when = f" when {param} is left at None" if param is not None else ""
            found.append(
                Diagnostic(
                    f"{ast.unparse(node)} in {function.node.name}() resolves to the model "
                    f"under evaluation{when}, which then grades its own output",
                    file=function.file.path,
                    line=node.lineno,
                    column=column_of(node),
                    end_line=end_line_of(node),
                    hint=_UNDER_TEST_HINT,
                )
            )
    yield from sorted(found, key=lambda d: (str(d.file), d.line or 0))

    if found:
        return
    if calls == 0:
        yield Outcome("skip", "No get_model() calls in code a scorer runs")
    else:
        yield Outcome(
            "pass",
            f"None of {calls} get_model() call(s) in code a scorer runs grades with the model "
            "under evaluation",
        )


# sandbox_timeout_scored


_TIMEOUT_EXCEPTIONS = frozenset({"TimeoutError", "SandboxTimeoutError"})
_TIMEOUT_HINT = (
    'read ex.reason in the handler and re-raise on "no_response" and "unknown"; only '
    'score a timeout whose reason is "command" or None, since None means the provider '
    "does not classify timeouts; or run the command under an in-sandbox timeout through "
    "exec_with_time_budget() from inspect-evals-utils and score its overrun flag"
)


def _is_timeout_handler(handler: ast.ExceptHandler) -> bool:
    """``except TimeoutError`` or ``except SandboxTimeoutError``, alone or in a tuple."""
    if handler.type is None:
        return False
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(
        (isinstance(t, ast.Name) and t.id in _TIMEOUT_EXCEPTIONS)
        or (isinstance(t, ast.Attribute) and t.attr in _TIMEOUT_EXCEPTIONS)
        for t in types
    )


def _reads_timeout_reason(handler: ast.ExceptHandler) -> bool:
    """Whether the handler reads ``.reason`` anywhere, as the compliant shape does."""
    return any(
        isinstance(node, ast.Attribute) and node.attr == "reason"
        for node in scope_nodes(handler.body)
    )


def _awaits_sandbox_exec(body: list[ast.stmt]) -> bool:
    """Whether the body awaits a sandbox ``.exec(...)`` call whose errors can get out of it."""
    return any(
        isinstance(call.func, ast.Attribute) and call.func.attr == "exec"
        for call in _awaited_calls(body)
    )


def _failed_exec_result(node: ast.expr) -> bool:
    """``ExecResult(False, ...)``, the failed result a scorer returns for a timeout."""
    if not (isinstance(node, ast.Call) and get_call_name(node) == "ExecResult"):
        return False
    value = (
        node.args[0]
        if node.args
        else next((k.value for k in node.keywords if k.arg == "success"), None)
    )
    return isinstance(value, ast.Constant) and value.value is False


def _returns_failed_exec_result(handler: ast.ExceptHandler) -> bool:
    """Whether the handler returns a failed ``ExecResult``."""
    return any(
        isinstance(node, ast.Return) and node.value is not None and _failed_exec_result(node.value)
        for node in scope_nodes(handler.body)
    )


def _calls_time_budget_helper(body: list[ast.stmt]) -> bool:
    """Whether the function calls ``exec_with_time_budget()``, which never catches the timeout."""
    return any(
        (get_call_name(node) or "").rsplit(".", 1)[-1] == "exec_with_time_budget"
        for node in scope_nodes(body)
        if isinstance(node, ast.Call)
    )


@rule(
    code="IEBP019",
    name="sandbox_timeout_scored",
    category="best_practices",
    scopes=("eval", "helper"),
    summary="A scorer that scores a sandbox exec() timeout tells an overrun from a stalled sandbox",
    references=(
        inspect_docs("scoring-policy", "Scoring Policy: Malfunctions", "malfunctions"),
        inspect_docs(
            "scoring-policy",
            "Scoring Policy: Attribution: whose output failed?",
            "attribution-whose-output-failed",
        ),
    ),
)
def sandbox_timeout_scored(ctx: LintContext) -> Iterable[Finding]:
    """A scorer that scores a sandbox exec() timeout tells an overrun from a stalled sandbox.

    ## What it does
    Flags a handler in code a scorer runs whose type is ``TimeoutError`` or
    ``SandboxTimeoutError``, alone or in a tuple, when all of these hold:

    - its ``try`` body awaits a sandbox ``.exec(...)`` call;
    - the handler does not read ``reason`` from the error;
    - the handler does not always raise; and
    - the handler turns the timeout into a result: a constant score, a failed
      ``ExecResult(False, ...)``, ``Score.unscored(...)``, or a constant it
      assigns to a name the function returns after the ``try``.

    A handler that reads ``ex.reason`` and re-raises on ``"no_response"`` and
    ``"unknown"`` before scoring ``"command"`` or ``None`` is compliant. So is
    a handler that always raises, a function that runs the command through
    ``exec_with_time_budget()`` from inspect-evals-utils, and a ``try`` that
    awaits no sandbox ``exec()`` call.

    This is a warning, not an error, so it does not block a migration: the
    fix needs ``SandboxTimeoutError.reason`` from inspect_ai 0.3.294 or later
    (UKGovernmentBEIS/inspect_ai#6308) or the ``exec_with_time_budget()``
    helper, and sites migrate eval by eval (UKGovernmentBEIS/inspect_evals#2747).

    **Known limits:** the timeout may be raised by a package helper the ``try``
    awaits rather than by an ``exec()`` call made directly (IEBP012 follows
    package calls; this rule does not); a handler that turns the timeout into
    a result only through a derived value or an alias is not traced; and a
    broad handler is left to ``scorer_failure_scored`` (IEBP012).

    ## Why is this bad?
    With ``exec(timeout=...)``, a program that runs too long and a sandbox
    that stops answering raise the same ``SandboxTimeoutError``. Scoring the
    timeout as a fail charges a stalled sandbox to the model, so the metric
    moves with the outage rate. Letting the error propagate instead fails the
    sample, which is visible and can be retried.

    ## How to fix it
    Read ``ex.reason`` and re-raise unless the program overran:
    ```python
    try:
        result = await sandbox().exec(cmd, timeout=limit)
    except SandboxTimeoutError as ex:
        if ex.reason in ("no_response", "unknown"):
            raise
        result = ExecResult(False, 1, "", "Timed out.")
    ```
    ``"command"`` means the program overran, and ``None`` means the provider
    does not classify timeouts, so scoring it keeps today's behaviour. Where
    the time limit is not part of the task, let every timeout propagate.

    For providers that do not classify, run the command through
    ``exec_with_time_budget()`` from inspect-evals-utils, which reads the exit
    code of an in-sandbox ``timeout`` and never catches the timeout.
    """
    parsed_files = parse_python_files(ctx)
    yield from parse_failures(parsed_files)

    code = ScorerCode.build(ctx, parsed_files.parsed)
    found: list[Diagnostic] = []
    for function in code.reached:
        if _calls_time_budget_helper(function.node.body):
            continue
        for node in scope_nodes(function.node.body):
            if not isinstance(node, (ast.Try, ast.TryStar)):
                continue
            if not _awaits_sandbox_exec(node.body):
                continue
            for handler in node.handlers:
                if not _is_timeout_handler(handler):
                    continue
                if _always_raises(handler) or _reads_timeout_reason(handler):
                    continue
                result = _constant_result(handler, node, function, code)
                if result is None:
                    if _returns_failed_exec_result(handler):
                        result = "returns ExecResult(False, ...)"
                    else:
                        continue
                found.append(
                    Diagnostic(
                        f"a sandbox exec() timeout in {function.node.name}() {result} "
                        "without reading reason, so a stalled sandbox is scored as a failure",
                        file=function.file.path,
                        line=handler.lineno,
                        end_line=_header_end(handler),
                        column=column_of(handler),
                        severity="warning",
                        hint=_TIMEOUT_HINT,
                    )
                )
    yield from sorted(found, key=lambda d: (str(d.file), d.line or 0))

    if found:
        return
    if not code.reached:
        yield Outcome("skip", "No @scorer functions found")
    else:
        yield Outcome(
            "pass",
            f"No sandbox exec() timeout is scored without reading reason in "
            f"{len(code.reached)} function(s) scorers run",
        )
