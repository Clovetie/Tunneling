"""Compare caller-supplied Roblox runtime performance samples, without collecting them."""

from __future__ import annotations

import math
import re
from typing import Any


SCHEMA = "arena-runtime-samples/1"
MAX_METRICS = 50
MIN_SAMPLES = 5
MAX_SAMPLES = 500
MAX_SAMPLE_VALUE = 1_000_000_000_000.0
_METRIC_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}\Z")

# These fields must match for a distribution comparison. `placeRevision` is
# intentionally excluded: a before/after comparison normally changes it.
_CONTEXT_FIELDS = (
    "scenarioId",
    "target",
    "environment",
    "deviceProfile",
    "runtimeVersion",
    "playerCount",
    "graphicsQuality",
    "networkProfile",
    "profiler",
    "profilerVersion",
    "sampleIntervalSeconds",
    "warmupSeconds",
    "durationSeconds",
)
_CONTEXT_TEXT_FIELDS = (
    "scenarioId",
    "environment",
    "deviceProfile",
    "runtimeVersion",
    "graphicsQuality",
    "networkProfile",
    "profiler",
    "profilerVersion",
    "placeRevision",
)
_LIMITATIONS = [
    "The tool compares caller-supplied values only; it does not capture, authenticate, or verify a profiler, device, place revision, or test conditions.",
    "Matching context labels do not prove that the baseline and candidate runs were actually equivalent; collect them with the same scenario, warm-up, duration, device, player load, graphics, network profile, and profiler.",
    "Median and nearest-rank p95 are descriptive summaries, not a significance test or causal attribution. Use repeated captures (preferably at least 20 samples per metric) and inspect Roblox profiling traces before changing code.",
    "The caller declares each metric's unit and better direction. Threshold crossings are review signals, not universal Roblox budgets or proof of a regression/improvement.",
    "This comparison does not replace `perf_audit`, which remains a structural scene-risk estimate rather than a runtime profiler.",
]


