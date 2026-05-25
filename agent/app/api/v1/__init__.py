"""``/api/v1`` route surface (BIBLE §C.9 — versioned API).

The historical ``app.api.<name>`` flat layout (``app.api.health``,
``app.api.admin_feedback``) attached each router under ``/api/v1/...`` by
hand via the ``APIRouter(prefix=...)`` argument. Stage 6.3 introduced the
nested ``app.api.v1.admin.<name>`` shape because the admin surface grew
beyond a single file (turns + conversations + feedback) and a peer
package makes the curation routes easy to discover. The old modules stay
in place — they continue to mount on the same URL prefix, so the on-wire
contract is unchanged.
"""
