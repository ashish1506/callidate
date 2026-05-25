# ADR-0001: Env / Profile Strategy

- **Status:** Accepted
- **Date:** 2026-05-21
- **Deciders:** ashish2010sharma@gmail.com (+ Callidate engineering)
- **Tags:** `config`, `infra`, `security`, `backend`, `frontend`

---

## Context

Callidate runs as two coordinated processes (`agent/` Python LiveKit worker + `web/` Next.js) that share a single configuration surface across three target environments: local developer Macs (`dev`), an eventual staging droplet (`staging`), and the production droplet decided in ADR-0005 (`prod`). Configuration spans roughly two dozen knobs (BIBLE §C.3) — Sarvam credentials, Ollama tuning, MinIO endpoints, latency budgets, log levels, admin HMAC password — and the team is small enough that an opinionated, file-based scheme beats anything more dynamic.

Three concrete constraints drive this decision:

1. **No secret may ever land in git.** BIBLE §C.4 makes this a Phase-0 gate; gitleaks pre-commit + CI is wired in stage 0.2. The config scheme must make committing a secret structurally awkward, not merely discouraged.
2. **Misconfiguration must fail loud at boot.** BIBLE §C.3 calls for `pydantic-settings` strict mode (unknown fields → boot failure) and exit code `78` (`EX_CONFIG`) on validation error. The file layout must let `pydantic-settings`' `env_file` tuple resolve every required key under any of `{dev, staging, prod}` without per-profile code branches.
3. **Per-developer overrides must be friction-free.** Six teammates will run the agent locally during the v1-local smoke (BIBLE §A "North Star"); each will have their own Sarvam key and personal Postgres password. They need a single file to edit, with zero git contention.

The `web/` side uses Next.js' built-in `.env*` cascade and Zod validators (BIBLE §C.3), but the **file naming, load order, and gitignore rules must match the agent** so that one `cp .env.dev.example .env.dev.local` step bootstraps both runtimes.

## Decision

> We will use `CALLIDATE_ENV ∈ {dev, staging, prod}` and a four-file load order per BIBLE §C.3, with `pydantic-settings` strict mode.

Concretely, the runtime resolves config from these sources, **top wins**:

| Precedence | Source | Committed? | Holds secrets? |
|---|---|---|---|
| 1 | Process env (Docker `environment:`, shell, Doppler `doppler run`) | n/a | yes (prod) |
| 2 | `.env.${CALLIDATE_ENV}.local` | **no** (gitignored) | yes (dev) |
| 3 | `.env.${CALLIDATE_ENV}` | yes | **no** |
| 4 | `.env` | yes | **no** |

`pydantic-settings` is configured in `agent/app/config.py` with `extra="forbid"` (strict mode) and `env_file=(".env", f".env.{ENV}", f".env.{ENV}.local")`. Missing required keys log `config.invalid` (structured) and exit `78`. The matching Next.js Zod schema (`web/lib/env.ts`, stage 5.2) enforces the same contract on the web side.

## Options Considered

| Option | Pros | Cons |
|---|---|---|
| **A. Four-file cascade + `CALLIDATE_ENV` selector** (chosen) | One mental model; per-developer `.local` is friction-free; strict mode at boot; pydantic + Zod both speak `.env` natively; gitleaks easy to wire | Four files per profile feels chatty; developers must remember which layer to edit |
| B. Single `.env` + branch on `CALLIDATE_ENV` in code | Fewer files | Pushes branching into runtime; impossible to validate per-profile contracts; encourages secrets in `.env` |
| C. Doppler/Vault from Phase 0 (no local files) | Bulletproof secrets posture | Onboarding requires Doppler login before `make up`; offline dev breaks; six-person team is not the right blast radius |
| D. `direnv` + shell-sourced `.envrc` | Works well for single-runtime projects | Doesn't help Docker — agent + web both run in containers that can't read host `.envrc`; second source of truth |
| E. Kubernetes-style `configmap.yaml` + `secret.yaml` files | Familiar to ops folk | Heavier than `pydantic-settings` understands natively; would need a shim layer; overkill for v1-local |

Option **A** wins because the cascade is the *minimum* shape that satisfies all three constraints simultaneously: no secrets in git (layers 3+4 are committed and secret-free by construction), boot-time strictness (pydantic strict mode + exit 78), and friction-free per-dev overrides (layer 2 is one gitignored file per developer).

## Consequences

### Positive

- **Secrets cannot accidentally land in git.** Layers 3 and 4 are committed-by-design and audited by gitleaks (`.gitleaks.toml` allow-lists *only* placeholder patterns — see Implementation Notes). Layer 2 is gitignored at multiple patterns (`*.local`, `.env*.local`, `.env.*.local`). Layer 1 is per-process and never touches disk.
- **One bootstrap command per developer:** `cp .env.dev.example .env.dev.local && $EDITOR .env.dev.local`. Tutorial-grade.
- **Strict mode catches drift early.** Adding a new env var means updating `Settings` *and* `.env.example` in the same PR — the typo or missing-key path fails at first boot, not in production at 2 a.m.
- **Doppler integration is additive, not migratory.** When ADR-0004 lands, prod just stops needing `.env.prod.local` — Doppler injects layer 1 directly. No file-format change.
- **Web + agent share a contract.** Both runtimes read the same files in the same order; one stage 5.2 Zod schema mirrors `Settings`, and the gitleaks allow-list covers both.

### Negative / Tradeoffs

