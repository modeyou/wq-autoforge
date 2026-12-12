"""Read the offline WebDataScope quality archive without extracting files."""

from __future__ import annotations

import ast
from collections import Counter
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import re
from statistics import fmean, median
from typing import Any
from zipfile import ZipFile
import zlib

import msgpack

from .checks import _number

_STEM = re.compile(r"(.+?)_([A-Z]{2,4})_(.+)_Delay(\d+)")
_RISK_NEUTS = {"SLOW", "FAST", "CROWDING", "STATISTICAL", "REVERSION_AND_MOMENTUM"}
_CADENCE_WINDOWS = {
    "daily": (5, 20), "weekly": (21, 21), "monthly": (21, 63),
    "quarterly": (63, 126), "semi-annual": (126, 252),
}


def _read_bin(archive: ZipFile, member: str) -> dict:
    data = msgpack.unpackb(zlib.decompress(archive.read(member)), raw=False, strict_map_key=False)
    if not isinstance(data, dict):
        raise ValueError(f"WebData {member} is not an object")
    return data


def _catalog(archive: ZipFile) -> tuple[dict, dict[tuple[str, str, str, int], str], list[str]]:
    entries = json.loads(archive.read("data/dataSetList.json").decode("utf-8"))
    if not isinstance(entries, list) or any(not isinstance(stem, str) for stem in entries):
        raise ValueError("WebData dataset catalog must be a list of file stems")
    profiles = {}
    malformed = []
    for stem in entries:
        match = _STEM.fullmatch(stem)
        if not match:
            malformed.append(stem)
            continue
        dataset, region, universe, delay = match.groups()
        key = (dataset, region, universe, int(delay))
        if key in profiles:
            raise ValueError(f"Duplicate WebData profile: {stem}")
        profiles[key] = stem
    return _read_bin(archive, "data/oth/info_data.bin"), profiles, malformed


def _window(region_stats: dict) -> dict[str, str | None]:
    return {"begin": region_stats.get("sub_beg_time"), "end": region_stats.get("sub_end_time")}


def _years(region_stats: dict) -> list[int]:
    end = region_stats.get("sub_end_time")
    match = re.match(r"\d{4}", end) if isinstance(end, str) else None
    if not match:
        raise ValueError("WebData region is missing a valid window end year")
    # The last bucket is the last *complete* calendar year before the archive cutoff.
    end_year = int(match[0])
    return list(range(end_year - 10, end_year))


def _community(record: dict) -> dict[str, float | int | None]:
    count = _number(record.get("count"))
    return {
        "count": int(count) if count is not None else None,
        "sharpe": _number(record.get("sharpe_ratio")),
        "fitness": _number(record.get("fitness_ratio")),
    }


def inventory(zip_path: str | Path) -> dict:
    with ZipFile(zip_path) as archive:
        info, profiles, malformed = _catalog(archive)
    by_config = Counter(f"{region}/{universe}/D{delay}" for _, region, universe, delay in profiles)
    coverage = {}
    no_community = []
    for key, row in sorted(info.items()):
        region, delay = key.rsplit("_", 1)
        stats = row["isos"]
        profiled = {ds for ds, reg, _, d in profiles if region == reg and d == int(delay)}
        no_community.extend(f"{key}:{ds}" for ds in sorted(profiled - stats["dataset"].keys()))
        coverage[key] = {
            "window": _window(row), "submission_count": stats["total_count"],
            "mean_sharpe": _number(stats["mean"].get("sharpe_ratio")),
            "mean_fitness": _number(stats["mean"].get("fitness_ratio")),
            "datasets": len(stats["dataset"]), "fields": len(stats["datafield"]),
            "categories": len(stats["category"]),
        }
    return {
        "profile_count": len(profiles), "listed_profile_count": len(profiles) + len(malformed),
        "profiles_by_config": dict(sorted(by_config.items())), "regions": coverage,
        "malformed_profiles": malformed, "profiles_without_community": no_community,
    }


