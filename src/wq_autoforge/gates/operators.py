"""Operator signatures and permissions from the BRAIN operator endpoint."""

from __future__ import annotations

import ast
import io
import keyword
import re
import tokenize
from dataclasses import dataclass
from types import MappingProxyType
from typing import Iterable, Mapping


PYRAMID_BANNED_OPERATORS = frozenset({"trade_when", "add", "multiply"})
_QUOTES = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"})
_INFIX_SIGNATURE = re.compile(r"\s*([a-zA-Z_]\w*)\s*(?:!=|<=|>=|==|<|>)\s*([a-zA-Z_]\w*)\s*")
_PROMPT_PRIORITY = (
    "ts_rank", "ts_zscore", "ts_mean", "ts_delta", "ts_std_dev", "ts_corr", "ts_covariance",
    "ts_regression", "ts_decay_linear", "ts_backfill", "ts_quantile", "ts_scale",
    "rank", "zscore", "winsorize", "scale", "normalize", "quantile",
    "group_rank", "group_zscore", "group_neutralize", "group_scale", "group_backfill",
    "group_mean", "group_median", "bucket",
    "signed_power", "log", "abs", "sqrt", "sign", "divide", "subtract", "reverse", "hump",
    "pasteurize", "power", "exp", "min", "max", "if_else", "is_nan", "nan_mask",
)
_VECTOR_PROMPT_PRIORITY = ("vec_avg", "vec_sum", "vec_max", "vec_min", "vec_stddev", "vec_count")


@dataclass(frozen=True)
class OperatorSpec:
    name: str
    positional: tuple[str, ...]
    keyword: tuple[str, ...]
    defaults: Mapping[str, str]
    scopes: frozenset[str]
    level: str | int
    variadic: bool = False
    alternative_keywords: frozenset[str] = frozenset()

    @property
    def all_args(self) -> tuple[str, ...]:
        return self.positional + self.keyword


def _signature_args(signature_tail: str) -> list[str]:
    """Split only on commas at the first level, preserving argument examples."""
    depth, start = 0, 1
    result = []
    for item in tokenize.generate_tokens(io.StringIO(signature_tail).readline):
        if item.type != tokenize.OP:
            continue
        if item.string in {"(", "[", "{"}:
            depth += 1
        elif item.string in {")", "]", "}"}:
            depth -= 1
            if depth == 0:
                result.append(signature_tail[start:item.start[1]].strip())
                return result if result != [""] else []
        elif item.string == "," and depth == 1:
            result.append(signature_tail[start:item.start[1]].strip())
            start = item.end[1]
    raise ValueError("unterminated signature")


def _signature_parts(arguments: list[str]) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, str], bool]:
    positional, named, defaults = [], [], {}
    variadic = False
    for i, text in enumerate(arguments, start=1):
        if re.fullmatch(r"\.{2,}", text):
            variadic = True
            continue
        if re.search(r"\s\.{2,}$", text):
            variadic, text = True, text.split()[0]
        if "=" in text:
            name, value = (part.strip() for part in text.split("=", 1))
            if not name.isidentifier() or keyword.iskeyword(name):
                raise ValueError(f"invalid keyword parameter {name!r}")
            parsed = ast.parse(value, mode="eval").body
            if not isinstance(parsed, (ast.Name, ast.Constant, ast.UnaryOp)):
                raise ValueError(f"unsupported default for {name}")
            named.append(name)
            # In the platform signature, lookback=d means a required window.
            if value != "d":
                defaults[name] = value
        else:
            # Examples like bucket(rank(x), ...) and ts_step(1) stand in for
            # the corresponding input slot. Numbered prose names are compacted.
            name = re.sub(r"\s+(?=\d+$)", "", text)
            if not name:
                raise ValueError("empty argument")
            if not name.isidentifier() or keyword.iskeyword(name):
                demo = ast.parse(text, mode="eval").body
                name = (demo.args[0].id if isinstance(demo, ast.Call) and len(demo.args) == 1
                        and isinstance(demo.args[0], ast.Name) else f"arg{i}")
            positional.append(name)
    if len(set(positional + named)) != len(positional) + len(named):
        raise ValueError("duplicate parameter")
    return tuple(positional), tuple(named), defaults, variadic


