"""Safe, typed scoring expressions: numbers, task codes, + - * /, min, max, abs, round(x, n). Nothing else.

Parsed with Python's `ast` against a strict whitelist; never eval()'d. Unit-checked before use.
"""
from __future__ import annotations

import ast
from decimal import Decimal

from app.engine.units import NotConfigured, Quantity, Unit, UnitError

FUNCS = {"min", "max", "abs", "round"}
MAX_LEN = 500


class ExpressionError(Exception):
    pass


def parse(expr: str) -> ast.Expression:
    if not expr or len(expr) > MAX_LEN:
        raise ExpressionError("expression is empty or too long")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise ExpressionError(f"syntax error: {e.msg}") from None
    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.Load, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.USub, ast.UAdd)):
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            continue
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            continue
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            continue
        if isinstance(node, ast.Name):
            continue
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in FUNCS or node.keywords:
                raise ExpressionError("only min, max, abs and round(x, n) calls are allowed")
            continue
        raise ExpressionError(f"'{type(node).__name__}' is not allowed in expressions")
    return tree


def _const(node: ast.Constant, src: str) -> Decimal:
    seg = ast.get_source_segment(src, node)
    return Decimal(seg if seg else str(node.value))


def names(expr: str) -> set[str]:
    tree = parse(expr)
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id not in FUNCS}


def typecheck(expr: str, units: dict[str, str]) -> Unit:
    tree = parse(expr)

    def t(node) -> Unit:
        if isinstance(node, ast.Expression):
            return t(node.body)
        if isinstance(node, ast.Constant):
            return Unit.NUMBER
        if isinstance(node, ast.Name):
            if node.id not in units:
                raise ExpressionError(f"unknown task code {node.id}")
            u = Unit(units[node.id])
            if u == Unit.GRADE:
                raise UnitError(f"{node.id} is an ordinal grade; convert it to points instead")
            return u
        if isinstance(node, ast.UnaryOp):
            return t(node.operand)
        if isinstance(node, ast.BinOp):
            a, b = t(node.left), t(node.right)
            if isinstance(node.op, (ast.Add, ast.Sub)):
                if a != b:
                    raise UnitError(f"cannot add/subtract {a.value} and {b.value}")
                return a
            if isinstance(node.op, ast.Mult):
                if a == Unit.NUMBER:
                    return b
                if b == Unit.NUMBER:
                    return a
                raise UnitError(f"cannot multiply {a.value} by {b.value}")
            if b == Unit.NUMBER:
                return a
            if a == b:
                return Unit.NUMBER
            raise UnitError(f"cannot divide {a.value} by {b.value}")
        if isinstance(node, ast.Call):
            f = node.func.id
            if f == "round":
                if len(node.args) != 2 or not isinstance(node.args[1], ast.Constant) or type(node.args[1].value) is not int:
                    raise ExpressionError("round needs (value, integer places)")
                return t(node.args[0])
            if f == "abs":
                if len(node.args) != 1:
                    raise ExpressionError("abs takes one argument")
                return t(node.args[0])
            if len(node.args) < 2:
                raise ExpressionError(f"{f} needs at least two arguments")
            us = {t(a) for a in node.args}
            if len(us) != 1:
                raise UnitError(f"{f} arguments must share one unit")
            return us.pop()
        raise ExpressionError("unsupported expression")

    return t(tree)


def evaluate(expr: str, env: dict[str, Quantity], rounding: dict | None = None) -> Quantity:
    tree = parse(expr)

    def ev(node) -> Quantity:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant):
            return Quantity(_const(node, expr), Unit.NUMBER)
        if isinstance(node, ast.Name):
            if node.id not in env:
                raise ExpressionError(f"no value for {node.id}")
            return env[node.id]
        if isinstance(node, ast.UnaryOp):
            v = ev(node.operand)
            return -v if isinstance(node.op, ast.USub) else v
        if isinstance(node, ast.BinOp):
            a, b = ev(node.left), ev(node.right)
            op = node.op
            if isinstance(op, ast.Add):
                return a + b
            if isinstance(op, ast.Sub):
                return a - b
            if isinstance(op, ast.Mult):
                return a * b
            return a / b
        if isinstance(node, ast.Call):
            f = node.func.id
            if f == "round":
                from app.engine.penalties import ROUNDING_MODES

                v = ev(node.args[0])
                places = node.args[1].value
                mode = (rounding or {}).get("mode")
                if mode not in ROUNDING_MODES:
                    raise NotConfigured("ROUNDING_NOT_CONFIGURED", "round() needs the rounding mode decided (D10)")
                return Quantity(v.value.quantize(Decimal(1).scaleb(-places), rounding=ROUNDING_MODES[mode]), v.unit)
            if f == "abs":
                v = ev(node.args[0])
                return Quantity(abs(v.value), v.unit)
            vals = [ev(a) for a in node.args]
            if len({v.unit for v in vals}) != 1:
                raise UnitError(f"{f} arguments must share one unit")
            pick = min if f == "min" else max
            return pick(vals, key=lambda q: q.value)
        raise ExpressionError("unsupported expression")

    return ev(tree)