class RegionUnavailable(ValueError):
    pass


def _region(info: dict, region: str, delay: int) -> tuple[str, dict]:
    key = f"{region.upper()}_{delay}"
    if key not in info:
        raise RegionUnavailable(f"{key} is not covered by WebData; available: {', '.join(sorted(info))}")
    return key, info[key]


def _quality(stats: dict, baseline: dict) -> str:
    count, sharpe, fitness = (stats[k] for k in ("count", "sharpe", "fitness"))
    mean_sharpe, mean_fitness = baseline["sharpe"], baseline["fitness"]
    if count is None or sharpe is None:
        return "NO_CROWD_DATA"
    if count >= 1000 and sharpe < 0.8 * mean_sharpe:
        return "TRAP"
    if count < 50:
        quality = "UNVERIFIED"
    elif count < 100:
        quality = "THIN"
    elif count <= 3000 and sharpe >= 1.1 * mean_sharpe:
        quality = "SWEET_SPOT"
    elif count <= 30_000:
        quality = "VERIFIED"
    else:
        quality = "SATURATED"
    if count >= 1000 and fitness is not None and mean_fitness is not None and fitness < 0.8 * mean_fitness:
        return quality + "+LOW_FITNESS"
    return quality


def _neutralizations(records: dict, min_count: int) -> list[dict]:
    values = {name: _community(row) for name, row in records.items()}
    total = sum(row["count"] or 0 for row in values.values())
    result = []
    for name, row in values.items():
        count, sharpe = row["count"], row["sharpe"]
        if count is None or count < min_count or sharpe is None:
            continue
        share = count / total
        osis_count = _number(records[name].get("osis_count"))
        result.append({
            "neut": name, **row, "share": share, "risk_based": name in _RISK_NEUTS,
            "osis_count": int(osis_count) if osis_count is not None else None,
            "proven_uncommon": sharpe * (1 - share),
        })
    return result


def _rank_quality(table: dict, neuts: dict, baseline: dict, min_count: int, label: str) -> list[dict]:
    rows = []
    for name, raw in table.items():
        stats = _community(raw)
        variants = _neutralizations(neuts.get(name, {}), min_count)
        rows.append({
            label: name, **stats, "class": _quality(stats, baseline),
            "x_mean": stats["sharpe"] / baseline["sharpe"] if stats["sharpe"] is not None else None,
            "best_neuts": sorted(variants, key=lambda row: (-row["sharpe"], row["neut"]))[:3],
            "novel_neuts": sorted(variants, key=lambda row: (-row["proven_uncommon"], row["neut"]))[:3],
        })
    return sorted(rows, key=lambda row: (-(row["count"] or 0), row[label]))


def rank_region(zip_path: str | Path, region: str, delay: int) -> dict:
    with ZipFile(zip_path) as archive:
        info, profiles, _ = _catalog(archive)
    key, record = _region(info, region, delay)
    stats, neuts = record["isos"], record["neutralization"]
    baseline = _community(stats["mean"])
    if baseline["sharpe"] is None or baseline["sharpe"] <= 0:
        raise ValueError(f"{key} has no valid regional Sharpe baseline")
    profiled = {dataset for dataset, reg, _, d in profiles if reg == region.upper() and d == delay}
    datasets = _rank_quality(stats["dataset"], neuts["dataset"], baseline, 20, "dataset")
    for row in datasets:
        row["has_field_profile"] = row["dataset"] in profiled
    return {
        "region_delay": key, "window": _window(record), "year_labels": _years(record),
        "region_mean": {"sharpe": baseline["sharpe"], "fitness": baseline["fitness"]},
        "categories": _rank_quality(stats["category"], neuts["category"], baseline, 20, "category"),
        "datasets": datasets,
        "sweet_spot": sorted((row for row in datasets if row["class"].startswith("SWEET_SPOT")),
                             key=lambda row: (-row["sharpe"], row["dataset"])),
        "traps": [row for row in datasets if row["class"] == "TRAP"],
        "fields": _rank_quality(stats["datafield"], neuts["datafield"], baseline, 5, "field"),
        "profile_only_datasets": sorted(profiled - stats["dataset"].keys()),
    }


