"""File server access. Every path is checked to be inside the repository root."""
from __future__ import annotations

import ntpath
import os
import re
import shutil
import stat
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from contextvars import ContextVar
from typing import BinaryIO

from .config import WORKFLOW_FOLDERS


class PathNotAllowed(Exception):
    pass


SYSTEM_FILES = {"thumbs.db", "desktop.ini", ".ds_store", "ehthumbs.db"}


def is_hidden(entry: os.DirEntry) -> bool:
    """Office lock files, Windows/Mac system files (Thumbs.db, desktop.ini), hidden or system items, and the
    Markdown the DMS writes beside a released document for the company's AI: it is the same document, and a
    second row for it in the folder only asks people which of the two is the procedure."""
    if entry.name.startswith(("~$", ".")) or entry.name.lower() in SYSTEM_FILES:
        return True
    if entry.name.lower().endswith(".md") and _beside_a_document(entry.path):
        return True
    try:
        return bool(getattr(entry.stat(), "st_file_attributes", 0) & 0x6)   # FILE_ATTRIBUTE_HIDDEN | SYSTEM
    except OSError:
        return True


def _beside_a_document(path: str) -> bool:
    """A Markdown file that carries the name of a document in the same folder is that document, not a file of
    its own. One somebody wrote themselves (notes.md, with nothing beside it) is shown like any other file."""
    stem = os.path.splitext(path)[0]
    try:
        with os.scandir(os.path.dirname(path) or ".") as it:
            return any(os.path.splitext(e.name)[0] == os.path.basename(stem) and not e.name.lower().endswith(".md")
                       for e in it if e.is_file())
    except OSError:
        return False


def is_read_only(path: str) -> bool:
    """The read-only attribute (Windows) / no write bit, whoever runs the service."""
    return not os.stat(path).st_mode & stat.S_IWRITE


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def resolve(root: str, path: str | None) -> str:
    """Return the absolute path for `path` (absolute, or relative to root) if it is inside root."""
    if not root:
        raise PathNotAllowed("DMS_REPOSITORY_ROOT is not set")
    if path and ".." in path.replace("\\", "/").split("/"):
        raise PathNotAllowed(path)
    if not path:
        full = root
    elif os.path.isabs(path) or path.startswith("\\\\"):
        full = path
    else:
        full = os.path.join(root, path)
    full = os.path.normpath(full)
    r, f = _norm(root), _norm(full)
    if f != r and not f.startswith(r.rstrip("\\/") + os.sep):
        raise PathNotAllowed(path)
    return full


