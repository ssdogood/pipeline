# DPL (Data Pipeline)

Internal data extraction pipeline for pulling data from Oracle and Active Directory into staging, then loading to Parquet and DuckLake.

## Environment Setup

```bash
# 1. Build and activate the environment from the shipped definition
#    (environment.yml - CONDA interpreter only, no relation to the
#     pipeline's config/environment.yaml selector; pyproject.toml owns
#    every Python package - the single-owner rule)
conda env create -f environment.yml
conda activate dpl

# 2. Register dpl AND all its dependencies into it (editable - a
#    DEVELOPER setup; a bundle receiver instead follows README-FIRST.txt
#    inside the unpacked bundle: pip install ".[test]")
python -m pip install -e ".[dev]"

# 3. Point DPL_HOME at the project root
export DPL_HOME=/path/to/your/pipeline

# 4. Optional: write logs to a different folder
export DPL_LOG_DIR=/path/to/your/logs

# 5. Optional: place the settings configuration in a different folder
export DPL_SETTINGS=/path/to/your/config

# 6. Optional but recommended: put lines 1-3 (and 4/5 if used) in your
#    shell profile so every new terminal is ready.
```

Add to ~/.zshrc or ~/.bashrc for persistence. Note: cron jobs must set this explicitly — they don't inherit your shell profile.

## Documentation

| Document | Purpose |
| --- | --- |
| `docs/Pass Manager Operations Guide.md` | Vault/password operations, environment setup (Step 0), known issues |
| `docs/Release Procedure.md` | How releases are built, self-certified, and published |
| `docs/Connection Pool And Session Management.md` | Session reuse, error classification, retry mechanics |
| `docs/Connection Scoping Operator Guide.md` | Narrowing a run with --tables / --connection |
| `docs/Parallel Extraction Reference.md` | Extraction plan, serial groups, folder concurrency |
| `docs/Handoff Markers Operator Guide.md` | Stg→trf handoff: .ready markers and the required dpl_table_id field |
| `docs/Pause Tables Operator Guide.md` | Pausing tables/connections and lifting pauses |
| `docs/Schedules & As-Of Operator Guide.md` | Scheduled-day extraction and as-of pulls |
| `docs/Staging Encryption Operator Guide.md` | Staging-side key sealing and write encryption |
| `docs/Email Service Operator Manual.md` | Notification service: tiers, templates, drills |
| `tests/integration/README.md` | Live-server integration tests (Oracle, LDAP) |
| `README-FIRST.txt` (inside release bundles) | Receiver instructions — not in the repo; fabricated at build time |

## Running

### The dpl command family

One front door. Version and capability catalog are always current,
read live from pyproject.toml and the registered capability modules:

```bash
dpl                          # full help (all commands and flags)
dpl --version                # version
dpl --functionality          # capability catalog: commands, connectors,
                             # vaulting, notifications, operations
```

### Run the pipeline

Main orchestrator. Handles profile selection, manifest writing, and history tracking:

```bash
# Full run (all tables)
dpl run --profile full

# Single extractor profile
dpl run --profile ad

# Validate configs and print the extraction plan; run NOTHING
python -m dpl.wrapper.run --dry-run
```

The underlying module is `python -m dpl.wrapper.run` with flags
`--profile`, `--tables`, `--paused-table`, `--connection`,
`--ignore-schedule`, `--dry-run`, `--settings`.

### Update history manually

After recovering failed runs or reconciling manifests:

```bash
dpl update-history --dry-run
```

Legacy names still work (one deprecation note, then the same behavior):

```bash
dpl-run --profile full        # prefer: dpl run --profile full
dpl-update-history --dry-run  # prefer: dpl update-history --dry-run
```

## Extractors (direct)

Oracle extraction (usually called from wrapper):

```bash
python -m dpl.stg.extractors.oracle_to_stg
```

Active Directory extraction:

```bash
python -m dpl.stg.extractors.ad_to_stg
```

## Schema regeneration

Regenerate schema_master_auto.csv after config changes:

```bash
python -m dpl.stg.lib.generate_schemas --force
```

Use --tables TABLE_A,TABLE_B to regenerate specific tables only.

## Project Structure

