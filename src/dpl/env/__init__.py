"""dpl.env — THE environment resolver.

Charter (T-002 OQ-001): the single place that resolves WHICH environment
this machine runs (config/environment.yaml is the one and only
declaration). Impure by design (it reads that file); foundational for
every other package. Kept OUT of dpl.common to preserve its purity rule.
"""
