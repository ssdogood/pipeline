# Layering & Session Invariants

**Modules:** `src/dpl/budget/policy.py` (session invariant, structural demand, capacity guard) · `src/dpl/wrapper/run.py` (startup guard, runtime capacity line, run-end tripwire) · **Applies to:** the whole pipeline — stg → trf → dwh
**Introduced:** v0.3.0 (owner doctrine, 2026-12-14/19) · **Status:** LOCKED

---

## 1. The session invariant — structural

**Source-side DuckDB sessions never exceed connections × table_concurrency — by construction.**

The governing principle: *"measure at one place and it should be at one place only and exactly what is being set."* **Policy is not a control; structure is.** An invariant that lives only in memory or in a knobs wiki degrades: new operators arrive in 6–12 months, institutional forgetting sets in, and capacity problems get mis-blamed on the source team. So the invariant is enforced by structure and by mechanical guards that produce evidence, not by vigilance.

The invariant is a **ceiling, not a target**: the guarantee is that the bound is never exceeded. A run whose observed concurrency is *below* the bound used less concurrency than the structure allows — that is healthy, never a violation.

The plan's hard ceiling on tables in flight is `max_parallel_connections × max(table_concurrency)` (see the companion *Parallel Extraction* document; `table_concurrency` values above 2 are rejected at validation, so no configuration can ever exceed the ceiling).

## 2. The layering contract

| Layer | Role | What it may NOT do |
|---|---|---|
| **stg** | Faithful landing only. Reads the query from the YAML file, sends it to the source database via the established connection, and writes whatever result set comes back as Parquet **as-is**, applying only the encryption, handing files directly to the storage writer without any manipulation. Lean and clean; no playing with the data. | No table rules. No dedup. No sort. No cleanse/casting/reorder. The schema-existence check MUST happen and MUST NOT be excluded (type lenience; next-day drift catch) — it is the one check stg keeps. |
| **trf** | The one place where MEANING is decided. Dedup moves here — MANDATORY. Sort moves here — OPTIONAL (default off). Cleanse, casting, column reorder move here. Inherits the 1-session-per-table discipline. | Nothing structural: meaning lives here, nowhere else. |
| **dwh** | Lean: stream read/write. The verified-or-nothing row-count check stays. | No re-interpretation of data; it is the landing of decided meaning. |

**Single-pass discipline (fleet-wide).** Every leg operates single-pass — a worker holds at most ONE gated session per table (open-use-close, acquire-late). Hold-and-wait stall becomes structurally impossible, not merely forbidden: the failure class dies by construction, not by rule.

In the target shape every table completes in ONE DuckDB session; the intermediate staging session does not exist. The movement of transforms out of stg into trf is the transform-movement implementation's work — this document freezes the contract that movement must satisfy.

## 3. The mechanical guards (as built)

### 3.1 Single source of expected demand

`dpl.budget.policy.structural_demand(worst_case_sessions)` is the ONE definition of the expected-demand formula, with the discipline multiplier as one named constant (`DISCIPLINE_SESSIONS_PER_TABLE`). The runtime capacity line, the startup guard, and the run-end tripwire all consume this function and nothing else. When the discipline flips (see §6), it is a one-constant change reviewed at the gate — never three copies of a number drifting apart.

### 3.2 Startup capacity guard — fail-fast refusal

At startup, before any run begins, the configured session cap (`duckdb.max_sessions`) is compared live against the structural demand of the plan. The comparison is **number-agnostic**: the design is ready for all possible numbers, so cap ≥ demand passes (headroom or exact — neither is special-cased) and cap < demand refuses. The refusal is loud and named: it carries the offending cap, the demand, the multiplier, and the remedy (raise the cap or lower parallelism). Nothing persists between runs — the comparison is made fresh at every start. A warning is memory-dependent by definition; a refusal is structure.

### 3.3 Run-end tripwire — ceiling semantics

The run's observed-peak concurrent-session count (the per-process high-water mark; the measurement machinery is untouched) is compared at the exit funnel against the run's structural ceiling — `structural_demand` of the run's own plan, max across profile steps. Observed peak ABOVE the ceiling is a provable regression: something holds more sessions per table than the current discipline allows. That logs one loud, named line (`SESSION INVARIANT TRIPWIRE`). Observed at-or-below the ceiling is compliant and silent — a false alarm on a legitimate low-concurrency night would be alarm fatigue, and alarm fatigue kills tripwires.

Semantics are per-process, exactly as the session-management machinery documents them: each process logs its OWN peak; the machine-wide figure is the sum across co-running processes.

### 3.4 Runtime capacity line

An INFO line prints the demand beside the cap — `demand = multiplier × worst_case_sessions` vs `session cap` — and becomes LOUD (`DEMAND EXCEEDS CAP`, with the remedy) when demand exceeds the cap. The stall configuration is thus made visible at runtime. Its arithmetic consumes the single source (§3.1); its printed meaning is the operative discipline's story and nothing more.

## 4. Current shape vs target shape

| Property | As built today | Target shape |
|---|---|---|
| Gated source-side sessions per stg table | 2 (the intermediate staging session + the storage writer's session) | 1, by construction |
| Discipline multiplier | 2 (interim, one named constant) | 1 (owner doctrine act — see §6) |
| Hold-and-wait stall | Possible only as a configuration problem, made visible by the capacity line and tripwire | Structurally impossible (single-pass discipline) |
| Meaning decisions (dedup/sort/cleanse) | In stg today | trf — the one place where MEANING is decided |

The as-built column is stated honestly: the guards, the tripwire, and the single source are in place and operative; the session-count collapse to 1-per-table arrives with the transform movement, at which point the multiplier flips and the tripwire follows automatically (it consumes the single source, so it cannot drift from it).

## 5. Why this document exists

This is the month-seven pre-emption. The "as-is" contract is WRITTEN here, so re-adding table rules to stg later is a documented violation with a reference, not an improvisation. The mis-blaming scenario (our capacity problems blamed on the source team) is pre-empted by evidence — the tripwire names a provable regression when one occurs — not by anyone's vigilance.

## 6. The deferral, in writing

- **Interim rule (operative now):** the ×2 discipline for stg. The runtime capacity line prints it; the startup guard enforces it; the tripwire ceiling follows it.
- **Final rule (deferred):** the cap formula `cap ≥ Σ per-leg tables-in-flight` (no multiplier; slice = RAM × budget% ÷ cap) is confirmed after the transform movement lands. Due point: confirmed after the transform-movement implementation (owner re-rules the final form).
- **The flip is an owner doctrine act** — the owner re-rules; the change is applied as the one-constant edit it is; it is reviewed at the gate. Six flip points (where the multiplier lives today) are recorded in the internal tracker; this operator-facing document deliberately carries no internal identifiers.

Deferred-in-writing is legitimate; dangling is not. This section is the record.