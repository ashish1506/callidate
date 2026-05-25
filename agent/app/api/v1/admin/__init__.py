"""``/api/v1/admin`` curation routes (BIBLE §F Phase 6.3, ADR-0010).

Three FastAPI routers live here:

  * :mod:`app.api.v1.admin.turns` — ``PATCH /api/v1/admin/turns/{id}``
    flips ``turns.include_in_training`` and audits the change.
  * :mod:`app.api.v1.admin.conversations` —
    ``PATCH /api/v1/admin/conversations/{id}`` does the conversation-level
    equivalent (the §D CHECK enforces ``excluded_reason`` when the flag
    is FALSE).
  * The feedback UPSERT lives in :mod:`app.api.admin_feedback` (Stage 5.7)
    rather than here — the route surface predates this package and moving
    it would break the existing test suite; the on-wire URL is identical.

Each route is dependency-injected with its repositories so unit tests can
override the pool-bound implementations with in-memory fakes via
``app.dependency_overrides``.
"""
