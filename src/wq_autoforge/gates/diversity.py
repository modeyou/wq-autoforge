"""Reject duplicate structures and report closely related batch members."""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass
from itertools import combinations

from .ast_corrector import _operator_name, _parse_expression
from .fingerprint import _features, _jaccard, _render, _skeleton_tree, normalize_expression


NEAR_DUPLICATE_THRESHOLD = 0.85


@dataclass(frozen=True)
class SimilarPair:
    left: int
    right: int
    similarity: float


@dataclass(frozen=True)
class DiversityCheck:
    ok: bool
    total: int
    unique_expressions: int
    unique_structures: int
    near_duplicate_pairs: list[SimilarPair]
    mean_similarity: float | None
    max_similarity: float | None
    reasons: list[str]


def check_batch_diversity(expressions: list[str]) -> DiversityCheck:
    structures = []
    normalized = set()
    features = []
    for i, expr in enumerate(expressions):
        try:
            tree = _skeleton_tree(expr)
            structures.append(_render(tree))
            normalized.add(normalize_expression(expr))
            features.append(_features(tree))
        except ValueError as exc:
            raise ValueError(f"batch expression {i}: {exc}") from exc
    similarities = maximum = 0.0
    pair_count = 0
    similar_pairs = []
    for i, j in combinations(range(len(features)), 2):
        similarity = _jaccard(features[i], features[j])
        similarities += similarity
        maximum = max(maximum, similarity)
        pair_count += 1
        if similarity >= NEAR_DUPLICATE_THRESHOLD:
            similar_pairs.append(SimilarPair(i, j, similarity))
    reasons = []
    if not expressions:
        reasons.append("batch has no expressions")
    if similar_pairs:
        reasons.append(f"{len(similar_pairs)} pair(s) at or above Jaccard {NEAR_DUPLICATE_THRESHOLD}")
    return DiversityCheck(not reasons, len(expressions), len(normalized), len(set(structures)), similar_pairs,
                          similarities / pair_count if pair_count else None, maximum if pair_count else None, reasons)


def theme_diversity_axes(expressions: list[str]) -> dict:
    wrappers, windows = set(), set()
    for expression in expressions:
        root = _parse_expression(expression).body
        wrappers.add(_operator_name(root.func) if isinstance(root, ast.Call) else type(root).__name__)
        for node in ast.walk(root):
            if not isinstance(node, ast.Call) or not _operator_name(node.func).startswith("ts_"):
                continue
            args = node.args[1:] + [kw.value for kw in node.keywords if kw.arg in {"d", "window", "lookback"}]
            for arg in args:
                if isinstance(arg, ast.Constant) and type(arg.value) is int and arg.value > 0:
                    windows.add("short" if arg.value <= 20 else "medium" if arg.value <= 63 else "long")
                    break
    return {"outer_wrappers": sorted(wrappers), "window_buckets": sorted(windows)}


def compute_diversity_scorecard(simulations: list[dict]) -> dict:
    """Summarize diversity and simulation statuses for a review window."""
    check = check_batch_diversity([row["expression"] for row in simulations])
    return {
        "total": check.total,
        "unique_expressions": check.unique_expressions,
        "unique_structures": check.unique_structures,
        "unique_structure_ratio": check.unique_structures / check.total if check.total else None,
        "near_duplicate_pair_count": len(check.near_duplicate_pairs),
        "mean_similarity": check.mean_similarity,
        "max_similarity": check.max_similarity,
        "status_counts": dict(Counter(row["status"] for row in simulations if "status" in row)),
    }
