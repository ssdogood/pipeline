"""dpl.secrets — root-level credential and key services.

Home of the pass_mgr vault providers and the staging parquet key bin
(stg_keys), relocated per T-002 DD §5 (rows P-01, L-21). Secrets never
transit config files, logs, or paths (Coding-Standards §9).
"""
