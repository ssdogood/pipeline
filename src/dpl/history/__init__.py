"""dpl.history — the run-history database domain (T-002 B-007b).

Cross-cutting package (owner ruling 2026-12-02): history_db.py is the
ONLY module in the codebase permitted to touch sqlite3 (ARCH-D1
doctrine, preserved here with a wider umbrella). Consumers span every
area — wrapper (update_history), email service (record_email_send),
ops scripts (init/check/compare) — and future report modules are born
here. missed_days' direct sqlite3 use (CR-001) routes through
history_db.py at the corrections batch.
"""
