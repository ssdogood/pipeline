# Layering & Session Invariants

**Modules:** `src/dpl/budget/policy.py` (session invariant, structural demand, capacity guard) · `src/dpl/wrapper/run.py` (startup guard, runtime capacity line, run-end tripwire) · **Applies to:** the whole pipeline — stg → trf → dwh
**Introduced:** v0.3.0 (owner doctrine, 2026-12-14/19) · **Status:** LOCKED

---

## 1. What this is

One architectural rule the pipeline lives by: **source-side DuckDB sessions
never exceed connections × table_concurrency — by construction.** "Policy is
not a control; structure is." A rule everyone must remember degrades — new
operators arrive, institutional forgetting sets in, and capacity problems get
mis-blamed on the source team — so the rule is enforced by structure and by
mechanical guards that produce evidence. This guide covers the invariant, the
layering contract (stg → trf → dwh), the guards, the one knob that matters
(`duckdb.max_sessions`), and what to do when a guard fires. It is written for
an operator with no prior context; every check below is executable cold.

## 2. Prerequisites

- **Environment:** conda env `dpl` activated (gate tools and tests resolve
  dependencies only in that env); `DPL_HOME` pointing at the project root
  (cron sets this; interactive shells usually resolve it by walk-up).
- **Configuration:** the `duckdb:` section of `config/<environment>/
  settings.yaml` carries the capacity knobs (template defaults apply when
  absent — section 6). Settings are read at STARTUP; a running process is
  never reconfigured mid-run.
- **Access:** the normal extraction access only (source database, LDAP).
  This feature introduces no new secrets, keys, or encryption changes.

## 3. The session invariant — structural

The guarantee is a **ceiling, not a target**: source-side DuckDB sessions are
never allowed to exceed `connections × table_concurrency`. A run whose
observed concurrency is *below* the bound used less concurrency than the
structure allows — that is healthy, never a violation.

The plan's hard ceiling on tables in flight is
`max_parallel_connections × max(table_concurrency)` (see the companion
*Parallel Extraction* document; `table_concurrency` values above 2 are
rejected at validation, so no configuration can ever exceed the ceiling).

## 4. The layering contract

| Layer | Role | What it may NOT do |
|---|---|---|
| **stg** | Faithful landing only. Reads the query from the YAML file, sends it to the source database via the established connection, and writes whatever result set comes back as Parquet **as-is**, applying only the encryption, handing files directly to the storage writer without any manipulation. Lean and clean; no playing with the data. | No table rules. No dedup. No sort. No cleanse/casting/reorder. The schema-existence check MUST happen and MUST NOT be excluded (type lenience; next-day drift catch) — it is the one check stg keeps. |
| **trf** | The meaning layer — its design is OUT OF SCOPE for this item (owner ruling 2026-12-19: decided at trf level). Per the owner's override: **no dedup at all** (dedup is removed, not moved); **sort is gone**; cleanse/casting/reorder, if any, are trf-level decisions. Inherits the 1-session-per-table discipline. | Nothing structural: whatever meaning is decided lives here, nowhere else. |
| **dwh** | Lean: stream read/write. The verified-or-nothing row-count check stays. | No re-interpretation of data; it is the landing of decided meaning. |

**Single-pass discipline (fleet-wide).** Every leg operates single-pass — a
worker holds at most ONE gated session per table (open-use-close,
acquire-late). Hold-and-wait stall becomes structurally impossible, not
merely forbidden: the failure class dies by construction, not by rule.

In the shape now built, every table completes in ONE DuckDB session (the
storage writer's); the intermediate staging session does not exist. *(Owner
override 2026-12-19: stg's transforms are REMOVED — no dedup at all, sort
gone, no cleanse/casting/reorder; stg stores as-is. What trf does, if
anything, is a trf-level decision, outside this item.)* Re-adding table
rules to stg later would be a documented violation of this contract, not an
improvisation.

## 5. The mechanical guards (as built)

### 5.1 Single source of expected demand

`dpl.budget.policy.structural_demand(worst_case_sessions)` is the ONE
definition of the expected-demand formula, with the discipline multiplier as
one named constant. The runtime capacity line, the startup guard, and the
run-end tripwire all consume this function and nothing else, so nothing can
drift from it. The discipline has flipped (section 11): it was a one-constant
change reviewed at the gate — never three copies of a number drifting apart.