def same_path(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and _norm(a) == _norm(b)


LONG_PATH = 200          # Office cannot open longer paths (about 218 characters, as URL): use the short (8.3) path


def url_len(path: str) -> int:
    """The length Office sees: the path as a URL (a space is %20, a Hebrew letter is %D7%xx = 6 characters)."""
    from urllib.parse import quote
    return len(quote(path.replace("\\", "/"), safe="/:"))


def short_path(path: str, force: bool = False) -> str:
    """The Windows short (8.3) form of a long path, e.g. \\\\srv\\Shares\\QUALIT~1\\..., so Office can open it
    (8.3 names are ASCII: Hebrew names become short too). The same path when it is short enough (unless force),
    when not on Windows, or when the volume has no 8.3 names."""
    if os.name != "nt" or (not force and url_len(path) <= LONG_PATH):
        return path
    try:
        import ctypes
        ext = "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetShortPathNameW(ext, buf, 32768)
        if not n or n >= 32768:
            return path
        short = buf.value
        if short.startswith("\\\\?\\UNC\\"):
            short = "\\\\" + short[8:]
        elif short.startswith("\\\\?\\"):
            short = short[4:]
        return short if len(short) < len(path) else path
    except (OSError, AttributeError, ValueError):
        return path


def extended(path: str) -> str:
    """The \\\\?\\ form of a Windows path. Over about 260 characters Windows says the file is not there at all,
    and a few Hebrew folder names reach that on their own; given this way it is found."""
    if os.name != "nt" or not path or path.startswith("\\\\?\\"):
        return path
    p = os.path.abspath(path)
    return "\\\\?\\UNC\\" + p[2:] if p.startswith("\\\\") else "\\\\?\\" + p


def is_file(path: str | None) -> bool:
    """os.path.isfile, and the long path too (see extended)."""
    return bool(path) and (os.path.isfile(path) or (os.name == "nt" and os.path.isfile(extended(path))))


def exists(path: str | None) -> bool:
    return bool(path) and (os.path.exists(path) or (os.name == "nt" and os.path.exists(extended(path))))


SHORT: list[tuple[str, str]] = []          # (long prefix, short prefix), set by the app from DMS_SHORT_PATHS
ROOT = [""]
CLIENT_ROOT = [""]                         # DMS_CLIENT_ROOT: the same root as other PCs reach it (not an admin share)
CLIENT_SHORT: list = []                    # DMS_CLIENT_SHORT_PATHS: a share of its own for a folder, to keep paths short
# this user's own drive letters (the page sends them, X-DMS-Drives), when they differ from DMS_SHORT_PATHS
USER_SHORT: ContextVar[list | None] = ContextVar("USER_SHORT", default=None)


def _pairs(root: str, mapping: dict) -> list[tuple[str, str]]:
    return sorted(((os.path.join(root, folder), short) for folder, short in mapping.items()), key=lambda x: -len(x[0]))


def set_short_paths(root: str, mapping: dict, client_root: str = "", client_mapping: dict | None = None) -> None:
    ROOT[0] = root
    CLIENT_ROOT[0] = client_root.rstrip("\\/")
    SHORT[:] = _pairs(root, mapping)
    CLIENT_SHORT[:] = _pairs(root, client_mapping or {})


def user_drives(mapping: dict, local: bool = True):
    """For one request: this user's drive letters first, then DMS_SHORT_PATHS (the drives of the PC that runs the
    DMS - only for requests from that PC; another PC gets the network path). Returns the token to reset."""
    # another PC: its own share for a folder first (a shorter path, Office has a limit), then the root
    client = [] if local else CLIENT_SHORT + ([(ROOT[0], CLIENT_ROOT[0])] if CLIENT_ROOT[0] else [])
    if mapping:
        return USER_SHORT.set(_pairs(ROOT[0], mapping) + (SHORT if local else client))
    return USER_SHORT.set(None if local else client)


def user_path(path: str) -> str:
    """The path users open and copy: $Root\\02_Customers\\... -> the short path of that folder (DMS_SHORT_PATHS)."""
    if not path:
        return path
    n = os.path.normcase(os.path.normpath(path))
    us = USER_SHORT.get()
    for long, short in (SHORT if us is None else us):
        for lg in (long, _short_prefix(long)):                 # the folder, or its 8.3 form in a short path
            lp = os.path.normcase(os.path.normpath(lg))
            if n == lp or n.startswith(lp + os.sep):
                rest = os.path.normpath(path)[len(os.path.normpath(lg)):].lstrip("\\/")
                return short + ("\\" + rest.replace("/", "\\") if rest else "")
    return path


_SHORT_PREFIX: dict[str, str] = {}


def _short_prefix(long: str) -> str:
    if long not in _SHORT_PREFIX:
        _SHORT_PREFIX[long] = short_path(long, force=True)
    return _SHORT_PREFIX[long]


def office_uri(path: str, edit: bool = False) -> str | None:
    """ms-word/ms-excel/ms-powerpoint link that opens the file from the server in the desktop app
    (a long path is given in its short 8.3 form). View only, unless edit."""
    app = {".doc": "ms-word", ".docx": "ms-word", ".docm": "ms-word",
           ".xls": "ms-excel", ".xlsx": "ms-excel", ".xlsm": "ms-excel",
           ".ppt": "ms-powerpoint", ".pptx": "ms-powerpoint"}.get(os.path.splitext(path)[1].lower())
    if not app:
        return None
    full, path = path, user_path(path)
    if OPENER.get() and (url_len(path) > LONG_PATH or not path.isascii()):
        # this PC has the rh-dms: handler (Set-DmsDrives): Office opens the path itself, like a double-click in Explorer
        # (also for Hebrew names: Excel does not decode %D7.. in an ms-excel: link and cannot find the file)
        from urllib.parse import quote
        return "rh-dms:" + ("" if edit else "ro/") + quote(path, safe="")   # view: read-only (approved files)
    if url_len(path) > LONG_PATH or not path.isascii():
        # too long for Office as a file path, or a Hebrew name (6 characters each as a URL, and Excel does not
        # decode them): the 8.3 names of the same path - plain ASCII, short, and nothing to install on the PC.
        # The file's own name is kept whenever it can be: an 8.3 name holds three letters, so Quote.xlsx would
        # arrive as QUOTE~1.XLS and Excel says the format and the extension do not match.
        folder, _, name = full.replace("/", "\\").rpartition("\\")      # a Windows path, whatever runs this
        folder = short_path(folder, force=True)
        for candidate in ([user_path(os.path.join(folder, name))] if name.isascii() else []) + [user_path(short_path(full, force=True))]:
            if url_len(candidate) <= LONG_PATH and candidate.isascii():
                path = candidate
                break
        else:
            short = user_path(short_path(full, force=True))
            if url_len(short) < url_len(path) or (short.isascii() and not path.isascii()):
                path = short
    if (url_len(path) > LONG_PATH or not path.isascii()) and BASE_URL.get():
        # still too long, or a name Office cannot carry in a file link (Hebrew, and the volume has no 8.3 name
        # for that file): the DMS link (WebDAV) - the original file name, and Save writes back to the same file.
        # The PC needs the WebClient service for this one, so Set-DmsShortPaths gives the files short names
        from urllib.parse import quote
        return (f"{app}:{'ofe' if edit else 'ofv'}|u|{BASE_URL.get().rstrip('/')}/api/o/{open_token(full)}/"
                f"{quote(os.path.basename(full))}")
    # A file:// URL: Office maps it to a zone by its host, and the file server belongs to the Local intranet.
    # A bare Windows path (\\RHFS02\...) cannot be mapped to a zone at all and Office then treats it as the
    # Restricted Sites zone and blocks the file, so the URL form is the one that opens.
    # DMS_OFFICE_NATIVE_PATH=1 hands Office the path itself instead, for a PC where the URL form is refused.
    if os.environ.get("DMS_OFFICE_NATIVE_PATH", "").strip().lower() in ("1", "true", "yes", "on"):
        url = path.replace("/", "\\")
    else:
        url = "file:" + path.replace("\\", "/") if path.startswith("\\\\") else "file:///" + path.replace("\\", "/").lstrip("/")
    return f"{app}:{'ofe' if edit else 'ofv'}|u|{url}"


def open_uri(path: str, edit: bool = False) -> str | None:
    """The link that opens the file on the user's PC, whatever its kind: an Office file in Word / Excel /
    PowerPoint, every other file with the application Windows associates with that extension (the rh-dms:
    handler, like a double-click in Explorer). None when this PC has no way to open it from the page: the
    page then says the format cannot be opened here and offers Download."""
    uri = office_uri(path, edit)
    if uri or not OPENER.get():
        return uri
    from urllib.parse import quote

    return "rh-dms:" + ("" if edit else "ro/") + quote(user_path(path), safe="")


OPENER: ContextVar[bool] = ContextVar("OPENER", default=False)   # the user's PC has the rh-dms: link handler
BASE_URL: ContextVar[str] = ContextVar("BASE_URL", default="")   # this request's DMS address, for the short Open link
OPEN_TOKENS: dict[str, str] = {}


def _tokens_file() -> str:
    return os.path.join(ROOT[0], "04_Workflow_System", "OpenLinks.json") if ROOT[0] else ""


def open_token(path: str) -> str:
    """A short hash for a path, kept in 04_Workflow_System\\OpenLinks.json (the links work after a restart)."""
    import hashlib
    import json
    t = hashlib.sha1(os.path.normcase(path).encode("utf-8")).hexdigest()[:16]
    if OPEN_TOKENS.get(t) != path:
        OPEN_TOKENS[t] = path
        f = _tokens_file()
        if f:
            try:
                os.makedirs(os.path.dirname(f), exist_ok=True)
                with open(f + ".tmp", "w", encoding="utf-8") as out:
                    json.dump(OPEN_TOKENS, out, ensure_ascii=False)
                os.replace(f + ".tmp", f)
            except OSError:
                pass
    return t


def open_path(token: str) -> str | None:
    if token not in OPEN_TOKENS and _tokens_file():
        import json
        try:
            with open(_tokens_file(), encoding="utf-8") as f:
                OPEN_TOKENS.update({k: v for k, v in json.load(f).items() if k not in OPEN_TOKENS})
        except (OSError, ValueError):
            pass
    return OPEN_TOKENS.get(token)


def _ascii_name(path: str) -> str:
    """A short ASCII file name for the link (Word shows it as the title): the ASCII part of the name, else "document"."""
    base, ext = os.path.splitext(os.path.basename(path))
    a = re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9._-]+", "_", base)).strip("_.")[:60]
    return (a or "document") + ext.lower()


