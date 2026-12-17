# Comparing Roblox runtime performance samples

`compare_runtime_samples` is an offline, read-only comparison helper for numeric samples that an operator collected from actual Roblox profiling or Stats tools. It does **not** connect to Studio, record a sample, verify the source of a measurement, or change `perf_audit`.

## Collection workflow

1. Choose a repeatable scenario and record a non-sensitive place revision label.
2. Capture the same client or server target, runtime version, device profile, player count, graphics setting, network profile, profiler/version, warm-up, duration, and sample interval before and after the change. Keep those labels identical. Only `placeRevision` is expected to differ.
3. Use Roblox's available runtime profiling/Stats tools to collect numeric samples for the same metric and unit. Prefer at least 20 values per metric; the tool accepts 5–500 so small descriptive samples can still be compared, but their p95 is weak evidence.
4. Send both records as `baseline` and `candidate` to `compare_runtime_samples`. Declare `direction` as `lower_is_better` or `higher_is_better`; this choice is supplied by the caller, not inferred by the tool.
5. Inspect the distributions and any threshold signals alongside the actual profiler traces. Repeat surprising captures and verify behavior/correctness before attributing a change to the code.

Do not include credentials, private player data, place IDs, or other secrets in labels. Short local labels are sufficient.

## Input contract: `arena-runtime-samples/1`

Each run has exactly `schema`, `capture`, and `metrics` fields. The `capture` object has exactly these required fields:

- `scenarioId`, `target` (`client` or `server`), `environment`, `deviceProfile`, `runtimeVersion`, `playerCount`, `graphicsQuality`, `networkProfile`, `profiler`, `profilerVersion`
- `sampleIntervalSeconds`, `warmupSeconds`, `durationSeconds`
- `placeRevision` — a caller-chosen label; the baseline and candidate labels may differ.

`metrics` is a map of up to 50 short metric names to `{ "unit": ..., "direction": ..., "samples": [...] }`. Each series contains 5–500 finite, non-negative numeric samples, capped at `1e12` each. Metric names, units, and better-direction must match between runs. The tool refuses to compare when any required context label or metric definition differs; it reports only the mismatched field names, not the context values.

Example (abbreviated sample arrays):

```json
{
  "schema": "arena-runtime-samples/1",
  "capture": {
    "scenarioId": "match-one-round",
    "target": "client",
    "environment": "physical_device",
    "deviceProfile": "budget-android-4gb",
    "runtimeVersion": "0.700.0",
    "playerCount": 4,
    "graphicsQuality": "level-4",
    "networkProfile": "50ms-10Mbps-1pct-loss",
    "profiler": "Roblox MicroProfiler + Stats",
    "profilerVersion": "0.700.0",
    "sampleIntervalSeconds": 5,
    "warmupSeconds": 30,
    "durationSeconds": 120,
    "placeRevision": "before-change"
  },
  "metrics": {
    "clientFrameMs": {
      "unit": "ms",
      "direction": "lower_is_better",
      "samples": [16.2, 16.5, 17.1, 16.8, 18.0]
    }
  }
}
```

For the candidate, copy the same capture context and metric definition, update `placeRevision`, and provide the candidate samples. The 5-value example meets the input minimum only; collect more observations for useful percentile comparisons.

## Result interpretation

For each metric the result includes sample count, min, median, nearest-rank p95, max, and signed adverse deltas. A positive adverse change means worse according to the caller-declared direction. `thresholdSignal` (`regression_signal`, `improvement_signal`, `mixed`, `within_threshold`, `partially_unquantified`, or `unquantified`) is descriptive and uses the caller's `regressionThresholdPercent` (default 10%). A zero baseline may make a percentage unquantifiable; the tool returns the absolute delta and never serializes `NaN`/infinity.

These distributions are not a significance test, causal attribution, engine certification, or universal performance budget. Matching labels are self-reported and cannot prove that real conditions matched. Do not treat one run or one mock as evidence of physical-device, network-scale, or production performance.

`perf_audit` remains a separate structural scene-risk estimate based on hierarchy/class/property coverage. It is not a runtime profiler and its counts must not be substituted for captured frame-time, memory, physics, or network samples.
