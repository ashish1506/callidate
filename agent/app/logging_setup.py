"""Structlog wiring + redaction processors for the Callidate agent (BIBLE §C.1).

``configure_logging`` is the single entry point. Once called (``app.main``
invokes it post-config-validation; Stage 2.5 wires it into the FastAPI
factory and the LiveKit worker entry-point), every
``structlog.get_logger(...)`` emits JSON to stdout whose shape satisfies the
§C.1 contract:

  * **Mandatory fields on every line** — ``ts`` (ISO-8601 UTC), ``level``,
    ``service``, ``env``, ``logger``, plus whatever
    ``request_id`` / ``conversation_id`` / ``turn_id`` are bound on the
    current contextvars (Stage 2.5 binds these from the correlation-id
    middleware).
  * **Sensitive keys dropped** — ``Authorization``, ``api-subscription-key``,
    ``Cookie``, ``Set-Cookie``, ``password``, ``note``, ``corrected_text``.
    Matching is case-insensitive because HTTP middleware tends to lower-case
    header names while §C.1 lists the canonical CamelCase form.
  * **``tester_name`` hashed** — replaced with the first 12 hex chars of its
    SHA-256 so session-level correlation survives while the cleartext does
    not.
  * **String values >512 chars replaced** with the ``…<truncated:len=N>``
    marker so a verbose payload (e.g. a Sarvam request body) can't blow up
    log volume.

structlog is wired to stdlib ``logging`` (``stdlib.LoggerFactory`` +
``stdlib.BoundLogger``) so ``add_logger_name`` can read ``logger.name`` and
third-party libraries that log via ``logging.getLogger(__name__)`` flow
through the same JSON-to-stdout pipe. The stdlib root logger receives a
single ``StreamHandler(sys.stdout)`` whose formatter is just
``%(message)s`` — structlog has already rendered the JSON, so stdlib's only
job is to deliver the bytes.
"""

from __future__ import annotations

import hashlib
import logging
import sys
from typing import Any

import structlog
from structlog.contextvars import bind_contextvars

__all__ = [
    "bind_request_context",
    "configure_logging",
    "inject_static_fields",
    "redact_processor",
    "truncate_long_strings",
]

# -----------------------------------------------------------------------------
# §C.1 redaction policy — single source of truth.
#
# Lowercase entries because matching is case-insensitive: HTTP middleware
# normalizes header names to lowercase, so a canonical ``Authorization`` and a
# wire-cased ``authorization`` must both land in the drop set.
# -----------------------------------------------------------------------------
_REDACT_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "api-subscription-key",
        "cookie",
        "set-cookie",
        "password",
        "note",
        "corrected_text",
    }
)

# Fields whose value is hashed rather than dropped (§C.1). Preserves
# cross-line correlation — same tester ⇒ same 12-char prefix — without
# letting the cleartext leak into the log stream.
_HASH_KEYS: frozenset[str] = frozenset({"tester_name"})

# §C.1 truncation threshold. The marker is the prompt's literal text: the
# leading ``…`` signals the elision to a reader, the ``len=`` carries the
# original length so an operator can size-check how much was dropped.
_TRUNCATE_LIMIT: int = 512

# Sentinel attribute on the stdlib handler we install so repeat calls to
# ``configure_logging`` (test reconfigure, config reload) replace our writer
# instead of stacking another one on top — the boot-line tests are noisy
# enough already without duplicate emission.
_HANDLER_MARKER = "_callidate_log_handler"