Can = Callable[[str, str], bool]          # (path, "read" | "write") -> allowed


def _allow_all(_path: str, _access: str) -> bool:
    return True


def list_folder(root: str, path: str | None, can: Can = _allow_all) -> dict:
    """One folder, showing only what the user may read. Raises PermissionError when the user may
    not read the folder itself."""
    folder = resolve(root, path)
    if not os.path.isdir(folder):
        raise FileNotFoundError(folder)
    if not can(folder, "read"):
        raise PermissionError(folder)
    folders, files = [], []
    with os.scandir(folder) as it:
        for entry in sorted(it, key=lambda x: x.name.lower()):
            if is_hidden(entry) or not can(entry.path, "read"):
                continue
            st = entry.stat()
            item = {"name": entry.name, "path": entry.path,
                    "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat()}
            if entry.is_dir():
                item["workflowFolder"] = entry.name in WORKFLOW_FOLDERS
                folders.append(item)
            else:
                # The .md beside a released document is the copy the AI reads, not a document: it is left
                # out of what people see, so a folder of ten documents does not list twenty files. One
                # released as a document in its own right has nothing beside it and is listed.
                from . import markdown as _md
                if _md.is_beside(entry.path):
                    continue
                item.update(size=st.st_size, readOnly=is_read_only(entry.path),
                            officeUri=open_uri(entry.path))
                files.append(item)
    parent = None if _norm(folder) == _norm(root) else os.path.dirname(folder)
    rel = os.path.relpath(folder, root)
    managed = any(p in WORKFLOW_FOLDERS[1:] for p in ([] if rel == "." else rel.replace("\\", "/").split("/")))
    return {"path": folder, "relative": "" if rel == "." else rel, "parent": parent, "managed": managed,
            "canWrite": not managed and can(folder, "write"),
            "folders": folders, "files": files}


def save_upload(root: str, folder: str, filename: str, stream: BinaryIO, max_bytes: int, overwrite: bool = False,
                released: bool = False) -> str:
    """Write an uploaded file into `folder` (inside root): to a temporary name first, then renamed,
    so a broken upload never leaves half a file. Workflow folders are refused, except with `released`:
    the file goes straight into the folder's Current_ReadOnly, read only (saved without workflow)."""
    target_dir = resolve(root, folder)
    if released:
        target_dir = os.path.join(target_dir, WORKFLOW_FOLDERS[2])
        os.makedirs(target_dir, exist_ok=True)
    if not os.path.isdir(target_dir):
        raise FileNotFoundError(target_dir)
    if not released and os.path.basename(target_dir) in WORKFLOW_FOLDERS[1:]:
        raise PathNotAllowed("files cannot be saved into a workflow folder")
    name = os.path.basename(filename.replace("\\", "/"))
    if not name or name in (".", "..") or any(c in name for c in '<>:"|?*'):
        raise PathNotAllowed(f"invalid file name {filename!r}")
    target = os.path.join(target_dir, name)
    if os.path.exists(target) and not overwrite:
        raise FileExistsError(target)
    tmp = os.path.join(target_dir, f".upload-{uuid.uuid4().hex}.partial")
    size = 0
    try:
        with open(tmp, "wb") as out:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError(f"the file is larger than {max_bytes // (1024 * 1024)} MB")
                out.write(chunk)
        if os.path.exists(target) and is_read_only(target):
            if not released:
                raise PermissionError("the existing file is read-only (controlled)")
            os.chmod(target, os.stat(target).st_mode | stat.S_IWRITE)
        os.replace(tmp, target)
        if released:
            os.chmod(target, os.stat(target).st_mode & ~stat.S_IWRITE & ~stat.S_IWGRP & ~stat.S_IWOTH)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return target


OBSOLETE = "Obsolete_ReadOnly"


def may_see_obsolete(folder: str, can: Can = _allow_all) -> bool:
    """Obsolete_ReadOnly holds the revisions that are no longer in force. They are kept so a question about
    what the instruction said in 2019 can still be answered - not so that whoever searches for a work
    instruction is handed the old one beside the current one. Only someone AD gives Modify on the document
    folder (the folder Obsolete_ReadOnly sits in) sees them in a search: the people who own the document.

    `folder` is the folder Obsolete_ReadOnly is in, not Obsolete_ReadOnly itself. Modify means Modify:
    Write on its own, which a folder hands out by inheritance to people who may file documents there, is
    not enough - what is asked for is the right to change and remove what is already in the folder.
    """
    return bool(can(folder, "modify"))      # Modify, as Explorer ticks it - Write alone is not it


def walk_search(start: str, text: str, can: Can = _allow_all, limit: int = 200,
                folders_only: bool = False) -> Iterator[dict]:
    """Files and folders under `start` whose name contains every word of `text` (any order, case-insensitive),
    skipping what the user may not read. An old revision in Obsolete_ReadOnly is a result only for someone
    with Modify on the folder the document lives in. Stops after `limit` results."""
    words, found, stack = text.lower().split(), 0, [start]
    parts = os.path.normpath(start).split(os.sep)
    if OBSOLETE in parts:                       # the search was started inside Obsolete_ReadOnly itself
        above = os.sep.join(parts[:parts.index(OBSOLETE)])
        if not may_see_obsolete(above, can):
            return
    while stack and found < limit:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda x: x.name.lower())
        except OSError:
            continue
        for entry in entries:
            if is_hidden(entry) or not can(entry.path, "read"):
                continue
            is_dir = entry.is_dir()
            if is_dir:
                if entry.name == OBSOLETE and not may_see_obsolete(current, can):
                    continue                    # not this person's old revisions, and not the folder either
                stack.append(entry.path)
            else:
                from . import markdown as _md
                if _md.is_beside(entry.path):
                    continue            # the AI's copy of a document is not a search result
            name = entry.name.lower()
            if words and all(w in name for w in words) and (is_dir or not folders_only):
                found += 1
                yield {"name": entry.name, "path": entry.path, "isFolder": is_dir,
                       "officeUri": None if is_dir else open_uri(entry.path)}
                if found >= limit:
                    return


