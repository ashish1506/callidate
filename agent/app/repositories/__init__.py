"""Repository layer — the only place in the agent allowed to contain SQL strings.

Per BIBLE §C.4 every SQL statement the agent executes lives in this package
and uses asyncpg parameterized placeholders (``$1``, ``$2``, …). f-string
SQL is **forbidden**; a CI grep gate enforces it.

Layout (BIBLE §E):

  * ``base.py``         — ``Protocol`` interfaces, one per table.
  * ``pg.py``           — ``PgPool`` singleton + ``transaction()`` helper +
                          the ``bootstrap_pool()`` / ``shutdown_pool()``
                          functions wired into the FastAPI lifespan.
  * ``scenarios.py``,   — concrete asyncpg implementations.
    ``prompts.py``,
    ``conversations.py``,
    ``turns.py``,
    ``feedback.py``,
    ``events.py``,
    ``model_runs.py``,
    ``failed_turns.py``,
    ``audit_log.py``

The split (one file per table) keeps each query localised next to its
shape — code review of a schema change touches one file, not nine.
"""
