"""Parse and repair a single FastExpr expression without evaluating it."""

from __future__ import annotations

import ast
import io
import math
import tokenize
from dataclasses import dataclass, field
from typing import Iterable

from .operators import OperatorCatalog, OperatorSpec, PYRAMID_BANNED_OPERATORS

_ALIASES = {
    "ts_moving_average": "ts_mean", "ts_avg": "ts_mean", "decay_linear": "ts_decay_linear",
    "ts_decay_exponential": "ts_decay_exp_window", "ts_decay_exp": "ts_decay_exp_window",
    "sub": "subtract", "div": "divide", "neg": "reverse",
}
_PARAM_ALIASES = tuple(map(frozenset, (
    ("d", "d1", "day", "days", "lookback", "window", "time"),
    ("p", "power", "y", "exp"), ("factor", "hump"), ("target_tvr", "target"), ("group", "g"),
)))
_INFIX = {
    ast.Add: "add", ast.Sub: "subtract", ast.Mult: "multiply", ast.Div: "divide",
    ast.Pow: "power", ast.And: "and", ast.Or: "or", ast.Not: "not", ast.USub: "reverse",
    ast.Lt: "less", ast.LtE: "less_equal", ast.Eq: "equal", ast.NotEq: "not_equal",
    ast.Gt: "greater", ast.GtE: "greater_equal",
}
_BOOLEAN_OPS = {"and", "or", "not"}
_KEYWORD_PREFIX = "__fast_expr_keyword_"
_GROUP_FIELDS = frozenset({"market", "sector", "industry", "subindustry", "country", "exchange", "currency", "region"})
_DEFAULT_ENUM_ARGS = frozenset({"driver", "ignore", "mode"})


@dataclass
class ValidationResult:
    ok: bool
    fixed_expr: str | None = None
    fixes_applied: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    operators_used: list[str] = field(default_factory=list)
    fields_used: list[str] = field(default_factory=list)
    operator_count: int = 0
    datasets_used: list[str] = field(default_factory=list)

    @property
    def field_count(self) -> int:
        return len(self.fields_used)

    @property
    def dataset_count(self) -> int:
        return len(self.datasets_used)


def _parse_expression(text: str, *, program=False):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("expression must be non-empty")
    tokens = list(tokenize.generate_tokens(io.StringIO(text.strip()).readline))
    previous = None
    for i, item in enumerate(tokens):
        if item.type == tokenize.NAME:
            if item.string.startswith(_KEYWORD_PREFIX):
                raise ValueError("reserved expression identifier")
            # Python reserves these names; FastExpr permits a functional form.
            if item.string in _BOOLEAN_OPS:
                j = i + 1
                while j < len(tokens) and tokens[j].type == tokenize.NL:
                    j += 1
                if (j < len(tokens) and tokens[j].string == "(" and (item.string == "not" or previous is None
                        or previous.string in {"(", ",", "=", "and", "or", "not"})):
                    tokens[i] = item._replace(string=_KEYWORD_PREFIX + item.string)
        if item.type != tokenize.NL:
            previous = item
    return ast.parse(tokenize.untokenize(tokens), mode="exec" if program else "eval")


def _operator_name(node: ast.Name) -> str:
    return node.id.removeprefix(_KEYWORD_PREFIX)


def _render(tree: ast.AST) -> str:
    tokens = tokenize.generate_tokens(io.StringIO(ast.unparse(tree)).readline)
    return tokenize.untokenize(
        item._replace(string=item.string.removeprefix(_KEYWORD_PREFIX))
        if item.type == tokenize.NAME else item for item in tokens
    )


def _param_name(name: str, spec: OperatorSpec) -> str:
    if name in spec.all_args:
        return name
    matches = {p for group in _PARAM_ALIASES if name in group for p in spec.all_args if p in group}
    if len(matches) == 1:
        return matches.pop()
    raise ValueError(f"{spec.name}: unknown or ambiguous parameter {name}")


def _reject_vector_ratio(left, right):
    if (isinstance(left, ast.Call) and isinstance(right, ast.Call)
            and _operator_name(left.func) == "vec_sum" and _operator_name(right.func) == "vec_avg"
            and len(left.args) == len(right.args) == 1
            and ast.dump(left.args[0]) == ast.dump(right.args[0])):
        raise ValueError("degenerate vec_sum(X) / vec_avg(X) ratio")


