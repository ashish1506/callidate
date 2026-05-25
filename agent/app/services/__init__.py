"""Domain services that bridge the agent runtime to external systems.

Each module here owns the wire-level contract with one external dependency
(MinIO, Sarvam, Ollama, LiveKit, …) and exposes a small typed facade that
the rest of the application talks to. Per BIBLE §C.2, every service maps
upstream errors onto the typed `CallidateError` hierarchy (introduced in
Stage 2.x).
"""