def _concentration(raw: Any) -> tuple[float | None, str]:
    if raw is None or raw == "":
        return None, "MISSING"
    # Bins are tuple keys in a Python literal, not JSON keys.
    try:
        years = ast.literal_eval(raw) if isinstance(raw, str) else raw
    except (ValueError, SyntaxError):
        return None, "MALFORMED"
    if not isinstance(years, list) or any(not isinstance(year, dict) for year in years):
        return None, "MALFORMED"
    shares = []
    for row in years:
        weights = list(map(_number, row.values()))
        if any(value is None or value < 0 for value in weights):
            return None, "MALFORMED"
        total = sum(weights)
        if total > 0:
            shares.append(max(weights) / total)
    return (fmean(shares), "OK") if shares else (None, "EMPTY")


def _series(record: dict, key: str) -> list:
    values = record.get(key)
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{key} must be a series")
    return list(values)


def _field_profile(field: str, record: dict, years: list[int]) -> dict:
    coverage = list(map(_number, _series(record, "CoverageRatio")))
    if len(coverage) > len(years):
        raise ValueError(f"{field} has more coverage buckets than the WebData calendar")
    early = next((i for i, value in enumerate(coverage) if value is not None and value >= 0.4), None)
    cadence_series = [value for value in _series(record, "frequency") if isinstance(value, str)]
    cadence = cadence_series[-1] if cadence_series else None
    floor, window = _CADENCE_WINDOWS.get(cadence, (None, None))
    longs = [value for x in _series(record, "LongCount") if (value := _number(x)) is not None]
    shorts = [value for x in _series(record, "ShortCount") if (value := _number(x)) is not None]
    median_long, median_short = median(longs) if longs else None, median(shorts) if shorts else None
    integer = (_series(record, "IntegerStatus") or [None])[-1]
    skew = (_series(record, "skenewss") or [None])[-1]
    kurtosis = (_series(record, "kurtosis") or [None])[-1]
    concentration, distribution_status = _concentration(record.get("yearly_distribution"))
    valid_coverage = [value for value in coverage if value is not None]
    recent = coverage[-3:]
    recent_mean = fmean(recent) if recent and None not in recent else None
    flags = []
    if recent_mean is None:
        flags.append("MISSING_RECENT_COVERAGE")
    elif recent_mean < 0.4:
        flags.append("BACKFILL_REQUIRED")
    if early is not None and early >= 4:
        flags.append(f"LATE_START(y{early + 1}/{years[early]})")
    negatives = _series(record, "NegativeValues")
    if negatives and all(value == -1 for value in negatives):
        flags.append("ONE_SIDED(no negatives any year)")
    elif median_short is not None and median_short < max(5, 0.02 * (median_long or 1)):
        flags.append(f"SPARSE_SHORT(median ShortCount={median_short:.0f})")
    if concentration is not None and concentration >= 0.6:
        flags.append(f"NEEDS_RANK(max-bin share {concentration:.2f})")
    elif skew == 1:
        flags.append("NEEDS_RANK(skenewss=1)")
    if integer == 1:
        flags.append("DISCRETE(IntegerStatus=1)")
    if len(set(cadence_series)) > 1:
        flags.append(f"CADENCE_CHANGED({cadence_series[0]}->{cadence})")
    return {
        "field": field, "cov_mean_recent": recent_mean,
        "cov_min": min(valid_coverage, default=None), "cov_max": max(valid_coverage, default=None),
        "usable_start_index": early + 1 if early is not None else None,
        "usable_start_year": years[early] if early is not None else None,
        "cadence": cadence, "window_floor": floor, "window_recommended": window,
        "med_long": median_long, "med_short": median_short, "int_flag": integer,
        "skew_flag": skew, "kurt_flag": kurtosis, "bin_concentration": concentration,
        "distribution_status": distribution_status, "flags": flags, "coverage_series": coverage,
    }


