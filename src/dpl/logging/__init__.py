"""dpl.logging — root logging package.

Setup, handlers, and config-driven per-area levels (BR R-008, DD-004).
Area code logs via standard ``logging.getLogger(__name__)``; package
names convey areas. Name verified collision-safe vs stdlib (DD OQ-004):
absolute imports resolve ``import logging`` to stdlib everywhere.
NEVER import this package as ``from dpl import logging``.
"""
