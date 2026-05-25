"""Contract tests against recorded fixtures (BIBLE §C.7).

Each module here exercises one external dependency through its
:mod:`app.services` wrapper, replaying a VCR cassette stored under
``agent/fixtures/<service>_<scenario>.cassette.yaml``. The
:option:`--block-network` flag is set in CI so a cassette miss surfaces
loud — never a silent live call (BIBLE §C.7 "contract test refresh").
"""