### 5.2 Startup capacity guard — fail-fast refusal

At startup, before any run begins, the configured session cap
(`duckdb.max_sessions`) is compared live against the structural demand of the
plan. The comparison is **number-agnostic**: cap ≥ demand passes (headroom
or exact — neither is special-cased) and cap < demand refuses. The refusal
is loud and named; it carries the offending cap, the demand, the multiplier,
and the remedy:

```
duckdb.max_sessions (cap C) is below the structural session demand (D = 1 x worst_case_sessions N) - raise duckdb.max_sessions to >= D or lower parallelism (T-011 session invariant: source-side sessions never exceed connections x table_concurrency)
```

(The parenthetical identifier inside the real refusal text is a system
provenance stamp in the log string, reproduced verbatim because that is what
the operator will actually see; this document carries no further internal
identifiers.) Nothing persists between runs — the comparison is made fresh at
every start. A warning is memory-dependent by definition; a refusal is
structure. The refusal never masks an exit code or a run record: dry-run
refusal exits 3 (EXIT_CONFIG); the extract-path refusal surfaces at the step
boundary — the same seam as the existing config refusals.

### 5.3 Run-end tripwire — ceiling semantics

The run's observed-peak concurrent-session count (the per-process high-water
mark; the measurement machinery is untouched) is compared at the exit funnel
against the run's structural ceiling — `structural_demand` of the run's own
plan, max across profile steps. Observed ABOVE the ceiling logs one loud,
named WARNING; observed at-or-below is compliant and silent:

```
SESSION INVARIANT TRIPWIRE (T-011 R-003): observed peak concurrent DuckDB sessions (X) exceeds the structural maximum (Y) - provable regression: something holds more sessions per table than the current discipline allows; the invariant is source-side sessions never exceed connections x table_concurrency
```

Semantics are per-process: each process logs its OWN peak; the machine-wide
figure is the sum across co-running processes. Alarm fatigue is exactly why
the comparison is a ceiling and not an inequality — a false alarm on a
legitimate low-concurrency night would teach operators to ignore the line.

### 5.4 Runtime capacity line

An INFO line prints the demand beside the cap — its arithmetic consumes the
single source — and becomes LOUD when demand exceeds the cap:

```
DuckDB capacity rule (T-008/J-076): stg streaming demand ≈ 1 × worst_case_sessions (N) = D; session cap: C
```

With the startup guard in effect, a compliant configuration (D ≤ C) is the
only state in which a run proceeds at all; the loud `DEMAND EXCEEDS CAP`
suffix is a backstop (see Troubleshooting).

## 6. Configuration reference

| Key | Meaning | Template default | Notes |
|---|---|---|---|
| `duckdb.max_sessions` | machine-wide concurrent-session cap (all legs share it) | 8 | **Guarded at startup**: cap < structural demand (worst_case_sessions — the discipline multiplier is 1) REFUSES the run instead of warning. Raising it shrinks per-session memory slices (the aggregate-memory trade-off still applies: per-session limit = RAM × budget% ÷ cap) |
| `duckdb.budget_percent` | aggregate budget as % of machine RAM | 40 | 1–60; raising it enlarges per-session slices |
| `duckdb.spill_per_session` | per-session spill ceiling | 8GB | aggregate on disk ≈ cap × this; a startup guard warns when cap × spill exceeds free scratch disk (advisory) |
| the discipline multiplier | 1 session per stg table (flipped 2→1, owner doctrine 2026-12-19) | 1 | **Not a config knob — it is code** (one named constant, single source). The guards and tripwire follow it automatically; the capacity line prints it |

Settings live in `config/<environment>/settings.yaml` and are read at
STARTUP; a running process is never reconfigured mid-run.

## 7. Operating the feature

1. Check the applied capacity arithmetic at any time:
   ```
   python -c "from dpl.budget import structural_demand, DISCIPLINE_SESSIONS_PER_TABLE as M; print(f'discipline x{M}: demand = {M} x worst_case_sessions; worst = max_parallel_connections x max(table_concurrency)')"
   ```
2. During a run, confirm the capacity line appears once, with D ≤ C
   (section 5.4). Its absence in a real run means the run died before plan
   build — or was refused (section 5.2).
3. Confirm no tripwire line and no startup refusal in the run's log
   (`logs/runs/<run_id>/`). A tripwire line is a provable regression —
   section 9.