class _ExpressionChecker(ast.NodeTransformer):
    def __init__(self, catalog: OperatorCatalog | None, scope: str = "REGULAR",
                 banned: frozenset[str] = frozenset(), fill_defaults: bool = False):
        self.catalog, self.scope, self.banned, self.fill_defaults = catalog, scope, banned, fill_defaults
        self.fixes: list[str] = []
        self.operators: list[str] = []
        self.vector_fields = set()

    def visit_Name(self, node):
        if node.id.lower().startswith("rsk88_mfm_ase1_ind_"):
            raise ValueError(f"{node.id}: blacklisted concentration trap")
        if node.id not in self.vector_fields:
            return node
        self.fixes.append(f"VECTOR: {node.id} -> vec_avg({node.id})")
        return self.visit_Call(ast.Call(func=ast.Name(id="vec_avg", ctx=ast.Load()), args=[node], keywords=[]))

    def _operator(self, name: str) -> OperatorSpec | None:
        self.operators.append(name)
        if self.catalog is None:
            return None
        return self.catalog.require(name, self.scope, banned_operators=self.banned)

    def visit_Call(self, node: ast.Call) -> ast.Call:
        if (not isinstance(node.func, ast.Name) or any(arg.arg is None for arg in node.keywords)
                or any(isinstance(arg, ast.Starred) for arg in node.args)):
            raise ValueError("only named operators and explicit arguments are supported")
        name = _operator_name(node.func)
        alias = _ALIASES.get(name)
        if self.catalog is not None and alias and self.catalog.get(alias):
            self.fixes.append(f"{name} -> {alias}")
            name = alias
            node.func.id = alias
        spec = self._operator(name)
        if spec is not None:
            self._bind(node, spec)
        def visit_input(arg):
            if name.startswith("vec_") and isinstance(arg, ast.Name):
                if arg.id in self.vector_fields:
                    return arg
            return self.visit(arg)

        node.args = [visit_input(arg) for arg in node.args]
        for arg in node.keywords:
            arg.value = visit_input(arg.value)
        if name == "divide" and len(node.args) >= 2:
            _reject_vector_ratio(*node.args[:2])
        return node

    def _bind(self, node: ast.Call, spec: OperatorSpec) -> None:
        args = dict(zip(spec.positional, node.args))
        overflow = node.args[len(spec.positional):]
        if not spec.variadic:
            if len(overflow) > len(spec.keyword):
                raise ValueError(f"{spec.name}: too many arguments")
            for name, value in zip(spec.keyword, overflow):
                if name in spec.alternative_keywords:
                    raise ValueError(f"{spec.name}: specify {sorted(spec.alternative_keywords)} by name")
                args[name] = value
                self.fixes.append(f"{spec.name}: moved extra positional argument to {name}=")
        for kw in node.keywords:
            name = _param_name(kw.arg, spec)
            if name in args:
                raise ValueError(f"{spec.name}: duplicate argument {name}")
            args[name] = kw.value
            if kw.arg != name:
                self.fixes.append(f"{spec.name}: {kw.arg}= -> {name}=")
            if name in spec.positional:
                self.fixes.append(f"{spec.name}: moved {name}= to positional slot")
        missing = set(spec.all_args).difference(args, spec.defaults, spec.alternative_keywords)
        if missing:
            raise ValueError(f"{spec.name}: missing required arguments {sorted(missing)}")
        if spec.alternative_keywords and len(spec.alternative_keywords.intersection(args)) != 1:
            raise ValueError(f"{spec.name}: specify exactly one of {sorted(spec.alternative_keywords)}")
        for name, value in list(args.items()):
            if name == "driver":
                val = value.value if isinstance(value, ast.Constant) else value.id if isinstance(value, ast.Name) else None
                if val not in {"gaussian", "uniform", "cauchy"}:
                    raise ValueError(f"{spec.name}: driver must be gaussian, uniform, or cauchy")
            elif name in spec.defaults:
                default_node = ast.parse(spec.defaults[name], mode="eval").body
                if isinstance(default_node, ast.Constant) and isinstance(default_node.value, str):
                    if isinstance(value, ast.Constant) and not isinstance(value.value, str):
                        raise ValueError(f"{spec.name}: {name} requires a string value")
        if self.fill_defaults:
            for name, value in spec.defaults.items():
                if name not in args:
                    args[name] = ast.parse(value, mode="eval").body
                    self.fixes.append(f"{spec.name}: filled default {name}={value}")
        kw_only = {"k"} if spec.name == "kth_element" else set()
        node.args = [args[name] for name in spec.positional if name not in kw_only] + (overflow if spec.variadic else [])
        node.keywords = [ast.keyword(arg=name, value=args[name]) for name in spec.positional if name in kw_only and name in args] + [
            ast.keyword(arg=name, value=args[name]) for name in spec.keyword if name in args
        ]

    def _infix(self, node: ast.AST, operators: list[ast.AST]) -> ast.AST:
        for operator in operators:
            name = _INFIX.get(type(operator))
            if name is None:
                raise ValueError(f"unsupported operator {type(operator).__name__}")
            self._operator(name)
        return ast.NodeTransformer.generic_visit(self, node)

    def visit_BinOp(self, node: ast.BinOp) -> ast.BinOp:
        node = self._infix(node, [node.op])
        if isinstance(node.op, ast.Div):
            _reject_vector_ratio(node.left, node.right)
        return node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.BoolOp:
        return self._infix(node, [node.op] * (len(node.values) - 1))

    def visit_Compare(self, node: ast.Compare) -> ast.Compare:
        if len(node.ops) != 1:
            raise ValueError("chained comparisons are unsupported")
        return self._infix(node, node.ops)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.UnaryOp:
        if isinstance(node.op, (ast.UAdd, ast.USub)) and isinstance(node.operand, ast.Constant) and type(node.operand.value) in {int, float}:
            return ast.NodeTransformer.generic_visit(self, node)
        return self._infix(node, [node.op])

    def visit_Constant(self, node: ast.Constant) -> ast.Constant:
        if type(node.value) not in {str, bool, int, float} or (isinstance(node.value, float) and not math.isfinite(node.value)):
            raise ValueError("unsupported or non-finite literal")
        return node

    def generic_visit(self, node: ast.AST) -> ast.AST:
        if isinstance(node, (ast.Expression, ast.Name, ast.Load, ast.operator, ast.unaryop, ast.boolop, ast.cmpop)):
            return super().generic_visit(node)
        raise ValueError(f"forbidden expression construct: {type(node).__name__}")


