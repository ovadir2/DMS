"""Empty the SharePoint lists and libraries the pilot filled, with the DMS's own account.

No second sign-in and nothing to install: the DMS already talks to SharePoint with its certificate, so the
clearing goes the same way. The lists are emptied, never deleted - the columns, the views and the Approver
Matrix (which holds the rules, not the pilot's data) stay as they are.

    cd webapi
    .\\.venv\\Scripts\\python -m dms_api.spreset             # says what it would empty
    .\\.venv\\Scripts\\python -m dms_api.spreset --write     # does it

Or the register rows of one folder only - what a self-test leaves behind, with everything else untouched:

    .\\.venv\\Scripts\\python -m dms_api.spreset --documents-under=DMS-Selftest --write
"""
from __future__ import annotations

import logging
from urllib.parse import quote, urlparse

from .sharepoint import AUDIT, DECISIONS, DELEGATIONS, NOTIFY, REGISTER, SharePoint, SharePointError

logger = logging.getLogger("dms_api.spreset")

# What the pilot wrote. The Approver Matrix is not here on purpose: those are the rules of the company.
LISTS = (REGISTER, AUDIT, DECISIONS, DELEGATIONS, NOTIFY)


def _items(sp: SharePoint, url: str) -> list[dict]:
    out: list[dict] = []
    page_url = f"{url}/items?$select=Id&$top=500"
    while page_url:
        page = sp._call("GET", page_url)          # noqa: SLF001 - this module is part of the DMS
        out.extend(page.get("value", []))
        page_url = page.get("odata.nextLink")
    return out


def _delete(sp: SharePoint, url: str) -> None:
    sp._call("POST", url, headers={"IF-MATCH": "*", "X-HTTP-Method": "DELETE"})   # noqa: SLF001


def clear_list(sp: SharePoint, rel: str, *, write: bool = False, say=lambda _m: None) -> dict:
    """One list of the control site, emptied item by item. Returns what was found and what was removed.

    SharePoint has no "delete every item" call, so this is one request per row and a list of a few hundred
    takes minutes. It says where it is as it goes: a silent command that takes that long reads as a stuck
    one, and the first instinct is to stop it half way."""
    url = sp._list(rel)                                                            # noqa: SLF001
    say(f"  {rel:<28} reading...")
    try:
        items = _items(sp, url)
    except SharePointError as e:
        say(f"  {rel:<28} FAILED: {str(e)[:160]}")
        return {"list": rel, "found": 0, "removed": 0, "error": str(e)}
    say(f"  {rel:<28} {len(items):>5} item(s)" + (" - removing" if write and items else ""))
    removed, failed = 0, ""
    if write:
        for item in items:
            try:
                _delete(sp, f"{url}/items({item['Id']})")
                removed += 1
                if removed % 25 == 0 or removed == len(items):
                    say(f"  {rel:<28} {removed}/{len(items)}")
            except SharePointError as e:
                failed = str(e)
                say(f"  {rel:<28} FAILED after {removed}: {str(e)[:160]}")
                break
    return {"list": rel, "found": len(items), "removed": removed, **({"error": failed} if failed else {})}


def clear_library(sp: SharePoint, site: str, title: str, *, write: bool = False, say=lambda _m: None) -> dict:
    """A document library of that site: every folder and every file in it, so the copies the DMS left for
    approving and for reading are gone. The library itself stays."""
    root = f"{urlparse(site).path.rstrip('/')}/{title}"
    base = f"{site}/_api/web/GetFolderByServerRelativePath(DecodedUrl='{quote(root, safe='/')}')"
    try:
        folders = sp._call("GET", f"{base}/Folders?$select=Name,ServerRelativeUrl").get("value", [])  # noqa: SLF001
        files = sp._call("GET", f"{base}/Files?$select=Name,ServerRelativeUrl").get("value", [])      # noqa: SLF001
    except SharePointError as e:
        say(f"  {title:<28} FAILED: {str(e)[:160]}")
        return {"library": title, "found": 0, "removed": 0, "error": str(e)}
    inside = [f for f in folders if f.get("Name") not in ("Forms",)] + files
    say(f"  {title:<28} {len(inside):>5} item(s)" + (" - removing" if write and inside else ""))
    removed, failed = 0, ""
    if write:
        for item in inside:
            kind = "GetFolderByServerRelativePath" if item in folders else "GetFileByServerRelativePath"
            try:
                _delete(sp, f"{site}/_api/web/{kind}(DecodedUrl='{quote(item['ServerRelativeUrl'], safe='/')}')")
                removed += 1
            except SharePointError as e:
                failed = str(e)
                say(f"  {title:<28} FAILED after {removed}: {str(e)[:160]}")
                break
    return {"library": title, "found": len(inside), "removed": removed, **({"error": failed} if failed else {})}


