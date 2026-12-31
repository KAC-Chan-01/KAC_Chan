"""Shared safe XP curve evaluation and validation for both Discord bot and Web UI."""

from __future__ import annotations

import ast
import math
import operator
from typing import Any

MAX_XP_CAP = 10**12
MAX_TABLE_LEVELS = 100_000
MIN_CURVE_STEP_XP = 10
CURVE_SAMPLE_MAX_LEVEL = 1000
MAX_ADMIN_XP_ADJUST = 100_000_000

_SAFE_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_SAFE_UNARYOPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_SAFE_FUNCS = {
    "sqrt": math.sqrt,
    "pow": math.pow,
    "floor": math.floor,
    "ceil": math.ceil,
    "round": round,
    "min": min,
    "max": max,
    "log": math.log,
    "log10": math.log10,
    "abs": abs,
}


def _eval_ast_node(node: ast.AST, level: int) -> float:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body, level)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.Name) and node.id == "level":
        return float(level)
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BINOPS:
        left = _eval_ast_node(node.left, level)
        right = _eval_ast_node(node.right, level)
        if isinstance(node.op, ast.Pow) and abs(right) > 50:
            raise ValueError("Exponent too large in formula.")
        return float(_SAFE_BINOPS[type(node.op)](left, right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARYOPS:
        return float(_SAFE_UNARYOPS[type(node.op)](_eval_ast_node(node.operand, level)))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SAFE_FUNCS:
        args = [_eval_ast_node(arg, level) for arg in node.args]
        return float(_SAFE_FUNCS[node.func.id](*args))
    raise ValueError("Unsupported syntax in formula.")


def _eval_curve_raw(curve: dict[str, Any], level: int, parsed_tree: ast.AST | None = None) -> float:
    """Evaluate a curve at `level` without swallowing errors (used by validator and runtime)."""
    ctype = curve.get("type", "polynomial")
    if ctype == "linear":
        base = float(curve.get("base", 100))
        step = float(curve.get("step", 50))
        return base + step * level
    if ctype == "exponential":
        base = float(curve.get("base", 100))
        rate = float(curve.get("rate", 1.25))
        if not (math.isfinite(base) and math.isfinite(rate)):
            raise ValueError("Non-finite exponential parameters.")
        try:
            val = base * (rate ** level)
        except OverflowError:
            if base > 0 and rate > 1.0:
                return float(MAX_XP_CAP)
            raise
        if not math.isfinite(val) and base > 0 and rate > 1.0:
            return float(MAX_XP_CAP)
        return val
    if ctype == "custom":
        if parsed_tree is None:
            formula = str(curve.get("formula", "5 * level^2 + 50 * level + 100")).strip().replace("^", "**")
            parsed_tree = ast.parse(formula, mode="eval")
        return _eval_ast_node(parsed_tree, level)
    # polynomial
    a = float(curve.get("a", 5))
    b = float(curve.get("b", 50))
    c = float(curve.get("c", 100))
    return a * (level ** 2) + b * level + c


def validate_custom_formula(
    formula: str,
    *,
    min_step: int = MIN_CURVE_STEP_XP,
    sample_max: int = CURVE_SAMPLE_MAX_LEVEL,
) -> tuple[bool, str]:
    """Verify a custom XP formula is safe and returns a finite value >= min_step for levels 0..sample_max."""
    cleaned = str(formula or "").strip().replace("^", "**")
    if not cleaned:
        return False, "Formula cannot be empty."
    if len(cleaned) > 180:
        return False, "Formula is too long (maximum 180 characters)."
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError as e:
        return False, f"Invalid formula syntax: {e.msg}."

    for lvl in range(0, sample_max + 1):
        try:
            val = _eval_ast_node(tree, lvl)
        except ZeroDivisionError:
            return False, f"Formula divides by zero at level {lvl}."
        except Exception as e:
            return False, f"Invalid formula at level {lvl}: {e}"
        if not math.isfinite(val) or val < min_step:
            return (
                False,
                f"Formula must return a finite value of at least {min_step} XP at every level "
                f"(got {val} at level {lvl}).",
            )
    return True, "OK"


def validate_curve(
    curve: dict[str, Any],
    *,
    min_step: int = MIN_CURVE_STEP_XP,
    sample_max: int = CURVE_SAMPLE_MAX_LEVEL,
) -> tuple[bool, str]:
    """Validate any curve type across levels 0..sample_max before saving."""
    if not isinstance(curve, dict):
        return False, "Invalid curve configuration."

    ctype = str(curve.get("type", "")).strip().lower()
    if ctype not in ("polynomial", "linear", "exponential", "custom"):
        return False, "Invalid curve type."

    parsed_tree: ast.AST | None = None
    if ctype == "custom":
        ok, err = validate_custom_formula(
            str(curve.get("formula", "")),
            min_step=min_step,
            sample_max=sample_max,
        )
        return ok, err

    if ctype == "exponential":
        try:
            base = float(curve.get("base", 100))
            rate = float(curve.get("rate", 1.25))
        except (TypeError, ValueError):
            return False, "Exponential parameters must be numbers."
        if not (math.isfinite(base) and math.isfinite(rate)):
            return False, "Exponential parameters must be finite numbers."
        if rate <= 1.0 or rate > 5.0:
            return False, "Exponential rate must be between 1.01 and 5.0."
        if base < min_step:
            return False, f"Exponential base must be at least {min_step} XP."
    elif ctype == "linear":
        try:
            base = float(curve.get("base", 100))
            step = float(curve.get("step", 50))
        except (TypeError, ValueError):
            return False, "Linear parameters must be numbers."
        if not (math.isfinite(base) and math.isfinite(step)):
            return False, "Linear parameters must be finite numbers."
    else:  # polynomial
        try:
            a = float(curve.get("a", 5))
            b = float(curve.get("b", 50))
            c = float(curve.get("c", 100))
        except (TypeError, ValueError):
            return False, "Polynomial parameters must be numbers."
        if not (math.isfinite(a) and math.isfinite(b) and math.isfinite(c)):
            return False, "Polynomial parameters must be finite numbers."

    for lvl in range(0, sample_max + 1):
        try:
            val = _eval_curve_raw(curve, lvl, parsed_tree=parsed_tree)
        except Exception as e:
            return False, f"Curve failed at level {lvl}: {e}"
        if not math.isfinite(val) or val < min_step:
            return (
                False,
                f"Curve must require at least {min_step} XP at every level "
                f"(got {val} at level {lvl}).",
            )
    return True, "OK"


def xp_needed_for_next_level(curve: dict[str, Any], level: int) -> int:
    """Return XP required to advance from `level` to `level + 1`."""
    try:
        val = _eval_curve_raw(curve, level)
    except Exception:
        val = 5 * (level ** 2) + 50 * level + 100

    if not math.isfinite(val) or val < 1:
        return 1
    return min(MAX_XP_CAP, int(round(val)))