def _parse_spec(name: str, definition: str, scopes: frozenset[str], level: str | int) -> OperatorSpec:
    signatures = re.split(r"\s+or\s+(?=" + re.escape(name) + r"\s*\()", definition.strip().translate(_QUOTES))
    parts = []
    for signature in signatures:
        call = re.match(re.escape(name) + r"\s*(?=\()", signature)
        if call:
            parts.append(_signature_parts(_signature_args(signature[call.end():])))
        elif infix := _INFIX_SIGNATURE.fullmatch(signature):
            parts.append((infix.groups(), (), {}, False))
        elif signature == name:
            parts.append(((), (), {}, False))
        else:
            raise ValueError(f"unsupported signature {definition!r}")
    positional, named, defaults, variadic = parts[0]
    alternatives: set[str] = set()
    if len(parts) > 1:
        shared = set(named).intersection(*(set(part[1]) for part in parts[1:]))
        ordered = dict.fromkeys(key for part in parts for key in part[1])
        alternatives = set(ordered) - shared
        if (any(p != positional or v != variadic for p, _, _, v in parts)
                or any(len(set(n) - shared) != 1 for _, n, _, _ in parts)):
            raise ValueError("unsupported overloads")
        named = tuple(ordered)
        defaults = {key: defaults[key] for key in named if key in shared and key in defaults}
    return OperatorSpec(name, positional, named, MappingProxyType(defaults), scopes, level, variadic,
                        frozenset(alternatives))


class OperatorCatalog:
    def __init__(self, specs: Mapping[str, OperatorSpec], banned_operators: Iterable[str] = ()):
        self._specs = MappingProxyType(dict(specs))
        self.banned_operators = frozenset(banned_operators)

    @classmethod
    def from_platform_json(cls, raw_ops: list[dict] | dict, *, banned_operators: Iterable[str] = ()) -> OperatorCatalog:
        rows = raw_ops.get("results") if isinstance(raw_ops, dict) else raw_ops
        if not isinstance(rows, list):
            raise ValueError("expected BRAIN operators list or results wrapper")
        specs = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"].isidentifier():
                raise ValueError("operator row is missing a valid name")
            name, level = row["name"], row.get("level")
            if level is None or row.get("in_list", True) is not True:
                continue
            scopes = row.get("scope")
            if not isinstance(scopes, list) or any(not isinstance(item, str) for item in scopes):
                raise ValueError(f"{name}: operator scope must be a list of strings")
            definition = row.get("definition")
            if not isinstance(definition, str) or name in specs:
                raise ValueError(f"{name}: missing definition or repeated operator")
            try:
                specs[name] = _parse_spec(name, definition, frozenset(scopes), level)
            except (ValueError, SyntaxError, tokenize.TokenError) as exc:
                raise ValueError(f"{name}: {exc}") from exc
        return cls(specs, banned_operators)

    def get(self, name: str) -> OperatorSpec | None:
        return self._specs.get(name)

    def require(self, name: str, scope: str, *, banned_operators: Iterable[str] = ()) -> OperatorSpec:
        spec = self.get(name)
        if spec is None:
            raise ValueError(f"unknown or unavailable operator: {name}")
        if scope not in spec.scopes:
            raise ValueError(f"{name}: not permitted in {scope} scope")
        if name in self.banned_operators or name in banned_operators:
            raise ValueError(f"{name}: banned operator")
        return spec

    def valid_names(self, scope: str = "REGULAR") -> frozenset[str]:
        return frozenset(name for name, spec in self._specs.items()
                         if scope in spec.scopes and name not in self.banned_operators)

    def prompt_subset(self, scope: str = "REGULAR", *, banned_operators: Iterable[str] = (),
                      include_vector: bool = False, priority_ops: Iterable[str] = (),
                      limit: int = 45) -> list[str]:
        banned = self.banned_operators | frozenset(banned_operators)
        available = {name for name, spec in self._specs.items()
                     if scope in spec.scopes and name not in banned}
        ordered = [str(name) for name in priority_ops if isinstance(name, str)]
        if include_vector:
            ordered.extend(_VECTOR_PROMPT_PRIORITY)
        ordered.extend(_PROMPT_PRIORITY)
        return list(dict.fromkeys(name for name in ordered if name in available))[:limit]