def _text(value: Any, name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be a non-empty string of at most {maximum} characters")
    return value.strip()


def _number(value: Any, name: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number between {minimum:g} and {maximum:g}")
    try:
        value = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number between {minimum:g} and {maximum:g}") from exc
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be a finite number between {minimum:g} and {maximum:g}")
    return value


def _validate_capture(run: Any, label: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    if not isinstance(run, dict):
        raise ValueError(f"{label} must be an object")
    if set(run) != {"schema", "capture", "metrics"}:
        raise ValueError(f"{label} must contain exactly schema, capture, and metrics")
    if run.get("schema") != SCHEMA:
        raise ValueError(f"{label}.schema must be {SCHEMA!r}")

    capture = run.get("capture")
    if not isinstance(capture, dict):
        raise ValueError(f"{label}.capture must be an object")
    expected_fields = set(_CONTEXT_FIELDS) | {"placeRevision"}
    if set(capture) != expected_fields:
        missing = sorted(expected_fields - set(capture))
        extra = sorted(set(capture) - expected_fields)
        details = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if extra:
            details.append("unexpected " + ", ".join(extra))
        raise ValueError(f"{label}.capture has invalid fields ({'; '.join(details)})")

    normalized_capture = {
        key: _text(capture[key], f"{label}.capture.{key}", 128)
        for key in _CONTEXT_TEXT_FIELDS
    }
    target = _text(capture["target"], f"{label}.capture.target", 16).lower()
    if target not in ("client", "server"):
        raise ValueError(f"{label}.capture.target must be 'client' or 'server'")
    normalized_capture["target"] = target

    player_count = capture["playerCount"]
    if isinstance(player_count, bool) or not isinstance(player_count, int) or not 1 <= player_count <= 100:
        raise ValueError(f"{label}.capture.playerCount must be an integer between 1 and 100")
    normalized_capture["playerCount"] = player_count
    normalized_capture["sampleIntervalSeconds"] = _number(
        capture["sampleIntervalSeconds"], f"{label}.capture.sampleIntervalSeconds", 0.01, 3600.0
    )
    normalized_capture["warmupSeconds"] = _number(
        capture["warmupSeconds"], f"{label}.capture.warmupSeconds", 0.0, 600.0
    )
    normalized_capture["durationSeconds"] = _number(
        capture["durationSeconds"], f"{label}.capture.durationSeconds", 1.0, 3600.0
    )

    metrics = run.get("metrics")
    if not isinstance(metrics, dict) or not 1 <= len(metrics) <= MAX_METRICS:
        raise ValueError(f"{label}.metrics must contain 1 to {MAX_METRICS} named metric series")
    normalized_metrics: dict[str, dict[str, Any]] = {}
    for name, metric in metrics.items():
        if not isinstance(name, str) or not _METRIC_NAME.fullmatch(name):
            raise ValueError("metric names must be 1-64 characters: a letter followed by letters, digits, '.', '_' or '-'")
        if not isinstance(metric, dict) or set(metric) != {"unit", "direction", "samples"}:
            raise ValueError(f"{label}.metrics.{name} must contain exactly unit, direction, and samples")
        unit = _text(metric.get("unit"), f"{label}.metrics.{name}.unit", 24)
        direction = metric.get("direction")
        if direction not in ("lower_is_better", "higher_is_better"):
            raise ValueError(f"{label}.metrics.{name}.direction must be 'lower_is_better' or 'higher_is_better'")
        samples = metric.get("samples")
        if not isinstance(samples, list) or not MIN_SAMPLES <= len(samples) <= MAX_SAMPLES:
            raise ValueError(f"{label}.metrics.{name}.samples must contain {MIN_SAMPLES} to {MAX_SAMPLES} values")
        values = [
            _number(value, f"{label}.metrics.{name}.samples[{index}]", 0.0, MAX_SAMPLE_VALUE)
            for index, value in enumerate(samples)
        ]
        normalized_metrics[name] = {"unit": unit, "direction": direction, "samples": values}

    return normalized_capture, normalized_metrics


def _percentile(sorted_values: list[float], percentile: float) -> float:
    # Nearest-rank quantile: deterministic, no interpolation that might imply
    # more precision than a small caller-supplied sample can support.
    rank = max(1, math.ceil(percentile * len(sorted_values)))
    return sorted_values[rank - 1]


def _summary(samples: list[float]) -> tuple[dict[str, Any], float, float]:
    values = sorted(samples)
    middle = len(values) // 2
    median = values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2.0
    p95 = _percentile(values, 0.95)
    rounded = {
        "sampleCount": len(values),
        "min": round(values[0], 6),
        "median": round(median, 6),
        "p95": round(p95, 6),
        "max": round(values[-1], 6),
    }
    return rounded, median, p95


def _adverse_delta(baseline: float, candidate: float, direction: str) -> float:
    # Positive means worse, negative means better, independent of metric direction.
    return candidate - baseline if direction == "lower_is_better" else baseline - candidate


def _adverse_percent(baseline: float, candidate: float, direction: str) -> float | None:
    if baseline == 0.0:
        return 0.0 if candidate == 0.0 else None
    percent = _adverse_delta(baseline, candidate, direction) / abs(baseline) * 100.0
    return round(percent, 3) if math.isfinite(percent) else None


def _signal(median_percent: float | None, p95_percent: float | None,
            threshold: float) -> str:
    values = (median_percent, p95_percent)
    quantifiable = [value for value in values if value is not None]
    if not quantifiable:
        return "unquantified"
    regression = any(value > threshold for value in quantifiable)
    improvement = any(value < -threshold for value in quantifiable)
    if regression and improvement:
        return "mixed"
    if regression:
        return "regression_signal"
    if improvement:
        return "improvement_signal"
    if len(quantifiable) != len(values):
        return "partially_unquantified"
    return "within_threshold"


def compare_performance_samples(
    baseline: Any,
    candidate: Any,
    regression_threshold_percent: Any = 10.0,
) -> dict[str, Any]:
    """Compare two bounded, manually collected runtime sample sets.

    Values are never treated as authenticated profiler data. Exact context-label
    matching prevents obvious cross-device/scenario comparisons; it cannot prove
    that a caller actually used those same conditions.
    """
    threshold = _number(regression_threshold_percent, "regressionThresholdPercent", 0.0, 100.0)
    base_capture, base_metrics = _validate_capture(baseline, "baseline")
    next_capture, next_metrics = _validate_capture(candidate, "candidate")

    mismatches = [field for field in _CONTEXT_FIELDS
                  if base_capture[field] != next_capture[field]]
    if set(base_metrics) != set(next_metrics):
        mismatches.append("metricNames")
    else:
        for name in sorted(base_metrics):
            if base_metrics[name]["unit"] != next_metrics[name]["unit"]:
                mismatches.append(f"metrics.{name}.unit")
            if base_metrics[name]["direction"] != next_metrics[name]["direction"]:
                mismatches.append(f"metrics.{name}.direction")

    common = {
        "schema": "arena-performance-comparison/1",
        "baselinePlaceRevision": base_capture["placeRevision"],
        "candidatePlaceRevision": next_capture["placeRevision"],
        "regressionThresholdPercent": round(threshold, 3),
        "limitations": list(_LIMITATIONS),
    }
    if mismatches:
        return {
            **common,
            "comparable": False,
            "incompatibleFields": sorted(set(mismatches)),
            "metricsCompared": 0,
            "metrics": [],
            "summary": {"regressionSignals": 0, "improvementSignals": 0,
                        "mixedSignals": 0, "withinThreshold": 0,
                        "partiallyUnquantified": 0, "unquantified": 0},
        }

    results = []
    for name in sorted(base_metrics):
        base_metric = base_metrics[name]
        next_metric = next_metrics[name]
        base_stats, base_median, base_p95 = _summary(base_metric["samples"])
        next_stats, next_median, next_p95 = _summary(next_metric["samples"])
        direction = base_metric["direction"]
        median_delta = _adverse_delta(base_median, next_median, direction)
        p95_delta = _adverse_delta(base_p95, next_p95, direction)
        median_percent = _adverse_percent(base_median, next_median, direction)
        p95_percent = _adverse_percent(base_p95, next_p95, direction)
        results.append({
            "name": name,
            "unit": base_metric["unit"],
            "direction": direction,
            "baseline": base_stats,
            "candidate": next_stats,
            "medianAdverseDelta": round(median_delta, 6),
            "p95AdverseDelta": round(p95_delta, 6),
            "medianAdverseChangePercent": median_percent,
            "p95AdverseChangePercent": p95_percent,
            "thresholdSignal": _signal(median_percent, p95_percent, threshold),
        })

    counts = {"regressionSignals": 0, "improvementSignals": 0, "mixedSignals": 0,
              "withinThreshold": 0, "partiallyUnquantified": 0, "unquantified": 0}
    key_map = {
        "regression_signal": "regressionSignals",
        "improvement_signal": "improvementSignals",
        "mixed": "mixedSignals",
        "within_threshold": "withinThreshold",
        "partially_unquantified": "partiallyUnquantified",
        "unquantified": "unquantified",
    }
    for result in results:
        counts[key_map[result["thresholdSignal"]]] += 1

    return {
        **common,
        "comparable": True,
        "incompatibleFields": [],
        "metricsCompared": len(results),
        "metrics": results,
        "summary": counts,
    }
