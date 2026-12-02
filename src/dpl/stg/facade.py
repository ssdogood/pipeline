"""dpl.stg.facade — the ONLY public surface of the extraction stage.

Contract (T-002 DD-002): wrapper and other stages import from HERE and
nowhere else inside dpl.stg. Residents (extractors, lib modules, inner
wrapper) arrive in batches B-006..B-007 per the T-002 IP; until then this
facade re-exports the current import paths so callers are decoupled from
the upcoming relocation.
"""