def run(sp: SharePoint, *, write: bool = False, libraries: tuple[str, ...] = ("Approvals", "Views"),
        exchange: bool = True, say=lambda _m: None) -> list[dict]:
    """Everything the pilot wrote in SharePoint: the lists of the control site, the two libraries where the
    DMS puts copies, and what was shared on the Exchange site."""
    out = [clear_list(sp, rel, write=write, say=say) for rel in LISTS]
    site = sp.review_site()
    for title in libraries:
        if title:
            out.append(clear_library(sp, site, title, write=write, say=say))
    if exchange and sp.s.ex_site_url:
        try:
            lists = sp._call("GET", f"{sp.s.ex_site_url}/_api/web/lists?$select=Title,BaseTemplate,Hidden"  # noqa: SLF001
                             ).get("value", [])
        except SharePointError as e:
            out.append({"library": sp.s.ex_site_url, "found": 0, "removed": 0, "error": str(e)})
            lists = []
        for one in lists:
            if one.get("BaseTemplate") == 101 and not one.get("Hidden") and one.get("Title") != "Site Assets":
                out.append(clear_library(sp, sp.s.ex_site_url, one["Title"], write=write, say=say))
    return out


def clear_documents(sp: SharePoint, where: str, *, write: bool = False, say=lambda _m: None) -> dict:
    """The register rows of the documents of one folder - the walk's own, and nothing else.

    A self-test leaves records behind that the page cannot remove: a document that was approved keeps its
    row, which is right for a real document and only clutter for a test one. This takes the rows whose
    file is under the folder named, by their paths, so a real document elsewhere cannot be caught by it."""
    from .sharepoint import REGISTER
    key = (where or "").strip().lower()
    if len(key) < 4:
        raise ValueError("Name the folder whose documents are to be removed")
    url = sp._list(REGISTER)                                                       # noqa: SLF001
    # Only the fields every register has: the id of the document is a column whose internal name differs
    # from site to site (this one has none called DocumentID), and asking for it fails the whole read.
    rows, page = [], f"{url}/items?$select=Id,Title,WorkingUncPath,CurrentUncPath&$top=500"
    while page:
        got = sp._call("GET", page)                                                # noqa: SLF001
        rows.extend(got.get("value", []))
        page = got.get("odata.nextLink")
    mine = [r for r in rows if key in f"{r.get('WorkingUncPath') or ''}{r.get('CurrentUncPath') or ''}".lower()]
    say(f"  {REGISTER:<28} {len(mine)} of {len(rows)} row(s) under {where}")
    removed, failed = 0, ""
    for r in mine:
        say(f"    {r.get('Title') or r['Id']}" + ("" if write else " (would be removed)"))
        if not write:
            continue
        try:
            _delete(sp, f"{url}/items({r['Id']})")
            removed += 1
        except SharePointError as e:
            failed = str(e)
            say(f"    {r.get('Title') or r['Id']}: {str(e)[:160]}")
    return {"list": REGISTER, "found": len(mine), "removed": removed, "error": failed}


def main(argv: list[str]) -> int:   # pragma: no cover - the command
    from .config import Settings
    write = "--write" in argv
    only = next((a.split("=", 1)[1] for a in argv if a.startswith("--documents-under=")), "")
    s = Settings.from_env()
    if not s.site_url:
        print("DMS_SITE_URL is not set: run this from webapi, where the .env is.")
        return 2
    sp = SharePoint(s)
    print(f"Control site : {s.site_url}")
    print(f"Exchange site: {s.ex_site_url or '(none)'}\n")
    def say(message: str) -> None:
        print(message, flush=True)              # it takes minutes: say where it is while it runs

    if only:                      # one folder's documents (the self-test), not the whole pilot
        rows = [clear_documents(sp, only, write=write, say=say)]
    else:
        rows = run(sp, write=write, libraries=(s.review_library, s.view_library), say=say)
    total = sum(r["found"] for r in rows)
    if not write:
        print(f"\n{total} item(s) would be removed. Nothing was changed. Add --write to do it.")
    else:
        print(f"\nRemoved {sum(r['removed'] for r in rows)} of {total}.")
    return 1 if any(r.get("error") for r in rows) else 0


if __name__ == "__main__":   # pragma: no cover
    import sys
    raise SystemExit(main(sys.argv))
