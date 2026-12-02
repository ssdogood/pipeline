"""dpl.stg — the EXTRACTION stage package.

Owns everything extraction: lib (connectors, writers, session pool),
extractors (ad_to_stg, oracle_to_stg), and the stg-internal wrapper.
Outsiders import ONLY dpl.stg.facade (BR R-005, DD-002).
"""