def _field_info(node: ast.AST, meta: dict[str, dict] | None, catalog: OperatorCatalog | None = None) -> tuple[list[str], list[str], list[str]]:
    fields: set[str] = set()
    datasets: set[str] = set()
    errors: list[str] = []

    def walk(item: ast.AST, *, vector: bool = False, event_unwrapped: bool = False,
             group: bool = False, enum: bool = False) -> None:
        if isinstance(item, ast.Name):
            name = item.id
            if name in {"true", "false"} or name.lower() == "nan":
                return
            if group and name in _GROUP_FIELDS or enum and name not in (meta or {}):
                return
            if meta is None:
                fields.add(name)
                return
            row = meta.get(name)
            if not isinstance(row, dict):
                errors.append(f"unknown data field: {name}")
                return
            fields.add(name)
            dataset = row.get("dataset", row.get("dataset_id"))
            if isinstance(dataset, dict):
                dataset = dataset.get("id")
            if isinstance(dataset, str) and dataset:
                datasets.add(dataset)
            else:
                errors.append(f"{name}: missing dataset metadata")
            field_type = row.get("type")
            if not isinstance(field_type, str) or not field_type:
                errors.append(f"{name}: missing field type metadata")
            elif field_type.upper() == "VECTOR" and not vector:
                errors.append(f"{name}: VECTOR field must be wrapped in a vec_* operator")
            elif field_type.upper() == "EVENT" and event_unwrapped:
                errors.append(f"{name}: EVENT field cannot be the direct first argument of ts_*")
            return
        if isinstance(item, ast.Call):
            name = _operator_name(item.func)
            spec = catalog.get(name) if catalog else None
            for i, arg in enumerate(item.args):
                slot = spec.positional[i] if spec and i < len(spec.positional) else None
                group_index = 2 if name in {"group_mean", "group_extra"} else 1
                group_slot = (slot in {"group", "g", "g1", "g2"} or name == "group_cartesian_product"
                              or slot is None and name.startswith("group_") and i == group_index)
                walk(arg, vector=vector or name.startswith("vec_"), group=group_slot or group,
                     event_unwrapped=i == 0 and name.startswith("ts_"))
            for kw in item.keywords:
                default = spec.defaults.get(kw.arg) if spec else None
                enum_literal = (isinstance(kw.value, ast.Name) and
                                (kw.value.id == default or kw.arg in _DEFAULT_ENUM_ARGS and kw.value.id == "gaussian"))
                is_first = kw.arg == (spec.positional[0] if spec and spec.positional else "x")
                walk(kw.value, vector=vector or name.startswith("vec_"),
                     group=group or kw.arg in {"group", "g", "g1", "g2"}, enum=enum_literal,
                     event_unwrapped=is_first and name.startswith("ts_"))
            return
        for child in ast.iter_child_nodes(item):
            walk(child, vector=vector)

    walk(node)
    return sorted(fields), sorted(datasets), list(dict.fromkeys(errors))