RECYCLE = os.path.join("04_Workflow_System", "Recycle")


def valid_name(name: str) -> str:
    name = (name or "").strip().rstrip(".")
    if not name or name in (".", "..") or any(c in name for c in '<>:"/\\|?*') or name in WORKFLOW_FOLDERS:
        raise PathNotAllowed(f"invalid name {name!r}")
    return name


def check_editable(root: str, path: str, protected_depth: int, workflow_too: bool = False) -> str:
    """An item the user may rename or delete: inside root, deeper than the structure folders
    (e.g. 02_Customers\\Customer_A) and not a workflow folder or something inside one."""
    full = resolve(root, path)
    rel = os.path.relpath(full, root)
    parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]
    if len(parts) <= protected_depth:
        raise PathNotAllowed("the company folder structure cannot be changed here")
    if not workflow_too and (any(p in WORKFLOW_FOLDERS[1:] for p in parts) or parts[-1] == "Working"):
        raise PathNotAllowed("workflow folders are managed by the DMS")
    if not os.path.exists(full):
        raise FileNotFoundError(full)
    if not workflow_too and os.path.isdir(full) and contains_workflow_folder(full):
        raise PathNotAllowed("this folder holds DMS workflow folders (Submitted / Current_ReadOnly / Obsolete_ReadOnly)")
    return full


