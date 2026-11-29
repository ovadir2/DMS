"""The register, the audit and the Approver Matrix, read before anybody asks for them.

The DMS keeps each of these for DMS_REGISTER_CACHE_SECONDS. Whoever opens a page just after that runs out
pays the whole SharePoint round trip - six seconds on a register of any size, and it is always somebody.
So the DMS reads them again a moment before they go stale, in the background, and the page finds them
there. Nothing is written, nothing is decided here: it is the same read, made early.
"""
from __future__ import annotations

import logging
import threading
import time

from .config import Settings

log = logging.getLogger("dms_api.cache_warm")


def run_once(sp, s: Settings) -> list[str]:
    """Read each one again. Returns what was refreshed, for the log."""
    done = []
    for what, call in (("register", lambda: sp.documents(refresh=True)),
                       ("audit", lambda: sp.audit_events(refresh=True)),
                       ("matrix", lambda: sp.matrix_rows(refresh=True) if hasattr(sp, "matrix_rows") else None)):
        try:
            call()
            done.append(what)
        except Exception as e:  # noqa: BLE001 - a warm cache is a convenience, never a reason to fail
            log.info("%s was not read ahead: %s", what, e)
    return done


def start(sp, s: Settings) -> threading.Thread | None:
    if s.register_cache_seconds <= 0 or not s.warm_cache:
        return None
    every = max(10, s.register_cache_seconds - 5)

    def loop():
        time.sleep(15)                     # let the DMS finish starting
        while True:
            run_once(sp, s)
            time.sleep(every)

    t = threading.Thread(target=loop, name="dms-cache-warm", daemon=True)
    t.start()
    log.info("Reading the register ahead every %s seconds, so a page never waits for SharePoint", every)
    return t
