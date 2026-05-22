# syntax=docker/dockerfile:1.7
# =============================================================================
# Callidate — agent image (Stage 2.1).
#
# Two-stage build per BIBLE §C.8:
#   - `build`   : full toolchain; materializes /opt/venv from uv.lock with
#                 `uv sync --frozen` so the resolution is reproducible.
#   - `runtime` : `python:3.13-slim`; copies /opt/venv + /app from `build`,
#                 drops to non-root UID 1001:1001 per BIBLE §C.4, exposes the
#                 FastAPI admin port (BIBLE §C.5), and runs the LiveKit
#                 worker entry-point (Stage 2.5 lands the actual module).
#
# Build cache discipline:
#   The dependency manifests (`pyproject.toml`, `uv.lock`) are copied BEFORE
#   the rest of the source so `docker build` short-circuits the slow
#   `uv sync` layer when only application code changes.
# =============================================================================

# -----------------------------------------------------------------------------
# Stage 1 — build: install dependencies into a project-owned venv at
# /opt/venv. We pin the uv binary by copying it from the official multi-arch
# image; bumping uv is a one-line, reproducible change.
# -----------------------------------------------------------------------------
FROM python:3.13-slim AS build

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # Tell uv where to put the venv so the runtime stage can `COPY --from=`
    # a single, known path instead of guessing.
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    # `copy` is the only link mode that works across an overlayfs boundary
    # when we cross-stage COPY the venv into the runtime image.
    UV_LINK_MODE=copy

# Minimal toolchain. `build-essential` future-proofs the lock against deps
# that ship sdist-only for an arch (asyncpg/cryptography normally have
# wheels for 3.13 on linux/amd64+arm64, but the build stage absorbs the
# weight either way).
RUN apt-get update \
    && apt-get install --no-install-recommends -y \
       build-essential \
       ca-certificates \
       curl \
    && rm -rf /var/lib/apt/lists/*

# Pin uv to the host-installed version so local resolution and CI/image
# resolution can never diverge. Bumping is a single-line digest change.
COPY --from=ghcr.io/astral-sh/uv:0.11.15 /uv /uvx /usr/local/bin/

WORKDIR /app

# Step 1 — copy ONLY the dependency manifests so a code-only change skips
# the (slow) resolution layer below.
COPY pyproject.toml uv.lock ./

# Step 2 — resolve + install dependencies (NOT the project itself yet),
# producing /opt/venv. `--frozen` makes uv refuse to update the lockfile
# (BIBLE §C.4 — lockfile drift is a CI failure).
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project

# Step 3 — pull in the rest of the source. The accompanying `.dockerignore`
# keeps host-side .venv / caches / .git out of the build context.
COPY . .

# Step 4 — install the project itself (editable). Re-runs only on code
# churn, not on lock churn.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen

# Step 5 — trim the venv before it's COPY'd into runtime. We do this in the
# build stage so `binutils` (for strip) and the find/rm machinery stay out
# of the runtime image entirely (BIBLE §C.4 — minimal attack surface).
# Recovers ~120 MB toward the < 500 MB ceiling in the Stage 2.1 DoD.
#
# Important: we do NOT delete any directory called `docs`. Botocore ships
# `botocore/docs/` as a *runtime* subpackage (the docstring renderer that
# `botocore.client` imports at module load), not documentation; nuking it
# breaks boto3 at boot with `ModuleNotFoundError: No module named
# botocore.docs`. The few MB it costs is well under the §C.8 ceiling.
RUN find /opt/venv -depth \
        \(  -type d \( -name '__pycache__' -o -name 'tests' -o -name 'test' \
                    -o -name 'examples' \) \
         -o -type f \( -name '*.pyc' -o -name '*.pyo' \) \
        \) -prune -exec rm -rf {} + \
 && find /opt/venv -type f -name '*.so' -print0 \
        | xargs -0 -r strip --strip-unneeded 2>/dev/null || true

# -----------------------------------------------------------------------------
# Stage 2 — runtime: minimal image. No build-essential, no uv compilation
# toolchain. `curl` stays for the healthcheck (BIBLE §C.5). Non-root per
# BIBLE §C.4.
# -----------------------------------------------------------------------------
FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    # Put the venv's bin on PATH so `python` resolves to the venv interpreter
    # (boto3/asyncpg/structlog/etc.) without requiring `uv run` wrapping.
    PATH="/opt/venv/bin:${PATH}" \
    UV_PROJECT_ENVIRONMENT=/opt/venv

# `curl` for the HEALTHCHECK; `ca-certificates` so outbound HTTPS to Sarvam
# (api.sarvam.ai) trusts the system CA bundle. Both are tiny.
RUN apt-get update \
    && apt-get install --no-install-recommends -y \
       ca-certificates \
       curl \
    && rm -rf /var/lib/apt/lists/* \
    # Dedicated, fixed UID/GID — keeps bind-mounted volumes' ownership
    # predictable across hosts (BIBLE §C.4).
    && groupadd --system --gid 1001 callidate \
    && useradd  --system --uid 1001 --gid 1001 \
                --home-dir /app --no-create-home --shell /usr/sbin/nologin \
                callidate

# Note: uv is deliberately NOT copied into the runtime image — that follows
# the recipe in the official uv Docker guide ("once the venv is baked, omit
# uv from the final image"). The venv is on PATH so `python -m app.main`
# resolves the venv interpreter directly, and we shave ~55 MB off the image
# to clear the < 500 MB DoD ceiling without sacrificing reproducibility
# (the build stage still pins uv 0.11.15 against the host).

# Resolved venv + source from the build stage. `--chown` flips ownership at
# copy time; the alternative (`chown -R` after copy) would double image size
# by rewriting every layer.
COPY --from=build --chown=1001:1001 /opt/venv /opt/venv
COPY --from=build --chown=1001:1001 /app /app

# Drop the stdlib bytecode cache (regenerated on first import; saves ~12 MB
# at no functional cost). The venv itself was already trimmed in the build
# stage so no further cleanup is needed here.
RUN find /usr/local/lib/python3.13 -depth -type d -name '__pycache__' -exec rm -rf {} +

# Stage 4.6 — dead-letter JSONL queue (BIBLE §C.2, §H.3). Compose mounts a
# named volume at this path; we pre-create it with the runtime user's
# ownership so Docker's volume-on-empty-target initialisation propagates the
# right UID/GID (1001:1001) onto the volume's root. Without this step the
# volume mounts as root:root and the first append from the agent process
# would EACCES.
RUN mkdir -p /var/log/callidate && chown 1001:1001 /var/log/callidate

WORKDIR /app
USER 1001:1001

EXPOSE 8080

# Liveness probe targets the FastAPI admin port. /healthz is wired in Stage
# 2.5; until then the container is unhealthy by design — base compose keeps
# a placeholder `exit 0` healthcheck at the orchestrator level so other
# stages' `--wait` doesn't fail.
HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=3 \
    CMD curl -f http://localhost:8080/healthz || exit 1

# Invoke the venv's python directly (it's first on PATH). Equivalent to
# `uv run python -m app.main start` on the host but without the 55 MB uv
# binary in the runtime image (BIBLE §C.4 — minimal attack surface).
# Stage 2.5 introduces the actual `app.main:start` callable; until then the
# compose service runs a `sleep infinity` override so the build can be
# exercised independently of runtime correctness.
CMD ["python", "-m", "app.main", "start"]