def is_dashboard(name: str) -> bool:
    """A dashboard page: an HTML file with dashboard_ in its name. It is a tool, not a document - it is opened
    and it runs, it is not released, approved or made read only, and it stays where it was put."""
    base = os.path.basename((name or "").replace("\\", "/").rstrip("/")).lower()
    if not base.endswith((".html", ".htm")):
        return False
    # The name as a person types it: "DB_Dashboard .html", "dashboard DB.html", "db-dashboard.html" are all
    # the same intention, and a file that misses the rule over a stray space is released and then stuck in a
    # folder nobody can take it out of.
    stem = re.sub(r"[\s\-]+", "_", os.path.splitext(base)[0].strip()).strip("_")
    return stem == "dashboard" or stem.startswith("dashboard_") or stem.endswith("_dashboard") or "_dashboard_" in stem


def kpis_folder(root: str, path: str) -> str | None:
    """The departmental (or customer) KPIs folder this path is in, or None. The KPIs folders are part of the
    blueprint - one in every department and one in every customer - so they are known by where they sit in the
    skeleton and not by a folder somebody happened to name KPIs inside their own work."""
    from . import blueprint
    try:
        parts = [p for p in os.path.relpath(resolve(root, path), root).replace("\\", "/").split("/") if p and p != "."]
    except (PathNotAllowed, ValueError):
        return None
    for n in range(len(parts), 0, -1):
        if parts[n - 1].lower() != "kpis":
            continue
        d = blueprint.describe(parts[:n])
        if d and d.get("en") == "KPIs":
            return os.path.join(root, *parts[:n])
    return None


