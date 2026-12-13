"""Functionality registry - single index of modules carrying ``__func_msg__``.

Pure data: this module imports nothing, executes nothing. Adding a
capability means adding its path here AND an ``__func_msg__`` block in
the module itself. The gate-time sweep test (tests/unit/test_cli.py)
enforces both directions of that pairing - a registry entry without a
matching ``__func_msg__`` fails the suite, and a module carrying an
``__func_msg__`` that is not registered here also fails the suite.

Paths are relative to ``src/dpl/`` and always use POSIX separators.
"""

MODULES = (
    "wrapper/run.py",
    "wrapper/update_history.py",
    "stg/lib/generate_schemas.py",
    "stg/lib/connector_routes.py",
    "connectors/oracle_connect.py",
    "connectors/ldap_connect.py",
    "secrets/__init__.py",
    "secrets/stg_keys.py",
    "email/__init__.py",
    "common/pause.py",
    "common/pause_digest.py",
    "history/history_db.py",
    "ops/one_time/manifest_compare.py",
    "connectors/session_pool.py",
    "stg/lib/write_parquet.py",
    "stg/lib/extraction_config.py",
    "stg/lib/handoff.py",
    "common/schedule.py",
    "common/asof.py",
    "common/handoff.py",
    "stg/lib/missed_days.py",
    "stg/lib/schema_dispatch.py",
    "stg/wrapper/folder_runner.py",
    "stg/extractors/oracle_to_stg.py",
    "stg/extractors/ad_to_stg.py",
    "storage/engine.py",
    "storage/writer.py",
    "storage/reader.py",
    "storage/formats.py",
    "storage/export.py",
    "budget/policy.py",
    "budget/gate.py",
)
