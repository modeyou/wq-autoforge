"""Exact simulation fingerprints and parameter-insensitive expression shapes."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import tokenize
from collections import Counter
from typing import Mapping

from .ast_corrector import _ExpressionChecker, _parse_expression, _render

_SETTING_ALIASES = {
    "instrument_type": "instrumentType", "test_period": "testPeriod",
    "unit_handling": "unitHandling", "nan_handling": "nanHandling", "max_trade": "maxTrade",
    "selection_handling": "selectionHandling", "selection_limit": "selectionLimit",
    "component_activation": "componentActivation",
}
_SETTING_DEFAULTS = {
    "instrumentType": "EQUITY", "decay": 0, "neutralization": "NONE", "truncation": 0,
    "testPeriod": "P0Y0M", "unitHandling": "VERIFY", "nanHandling": "OFF", "language": "FASTEXPR",
    "visualization": True, "pasteurization": "ON", "maxTrade": "OFF",
}
_SUPER_SETTINGS = {"selectionHandling": "POSITIVE", "selectionLimit": 10, "componentActivation": "IS"}
_UPPERCASE = frozenset({"instrumentType", "region", "universe", "neutralization", "testPeriod",
                        "unitHandling", "nanHandling", "language", "pasteurization", "maxTrade",
                        "selectionHandling", "componentActivation"})
FINGERPRINT_EXPRESSIONS = ("selection", "combo")


def normalize_expression(expression: str) -> str:
    """Strip formatting while preserving whitespace inside quoted literals."""
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("expression must be a non-empty string")
    tokens: list[str] = []
    previous = None
    try:
        for item in tokenize.generate_tokens(io.StringIO(expression.strip()).readline):
            if not item.string.strip() or item.type in {tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT}:
                continue
            if previous in {tokenize.NAME, tokenize.NUMBER} and item.type in {tokenize.NAME, tokenize.NUMBER}:
                tokens.append(" ")
            if item.type == tokenize.COMMENT:
                tokens.extend((item.string, "\n"))
            else:
                tokens.append(item.string)
            previous = item.type
    except (IndentationError, tokenize.TokenError) as exc:
        raise ValueError(f"invalid expression: {exc}") from exc
    return "".join(tokens)


def _settings(settings: Mapping, sim_type: str | None) -> dict:
    if not isinstance(settings, Mapping):
        raise ValueError("settings must be a mapping")
    values = {}
    for key, value in settings.items():
        key = _SETTING_ALIASES.get(key, key)
        if key in values and value != values[key]:
            raise ValueError(f"conflicting setting {key}")
        values[key] = value
    embedded = values.get("type")
    if embedded is not None and sim_type is not None and str(embedded).upper() != sim_type:
        raise ValueError("conflicting simulation types")
    sim_type = sim_type or str(embedded if embedded is not None else
                               "SUPER" if set(values).intersection(_SUPER_SETTINGS) else "REGULAR").upper()
    if sim_type not in {"REGULAR", "SUPER"}:
        raise ValueError(f"unsupported simulation type: {sim_type}")
    required = {"region", "universe", "delay"}
    missing = required.difference(values)
    if missing:
        raise ValueError(f"settings missing required keys: {sorted(missing)}")
    result = {**_SETTING_DEFAULTS, **{key: values[key] for key in required}}
    if sim_type == "SUPER":
        result.update(_SUPER_SETTINGS, type="SUPER", __super__=True)
    for key in result.keys() & values.keys():
        if key != "type" and key != "__super__":
            result[key] = values[key]
    for key in result.keys() & _UPPERCASE:
        result[key] = str(result[key]).upper()
    def integer(key: str) -> int:
        number = float(result[key])
        if not number.is_integer() or isinstance(result[key], bool):
            raise ValueError(f"{key} must be an integer")
        return int(number)
    result["delay"] = integer("delay")
    if sim_type == "SUPER":
        result["selectionLimit"] = integer("selectionLimit")
    for key in ("decay", "truncation"):
        number = float(result[key])
        result[key] = int(number) if number.is_integer() else number
    if not isinstance(result["visualization"], bool):
        raise ValueError("visualization must be a boolean")
    return result


def canonical_settings_dict(settings: Mapping, *, sim_type: str | None = None) -> dict:
    return _settings(settings, sim_type.upper() if sim_type is not None else None)


def canonical_settings(settings: Mapping, *, sim_type: str | None = None) -> str:
    return json.dumps(canonical_settings_dict(settings, sim_type=sim_type), ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"), allow_nan=False)


def simulation_fingerprint(expression: str, settings: Mapping, extras: Mapping | None = None) -> str:
    """Hash an expression, its material settings, and both SUPER code blocks."""
    blocks = [normalize_expression(expression)]
    sim_type = "SUPER" if extras and any(key in extras for key in FINGERPRINT_EXPRESSIONS) else None
    if sim_type == "SUPER":
        for key in FINGERPRINT_EXPRESSIONS:
            blocks.append(normalize_expression(extras[key]) if key in extras else "")
    payload = "\n".join([*blocks, canonical_settings(settings, sim_type=sim_type)])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class _Skeleton(ast.NodeTransformer):
    def visit_Constant(self, node: ast.Constant) -> ast.Name:
        return ast.Name(id="__literal__", ctx=ast.Load())

    def visit_Name(self, node: ast.Name) -> ast.Name:
        return self.visit_Constant(node) if node.id in {"true", "false"} else node

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        if isinstance(node.op, (ast.UAdd, ast.USub)) and isinstance(node.operand, ast.Constant):
            return self.visit_Constant(node.operand)
        return self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> ast.Call:
        node.keywords.sort(key=lambda item: item.arg)
        if isinstance(node.func, ast.Name) and node.func.id.startswith("ts_"):
            for index, argument in enumerate(node.args):
                value = argument
                if isinstance(value, ast.UnaryOp) and isinstance(value.op, (ast.UAdd, ast.USub)):
                    value = value.operand
                if isinstance(value, ast.Constant) and type(value.value) is int:
                    window = abs(value.value)
                    bucket = "__win_short__" if window <= 20 else "__win_med__" if window <= 63 else "__win_long__"
                    node.args[index] = ast.copy_location(ast.Name(id=bucket, ctx=ast.Load()), argument)
        return self.generic_visit(node)


def _skeleton_tree(expr: str) -> ast.Expression:
    try:
        tree = _ExpressionChecker(None).visit(_parse_expression(expr))
        return _Skeleton().visit(tree)
    except (ValueError, SyntaxError, tokenize.TokenError, RecursionError) as exc:
        raise ValueError(f"invalid expression: {exc}") from exc


def structural_skeleton(expr: str) -> str:
    """Keep signal identifiers and operator structure; replace literal knobs."""
    return _render(_skeleton_tree(expr))


def _features(tree: ast.Expression) -> Counter:
    def label(node):
        return (type(node).__name__, node.id if isinstance(node, ast.Name) else node.arg if isinstance(node, ast.keyword) else "")

    result = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Load):
            continue
        result[(label(node),)] += 1
        for i, child in enumerate(ast.iter_child_nodes(node)):
            if not isinstance(child, ast.Load):
                result[(label(node), i, label(child))] += 1
    return result


def _jaccard(left: Counter, right: Counter) -> float:
    return (left & right).total() / (left | right).total()


def expression_similarity(expr_a: str, expr_b: str) -> float:
    """Multiset Jaccard over AST nodes and ordered parent-child edges."""
    return _jaccard(_features(_skeleton_tree(expr_a)), _features(_skeleton_tree(expr_b)))