def _hash_value(value: str) -> str:
    """First 12 hex chars of SHA-256(value) (§C.1)."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def redact_processor(
    _logger: Any,
    _method_name: str,
    event_dict: structlog.types.EventDict,
) -> structlog.types.EventDict:
    """Drop sensitive keys; hash ``tester_name``. Case-insensitive on keys."""
    for key in list(event_dict.keys()):
        lk = key.lower()
        if lk in _REDACT_KEYS:
            del event_dict[key]
        elif lk in _HASH_KEYS:
            value = event_dict[key]
            if isinstance(value, str):
                event_dict[key] = _hash_value(value)
    return event_dict


def truncate_long_strings(
    _logger: Any,
    _method_name: str,
    event_dict: structlog.types.EventDict,
) -> structlog.types.EventDict:
    """Replace any string value over 512 chars with the §C.1 truncation marker."""
    for key, value in list(event_dict.items()):
        if isinstance(value, str) and len(value) > _TRUNCATE_LIMIT:
            event_dict[key] = f"…<truncated:len={len(value)}>"
    return event_dict


def inject_static_fields(service: str, env: str) -> structlog.types.Processor:
    """Return a processor that stamps ``service`` and ``env`` onto every line.

    Closes over the configured service/env so each emitted line carries the
    §C.1 mandatory provenance without callers having to remember to add it
    at the call site.
    """

    def _processor(
        _logger: Any,
        _method_name: str,
        event_dict: structlog.types.EventDict,
    ) -> structlog.types.EventDict:
        event_dict["service"] = service
        event_dict["env"] = env
        return event_dict

    return _processor


def _level_to_int(level: str) -> int:
    """Map ``INFO``/``info``/``WARN``/... onto the matching stdlib int level."""
    return logging.getLevelNamesMapping().get(level.upper(), logging.INFO)


def _install_stdout_handler(level: int) -> None:
    """Install our single JSON-to-stdout stdlib handler; replace ours if present.

    structlog renders each line into JSON, then hands it to stdlib's
    ``Logger`` (so ``stdlib.add_logger_name`` can read ``logger.name``); the
    stdlib handler delivers the bytes. ``%(message)s`` keeps stdlib from
    prepending its own ``LEVEL:logger:`` prefix to the already-rendered JSON.
    """
    root = logging.getLogger()
    root.handlers = [h for h in root.handlers if not getattr(h, _HANDLER_MARKER, False)]
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    setattr(handler, _HANDLER_MARKER, True)
    root.addHandler(handler)
    root.setLevel(level)


def configure_logging(level: str, env: str, service: str = "agent") -> None:
    """Wire process-wide structlog + stdlib per BIBLE §C.1.

    Idempotent: subsequent calls replace the processor chain and the stdlib
    handler so a config reload (or a test that calls this twice) doesn't
    stack writers or drift on the processor list.

    Processor order matters:

      1. ``merge_contextvars`` pulls bound ``request_id`` /
         ``conversation_id`` / ``turn_id`` (Stage 2.5 binds these from the
         correlation-id middleware) into the event_dict so every line
         carries the §C.1 correlation fields without explicit kwargs.
      2. ``add_log_level`` + ``add_logger_name`` add ``level`` and
         ``logger``.
      3. ``TimeStamper(..., key="ts")`` adds the §C.1 mandatory ``ts``
         field; structlog's default key is ``timestamp`` so we override to
         match the §C.1 wire shape literally.
      4. ``inject_static_fields`` adds ``service`` and ``env``.
      5. Redaction and truncation run *last* before the JSON renderer so
         every preceding processor sees the cleartext while only the
         on-the-wire payload carries the redacted form.
    """
    _install_stdout_handler(_level_to_int(level))
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso", utc=True, key="ts"),
            inject_static_fields(service=service, env=env),
            redact_processor,
            truncate_long_strings,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def bind_request_context(
    *,
    request_id: str | None = None,
    conversation_id: str | None = None,
    turn_id: str | None = None,
) -> None:
    """Bind the §C.1 correlation fields onto the current contextvars.

    Only fields whose value is not None are bound, so a caller that only
    knows the ``request_id`` does not null out a ``conversation_id`` that
    an outer scope already bound. Stage 2.5 calls this from the
    correlation-id middleware; Stage 4.x calls it from the LiveKit turn
    dispatcher.
    """
    payload: dict[str, str] = {}
    if request_id is not None:
        payload["request_id"] = request_id
    if conversation_id is not None:
        payload["conversation_id"] = conversation_id
    if turn_id is not None:
        payload["turn_id"] = turn_id
    if payload:
        bind_contextvars(**payload)