@lru_cache(maxsize=1)
def _cached_catalog(path, mtime_ns, size):
    with ZipFile(path) as archive:
        return _catalog(archive)[:2]


def _diagnose_dataset(
    zip_path: str | Path, region: str, delay: int, dataset_id: str, *, universe: str = "TOP3000",
) -> dict:
    stat = Path(zip_path).stat()
    info, profiles = _cached_catalog(zip_path, stat.st_mtime_ns, stat.st_size)
    with ZipFile(zip_path) as archive:
        key, record = _region(info, region, delay)
        choices = {uni: stem for (ds, reg, uni, d), stem in profiles.items()
                   if ds == dataset_id and reg == region.upper() and d == delay}
        selected_universe = universe if universe in choices else min(choices, default=None)
        stem = choices.get(selected_universe)
        profile = _read_bin(archive, f"data/{stem}.bin") if stem else {}
    years = _years(record)
    stats, neuts = record["isos"], record["neutralization"]
    fields = []
    for field, raw in profile.items():
        if not isinstance(raw, dict):
            raise ValueError(f"Field {field} in {stem} is not an object")
        row = _field_profile(field, raw, years)
        row["community"] = _community(stats["datafield"].get(field, {}))
        field_neuts = _neutralizations(neuts["datafield"].get(field, {}), 5)
        row["best_neuts"] = sorted(field_neuts, key=lambda value: (-value["sharpe"], value["neut"]))[:3]
        fields.append(row)
    fields.sort(key=lambda row: (-(row["community"]["count"] or 0), row["field"]))
    ds_neuts = _neutralizations(neuts["dataset"].get(dataset_id, {}), 20)
    return {
        "dataset": dataset_id, "region_delay": key, "window": _window(record), "year_labels": years,
        "profile": {"match": "unavailable" if not stem else "exact" if selected_universe == universe else "other_universe",
                    "requested_universe": universe, "universe": selected_universe, "stem": stem},
        "community": _community(stats["dataset"].get(dataset_id, {})),
        "best_neuts": sorted(ds_neuts, key=lambda row: (-row["sharpe"], row["neut"]))[:5],
        "novel_neuts": sorted(ds_neuts, key=lambda row: (-row["proven_uncommon"], row["neut"]))[:5],
        "flags": dict(Counter(flag.split("(", 1)[0] for row in fields for flag in row["flags"])),
        "cadences": dict(Counter(row["cadence"] or "UNKNOWN" for row in fields)), "fields": fields,
    }


@lru_cache(maxsize=64)
def _diagnose_dataset_cached(
    zip_path: str, mtime_ns: int, size: int, region: str, delay: int, dataset_id: str, universe: str,
) -> dict:
    del mtime_ns, size
    return _diagnose_dataset(zip_path, region, delay, dataset_id, universe=universe)


def diagnose_dataset(
    zip_path: str | Path, region: str, delay: int, dataset_id: str, *, universe: str = "TOP3000",
    allow_partial: bool = False,
) -> dict:
    path = Path(zip_path).resolve()
    stat = path.stat()
    result = _diagnose_dataset_cached(
        str(path), stat.st_mtime_ns, stat.st_size, region, delay, dataset_id, universe,
    )
    if result["profile"]["match"] == "unavailable" and not allow_partial:
        raise ValueError(f"No field profile for {dataset_id} in {result['region_delay']}")
    return deepcopy(result)


def clear_diagnose_cache() -> None:
    _cached_catalog.cache_clear()
    _diagnose_dataset_cached.cache_clear()
