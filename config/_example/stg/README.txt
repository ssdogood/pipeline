STAGING EXTRACTION CONFIG — WHAT LIVES WHERE

This folder (config/<environment>/stg/) is the home of STAGE-SIDE
extraction config. The placement rule is enforced by the validators:

  stg/
  ├── <pipe>_to_stg.yaml            <- PIPE CONFIG, one per pipe
  │                                    (oracle_to_stg.yaml, ad_to_stg.yaml...)
  │                                    Shape: see oracle_to_stg.yaml.example /
  │                                    ad_to_stg.yaml.example (in _templates/
  │                                    and _example/stg/). Copy, rename to a
  │                                    real pipe name, fill every REPLACE_ME.
  └── extractors/
      ├── schema_master_<pipe>_to_stg.csv   <- REGISTRY DATA, one per pipe
      └── table_rules_<pipe>_to_stg.csv     (headers: extractors/README.txt)

  ONE LEVEL UP (config/<environment>/):
  ├── run.yaml          <- the pipes: list — every pipe name registered here,
  │                        in execution order. An unregistered pipe file is
  │                        ignored; a registered name without its yaml or
  │                        CSV pair fails loudly at prepare.
  ├── settings.yaml     <- runtime knobs (paths, batch sizes, compression)
  └── wrapper.yaml      <- orchestration (profiles, retention, history db)

HOW TO PRODUCE THE CSVs (per family):
  ORACLE pipe: RUN THE GENERATOR — do not hand-write the schema master:
      python -m dpl.stg.lib.generate_schemas
    It connects, introspects every table's columns, and writes
    schema_master_oracle_to_stg.csv with a "do not edit by hand" banner.
    The table-rules CSV is OPTIONAL (no dedup/sort without it) and is
    hand-curated — see extractors/README.txt for its exact format.
  AD/LDAP pipe: HAND-PREPARE both — the generator has no AD introspection:
    schema_master_ad_to_stg.csv: one row per extracted attribute, using
    the exact header in extractors/README.txt.
    table_rules_ad_to_stg.csv: optional, same format as Oracle.

CREDENTIALS — ENFORCED CONTRACT (see the worked example in the
*.yaml.example files):
  Pipe yamls NEVER contain passwords. Each user nests under the
  connection's users: map; each user's ONLY credential key is
  credential_ref:, naming the secret registered in pass_mgr.yaml and
  stored in the vault (./vault.sh scan fills the value). Legacy
  'username:'/'secret:' keys are REJECTED by the validator.

NOTE ON THIS FOLDER: _example/ is a DEMO tree. Its pipe examples
register no pipes (run.yaml ships with pipes: []) — they show SHAPE only.
When promoting a copy to a real environment, fill REPLACE_MEs for real.

SETUP ORDER FOR A NEW PIPE:
  1. Copy the family example to stg/<pipe>_to_stg.yaml, fill REPLACE_MEs.
  2. Produce the pipe's CSVs (generate for Oracle; hand-prepare for AD)
     into stg/extractors/.
  3. Register the pipe name in run.yaml's pipes: list.
  4. Dry-run: python -m dpl.wrapper.run --dry-run  (validates everything,
     connects, plans — changes nothing).
  5. Real run: python -m dpl.wrapper.run

Common mistakes the validators reject on purpose:
  - Pipe yaml inside stg/extractors/          -> belongs in stg/
  - Schema master CSV in stg/                -> belongs in stg/extractors/
  - Passwords or legacy username:/secret: keys in pipe yaml
                                              -> users: + credential_ref: only
