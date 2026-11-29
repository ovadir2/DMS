"""Why a document type has no Approver Matrix rule (IQ-13).

The DMS asks SharePoint for the active rule of one document type. When it finds none, every document of
that type goes to the super users instead of to the people who should approve it - and from the page that
looks like nothing at all. This prints what is really in the Approver Matrix beside what the register
offers, so the mismatch is visible: a type spelt differently, IsActive not set, no final approver.

    py -m dms_api.matrix_check
"""
from __future__ import annotations

import sys

from .config import Settings
from .sharepoint import MATRIX, SharePoint


def rows(sp: SharePoint) -> list[dict]:
    """Every row of the Approver Matrix, as it is - no filter, so nothing is hidden by the one we use."""
    url = (f"{sp._list(MATRIX)}/items?$select=Id,Title,DocumentType,IsActive,"                 # noqa: SLF001
           f"MandatoryApprovers/EMail,FinalApprover/EMail&$expand=MandatoryApprovers,FinalApprover&$top=500")
    out = []
    for r in sp._call("GET", url).get("value", []):                                            # noqa: SLF001
        out.append({"id": r.get("Id"), "title": r.get("Title"), "type": r.get("DocumentType"),
                    "active": r.get("IsActive"),
                    "mandatory": [(u.get("EMail") or "") for u in (r.get("MandatoryApprovers") or [])],
                    "final": (r.get("FinalApprover") or {}).get("EMail") or ""})
    return out


def report(s: Settings | None = None) -> str:
    s = s or Settings.from_env()
    sp = SharePoint(s)
    offered = sp.choices("DocumentType")
    have = rows(sp)
    by_type = {}
    for r in have:
        by_type.setdefault((r["type"] or "").strip(), []).append(r)
    lines = [f"The Approver Matrix holds {len(have)} row(s); the register offers {len(offered)} type(s).", ""]
    lines.append("Type offered by the register".ljust(38) + "rule?  active  final")
    for t in offered:
        mine = by_type.get(t.strip(), [])
        active = [r for r in mine if r["active"]]
        asked = sp.approver_rule(t)
        lines.append(f"{t[:36]:38}{'yes' if mine else 'NO ':6} {len(active):<7} "
                     f"{(active[0]['final'] if active else '-')}"
                     + ("" if asked else "   <- the DMS finds no rule for this type"))
    spare = [t for t in by_type if t and t not in {x.strip() for x in offered}]
    if spare:
        lines += ["", "Rows whose DocumentType is not one the register offers (a spelling of its own):"]
        lines += [f"  {t!r}" for t in spare]
    inactive = [r for r in have if not r["active"]]
    if inactive:
        lines += ["", f"{len(inactive)} row(s) with IsActive not set - the DMS only uses active rules:"]
        lines += [f"  #{r['id']} {r['type']!r}" for r in inactive[:20]]
    no_final = [r for r in have if r["active"] and not r["final"] and not r["mandatory"]]
    if no_final:
        lines += ["", f"{len(no_final)} active row(s) with nobody on them (no mandatory approver, no final)."]
    return "\n".join(lines)


if __name__ == "__main__":   # pragma: no cover - the command
    sys.stdout.write(report() + "\n")