```bash
pipeline
├── config                              # Runtime configuration
│   ├── environment.yaml                # THE ONE declaration of this machine's
│   │                                   #   environment (development|test|production)
│   ├── logging.yaml                    # SHARED logging config (never per-env)
│   ├── _templates                      # Documented skeleton - copy me for a
│   │                                   #   full-fledged environment (REPLACE_ME_*)
│   ├── _example                        # Minimal RUNNABLE - copy me to boot fast
│   ├── development                     # ACTIVE env folder (GITIGNORED - machine
│   │   │                               #   local; e.g. config/test/ on the office)
│   │   ├── settings.yaml               #   Application level settings
│   │   ├── run.yaml                    #   Pipe registry (orchestrator)
│   │   ├── wrapper.yaml                #   Wrapper profiles
│   │   ├── email                       #   Email home:
│   │   │   ├── email_service.yaml      #     senders/recipients per env
│   │   │   └── smtp.yaml               #     SMTP vault pseudo-connection (flat)
│   │   ├── secrets                     #   Secrets home:
│   │   │   └── pass_mgr.yaml           #     Vault configuration (Fernet-only)
│   │   └── stg                         #   Extraction home: pipe yamls
│   │       └──                         #   + schema master CSVs + table rules
│   └── email_templates                 # SHARED message bodies (never per-env)
├── data
│   ├── agg                             # gold: aggregates/marts (future)
│   ├── cur                             # silver: typed, deduped, conformed (future)
│   ├── raw                             # bronze: ingested as-is (future)
│   ├── scratch                         # transient writer files, cleaned per run
│   └── staging                         # landing zone: <date>/<folder>/ parquet extracts
│       ├── _history                    # history is maintained in SQLite database
│       └── _runs                       # manifest files are maintained
├── docs                                # Documentation
├── logs
│   ├── runs                            # one folder per run: <run-id>/run.log
│   │                                   #   + per-area files (rotated)
│   └── ops                             # unified non-run activity stream
│       └── ops.log                     #   (vault ops, maintenance) + dpl_errors.log
│                                       #   cross-cutting error stream (both rotate
│                                       #   independently of run folders)
├── scripts                             # Build entry point + nightly scheduler examples
│   ├── build_release.py
│   └── dpl_nightly.{sh,bat}.example
├── secrets                             # Encrypted password vaults (Fernet-only)
│   ├── secrets.fernet.bin              # The vault (per environment)
│   ├── stg_keys-<env>.bin              # Staging key bin - created at first
│   │                                  #   extraction (not at setup; key alone
│   │                                  #   suffices until then)│   ├── backups
│   └── logs
├── src
│   └── dpl                             # The pipeline package - all production code
│       ├── common                       # Pure cross-cutting kernel (no IO, no state)
│       ├── connectors                  # Cross-cutting connection family: one flat
│       │                               #   module per protocol (oracle, ldap) +
│       │                               #   session_pool (promotion rule applies)
│       ├── env                          # Environment resolution (config/environment.yaml)
│       ├── secrets                      # Vault + password manager (Fernet-only)
│       ├── logging                      # Run-scoped + ops log streams
│       ├── email                        # Sending/transport service
│       ├── history                      # History DB (sole sqlite3 owner)
│       ├── ops                          # Operations and maintenance
│       │   ├── operational              #   recurring: vault_ops, check_timestamps,
│       │   │                           #     compare_runs
│       │   └── one_time                 #   one-time/utility: init_history_db,
│       │                               #     manifest_compare
│       ├── stg                          # STAGING stage - owns all extraction
│       │   ├── lib                      #   writers, introspection, routing registry,
│       │   │                           #     extraction config
│       │   ├── extractors               #   oracle_to_stg, ad_to_stg
│       │   ├── wrapper                 #   folder_runner (internal scheduling)
│       │   └── facade.py                #   THE ONLY entry point for the outer wrapper
│       ├── trf                          # TRANSFORM stage - placeholder
│       ├── dwh                          # DATA WAREHOUSE stage - placeholder
│       ├── wrapper                      # Outer orchestrator: run, profiles, update_history
│       ├── cli.py                       # dpl command family
│       └── func_registry.py             # Capability catalog (single index)
├── tests
│   ├── email_acceptance.py             # Offline email acceptance harness (moved from scripts/)
│   ├── integration                     # Live-server tests (Oracle, AD; deselected by default)
│   │   ├── README.md
│   │   ├── email
│   │   └── stg
│   ├── unit                            # Offline unit tests (mirror src/ structure)
│   └── test_package_boundaries.py      # Static import-discipline enforcement
├── environment.yml
├── LICENSE
├── pyproject.toml
├── run_offline_tests.bat               # Certification (test-kit side; not in production bundles)
├── run_offline_tests.sh
├── README.md
├── setup_secrets.bat                   # Machine provisioning (key material, ~)
├── setup_secrets.sh
├── vault.bat                           # Vault CLI entry points
└── vault.sh
```

## Configuration Files

### oracle_to_stg.yaml / ad_to_stg.yaml

Per-extractor config. Defines connections, tables to extract, and folder destinations. Folder names must be unique across all connections — validation fails at startup if violated.

### schema_master_*.csv

Single source of truth for column definitions. Regenerate with generate_schemas --force after changing config. Tables in schema master must match config exactly.

### table_rules_*.csv

Curated deduplication and sort rules. Per-table settings for:

* Dedup columns (all, none, or specific columns)
* Sort order (column_name- for descending)

### settings.*.yaml

Global runtime settings: batch sizes, compression, memory limits, and path roots. Machine-specific variants (laptop/prod) override defaults.

### wrapper.yaml

Wrapper orchestration config: profiles, manifest retention, history DB path.

### logging.yaml

Log format, level, and per-area log-level knobs. One centralized config, owned by `dpl/logging/`.

## Exit Codes

Wrapper returns exit codes for cron integration:

|Code|Meaning|
|----|---------|
|0|Success, all tables extracted|
|1|Some extractions failed|
|2|SQLite history DB failure|
|3|Config error (invalid YAML, missing schema)|

## Testing

Offline test suite (self-contained, no real connections):

```bash
pytest tests/
# or the certified green run:
run_offline_tests.sh    # macOS / Linux
run_offline_tests.bat   # Windows
```

Receivers of a release bundle certify via the companion test kit —
see README-FIRST.txt inside the unpacked bundle (the bundle itself
ships no test code, by design).

### Known Constraints

* Production deployments use the release bundle + test-kit certification flow — see `docs/Release Procedure.md`
* Manifests retained 90 days by default — adjust in wrapper.yaml
* Logs rotate at 5MB max, keep 5 backups — configure in logging.yaml
* Paths configured in settings yaml. For server, use settings.server.yaml
* Older/pre-AVX2 CPUs: polars aborts (0xc000001d) — install `polars-lts-cpu` once per machine; see `docs/Pass Manager Operations Guide.md`, Known Issues
* Secrets: Fernet is the whole and sole vault mechanism; no binaries are shipped or pinned

## Contact

You can contact me on silencesdogood at pm dot me.

### End Note

I only designed the application and tested it. The code is written by AI including the yaml files.