def _validate(expr: str, checker: _ExpressionChecker, field_meta: dict[str, dict] | None) -> ValidationResult:
    fields: list[str] = []
    datasets: list[str] = []
    try:
        if checker.catalog and field_meta and checker.catalog.get("vec_avg"):
            checker.vector_fields = {name for name, row in field_meta.items()
                                     if isinstance(row, dict) and str(row.get("type")).upper() == "VECTOR"
                                     and not name.lower().startswith("rsk88_mfm_ase1_ind_")}
        tree = checker.visit(_parse_expression(expr))
        fields, datasets, errors = _field_info(tree, field_meta, checker.catalog) if field_meta is not None else ([], [], [])
        fixed_expr = None if errors else _render(tree)
    except (ValueError, SyntaxError, tokenize.TokenError, RecursionError) as exc:
        fixed_expr, errors = None, [f"invalid expression: {exc}"]
    return ValidationResult(not errors, fixed_expr, checker.fixes, errors, list(dict.fromkeys(checker.operators)),
                            fields, len(checker.operators), datasets)


def correct_expression(expr: str, catalog: OperatorCatalog, *, scope: str = "REGULAR", track: str | None = None,
                       banned_operators: Iterable[str] = (), fill_defaults: bool = False,
                       field_meta: dict[str, dict] | None = None) -> ValidationResult:
    """Repair call bindings and optionally validate signal fields and datasets."""
    banned = frozenset(banned_operators)
    if track == "pyramid":
        banned |= PYRAMID_BANNED_OPERATORS
    return _validate(expr, _ExpressionChecker(catalog, scope, banned, fill_defaults), field_meta)


def validate_fields(expr: str, field_meta: dict[str, dict]) -> ValidationResult:
    """Check field existence, dataset membership and input types without a catalog."""
    return _validate(expr, _ExpressionChecker(None), field_meta)


def inspect_expression(expr: str) -> ValidationResult:
    """Extract written operators, including infix forms, without a catalog."""
    return _validate(expr, _ExpressionChecker(None), None)


def expression_inventory(expr: str) -> ValidationResult:
    """Local estimate for submitted FastExpr programs, excluding assignment targets."""
    checker = _ExpressionChecker(None)
    fields, locals_used = set(), set()
    try:
        statements = _parse_expression(expr, program=True).body
        if not statements or not isinstance(statements[-1], ast.Expr):
            raise ValueError("missing result expression")
        for stmt in statements:
            if not isinstance(stmt, ast.Expr) and not (
                isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
            ):
                raise ValueError("unsupported statement")
            node = checker.visit(stmt.value)
            names, _, _ = _field_info(node, None)
            fields.update(set(names) - locals_used)
            if isinstance(stmt, ast.Assign):
                locals_used.add(stmt.targets[0].id)
    except (ValueError, SyntaxError, tokenize.TokenError, RecursionError) as exc:
        return ValidationResult(False, errors=[str(exc)])
    return ValidationResult(True, operators_used=sorted(set(checker.operators)),
                            fields_used=sorted(fields), operator_count=len(checker.operators))
