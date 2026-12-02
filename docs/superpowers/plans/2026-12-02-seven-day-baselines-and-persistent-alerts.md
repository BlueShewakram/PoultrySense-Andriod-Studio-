# Seven-Day Individual Baselines & Persistent Anomaly Monitoring — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Give every reliably identified chicken a persisted 7-day behavior baseline and a persisted alert state machine, without changing the inference backend or fabricating lameness detection.

**Architecture:** New, dependency-light `poultrysense_ai/monitoring/` package owns identity persistence, daily aggregation, baselines, and alert state. `poultrysense_ai.py` only gains thin hooks: real crops into the existing appearance profiler, one `observe()` call per detection, start/stop lifecycle calls, and read-only HTTP endpoints. All persistence is atomic JSON under `poultrysense_ai/data/monitoring/`.

**Tech Stack:** Python 3.11, numpy, OpenCV (already installed), Flask (existing), unittest (existing test runner).

**Spec:** This file plus the audit findings in the conversation (thresholds, `BEHAVIOR_HISTORY_SAMPLE_SEC = 999`, `c_crop = None`, `with_reid: false`).

## Global Constraints

- Do not replace the DirectML/OpenVINO inference backend or change hardware config.
- Do not fabricate a gait/lameness score.
- Preserve existing APIs/fields; new JSON fields are additive only.
- Never merge two identities automatically. Ambiguous matches create an `unverified` identity.
- Baseline days with confirmed abnormal behavior are excluded, never absorbed.
- Monitoring failures must never stop the video loop or `/scan/stop`.

## Affected Files

Create:
- `poultrysense_ai/monitoring/__init__.py`
- `poultrysense_ai/monitoring/storage.py` — atomic JSON store + backup/corruption recovery
- `poultrysense_ai/monitoring/appearance.py` — crop → serializable appearance signature + distance
- `poultrysense_ai/monitoring/identity.py` — persistent identity registry, display bindings, ambiguity handling
- `poultrysense_ai/monitoring/behavior_daily.py` — configurable sampling + daily coverage/aggregation
- `poultrysense_ai/monitoring/baseline.py` — rolling 7-clean-day baseline + comparison
- `poultrysense_ai/monitoring/alerts.py` — hysteresis/recovery/occlusion/restart alert state machine
- `poultrysense_ai/monitoring/service.py` — orchestrator used by the server
- `poultrysense_ai/tests/test_appearance.py`
- `poultrysense_ai/tests/test_identity.py`
- `poultrysense_ai/tests/test_behavior_daily.py`
- `poultrysense_ai/tests/test_baseline.py`
- `poultrysense_ai/tests/test_alerts.py`
- `poultrysense_ai/tests/test_monitoring_service.py`
- `poultrysense_ai/tests/test_seven_day_integration.py`

Modify:
- `poultrysense_ai/poultrysense_ai.py` — sampling default 2 s, real crop sampling, monitoring hooks, routes
- `poultrysense_ai/.env` — document/configure sampling + monitoring paths
- `poultrysense_ai/pipeline/botsort.yaml` — comment only (tracker ReID stays off; reason documented)

## Task 1 — Configurable observation sampling
- Replace `BEHAVIOR_HISTORY_SAMPLE_SEC` default `999.0` with `2.0`, env `POULTRYSENSE_HISTORY_SAMPLE_SEC`.
- Add `DailyBehaviorAggregator` that throttles per identity, tracks observed seconds, coverage, anomaly duration and counts.
- Test: 0.5 s calls with 2 s interval produce 1 sample; percentages sum to ~100; coverage bounded 0..1.

## Task 2 — Persistent appearance identity
- `signature_from_crop(crop, box)`: 13-float scale-invariant vector (luminance, saturation, 8-bin hue, texture contrast, aspect).
- `IdentityRegistry.resolve(display_id, signature, ts)`: match ≤ 0.28 and margin ≥ 0.06; otherwise create an `unverified` identity. Bind display IDs in memory only.
- Enrollment from `poultrysense_ai/enroll/<label>/*` images (already discussed) creates verified identities.
- Persist `identities.json`; reload across restarts.
- Test: white/brown separate, ambiguity never merges, save/reload matches same bird, display rebinding after ID change.

## Task 3 — Seven-day baselines
- `BaselineManager` stores last 7 clean days per identity; requires ≥2 clean days, coverage ≥ 0.15.
- Clean = final state Healthy, identity reliable, no critical anomaly, anomaly duration < 30 s.
- Compare activity (walk+peck) and recumbency; drops ≥10% → Monitor, ≥20% or recumbent rise ≥15% → Needs Attention.
- Test: abnormal day excluded; low coverage excluded; comparison deltas correct; insufficient-baseline path returns not-ready.

## Task 4 — Persistent alert state machine
- States: Healthy, Monitor, Needs Attention, Critical Alert (existing project vocabulary).
- Enter delays 10/20/30 s; recovery steps down one level per 60/120/180 s.
- Critical immobility enters immediately.
- Missing observations hold the state and block recovery; stale after restart marks `data_sufficient=False`.
- Persist state + transition history; keep history across scans/restarts.
- Test: persistence while anomaly persists, gradual recovery, occlusion hold, restart restore, immediate critical.

## Task 5 — Server wiring
- `scan_start` → `monitoring.start_scan`.
- Per detection: sample crop every 0.75 s (guarded), pass to `assign_display_id`, call `monitoring.observe`, attach additive identity/alert fields.
- `scan_stop` → `monitoring.finish_scan`, add `daily_records`, `baseline`, `identities` to response.
- Add `/monitoring/status`, `/monitoring/identities`, `/monitoring/baseline`, `/monitoring/alerts`.
- Wrap every hook in try/except so monitoring can never break the stream.

## Task 6 — Validation
- `python -m unittest discover -s poultrysense_ai/tests -v` (baseline: 71 pass, 1 pre-existing `MIN_BOX_FRACTION` failure).
- New integration tests: 7 healthy days; Day 3–4 anomaly; recovery; display ID change; occlusion; restart; insufficient baseline.
- `python -m py_compile poultrysense_ai/poultrysense_ai.py`.
- Report real results and what still needs labeled footage (limping, disease classification).
