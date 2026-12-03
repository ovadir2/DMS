"""The share log of each customer: <root>\\02_Customers\\<Customer>\\Shared\\DMS-Shared-Log.csv (DMS_SHARED_LOG), and of HR
(files shared with potential employees): <root>\\01_General\\HR\\Shared\\DMS-Shared-Log.csv, "Shared with" = name: email.
One row is appended for every file shared with the customer, by any user, and for every share that expired.
UTF-8 with BOM, so Excel shows Hebrew correctly. The file is read only for everyone: read-only attribute, and on
Windows its permissions are Read for users (no rename, no delete, no edit); only the account the DMS runs under
may change it, and the DMS only appends."""
from __future__ import annotations

import csv
import logging
import os
import stat
import subprocess
import threading
from datetime import datetime, timezone

from .config import Settings

HEADER = ["Date (UTC)", "Action", "Shared by", "Shared with", "Document ID", "Title", "Revision", "File",
          "Exchange link", "Available until"]
_lock = threading.Lock()
log = logging.getLogger("dms_api.shared_log")


def _read_only(p: str, on: bool) -> None:
    mode = os.stat(p).st_mode
    os.chmod(p, (mode & ~stat.S_IWRITE & ~stat.S_IWGRP & ~stat.S_IWOTH) if on else (mode | stat.S_IWRITE))


def protect_folder(folder: str) -> None:
    """The Shared folder is the DMS's own: what went out to a customer, and the log of it. Whoever could
    see it still can, and only the DMS may change it - so it cannot be renamed or deleted, here or in
    Explorer, and the copies in it are not edited after they were sent."""
    from .file_service import _protect
    try:
        _protect(folder)
    except Exception as e:  # noqa: BLE001 - a share is never held up by the permissions on its folder
        log.info("the Shared folder %s was not protected: %s", folder, e)


def read_only_copies(folder: str) -> int:
    """Every file in Shared is a copy already sent: read only, so nobody edits what the customer has."""
    done = 0
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        here = os.path.join(folder, name)
        if not os.path.isfile(here):
            continue
        try:
            _read_only(here, True)
            done += 1
        except OSError as e:
            log.info("%s was not made read only: %s", here, e)
    return done


def protect(p: str) -> None:
    """Windows: own permissions on the log, not inherited from the folder - Read for Authenticated Users and
    Users, Full for SYSTEM and Administrators, Modify for the DMS account. Rename and delete need Delete,
    which users then do not have."""
    if os.name != "nt":
        return
    try:
        me = subprocess.run(["whoami"], capture_output=True, text=True, timeout=10).stdout.strip()
        r = subprocess.run(["icacls", p, "/inheritance:r", "/grant:r", "*S-1-5-11:(R)", "*S-1-5-32-545:(R)",
                            "*S-1-5-18:(F)", "*S-1-5-32-544:(F)", f"{me}:(M)"], capture_output=True, text=True, timeout=30)
        if r.returncode:
            log.warning("Share log permissions of %s: %s", p, (r.stdout + r.stderr).strip())
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("Share log permissions of %s: %s", p, e)


HR_FOLDER = ("01_General", "HR")                  # the HR area: its Shared folder logs the shares with potential employees


def path_for(s: Settings, customer: str, hr: bool = False) -> str | None:
    """The log of that customer, under their folder. A customer with no folder of their own (chosen as "other" in
    the dialog) is logged in one log for all of them, under the customers folder itself; the row says who they are."""
    if not s.shared_log:
        return None
    if hr:
        base = os.path.join(s.repository_root, *HR_FOLDER)
    else:
        base = os.path.join(s.repository_root, s.customers_folder, customer)
        if customer and not os.path.isdir(base):
            base = os.path.join(s.repository_root, s.customers_folder)
    return os.path.join(base, *s.shared_log.replace("\\", "/").split("/"))


def hr_has(s: Settings, name: str) -> bool:
    """Was this person (a potential employee) shared with? Then the expiry of their files goes to the HR log."""
    p = path_for(s, "", hr=True)
    try:
        with open(p, encoding="utf-8-sig") as f:
            return any(row[3].lower().startswith(name.lower() + ":") for row in csv.reader(f) if len(row) > 3)
    except (OSError, TypeError):
        return False


def append(s: Settings, customer: str, rows: list[dict], hr: bool = False) -> str | None:
    """Append rows (keys as HEADER) to the customer's log (hr: the HR log); creates the Shared folder and the
    file if missing, so a first share is logged and protected like every other."""
    p = path_for(s, customer, hr)
    if not p or not rows:
        return None
    folder = os.path.dirname(p)
    fresh = not os.path.isdir(folder)
    os.makedirs(folder, exist_ok=True)                # the Shared folder, made on the first share
    if fresh:
        protect_folder(folder)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    with _lock:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        new = not os.path.exists(p)
        if not new:
            _read_only(p, False)
        with open(p, "a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(HEADER)
            for r in rows:
                w.writerow([r.get("Date (UTC)") or now, *[r.get(h, "") for h in HEADER[1:]]])
        _read_only(p, True)
        # every copy beside it is a file already sent: read only, so nobody edits what the customer has
        read_only_copies(os.path.dirname(p))
        if new:
            protect(p)
    return p