def kpi_place(root: str, folder: str, filename: str) -> tuple[str, bool] | None:
    """Where a file of a KPI package goes, when it is dropped into a KPIs folder: (the KPI's own subfolder,
    whether the file is released into its Current_ReadOnly).

    One KPI, one subfolder named after it. The page that runs the KPI stays at the root of that subfolder,
    writable, so a newer build replaces it; everything else it needs - the definition, the data - is released
    into Current_ReadOnly beside it, read only and approved, like any other document of the DMS.
    """
    kpis = kpis_folder(root, folder)
    if not kpis:
        return None
    name = os.path.basename((filename or "").replace("\\", "/").rstrip("/"))
    if not name:
        return None
    here = os.path.normcase(os.path.normpath(resolve(root, folder)))
    at_kpis = here == os.path.normcase(os.path.normpath(kpis))
    # A dashboard belongs to the department, not to one KPI: it reads several of them. Its page stays at the
    # root of the KPIs folder and what it reads is released into that folder's own Current_ReadOnly, so a
    # dashboard dropped on KPIs does not grow a KPI folder of its own.
    stem = re.sub(r"[\s\-]+", "_", os.path.splitext(name)[0].strip()).strip("_").lower()
    if at_kpis and (is_dashboard(name) or stem == "dashboard" or stem.startswith("dashboard_")
                    or stem.endswith("_dashboard")):
        return kpis, not name.lower().endswith((".html", ".htm"))
    # Dropped on the KPIs folder itself, the file says which KPI it belongs to: <KPI_ID>.html, <KPI_ID>.json.
    # Dropped on (or dragged as) a folder of its own, that folder is the KPI.
    where = os.path.join(kpis, valid_name(os.path.splitext(name)[0])) if at_kpis else resolve(root, folder)
    return where, not name.lower().endswith((".html", ".htm"))