- **Four files per profile is chatty.** A developer must internalize the layer model. Mitigated by the comment block at the top of every file and by `.env.example` listing the union.
- **Override surprises are possible.** A stale value in `.env.dev.local` silently wins over a corrected committed value. Mitigated by `Settings.model_dump()` being logged (key-only, no values) at boot — `config.loaded keys=[…]` — so the surface area is auditable.
- **Two ecosystems, two enforcement libraries.** `pydantic-settings` (Python) ≠ `zod` (Node). Drift is possible; `make verify-phase-0` (stage 0.4) does not yet cross-check the two — Phase 5 adds a schema-parity test (`web/tests/env-parity.test.ts`) that diffs the key sets.
- **Strict mode rejects extras.** A pasted-in env var with a typo (`SARVAM_API_KEY_` instead of `SARVAM_API_KEY`) fails boot with a useful error, but a stray Docker-Compose envvar that the agent doesn't care about *also* fails boot. We accept this — it's the explicit BIBLE §C.3 contract.

### Neutral / Notes

- **`.env.example` is the source of truth for "what keys exist."** Reviewers should refuse PRs that add a `Settings` field without a matching `.env.example` line, and vice versa. A future lint hook (Phase 8) can enforce this mechanically.
- **`NEXT_PUBLIC_*` keys** live in the same files; Next.js' loader inlines them into the client bundle. We deliberately use no `NEXT_PUBLIC_` for secrets (and the Zod schema in `web/lib/env.ts` will refuse to start the server if any `NEXT_PUBLIC_*` key holds a value matching the gitleaks secret detectors).
- **Staging is reserved but unused at the time of this ADR.** `.env.staging[.example]` is not created yet; when Phase 9 spins staging, the layer-3 / layer-4 split is identical to prod.

## Implementation Notes

Files written by Phase 0.3 (this stage):

- `.env` — committed base layer. Only the always-same values (model IDs, latency budgets, pool sizes).
- `.env.dev` — committed dev defaults. Service URLs that work inside `docker-compose.dev.yml` (e.g. `OLLAMA_BASE_URL=http://host.docker.internal:11434`, `MINIO_ENDPOINT=http://minio:9000`).
- `.env.dev.example` — template the developer copies to `.env.dev.local`. Contains only the keys that need a real value (secrets + per-dev overrides).
- `.env.prod.example` — production contract; values point to Doppler via `__REPLACE_VIA_DOPPLER__` sentinels.
- `.env.example` — master template; lists every key the agent + web read.
- `.gitignore` — extends the existing block to ensure `*.local`, `.env*.local`, `.env.*.local` are all excluded.
- `.gitleaks.toml` — extends the upstream default ruleset (`[extend] useDefault = true`) and adds an allow-list for placeholder patterns (`your_*_here`, `__REPLACE_*__`, `PLACEHOLDER`, `<your-*>`) plus a path allow-list for `.env*.example` and `docs/adr/*.md`.

Wiring deferred to later stages:

- Stage **2.2** (BIBLE §F) creates `agent/app/config.py` with the `Settings(BaseSettings)` class, `extra="forbid"`, and the `env_file` tuple shown in the Decision section. That stage owns the unit test that verifies missing `SARVAM_API_KEY` exits 78.
- Stage **5.2** creates `web/lib/env.ts` with a Zod schema mirroring `Settings`. Both schemas must add a new key in the same PR.
- Stage **6.1** is the first consumer of `ADMIN_SHARED_PASSWORD`; the HMAC shim retires when ADR-0008 picks a real auth provider.
- ADR-0004 (Phase 9.3) finalizes the prod secret store. Until then, `.env.prod.local` *may* exist on the production droplet but the long-term path is Doppler.

## Open Questions

- **Staging file layout.** Do we need a separate `.env.staging.example`, or does staging share `.env.prod.example` with a few overrides? Defer to Phase 9.1.
- **Schema-parity lint.** Should the Zod ↔ pydantic key-set diff be a `make` target or a CI-only check? Probably both, but the script lives in stage 5.2.
- **Secret rotation procedure.** Documented in `docs/RUNBOOK.md` once ADR-0004 picks Doppler vs SOPS vs Vault; touchpoints are minimal because rotation == new Doppler value + container restart.

## Rollback / Exit Strategy

- The cascade is plain `.env` files — `dotenv`-compatible, readable by every tool. Rolling back to a single-file scheme is `cp .env.dev.local .env && rm .env.dev*` (per developer); no schema migration is needed.
- Strict mode can be relaxed at any time by flipping `extra="forbid"` to `extra="ignore"` in `agent/app/config.py`. We would do this only with an ADR superseding this one.
- If Doppler turns out wrong for production (ADR-0004), the same four-file cascade still works with SOPS, Vault, or raw `.env.prod.local` on the host — only layer 1 changes shape.

## References

- BIBLE.md §C.3 — Configuration (load order + strict mode + exit-78 contract).
- BIBLE.md §C.4 — Security baseline (gitleaks gate, secret hygiene).
- BIBLE.md §E — Repository layout (file names + locations).
- BIBLE.md §F Phase 0.3 — this stage; Phase 2.2 — pydantic-settings wiring; Phase 5.2 — web-side Zod schema.
- ADR-0000 — Template.
- ADR-0004 (proposed) — Secrets management for prod (Doppler vs SOPS vs Vault).
- ADR-0008 (proposed) — Auth provider; supersedes the HMAC `ADMIN_SHARED_PASSWORD` shim.
- [pydantic-settings docs — `env_file` tuple + strict mode](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)
- [Next.js docs — `.env` load order](https://nextjs.org/docs/app/building-your-application/configuring/environment-variables)
- [gitleaks v8 config reference](https://github.com/gitleaks/gitleaks#configuration)
