"""HTTP route surface for the agent's admin port (BIBLE §C.5, §C.9).

Each module under ``app.api`` owns one router. Stage 2.5 lands ``health``;
``readyz`` + ``metrics`` arrive in Stage 2.7 (BIBLE §C.5); Stage 5.7 adds
``admin_feedback`` (``POST /api/v1/admin/feedback`` — UPSERT a turn rating
from the web BFF). All ``/api/v1/...`` routes attach to that prefix in
``app.http_app.create_app`` per §C.9, with the exception of the liveness
probes (``/healthz`` / ``/readyz``) which sit at the root so a stock Docker
healthcheck can hit them without parsing versioned paths.
"""
