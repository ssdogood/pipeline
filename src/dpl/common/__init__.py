"""dpl.common — pure-function kernel shared by all areas.

Charter (T-002 DD-003 / BR R-003): modules here must contain ONLY pure
functions — no IO, no state, no config interpretation. Any module doing
IO or holding state does not belong here; it belongs in a service package
(secrets, logging, email, env, ops) or an owning stage.
"""
