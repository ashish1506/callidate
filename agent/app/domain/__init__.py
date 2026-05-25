"""Pure domain types — frozen dataclasses + event-name constants.

The ``domain`` package owns the in-process shape of every record the agent
reads or writes (BIBLE §E). No SQL, no HTTP, no third-party imports — just
data classes that the repository layer hydrates from rows and the service
layer hands back to API handlers. Stage 2.6 lands ``models.py``; ``events.py``
(canonical event-type constants for the ``events`` table) follows in Phase 3.
"""