4. Confirm the turnstile is working: `ls data/scratch/budget_gate/ | wc -l`
   ≤ `max_sessions`. Slot-file contents are never data.
5. After any settings change, restart the run (startup-read config) and
   re-verify steps 2–4.

## 8. Health checks & monitoring

- The capacity line appears once per run (INFO), D ≤ C.
- No `SESSION INVARIANT TRIPWIRE` line in a healthy run.
- The observed-peak line (INFO, per process) reads ≤ the structural ceiling:
  ```
  DuckDB memory bound (T-008): observed peak concurrent DuckDB sessions: P
  ```
- `data/scratch/budget_gate/` slot-file count ≤ `max_sessions`.
- Cross-process accounting rides OS file locks; scratch is required to be
  LOCAL by house rule — on a network filesystem the lock semantics are
  platform-dependent. Keep it that way.

## 9. Troubleshooting

### Symptom: run refused at startup — "duckdb.max_sessions (cap C) is below the structural session demand (D = ...)"
- **Likely cause:** cap < demand — the exact misconfiguration the guard
  exists to catch (historically this ran with a warning; it now refuses by
  design).
- **Fix:** raise `duckdb.max_sessions` to ≥ D, or lower parallelism (fewer
  connections or table_concurrency); restart. No extraction work was
  performed — the refusal precedes any session acquisition, and the run
  record stays intact.

### Symptom: tripwire fired — "SESSION INVARIANT TRIPWIRE ... (X) exceeds the structural maximum (Y)"
- **Likely cause:** something held MORE sessions per table than the current
  discipline allows — a provable regression, not a tuning opinion.
- **Fix:** the decision tree lives in the Runbook (failure scenario 2). Do
  not silence the line; do not tune the knob to hide it. If the numbers are
  reproducible across restarts, escalate (section 10).

### Symptom: capacity line carries "— DEMAND EXCEEDS CAP: ..."
- **Likely cause:** the same cap < demand arithmetic, as the runtime
  backstop. With the startup guard in effect, that condition should refuse
  BEFORE this line is reachable — seeing it means the refusal seam did not
  cover that path.
- **Fix:** treat it as a refusal (same remedy) and collect the escalation
  bundle (section 10).

### Symptom: a capacity change did not take effect
- **Fix:** settings are read at STARTUP — restart the run first. If still
  not in effect, the edit landed in a different environment's
  `config/<environment>/settings.yaml`.

### Symptom: the run stalls (no progress, no error)
- **Fix:** check cap against demand (parallel connections ×
  table_concurrency — the discipline multiplier is 1). Cap below demand → the
  hold-and-wait stall class: raise the cap or lower parallelism and restart.
  Cap adequate → escalate with the bundle. The memory-side stall causes are
  covered by the aggregate-memory guard's own documentation.

## 10. Escalation

Stop and call the owner when: a refusal or tripwire is reproducible across
restarts; `DEMAND EXCEEDS CAP` appears on a run that was NOT refused; the
stall persists with an adequate cap. Gather first: the named refusal /
tripwire line verbatim, the settings file's `duckdb:` section, the plan's
`worst_case_sessions`, the run-log excerpt (`logs/runs/<run_id>/`),
timestamps, and the last known-good nightly date. **Never include secret
values** in the escalation bundle.

## 11. The deferral, in writing

- **The interim ×2 discipline is RETIRED:** the constant flipped 2→1
  (owner doctrine, 2026-12-19) when the stg removal landed — stg stores
  the source result set AS-IS, so ONE table holds ONE gated session (the
  storage writer's). The runtime capacity line prints it; the startup
  guard enforces it; the tripwire ceiling follows it.
- **Final rule (deferred):** the cap formula `cap ≥ Σ per-leg
  tables-in-flight` (no multiplier; slice = RAM × budget% ÷ cap) is
  confirmed AFTER the removal implementation lands. Due point reached:
  the removal implementation has landed (the discipline is 1); the owner
  re-rules the final form.
- **The flip is an owner doctrine act** — the owner re-rules; the change is
  applied as the one-constant edit it is; it is reviewed at the gate. The
  flip points are recorded in the internal item record; this operator-facing
  document deliberately carries no internal identifiers beyond the verbatim
  log quotes.

Deferred-in-writing is legitimate; dangling is not. This section is the
record.