"""What the suite must not depend on: the machine it runs on.

These tests are offline by design - a register in memory, a repository in a temporary folder - so that
they can be run before every deployment. On a domain-joined Windows server two things break that promise:
the DMS can really ask AD what an account may do (and the answer, for a temporary folder nobody granted
anything on, is "nothing"), and it can really turn RH\\name into an address. Then half the suite fails for
a reason that has nothing to do with the code - which is exactly what happened the first time it was run
on the server.

So the machine's AD is kept out of the suite here, in one place. A test that is about AD patches these
itself, which still works: this only decides what happens when nobody says otherwise.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_machine_ad(monkeypatch):
    from dms_api import security

    # "I cannot answer that here" - the same answer this code gives on any machine without a domain, and
    # the DMS then falls back to its own checks rather than refusing everything.
    monkeypatch.setattr(security, "may_see", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(security, "upn_of", lambda account: "", raising=False)
    monkeypatch.setattr(security.AdUser, "_users", {}, raising=False)
    yield
