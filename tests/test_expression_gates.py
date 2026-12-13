import pytest

from wq_autoforge.gates.ast_corrector import correct_expression, validate_fields
from wq_autoforge.gates.diversity import check_batch_diversity, compute_diversity_scorecard
from wq_autoforge.gates.fingerprint import (
    expression_similarity, normalize_expression, simulation_fingerprint, structural_skeleton,
)
from wq_autoforge.gates.operators import OperatorCatalog


def operator(name, definition, *, scope=("REGULAR",), **overrides):
    return {"name": name, "definition": definition, "scope": list(scope), "level": "ALL", **overrides}


@pytest.fixture
def catalog():
    return OperatorCatalog.from_platform_json({"results": [
        operator("rank", "rank(x, rate=2)"),
        operator("ts_mean", "ts_mean(x, d)"),
        operator("ts_backfill", "ts_backfill(x, lookback=d, k=1)"),
        operator("ts_decay_linear", "ts_decay_linear(x, d, dense=false)"),
        operator("signed_power", "signed_power(x, y)"),
        operator("multiply", "multiply(x ,y, ... , filter=false), x * y"),
        operator("add", "add(x, y, filter=false), x + y"),
        operator("less", "input1 < input2"),
        operator("and", "and(input1, input2)"),
        operator("group_rank", "group_rank(x, group)"),
        operator("vec_avg", "vec_avg(x)"),
        operator("vec_sum", "vec_sum(x)"),
        operator("divide", "divide(x, y)"),
        operator("hump", "hump(x, hump = 0.01)"),
        operator("bucket", 'bucket(rank(x), range=\u201c0, 1, 0.1\u201d, skipBoth=False)\n'
                 'or bucket(rank(x), buckets=\u201c2,5,6\u201d, skipBoth=False)'),
        operator("ghost", "nonsense", **{"level": None}),
        operator("unlisted", "unlisted(x)", in_list=False),
        operator("super_only", "super_only(x)", scope=("SUPER",)),
        operator("combo_only", "combo_only(x)", scope=("COMBO",)),
    ]})


def test_vector_defences(catalog):
    for expr in ("divide(vec_sum(sentiment), vec_avg(sentiment))", "rank(vec_sum(sentiment)/vec_avg(sentiment))"):
        rejected = correct_expression(expr, catalog, field_meta=FIELDS)
        assert not rejected.ok and "degenerate" in rejected.errors[0]
    fixed = correct_expression("rank(sentiment)", catalog, field_meta=FIELDS)
    assert fixed.fixed_expr == "rank(vec_avg(sentiment))" and fixed.operator_count == 2 and fixed.fixes_applied
    assert not correct_expression("rank(rsk88_mfm_ase1_ind_x)", catalog).ok


FIELDS = {
    "close": {"dataset": {"id": "prices"}, "type": "MATRIX"},
    "returns": {"dataset": {"id": "prices"}, "type": "MATRIX"},
    "sentiment": {"dataset_id": "sentiment", "type": "VECTOR"},
    "earnings": {"dataset_id": "financials", "type": "EVENT"},
}


def test_operator_whitelist_and_scope(catalog):
    assert {"ghost", "unlisted", "super_only", "combo_only"}.isdisjoint(catalog.valid_names())
    assert catalog.valid_names("SUPER") == {"super_only"}
    assert catalog.valid_names("COMBO") == {"combo_only"}
    assert catalog.get("ts_mean").all_args == ("x", "d")
    assert catalog.get("less").positional == ("input1", "input2")
    assert catalog.get("multiply").variadic
    assert correct_expression("super_only(close)", catalog, scope="SUPER").ok


def test_malformed_whitelisted_operator_fails_early():
    with pytest.raises(ValueError, match="broken"):
        OperatorCatalog.from_platform_json([operator("broken", "broken(x, d")])


def test_correct_operator_parameter_aliases_and_overflow(catalog):
    result = correct_expression("rank(decay_linear(ts_avg(x=close, lookback=20), days=5, dense=true), 0)",
                                catalog, field_meta=FIELDS)
    assert result.ok, result.errors
    assert result.fixed_expr == "rank(ts_decay_linear(ts_mean(close, 20), 5, dense=true), rate=0)"
    assert result.operators_used == ["rank", "ts_decay_linear", "ts_mean"]
    assert result.operator_count == 3
    assert result.fields_used == ["close"]
    assert any("lookback=" in fix for fix in result.fixes_applied)
    assert correct_expression("signed_power(close, exp=2)", catalog).fixed_expr == "signed_power(close, 2)"
    assert correct_expression("group_rank(close, g=industry)", catalog).fixed_expr == "group_rank(close, industry)"
    assert correct_expression("hump(close, factor=.01)", catalog).fixed_expr == "hump(close, hump=0.01)"


def test_live_style_signatures_and_defaults(catalog):
    assert correct_expression("ts_backfill(close, 20)", catalog, fill_defaults=True).fixed_expr == \
        "ts_backfill(close, lookback=20, k=1)"
    bucket = correct_expression('bucket(rank(close), buckets="2,5,6")', catalog, fill_defaults=True)
    assert bucket.ok, bucket.errors
    assert bucket.fixed_expr == "bucket(rank(close, rate=2), skipBoth=False, buckets='2,5,6')"
    assert correct_expression("multiply(close, returns, sentiment, filter=true)", catalog).ok
    assert correct_expression("and(close < 3, returns < 4)", catalog, field_meta=FIELDS).operator_count == 3