def in_workflow_folder(root: str, path: str) -> bool:
    """True for Submitted / Current_ReadOnly / Obsolete_ReadOnly and anything inside them."""
    rel = os.path.relpath(path, root).replace("\\", "/").split("/")
    return any(p in WORKFLOW_FOLDERS[1:] for p in rel)


def contains_workflow_folder(folder: str) -> bool:
    for _dirpath, dirs, _files in os.walk(folder):
        if any(d in WORKFLOW_FOLDERS for d in dirs):
            return True
    return False


# How a revision is written in a file name, by whoever wrote it: Rev02, Rev 2, rev.2, _Rev2_DRAFT, v21,
# V.21, ver 3, version 3, (v4) - and here it is usually not at the end but right after the document's own
# number: FO-1404-47-V01_EFEM_TP_CABLE-_11.05.2025.docx. So the marker is looked for anywhere in the name,
# and the last one wins (the DMS writes its own _RevNN at the end). The marker must stand on its own - a
# separator, a digit or the start before it - the separators people use are not fixed, so FO-1404-47V01,
# FO 1404 47 V 01 and FO-1404-47-V01 all read the same - and no digit glued to the number after it, so
# "Inv 203", "Invoice 2024" and the date in 11.05.2025 are not read as revisions (the letter before the v
# is what tells them apart). At most three digits: a year is not a
# revision. A decimal (v2.1) is taken by its major, because revisions here are 01, 02, 03.
_REV = re.compile(r"(?:(?<=^)|(?<=[ _\-\(\[.])|(?<=\d))(?:rev(?:ision)?|ver(?:sion)?|v)[ _\-.]*"
                  r"(?P<rev>\d{1,3})(?:\.\d+)?(?![\d])[ _\-]*[\)\]]?", re.I)
_TIDY = re.compile(r"[ _\-]{2,}")


def parse_revision(filename: str) -> tuple[str, int | None, str]:
    """'CRU 4 FCT Quote_Rev1.xlsx' -> ('CRU 4 FCT Quote', 1, '.xlsx'); 'FO-1404-47-V01_EFEM.docx' ->
    ('FO-1404-47_EFEM', 1, '.docx'); without a revision -> (stem, None, ext).

    The base is the name without the revision token, so the next revision of a document keeps everything
    its name said - the number, the description and the date - and carries the DMS's own _RevNN."""
    stem, ext = os.path.splitext(filename)
    stem = re.sub(r"_DRAFT$", "", stem, flags=re.I)
    found = list(_REV.finditer(stem))
    if not found:
        return stem, None, ext
    m = found[-1]
    base = (stem[:m.start()] + " " + stem[m.end():]) if m.end() < len(stem) else stem[:m.start()]
    base = re.sub(r"[\(\[]\s*[\)\]]", " ", base)             # "Layout ()" after (v4) came out
    base = _TIDY.sub(lambda x: x.group(0)[0], base.strip(" _-([")).strip(" _-([)]")
    return (base or stem[:m.start()].strip(" _-") or stem), int(m.group("rev")), ext


def copy_writable(source: str, target: str) -> str:
    """Copy a (read-only) approved file to a new writable draft."""
    if os.path.exists(target):
        raise FileExistsError(target)
    shutil.copy2(source, target)
    os.chmod(target, os.stat(target).st_mode | stat.S_IWRITE)
    return target


