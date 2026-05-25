"""Callidate agent application package.

Stage 1.3 lands the first real module under this package (``services.storage``).
Stage 2.1 promotes ``app`` to an importable, version-tagged distribution so the
runtime Dockerfile's ``CMD ["uv", "run", "python", "-m", "app.main", "start"]``
resolves and downstream code can read ``app.__version__`` for /metrics labels
and structlog boot lines (BIBLE §C.5).

Subsequent stages add ``config``, ``logging``, ``db``, ``repositories``,
``routes`` and the LiveKit agent entry-point — see BIBLE §E for the target
layout and §F for the phasing.
"""

# Kept in lock-step with the ``[project] version`` in ``pyproject.toml``. Bump
# both together; CI will surface drift via the wheel build at release time.
__version__ = "0.1.0"
