Schema master CSVs live here (one per pipe):
  schema_master_<pipe>_to_stg.csv
Pipe yamls live one level UP in stg/ - never here.

EXACT FILE FORMATS (headers are validated - the loader rejects a wrong
header or ragged rows):

schema_master_<pipe>_to_stg.csv
  header row (verbatim):
    folder, connection_name, schema, table_name, column_seq, column_name,
    dtype, description, policy_flags
  One row per column per table. Oracle pipes: GENERATE this with
  python -m dpl.stg.lib.generate_schemas (introspects the DB; writes the
  "do not edit by hand" banner) - never hand-write. AD/LDAP pipes: the
  generator has no AD introspection - HAND-PREPARE this file using the
  header above, one row per attribute you extract.
