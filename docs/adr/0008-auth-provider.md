# ADR-0008: Auth Provider for `/admin`

- **Status:** Proposed
- **Date:** 2026-05-22 (placeholder)
- **Deciders:** ashish2010sharma@gmail.com (+ Callidate engineering)
- **Tags:** `security`, `frontend`, `backend`

---

## Context

The `/admin` surface (Phase 6.2 conversation list, Phase 6.3 per-turn curation, Phase 6.4 export trigger) reviews **PII** — tester names, free-text notes, conversation audio — and is the only path that can flip `include_in_training` on individual turns. The threat model from BIBLE §C.4 / §B.2 distinguishes two postures:

1. **v1-local (Phase 7 gate, ~6 internal colleagues, http://localhost on a developer's Mac):** loss of audit trail is acceptable; what matters is that a casual visitor cannot stumble into someone else's transcript. A shared password is sufficient.
2. **v1-production (Phase 9 gate, DigitalOcean VM, TLS-fronted by Caddy):** the same surface is now reachable on the open internet. A shared password is unacceptable: it cannot be rotated per-user, it has no audit trail, and a leak compromises every reviewer simultaneously.

Phase 6.1 therefore ships a **shim**: a signed HMAC cookie minted by comparing a single shared password (`ADMIN_SHARED_PASSWORD`) against the submitted form, with the cookie itself signed by a separate secret (`ADMIN_SESSION_SECRET`) so password rotation does not invalidate active sessions. BIBLE §F Phase 8.3 then replaces this shim with a real identity provider, and this ADR records the decision.

The provider must:

- Issue per-user identities, so audit-log entries (BIBLE §D `audit_log.actor`) tie a `rate_turn` / `toggle_include` mutation to a human.
- Avoid running a credential store (no local password DB, no SMTP-bound password reset).
- Work for ≤ 10 internal reviewers — multi-tenant or SCIM provisioning is not required at v1.

## Decision

> Placeholder — final choice deferred to Phase 8.3. The shim shipped in Phase 6.1 (BIBLE §F.6.1; this codebase: `web/lib/auth.ts`, `web/app/admin/login/page.tsx`, `web/app/admin/layout.tsx`, `web/app/api/v1/admin/login/route.ts`) is intentionally narrow so that swapping it out is one PR.

The recommended direction (subject to confirmation in Phase 8.3) is **NextAuth + GitHub OAuth**: the team already has GitHub identities, NextAuth integrates cleanly with the Next.js App Router, and GitHub's OIDC endpoint requires no infrastructure on our side. The reviewer set is small enough that an allowlist of GitHub usernames in env config is acceptable.

## Options Considered

| Option | Pros | Cons |
|---|---|---|
| **A. v1-local: HMAC shim (chosen for Phase 6.1)** | Zero new infra; one env var per cluster; cookie is HttpOnly + SameSite=Lax + Secure-in-prod; constant-time compares both at login and at cookie verify. | No per-user identity (audit log can only stamp `"admin"`); password rotation requires a manual handoff; not safe to expose on the open internet. |
| **B. v1-production: NextAuth + GitHub OAuth (recommended for Phase 8.3)** | Per-user identity stitches into `audit_log.actor`; no credential store to operate; reviewers use their existing 2FA-protected GitHub login; allowlist by username keeps the blast radius small. | Adds a NextAuth dependency and a GitHub OAuth app to provision; requires HTTPS (already a Phase 9 requirement); session secret needs Doppler-managed rotation. |
| C. Self-hosted Keycloak / Authentik | Full OIDC; per-tenant isolation when v2 multi-tenancy lands. | Operational overhead disproportionate to ≤ 10 internal users; one more container to run, monitor, back up. |
| D. Mutual TLS via the LiveKit CA | No web flow needed; cert revocation is straightforward. | Cert distribution to reviewers' Macs is friction-heavy and inconsistent with the rest of the auth UX. |

## Consequences

### Positive

- The shim is intentionally crude — that is the feature. Every line of `web/lib/auth.ts` is replaceable; nothing about Phase 6.2 / 6.3 / 6.4 admin routes depends on the *identity model* beyond "cookie present → render".
- `audit_log.actor` already accepts a `VARCHAR(255)` (BIBLE §D) — the Phase 8.3 swap will write a stable subject string (`github:username`) without a schema migration.

### Negative / Tradeoffs

- Phase 6 audit-log entries cannot distinguish individual admins. Anyone with the password is logged as `actor='admin'`. Phase 8.3 fixes this by stamping the real `sub`.
- Two env vars (`ADMIN_SHARED_PASSWORD` + `ADMIN_SESSION_SECRET`) instead of one. The separation is intentional (session rotation decoupled from password rotation) but is a small operational cost for `cp .env.dev.example`.

### Neutral / Notes

- The cookie format is a compact two-segment `<payloadB64>.<sigB64>` — explicitly **not** a JWT. JWT's `alg:none` footgun is exactly the kind of complexity a shared-secret shim should avoid; if Phase 8.3 picks NextAuth the JWT comes back with a real signer.

## Implementation Notes

Files introduced in Phase 6.1:

- `web/lib/auth.ts` — `signAdminCookie`, `verifyAdminCookie`, `verifyAdminCookieValue`, `isAdminSharedPasswordCorrect`, `adminCookieAttributes`.
- `web/app/api/v1/admin/login/route.ts` — password compare + Set-Cookie.
- `web/app/admin/layout.tsx` — server-component guard that branches on the `x-pathname` header (set by `web/proxy.ts`) so `/admin/login` itself renders unauthenticated.
- `web/app/admin/login/page.tsx`, `web/components/admin/LoginForm.tsx` — UI.
- `web/proxy.ts` — adds `x-pathname` to request headers.

Env vars added (templates in `.env.example`, `.env.dev.example`, `.env.prod.example`):

- `ADMIN_SHARED_PASSWORD` — the human-typed password.
- `ADMIN_SESSION_SECRET` — HMAC-SHA256 key for the cookie. ≥ 16 chars; generate with `openssl rand -hex 32`.

Phase 8.3 swap-out checklist (to be filled in when the ADR moves to Accepted):

- [ ] Replace `web/lib/auth.ts` with the chosen provider's session helpers (or delete it outright if NextAuth owns sessions).
- [ ] Replace `POST /api/v1/admin/login` with the provider's callback handler.
- [ ] Drop `ADMIN_SHARED_PASSWORD` from `.env.*.example`.
- [ ] Migrate `audit_log.actor` writes from the literal `"admin"` to the real subject.
- [ ] Update `/admin/layout.tsx` to consume the provider's session API instead of the cookie primitive.

## Open Questions

- Do we keep the `x-pathname` proxy header after the swap, or migrate to NextAuth's `middleware`-style protected-route configuration? The header is generally useful (e.g., for analytics) and is cheap to keep.
- Phase 8.3 vs. an earlier flip: if the public-internet exposure happens before Phase 8 (e.g., during Phase 7's smoke if a colleague tunnels through ngrok), do we accept the shim or block the tunnel? Default answer: block the tunnel; revisit if needed.

## Rollback / Exit Strategy

If the chosen provider in Phase 8.3 turns out to be a poor fit, we revert by restoring this shim's commit and re-issuing `ADMIN_SHARED_PASSWORD` + `ADMIN_SESSION_SECRET` from Doppler. The rollback window is bounded by the lifetime of an active provider-issued cookie — once everyone has logged in via the new provider, restoring the old shim invalidates only their *new* sessions, not any pre-rollback state.

## References

- BIBLE.md §C.4 (Security baseline), §F Phase 6.1 (Auth shim), §F Phase 8.3 (Real auth scaffold), §J ADR Index entry 0008.
- ADR-0001 (env profile strategy — where `ADMIN_*` vars live).
- ADR-0003 (error envelope — login route's 401 / 429 / 400 shape).
