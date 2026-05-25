"""Cassette + respx fixtures for the contract suite (BIBLE §C.7).

Most files in this directory are pytest-recording YAML cassettes
(``sarvam_stt_hello.cassette.yaml`` and friends) consumed by the
contract tests via the cassette-directory override in
``tests/contract/conftest.py``. Stage 3.3 adds Python fixture modules
for the Ollama wrapper — the daemon is too variable to record a
cassette against, so we freeze the *schema* in
``fixtures/ollama_llm.py`` and stub the HTTP calls with respx.

This module exists only so ``fixtures`` resolves as a regular Python
package (not an implicit namespace package), which keeps mypy from
seeing ``fixtures/ollama_llm.py`` under two different module names
when the package and a parallel ``ollama_llm`` import path coexist.
"""