def keep_modified(path: str, when_ms: float) -> None:
    """Put the file's own date back on it after it was written here: a document that arrives already
    approved keeps the day it was written, so the folder and the document say the same thing.

    A file that is already read only (released) has the flag taken off for the moment it takes, because
    Windows refuses to set the time on a read-only file.
    """
    if not isinstance(when_ms, (int, float)) or when_ms <= 0:    # a caller inside the DMS passes nothing
        return
    when = when_ms / 1000.0
    if when > time.time() + 86400:                 # a date in the future is a wrong clock, not a document
        return
    ro = is_read_only(path)
    try:
        if ro:
            os.chmod(path, os.stat(path).st_mode | stat.S_IWRITE)
        os.utime(path, (when, when))
    except OSError:
        pass                                       # the file is saved; its date is not worth failing for
    finally:
        if ro:
            try:
                os.chmod(path, os.stat(path).st_mode & ~stat.S_IWRITE & ~stat.S_IWGRP & ~stat.S_IWOTH)
            except OSError:
                pass


def revision_name(base: str, rev: int, ext: str) -> str:
    return f"{base}_Rev{rev:02d}_DRAFT{ext}"


def make_folder(root: str, parent: str, name: str) -> str:
    parent_dir = resolve(root, parent)
    if not os.path.isdir(parent_dir):
        raise FileNotFoundError(parent_dir)
    if os.path.basename(parent_dir) in WORKFLOW_FOLDERS[1:]:
        raise PathNotAllowed("workflow folders are managed by the DMS")
    target = os.path.join(parent_dir, valid_name(name))
    os.mkdir(target)                     # FileExistsError when it exists
    return target


def rename_item(root: str, path: str, new_name: str, protected_depth: int, workflow_too: bool = False) -> str:
    full = check_editable(root, path, protected_depth, workflow_too)
    target = os.path.join(os.path.dirname(full), valid_name(new_name))
    if os.path.exists(target) and os.path.normcase(target) != os.path.normcase(full):
        raise FileExistsError(target)
    if os.path.isfile(full) and is_read_only(full):
        if not workflow_too:
            raise PermissionError("the file is read-only (controlled)")
        os.chmod(full, os.stat(full).st_mode | stat.S_IWRITE)   # the person holding the structure together
    os.rename(full, target)
    return target


def delete_item(root: str, path: str, protected_depth: int, user: str, force: bool = False) -> str:
    """Move the item to 04_Workflow_System\\Recycle\\<date>\\<user>\\<its path>, so a deletion can be undone.
    force (a DMS super user): a released file, in a workflow folder, may go too - it is moved to the recycle
    folder like everything else, and the register keeps its record."""
    full = resolve(root, path) if force else check_editable(root, path, protected_depth)
    for dirpath, _dirs, names in os.walk(full) if os.path.isdir(full) else [(os.path.dirname(full), [], [os.path.basename(full)])]:
        for n in names:
            if is_read_only(os.path.join(dirpath, n)):
                if not force:
                    raise PermissionError(f"{n} is read-only (controlled) and cannot be deleted")
                os.chmod(os.path.join(dirpath, n), 0o666)      # a super user may remove a released file
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    target = os.path.join(root, RECYCLE, stamp, user.split("@")[0], os.path.relpath(full, root))
    if os.path.exists(target):
        target += datetime.now(timezone.utc).strftime("_%H%M%S")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    os.replace(full, target)
    return target


def candidate_register_paths(path: str) -> list[str]:
    """Register paths a file can belong to: itself, and for a file the Workflow Service moved into
    Submitted, the place it came from (WorkingUncPath stays the user's original path)."""
    out = [path]
    sep = "\\" if "\\" in path else os.sep
    parent, name = path.rsplit(sep, 1) if sep in path else ("", path)
    if parent and ntpath.basename(parent.replace("/", "\\")) == "Submitted":
        base = parent.rsplit(sep, 1)[0]
        out.append(f"{base}{sep}{name}")
        out.append(f"{base}{sep}Working{sep}{name}")
    return out
