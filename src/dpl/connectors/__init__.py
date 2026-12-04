# dpl/connectors/__init__.py
"""Cross-cutting connector family (T-002 B-006b, A-18).

RAW, GENERIC plumbing only: open a connection, hand it to the caller,
caller does everything, caller closes. One flat module per protocol/driver
(oracle, ldap, ...) plus shared machinery (session_pool).

Connector contract: "We create connectors; ELT engineers create
extractors." Any area may call any connector freely. This package NEVER
imports stage code (stg/trf/dwh) - enforced by the boundary test suite.

Promotion rule (owner ruling 2026-12-03): a connector graduates to its
own directory when it needs its SECOND source file. Until then it is
one flat module.
"""
