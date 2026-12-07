"""Records whose revision does not match the revision in their own file name.

Zero used to be read as "no revision", so a document that arrived as WI-30-01-V00 was registered as 01.
The code no longer does that, but the records written before it still say what they said. This lists them
and, with --write, corrects each one - and writes a Control Audit row for it, because the revision of a
controlled document is not changed quietly.

    py -m dms_api.revision_fix              # what would change
    py -m dms_api.revision_fix --write      # change it
"""
from __future__ import annotations

import os
import sys

from . import files
from .config import Settings
from .sharepoint import SharePoint


def differences(sp, s: Settings) -> list[dict]:
    """Every document - released or in work - whose file name carries a revision the register does not
    agree with. A released one has its CurrentRevision corrected, one still in work its DraftRevision."""
    out = []
    for d in sp.documents():
        released = bool(d.get("currentUncPath"))
        path = d.get("currentUncPath") or d.get("workingUncPath") or ""
        if not path:
            continue
        field = "CurrentRevision" if released else "DraftRevision"
        said = str((d.get("currentRevision") if released else d.get("draftRevision")) or "").strip()
        _base, in_name, _ext = files.parse_revision(os.path.basename(path))
        if in_name is None:
            continue                                     # the name says nothing: the register decides
        name_says = f"{in_name:02d}"
        if said.lstrip("0") == name_says.lstrip("0") and said:
            continue                                     # 1 and 01 are the same revision
        out.append({"id": d["id"], "documentId": d.get("documentId") or "", "title": d.get("title") or "",
                    "register": said or "(none)", "name": name_says, "file": os.path.basename(path),
                    "path": path, "field": field})
    return out


def fix(sp, s: Settings, rows: list[dict]) -> list[str]:
    done = []
    for r in rows:
        try:
            sp.update(r["id"], {r["field"]: r["name"]})
            sp.audit(document_id=r["documentId"] or f"ID {r['id']}", event=s.choices["StatusChanged"],
                     from_status=s.choices["Approved_ReadOnly"], to_status=s.choices["Approved_ReadOnly"],
                     actor="RH-DMS-Workflow-Service",
                     details=(f"Revision corrected to {r['name']} from the file name ({r['file']}); "
                              f"the register said {r['register']}"),
                     source=s.choices["WorkflowService"])
            done.append(r["documentId"] or str(r["id"]))
        except Exception as e:  # noqa: BLE001 - one record that refuses does not stop the rest
            print(f"  {r['documentId']}: {e}")
    return done


if __name__ == "__main__":   # pragma: no cover - the command
    s = Settings.from_env()
    sp = SharePoint(s)
    rows = differences(sp, s)
    if not rows:
        print("Every released document agrees with the revision in its own file name.")
        raise SystemExit(0)
    print(f"{len(rows)} document(s) whose register revision is not what the file name says:\n")
    for r in rows:
        print(f"  {r['documentId']:<12} register {r['register']:<5} name says {r['name']}   "
              f"{r['file']}  ({r['field']})")
    if "--write" not in sys.argv:
        print("\nNothing was changed. Add --write to correct them (each one is written to Control Audit).")
        raise SystemExit(0)
    done = fix(sp, s, rows)
    print(f"\n{len(done)} corrected: {', '.join(done)}")
