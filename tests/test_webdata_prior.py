import json
from zipfile import ZipFile
import zlib

import msgpack
import pytest

from wq_autoforge.gates import webdata_prior
from wq_autoforge.gates.webdata_prior import diagnose_dataset, inventory, rank_region


def _stat(n, sharpe, fitness=0.5):
    return {"count": n, "sharpe_ratio": sharpe, "fitness_ratio": fitness}


@pytest.fixture
def webdata_zip(tmp_path):
    pack = tmp_path / "WebData_质量.zip"
    stem = "dataset1_USA_TOP1000_Delay1"
    info = {
        "USA_1": {
            "sub_beg_time": "2016-01-01", "sub_end_time": "2026-02-17",
            "isos": {
                "total_count": 5000, "mean": _stat(5000, 0.5), "category": {"新闻": _stat(500, 0.6)},
                "dataset": {"dataset1": _stat(3000, 0.7), "dataset2": _stat(1001, 0.3),
                            "dataset3": _stat(3001, 0.8)},
                "datafield": {"late_field": _stat(40, 0.55, float("nan"))},
            },
            "neutralization": {
                "dataset": {"dataset1": {"SLOW": _stat(80, 0.8), "FAST": _stat(20, 0.7)}},
                "datafield": {}, "category": {},
            },
        },
    }
    profile = {
        "late_field": {
            "CoverageRatio": [0.1] * 5 + [0.72, 0.6, 0.2, 0.3, 0.2],
            "frequency": ["monthly", "quarterly"], "IntegerStatus": [1], "NegativeValues": [-1] * 10,
            "yearly_distribution": "[{(0, 1): 80, (1, 2): 20}]",
        },
        "missing_field": {"CoverageRatio": [0.5] * 9 + [None], "yearly_distribution": "malformed"},
    }
    with ZipFile(pack, "w") as archive:
        archive.writestr("data/dataSetList.json", json.dumps([stem, "profileonly_USA_TOP3000_Delay1", "bad_stem"]))
        archive.writestr("data/oth/info_data.bin", zlib.compress(msgpack.packb(info)))
        archive.writestr(f"data/{stem}.bin", zlib.compress(msgpack.packb(profile)))
        archive.writestr("data/profileonly_USA_TOP3000_Delay1.bin", zlib.compress(msgpack.packb(profile)))
    return pack


def test_inventory_and_quality_rank(webdata_zip):
    report = inventory(webdata_zip)
    assert report["regions"]["USA_1"]["datasets"] == 3
    assert report["profile_count"] == 2 and report["listed_profile_count"] == 3
    assert report["malformed_profiles"] == ["bad_stem"]
    assert report["profiles_without_community"] == ["USA_1:profileonly"]
    ranking = rank_region(webdata_zip, "usa", 1)
    assert [row["dataset"] for row in ranking["sweet_spot"]] == ["dataset1"]
    assert [row["dataset"] for row in ranking["traps"]] == ["dataset2"]
    sweet = ranking["sweet_spot"][0]
    assert sweet["best_neuts"][0]["neut"] == "SLOW"
    assert sweet["novel_neuts"][0]["neut"] == "FAST"
    assert ranking["profile_only_datasets"] == ["profileonly"]
    assert ranking["categories"][0]["category"] == "新闻"
    assert ranking["fields"][0]["fitness"] is None


def test_diagnose_reports_universe_resolution_and_missing_data(webdata_zip):
    report = diagnose_dataset(webdata_zip, "USA", 1, "dataset1")
    assert report["profile"]["match"] == "other_universe"
    assert report["profile"]["universe"] == "TOP1000"
    late, missing = report["fields"]
    assert late["usable_start_year"] == 2021
    assert late["window_floor"] == 63 and late["window_recommended"] == 126
    assert late["bin_concentration"] == pytest.approx(0.8)
    assert "BACKFILL_REQUIRED" in late["flags"]
    assert "MISSING_RECENT_COVERAGE" in missing["flags"]
    assert missing["distribution_status"] == "MALFORMED"
    assert report["flags"]["NEEDS_RANK"] == 1
    assert diagnose_dataset(webdata_zip, "USA", 1, "profileonly")["community"]["count"] is None
    with pytest.raises(ValueError, match="No field profile"):
        diagnose_dataset(webdata_zip, "USA", 1, "dataset2")
    partial = diagnose_dataset(webdata_zip, "USA", 1, "dataset2", allow_partial=True)
    assert partial["profile"]["match"] == "unavailable"
    assert partial["community"]["count"] == 1001 and partial["fields"] == []


def test_diagnose_cache_key_uses_file_and_returns_isolated_copies(webdata_zip, monkeypatch):
    webdata_prior.clear_diagnose_cache()
    calls = []
    original = webdata_prior._diagnose_dataset

    def counted(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(webdata_prior, "_diagnose_dataset", counted)
    first = diagnose_dataset(webdata_zip, "USA", 1, "dataset1")
    first["profile"]["universe"] = "MUTATED"
    second = diagnose_dataset(webdata_zip, "USA", 1, "dataset1")
    assert len(calls) == 1
    assert second["profile"]["universe"] == "TOP1000"
