"""Mutants of a Python module, for mutation parity.

A mutant is the module with one small change that a test suite ought to
notice: a comparison turned around, `and` for `or`, a constant moved by one, a
return value dropped, a call or a `raise` left out. Mutants are numbered in a
fixed order over the module's syntax tree, so the same source always gives the
same numbering, and `apply_mutant(source, i)` rebuilds mutant `i` from the
source alone. That is what lets the pytest plugin (`mutation_plugin.py`) load
a mutant by number in another process without writing anything to disk.

Left alone, because a change there is either not behaviour or not worth a run:
type annotations, `if TYPE_CHECKING:` blocks, f-strings, docstrings and other
string constants, calls that only log, `@dataclass(...)` arguments, and
returns of a falsy constant (`return False` becoming `return None` changes
nothing a caller testing truth can see).
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass

LOGGER_NAMES = frozenset(
    {"logger", "log", "logging", "_logger", "_log", "LOGGER", "LOG"}
)

COMPARE_SWAPS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}

BINOP_SWAPS: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
}


@dataclass(frozen=True)
class Mutant:
    index: int
    line: int
    end_line: int
    operator: str
    description: str


class _Mutator(ast.NodeTransformer):
    """Counts every mutation site in a fixed order and applies one of them.

    With `target` None it only records the sites. With a target it replaces
    that site and leaves the rest of the tree as it was. Each node's own sites
    are counted before its children are visited, so the count up to the
    target is the same in both modes.
    """

    def __init__(self, target: int | None) -> None:
        self.target = target
        self.found: list[Mutant] = []
        self.applied = False

    def _site(self, node: ast.AST, operator: str, describe: Callable[[], str]) -> bool:
        index = len(self.found)
        self.found.append(
            Mutant(
                index=index,
                line=node.lineno,  # type: ignore[attr-defined]
                end_line=node.end_lineno or node.lineno,  # type: ignore[attr-defined]
                operator=operator,
                description=describe(),
            )
        )
        if index == self.target:
            self.applied = True
            return True
        return False

    # Subtrees that are not behaviour.

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.AST:
        return node

    def visit_arg(self, node: ast.arg) -> ast.AST:
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        if node.value is not None:
            node.value = self.visit(node.value)
        return node

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
        node.decorator_list = [self.visit(d) for d in node.decorator_list]
        node.args = self.visit(node.args)
        node.body = self._visit_body(node.body)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        return self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        return self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        node.decorator_list = [
            d if _is_dataclass_decorator(d) else self.visit(d)
            for d in node.decorator_list
        ]
        node.bases = [self.visit(b) for b in node.bases]
        node.keywords = [self.visit(k) for k in node.keywords]
        node.body = self._visit_body(node.body)
        return node

    def visit_If(self, node: ast.If) -> ast.AST:
        if _is_type_checking(node.test):
            node.orelse = self._visit_body(node.orelse)
            return node
        if isinstance(
            node.test, ast.Name | ast.Attribute | ast.Call | ast.Await
        ) and self._site(
            node.test,
            "negate-condition",
            lambda: f"if {_short(node.test)} -> if not {_short(node.test)}",
        ):
            node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
            return node
        node.test = self.visit(node.test)
        node.body = self._visit_body(node.body)
        node.orelse = self._visit_body(node.orelse)
        return node

    def _visit_body(self, body: list[ast.stmt]) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for i, stmt in enumerate(body):
            if i == 0 and _is_docstring(stmt):
                out.append(stmt)
                continue
            result = self.visit(stmt)
            if result is None:
                continue
            if isinstance(result, list):
                out.extend(result)
            else:
                out.append(result)
        if body and not out:
            return [ast.Pass()]
        return out

    def generic_visit(self, node: ast.AST) -> ast.AST:
        for field, old in ast.iter_fields(node):
            if (
                isinstance(old, list)
                and old
                and all(isinstance(value, ast.stmt) for value in old)
            ):
                setattr(node, field, self._visit_body(old))
            elif isinstance(old, list):
                new_values = []
                for value in old:
                    if isinstance(value, ast.AST):
                        value = self.visit(value)
                        if value is None:
                            continue
                    new_values.append(value)
                old[:] = new_values
            elif isinstance(old, ast.AST):
                new = self.visit(old)
                if new is None:
                    delattr(node, field)
                else:
                    setattr(node, field, new)
        return node

    # Mutation sites.

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        for i, op in enumerate(node.ops):
            swap = COMPARE_SWAPS.get(type(op))
            if swap is None:
                continue
            if self._site(
                node,
                "compare",
                lambda op=op, swap=swap: (
                    f"{_op(op)} -> {_op(swap())} in {_short(node)}"
                ),
            ):
                node.ops[i] = swap()
                return node
        return self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        swap: ast.boolop = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        if self._site(
            node, "boolean", lambda: f"{_op(node.op)} -> {_op(swap)} in {_short(node)}"
        ):
            node.op = swap
            return node
        return self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        if isinstance(node.op, ast.Not) and self._site(
            node, "drop-not", lambda: f"{_short(node)} -> {_short(node.operand)}"
        ):
            return node.operand
        return self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        swap = BINOP_SWAPS.get(type(node.op))
        if swap is not None and self._site(
            node,
            "arithmetic",
            lambda: f"{_op(node.op)} -> {_op(swap())} in {_short(node)}",
        ):
            node.op = swap()
            return node
        return self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST:
        swap = BINOP_SWAPS.get(type(node.op))
        if swap is not None and self._site(
            node,
            "arithmetic",
            lambda: f"{_op(node.op)}= -> {_op(swap())}= in {_short(node)}",
        ):
            node.op = swap()
            return node
        return self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        value = node.value
        if isinstance(value, bool):
            if self._site(node, "constant", lambda: f"{value} -> {not value}"):
                return ast.copy_location(ast.Constant(value=not value), node)
        elif isinstance(value, int):
            if self._site(node, "constant", lambda: f"{value} -> {value + 1}"):
                return ast.copy_location(ast.Constant(value=value + 1), node)
        return node

    def visit_Return(self, node: ast.Return) -> ast.AST:
        value = node.value
        if value is not None and not (
            isinstance(value, ast.Constant) and not value.value
        ):
            if self._site(
                node, "drop-return", lambda: f"return {_short(value)} -> return None"
            ):
                return ast.copy_location(ast.Return(value=None), node)
        return self.generic_visit(node)

    def visit_Expr(self, node: ast.Expr) -> ast.AST:
        call = node.value.value if isinstance(node.value, ast.Await) else node.value
        if isinstance(call, ast.Call) and _is_logging(call):
            return node
        if isinstance(call, ast.Call) and self._site(
            node, "drop-call", lambda: f"{_short(node.value)} -> pass"
        ):
            return ast.copy_location(ast.Pass(), node)
        return self.generic_visit(node)

    def visit_Raise(self, node: ast.Raise) -> ast.AST:
        if self._site(node, "drop-raise", lambda: f"{_short(node)} -> pass"):
            return ast.copy_location(ast.Pass(), node)
        return self.generic_visit(node)


def _is_docstring(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _is_dataclass_decorator(decorator: ast.expr) -> bool:
    func = decorator.func if isinstance(decorator, ast.Call) else decorator
    return (isinstance(func, ast.Name) and func.id == "dataclass") or (
        isinstance(func, ast.Attribute) and func.attr == "dataclass"
    )


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _is_logging(call: ast.Call) -> bool:
    func = call.func
    if not isinstance(func, ast.Attribute):
        return False
    owner = func.value
    if isinstance(owner, ast.Name):
        return owner.id in LOGGER_NAMES
    if isinstance(owner, ast.Attribute):
        return owner.attr in LOGGER_NAMES
    return False


def _op(op: ast.AST) -> str:
    return {
        ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
        ast.Is: "is", ast.IsNot: "is not", ast.In: "in", ast.NotIn: "not in",
        ast.And: "and", ast.Or: "or", ast.Add: "+", ast.Sub: "-",
    }[type(op)]  # fmt: skip


def _short(node: ast.AST, limit: int = 60) -> str:
    text = " ".join(ast.unparse(node).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def enumerate_mutants(source: str) -> list[Mutant]:
    """Every mutant of `source`, in the order `apply_mutant` numbers them."""
    mutator = _Mutator(target=None)
    mutator.visit(ast.parse(source))
    return mutator.found


def apply_mutant(source: str, index: int) -> ast.Module:
    """The syntax tree of `source` with mutant `index` applied."""
    mutator = _Mutator(target=index)
    tree = mutator.visit(ast.parse(source))
    if not mutator.applied:
        raise ValueError(
            f"mutant {index} does not exist; the source has {len(mutator.found)}"
        )
    return ast.fix_missing_locations(tree)