@pytest.mark.parametrize(("expr", "error"), [
    ("ts_mean(close, 20", "invalid expression"),
    ("[close for x in returns]", "forbidden expression construct"),
    ("obj.ts_mean(close, 20)", "only named operators"),
    ("ts_mean(*(close, 20))", "explicit arguments"),
    ("rank(close, **settings)", "explicit arguments"),
    ("ghost(close)", "unknown or unavailable operator"),
    ("unlisted(close)", "unknown or unavailable operator"),
    ("decay_exp(close, 20)", "unknown or unavailable operator"),
    ("ts_decay_exp(close, 20)", "unknown or unavailable operator"),
    ("super_only(close)", "not permitted in REGULAR"),
    ("ts_mean(close, seconds=20)", "unknown or ambiguous parameter"),
    ("ts_mean(close, 20, window=30)", "duplicate argument d"),
    ("ts_mean(close, d=20, d=30)", "duplicate argument d"),
    ("ts_mean(close)", "missing required arguments"),
    ("ts_backfill(close)", "missing required arguments"),
    ("rank(close, 1, 2)", "too many arguments"),
    ('bucket(close, range="0,1,0.1", buckets="2,5,6")', "exactly one"),
])
def test_syntax_catalog_and_binding_rejections(catalog, expr, error):
    result = correct_expression(expr, catalog)
    assert not result.ok
    assert result.fixed_expr is None
    assert error in result.errors[0]


@pytest.mark.parametrize("expr", ["add(close, 1)", "multiply(close, 2)", "close + 1", "close * 2"])
def test_pyramid_bans_apply_to_functional_and_infix_spelling(catalog, expr):
    assert correct_expression(expr, catalog).ok
    result = correct_expression(expr, catalog, track="pyramid")
    assert not result.ok and "banned operator" in result.errors[0]


def test_field_guards_and_distinct_dataset_counts():
    result = validate_fields("group_rank(ts_mean(vec_avg(sentiment), 20), sector) < rank(close / returns)", FIELDS)
    assert result.ok, result.errors
    assert result.field_count == 3 and result.dataset_count == 2
    assert result.datasets_used == ["prices", "sentiment"]
    assert not validate_fields("rank(sector)", FIELDS).ok
    assert not validate_fields("rank(sentiment)", FIELDS).ok
    assert not validate_fields("ts_mean(earnings, 20)", FIELDS).ok
    assert validate_fields("ts_mean(rank(earnings), 20)", FIELDS).ok
    assert not validate_fields("rank(unknown_field)", FIELDS).ok
    assert not validate_fields("rank(close)", {"close": {"type": "MATRIX"}}).ok


def test_fingerprint_ignores_format_but_hashes_material_settings_and_super_blocks():
    settings = {"region": "USA", "universe": "TOP3000", "delay": 1}
    regular = simulation_fingerprint("rank(close)", settings)
    assert len(regular) == 64
    assert simulation_fingerprint(" rank( close ) ", dict(settings, region="usa", decay=0.0, max_trade="off")) == regular
    assert simulation_fingerprint("rank(close)", dict(settings, delay=0)) != regular
    assert simulation_fingerprint("rank(close)", settings, {"selection": "rank(close)", "combo": "1"}) != regular
    super_settings = dict(settings, type="SUPER", selection_limit=20)
    a = simulation_fingerprint("rank(close)", super_settings, {"selection": "1", "combo": "23"})
    b = simulation_fingerprint("rank(close)", super_settings, {"selection": "12", "combo": "3"})
    assert a != b
    assert a != simulation_fingerprint("rank(close)", dict(super_settings, selection_limit=10),
                                       {"selection": "1", "combo": "23"})
    assert normalize_expression('bucket(close, range="a b")') == 'bucket(close,range="a b")'


def test_diversity_and_scorecard_distinguish_parameter_spin_from_structure():
    first, spin, other = "rank(ts_mean(close, -20))", "rank(ts_mean(close, 50))", "vec_avg(sentiment)"
    assert structural_skeleton(first) != structural_skeleton(spin)
    assert "__win_short__" in structural_skeleton(first) and "__win_med__" in structural_skeleton(spin)
    assert expression_similarity(first, spin) < 0.85
    assert expression_similarity(first, "rank(ts_mean(close, 5))") == 1.0
    assert expression_similarity(first, other) < 0.85
    assert check_batch_diversity([first, spin, other]).ok
    same_bucket = "rank(ts_mean(close, 5))"
    result = check_batch_diversity([first, spin, same_bucket, other])
    assert not result.ok and result.unique_expressions == 4 and result.unique_structures == 3
    assert [(p.left, p.right) for p in result.near_duplicate_pairs] == [(0, 2)]
    scorecard = compute_diversity_scorecard([
        {"expression": item, "status": "DONE"} for item in (first, spin, same_bucket, other)
    ])
    assert scorecard["near_duplicate_pair_count"] == 1 and scorecard["status_counts"] == {"DONE": 4}
    assert not check_batch_diversity([]).ok
    with pytest.raises(ValueError, match="batch expression 1"):
        check_batch_diversity([first, "rank("])
