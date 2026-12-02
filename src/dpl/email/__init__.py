"""dpl.email — root-level sending/transport service.

The sender pipeline (api, transport, composer, template, mask, result,
config) relocated from dpl.lib.email_service (DD §5 row E-01). Areas
compose their own mails in lazily-created per-area modules and hand
them to this root sender (BR R-007).
"""
