"""DMS Web API: browse the repository by customer (what AD allows), save files into it, register
a file and submit it for approval, and see each file's status.

Run:  uvicorn dms_api.main:app --host 0.0.0.0 --port 8080
Docs: /docs (OpenAPI). Page: /dms/dms-page?lang=EN&path=<folder>&name=<file> (stands there and ticks the
file; &start=1 opens Start workflow on it, which is what the Explorer right-click sends)
"""
from __future__ import annotations

import logging
import mimetypes
import os
import re
import time
import hashlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from . import access, blueprint, checkout, files, finder, markdown, security
from .ai import AiError, OpenWebUI
from .rag import RagError, RagTools
from .auth import current_user
from .config import WORKFLOW_FOLDERS, Settings
from .security import User
from .sharepoint import SharePoint, SharePointError

STATIC = Path(__file__).resolve().parent / "static"
logger = logging.getLogger("dms_api")


class NewFolderRequest(BaseModel):
    parent: str
    name: str


class TextRequest(BaseModel):
    path: str
    text: str


class CheckoutRequest(BaseModel):
    path: str
    edit: bool = True


class RenameRequest(BaseModel):
    path: str
    newName: str


class CopyFolderRequest(BaseModel):
    path: str = Field(description="The folder to copy")
    toParent: str = Field(description="The folder it is copied into")
    name: str | None = Field(None, description="A name for the copy; the folder's own name by default")
    withFiles: bool = Field(False, description="Copy what is in the folders too, not only their shape")


class SubmitRequest(BaseModel):
    approvers: list[str] | None = Field(None, description="Chosen approvers (emails); all must approve. [] = the Approver Matrix; "
                                                          "omitted = the approvers chosen at the last submission (if any)")


class DocRenameRequest(BaseModel):
    newName: str = Field(min_length=1, max_length=200)



class KpiOpen(BaseModel):
    folder: str                                       # the KPIs folder, or one KPI's folder under it
    kpi: str = ""                                     # the KPI to edit; empty: a new one

class DeleteRequest(BaseModel):
    path: str


class HireRequest(BaseModel):
    synelEmployeeId: str = Field(description="The Synel employee id the candidate was registered under")


class RegisterRequest(BaseModel):
    path: str = Field(description="UNC path of the file, inside the repository root")
    title: str | None = Field(None, description="Defaults to the file name without the extension")
    documentType: str | None = Field(None, description="Defaults to the type of the blueprint folder")
    documentArea: str | None = Field(None, description="Defaults to the area of the blueprint folder")
    controlMode: str | None = None
    documentId: str | None = Field(None, description="Defaults to <prefix>-<item id>, e.g. DMS-00012")
    revision: str | None = Field(None, description="The revision this document starts at. Left out, the DMS "
                                                   "reads it from the file name (v21, Rev.7, version 3) and "
                                                   "falls back to 01")
    submit: bool = Field(False, description="Also submit it for approval")
    approvers: list[str] | None = Field(None, description="Chosen approvers (emails); all must approve. Empty: the Approver Matrix")


class AskRequest(BaseModel):
    question: str = Field(min_length=2, max_length=4000)
    path: str | None = Field(None, description="A repository file to ask about; without it the knowledge bases are used")
    lang: str = "EN"


class RagRequest(BaseModel):
    question: str = Field(min_length=2, max_length=4000)
    tool: str = "qms"
    lang: str = "EN"
    new: bool = False                    # start a new conversation


class DecisionRequest(BaseModel):
    approve: bool
    comment: str = Field("", max_length=1000)


class DelegateRequest(BaseModel):
    to: str = Field(description="The person who approves instead (email)")
    on_behalf: str | None = Field(None, alias="from", description="Super users: the waiting approver being replaced")
    comment: str = Field("", max_length=1000)


class ReleaseRequest(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=200)   # files released without workflow (check boxes)


class ShareRequest(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    message: str = Field("", max_length=2000)
    customer: str | None = Field(None, max_length=200)  # only when the file is not under a customer folder
    documentIds: list[int] = Field(default_factory=list, max_length=50)  # more approved documents, same customer folder


class FirstLoadRequest(BaseModel):
    source: str = Field(description="The old repository folder (any path the service can read)")
    target: str = Field(description="The folder under the repository root")
    documentType: str | None = Field(None, description="Empty: each file gets the type of its blueprint folder")
    documentArea: str | None = Field(None, description="Empty: each file gets the area of its blueprint folder")
    controlMode: str | None = None
    dryRun: bool = True
    copyMissing: bool = True
    updateLinks: bool = True
    mode: str = Field("approve", pattern="^(approve|save)$",
                      description="approve: DMS approval simulated, into Current_ReadOnly; save: the files only, no workflow")
    approver: str | None = Field(None, description="approve: recorded as the approver (default DMS_FIRST_LOAD_APPROVER)")


class FindRequest(BaseModel):
    question: str = Field(min_length=2, max_length=1000)
    lang: str = "EN"


from contextvars import ContextVar

PAGE_LANG: ContextVar[str] = ContextVar("PAGE_LANG", default="EN")   # the language the user chose on the page

NOTIFY_TEXT = {
    "EN": {"waiting": ("{who}: {id} {title} - waiting for your approval", "approvals",
                       '{id} "{title}" is waiting for your approval.{from_}'),
           "approved": ("{id} {title} - approved", "workflows", '{id} "{title}" was approved.{from_}'),
           "rejected": ("{id} {title} - returned with remarks", "workflows",
                        '{id} "{title}" was returned with remarks: {comment}{by}'),
           "withdrawn": ("{id} {title} - withdrawn", "approvals",
                         '{id} "{title}" was withdrawn and no longer needs your approval.{from_}'),
           "test": ("DMS test notification", "", "This is a test of the DMS notifications (DMS Notifications list + DC-P2 flow)."),
           "open": "Open in the DMS"},
    "HE": {"waiting": ("{who}: {id} {title} - ממתין לאישורך", "approvals",
                       'המסמך {id} "{title}" ממתין לאישורך.{from_}'),
           "approved": ("{id} {title} - אושר", "workflows", 'המסמך {id} "{title}" אושר.{from_}'),
           "rejected": ("{id} {title} - הוחזר עם הערות", "workflows",
                        'המסמך {id} "{title}" הוחזר עם הערות: {comment}{by}'),
           "withdrawn": ("{id} {title} - נמשך", "approvals",
                         'המסמך {id} "{title}" נמשך ואינו ממתין עוד לאישורך.{from_}'),
           "test": ("הודעת בדיקה מה-DMS", "", "זוהי הודעת בדיקה של התראות ה-DMS (רשימת DMS Notifications וזרימת DC-P2)."),
           "open": "פתיחה ב-DMS"},
}


def answer_lang(question: str, page_lang: str) -> str:
    """Answer in the language of the question (a Hebrew question gets a Hebrew answer on the English page too)."""
    if any("\u0590" <= ch <= "\u05ff" for ch in question):
        return "HE"
    return "HE" if page_lang.upper() == "HE" and not any(ch.isascii() and ch.isalpha() for ch in question) else "EN"


def cert_days_left(sharepoint) -> int | None:
    """Days until the SharePoint sign-in certificate expires (None in the tests and in the playground)."""
    fn = getattr(sharepoint, "cert_days_left", None)
    return fn() if fn else None


def create_app(settings: Settings | None = None, sharepoint: SharePoint | None = None, ai: OpenWebUI | None = None) -> FastAPI:
    s = settings or Settings.from_env()
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    # Swagger UI at /dms/api-docs, ReDoc at /dms/api-redoc, the document itself at /api/openapi.json: all
    # three under the two paths IIS sends to the DMS, so they work on the pilot as they do in the playground.
    app = FastAPI(title="RH DMS Web API", version="1.1", docs_url="/dms/api-docs",
                  redoc_url="/dms/api-redoc", openapi_url="/api/openapi.json")
    app.state.settings = s
    files.set_short_paths(s.repository_root, s.short_paths, s.client_root, s.client_short_paths)
    own_register = sharepoint is None                            # False in the tests (they pass their own)
    if sharepoint is None and s.sharepoint == "memory":
        from .memory import MemorySharePoint
        sharepoint = MemorySharePoint(s)
    if sharepoint is None and s.sharepoint != "memory" and s.sp_auth == "interactive":
        sharepoint = SharePoint(s)
        account = sharepoint.sign_in()                          # pilot on a PC: opens the browser the first time
        logger.info("SharePoint: signed in as %s", account)
        if s.auth_mode == "dev" and not s.dev_user and account:
            s.dev_user = account                                # you are the DMS user too
    app.state.sp = sharepoint or SharePoint(s)
    left = cert_days_left(app.state.sp)
    if left is not None and left < 45:                      # nobody remembers a date two years out: say it out loud
        logger.warning("SharePoint certificate expires in %s days (%s). Make a new one with "
                       "scripts/new_dms_cert.py and upload it to the Entra app.", left, s.cert_path)
    if s.file_service_seconds > 0:
        from . import file_service
        file_service.start(app.state.sp, s)
    hr_dir = os.path.join(s.repository_root, "01_General", "HR")
    if s.shared_log and os.path.isdir(hr_dir):                 # HR shares with potential employees are logged here
        try:
            os.makedirs(os.path.join(hr_dir, s.shared_log.replace("\\", "/").split("/")[0]), exist_ok=True)
        except OSError as e:
            logger.warning("HR Shared folder not created: %s", e)
    if own_register:
        from . import exchange_expiry
        exchange_expiry.start(app.state.sp, s)
        from . import candidate_retention
        candidate_retention.start(app.state.sp, s)
        from . import cache_warm
        cache_warm.start(app.state.sp, s)
    app.state.ai = ai or OpenWebUI(s)
    app.state.rag = RagTools(s)
    from .filelinker import FileLinker
    app.state.linker = FileLinker(s)
    @app.middleware("http")
    async def office_dav_discovery(request: Request, call_next):
        """Office asks the server and the folders above a file whether they speak WebDAV (OPTIONS / PROPFIND)
        before it opens a DMS link for editing; without these answers Word opens it read only."""
        from fastapi.responses import Response
        path = request.url.path
        office = path.startswith(("/api/o", "/_vti")) or request.method not in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD")
        if office:                                              # what Word / Excel ask: logs\office.log (support)
            response = await _office(request, call_next, path)
            try:
                os.makedirs(os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs"), exist_ok=True)
                with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs", "office.log"), "a", encoding="utf-8") as f:
                    f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {request.method} {path} -> {response.status_code}"
                            f" | {request.headers.get('user-agent', '')[:80]}\n")
            except OSError:
                pass
            return response
        return await call_next(request)

    async def _office(request: Request, call_next, path: str):
        from urllib.parse import quote, unquote
        from fastapi.responses import Response
        dav = {"DAV": "1,2", "MS-Author-Via": "DAV", "Allow": "OPTIONS, GET, HEAD, PROPFIND, LOCK, UNLOCK, PUT"}
        is_file = path.startswith("/api/o/") and path.count("/") >= 4 and not path.endswith("/")
        if request.method == "OPTIONS" and not is_file and "access-control-request-method" not in request.headers:   # not a CORS preflight
            return Response(status_code=200, headers=dav)
        if request.method == "PROPFIND" and not is_file:
            body = ('<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:"><D:response>'
                    f"<D:href>{quote(unquote(path), safe='/')}</D:href><D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype>"
                    "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response></D:multistatus>")
            return Response(body, status_code=207, media_type='text/xml; charset="utf-8"', headers=dav)
        return await call_next(request)

    @app.middleware("http")
    async def never_cached(request: Request, call_next):
        """The page and everything it asks for are answered fresh. A folder listing kept by the browser is a
        repository as it was an hour ago - and on a new address (dms.rh.tech beside dms-pilot.rh.tech) the two
        caches are separate, so the same DMS appeared to hold different customers in each."""
        response = await call_next(request)
        # Say that the answer is UTF-8. Without the charset Windows PowerShell 5.1 reads a JSON answer as
        # Latin-1, and the register's own words come back as mojibake - so a script that asks the DMS for
        # a document type and gives it straight back finds nothing, which is how the Approver Matrix
        # looked empty from the IQ and the walk while the rules were there all along.
        kind = response.headers.get("content-type", "")
        if kind.startswith("application/json") and "charset" not in kind.lower():
            response.headers["content-type"] = "application/json; charset=utf-8"
        if request.url.path.startswith(("/api/", "/dms/")) and "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        if request.url.path.startswith("/api/kpi/"):
            # A page of the repository runs in a sandbox, so its origin is a nameless one and every answer
            # needs the header - the refusals most of all. Without it the browser hides "the key expired"
            # or "there is no approved data yet" behind "Failed to fetch", and the page's own message, which
            # says exactly what to do, is never shown.
            response.headers["Access-Control-Allow-Origin"] = "*"
            response.headers.setdefault("Access-Control-Allow-Headers", "*")
            response.headers.setdefault("Access-Control-Expose-Headers", "*")
        return response

    @app.middleware("http")
    async def page_language(request: Request, call_next):
        """The page sends its language (X-DMS-Lang); notifications are written in it."""
        token = PAGE_LANG.set("HE" if (request.headers.get("x-dms-lang") or "").upper() == "HE" else "EN")
        from .config import _short_paths
        from . import ntlm
        local = ntlm.is_local(request)                          # this PC, by localhost or by its network address
        drives = files.user_drives(_short_paths(request.headers.get("x-dms-drives") or ""), local)   # the user's drive letters
        base = files.BASE_URL.set(str(request.base_url))
        opener = files.OPENER.set(request.headers.get("x-dms-opener") == "1" or (local and ntlm.pc_has_opener()))
        try:
            return await call_next(request)
        finally:
            files.OPENER.reset(opener)
            files.BASE_URL.reset(base)
            files.USER_SHORT.reset(drives)
            PAGE_LANG.reset(token)

    @app.middleware("http")
    async def remote_signin(request: Request, call_next):
        """Pilot on a PC (dev mode): another PC signs in with its own Windows account (ntlm.py)."""
        from fastapi.responses import Response
        from starlette.concurrency import run_in_threadpool
        from . import ntlm
        if (s.auth_mode != "dev" or s.remote_signin != "ntlm" or ntlm.is_local(request)
                or request.method == "OPTIONS" or request.url.path == "/api/health"):
            return await call_next(request)
        ask = Response("Sign in with your Windows account (RH\\name).", status_code=401,
                       headers={"WWW-Authenticate": "NTLM"}, media_type="text/plain")
        conn = ntlm.connection(request)
        who = ntlm.from_cookie(request.cookies.get(ntlm.COOKIE, "")) or ntlm.signed_in(conn)
        fresh = False
        scheme, _, data = request.headers.get("authorization", "").partition(" ")
        if not who and scheme.lower() == "ntlm" and data:
            import base64
            try:
                challenge, account = await run_in_threadpool(ntlm.accept, conn, base64.b64decode(data))
            except Exception as e:  # noqa: BLE001 - wrong password, unknown account: ask again
                logging.getLogger("dms_api").warning("Windows sign-in from %s refused: %s", conn[0], e)
                return ask
            if challenge:
                return Response(status_code=401, headers={"WWW-Authenticate": "NTLM " + base64.b64encode(challenge).decode("ascii")})
            from .security import upn_of
            who, fresh = ((upn_of(account) or account).lower(), account), True
            ntlm.remember(conn, *who)
            logging.getLogger("dms_api").info("Windows sign-in from %s: %s (%s)", conn[0], who[0], account)
        if not who:
            return ask
        request.state.remote_user = who
        response = await call_next(request)
        if fresh:
            response.set_cookie(ntlm.COOKIE, ntlm.cookie_for(*who), max_age=ntlm.HOURS * 3600, httponly=True, samesite="lax")
        return response

    if s.allowed_origins:
        app.add_middleware(CORSMiddleware, allow_origins=s.allowed_origins, allow_credentials=True,
                           allow_methods=["*"], allow_headers=["*"])

    status_key = {v: k for k, v in s.choices.items() if k in ("Working", "Submitted", "Approved_ReadOnly")}

    def sp() -> SharePoint:
        return app.state.sp

    def with_key(d: dict) -> dict:
        return {**d, "statusKey": status_key.get(d.get("lifecycleStatus") or "", "Other"),
                "noWorkflow": bool(d.get("controlMode")) and d.get("controlMode") == blueprint.choice("Collaboration", sp().choices("ControlMode"))}

    def register_index() -> dict[str, dict]:
        idx: dict[str, dict] = {}
        for d in sp().documents():
            for p in (d.get("workingUncPath"), d.get("currentUncPath")):
                if p:
                    idx[os.path.normcase(os.path.normpath(p))] = d
        return idx

    def find_registered(path: str, idx: dict[str, dict]) -> dict | None:
        for c in files.candidate_register_paths(path):
            d = idx.get(os.path.normcase(os.path.normpath(c)))
            if d:
                return d
        return None

    @app.exception_handler(files.PathNotAllowed)
    async def _path(_: Request, e: files.PathNotAllowed):
        return JSONResponse({"detail": f"Path is outside the controlled repository: {e}"}, status_code=403)

    from collections import deque
    app.state.sp_errors = deque(maxlen=30)               # the last SharePoint errors, for the SharePoint check
    app.state.notify_log = deque(maxlen=20)              # the last notifications (written, skipped, failed)
    app.state.held = {}                                 # the folder each person took for pasting

    def last_sp_error() -> str:
        """What SharePoint last refused, for a message that would otherwise say only that something failed."""
        errors = getattr(app.state, "sp_errors", None)
        return (errors[0]["error"] if errors else "")[:160]

    def sp_error(what: str, e: Exception) -> None:
        app.state.sp_errors.appendleft({"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "what": what, "error": str(e)[:400]})

    @app.exception_handler(SharePointError)
    async def _sp(request: Request, e: SharePointError):
        sp_error(f"{request.method} {request.url.path}", e)
        return JSONResponse({"detail": f"SharePoint: {e}"}, status_code=502)

    # ------------------------------------------------------------------ public
    def _version() -> str:
        """The git commit this DMS runs (to check that a pull + restart took effect). Read from .git itself
        when git is not on the path - the account an application pool runs under usually has no git, and a
        build that says "unknown" is a build nobody can check."""
        import subprocess
        here = os.path.dirname(os.path.abspath(__file__))
        try:
            out = subprocess.run(["git", "-C", here, "rev-parse", "--short", "HEAD"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
            if out:
                return out
        except (OSError, subprocess.SubprocessError):
            pass
        folder = here
        for _ in range(4):                                   # webapi\dms_api -> the repository
            folder = os.path.dirname(folder)
            git = os.path.join(folder, ".git")
            if not os.path.isdir(git):
                continue
            try:
                head = open(os.path.join(git, "HEAD"), encoding="utf-8").read().strip()
                if head.startswith("ref:"):
                    ref = head.split(" ", 1)[1].strip()
                    path = os.path.join(git, *ref.split("/"))
                    if os.path.isfile(path):
                        return open(path, encoding="utf-8").read().strip()[:7]
                    packed = os.path.join(git, "packed-refs")  # a branch whose ref file was packed away
                    if os.path.isfile(packed):
                        for line in open(packed, encoding="utf-8"):
                            if line.rstrip().endswith(" " + ref):
                                return line.split(" ", 1)[0][:7]
                elif head:
                    return head[:7]                            # detached: the commit itself
            except OSError:
                break
        return "unknown"
    version = _version()
    logger.info("DMS version %s", version)
    # The departments and folders this company really has, learned from the file server
    # (py -m dms_api.learn), are part of the structure too - not somebody's own folders.
    markdown.OCR.update(on=s.ocr, languages=s.ocr_languages, max_pages=s.ocr_max_pages)
    if s.ocr:
        logger.info("OCR is on (%s, up to %d pages): a scan with no text of its own is read by Tesseract",
                    s.ocr_languages, s.ocr_max_pages)
    learned = blueprint.learn(s.repository_root)
    if learned:
        logger.info("%d folder(s) of this company's own structure were read from %s", learned, blueprint.LEARNED)

    def _openapi() -> dict:
        """The OpenAPI document: the routes as they are, with what each caller signs in with."""
        if not app.openapi_schema:
            from .openapi import spec
            app.openapi_schema = spec(app, f"1.1 ({version})", base=s.page_url.split("/dms/")[0] if s.page_url else "")
        return app.openapi_schema

    app.openapi = _openapi


    @app.get("/dms/api-try", include_in_schema=False)
    def api_try():
        """A page to try the four calls another system makes - as you, with your own AD rights.

        It is not part of the DMS page and nothing in the DMS links to it: its own address, its own file
        (static/api-try.html), and it uses nothing the published API does not give anybody else. It asks
        the DMS for a ticket and uses it exactly as an application would, so what it shows is what that
        application will get."""
        from fastapi.responses import HTMLResponse
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "api-try.html")
        with open(here, encoding="utf-8") as fh:
            return HTMLResponse(fh.read(), headers={"Cache-Control": "no-store"})

    @app.get("/api/openapi-all.json", include_in_schema=False)
    def openapi_all():
        """Every endpoint, the page's own included: for whoever is working on the DMS itself. What another
        system talks to is the short document at /api/openapi.json."""
        from .openapi import spec
        return spec(app, f"1.1 ({version})", full=True,
                    base=s.page_url.split("/dms/")[0] if s.page_url else "")

    @app.get("/api/health")
    def health():
        """Is the DMS up, and which build is it? Open it in the browser after a pull and a restart."""
        from . import validation
        return {"status": "ok", "version": version, "repositoryRoot": s.repository_root,
                "rootReachable": os.path.isdir(s.repository_root), "certDaysLeft": cert_days_left(app.state.sp),
                **validation.health(version)}

    @app.get("/api/client-config")
    def client_config(request: Request):
        """What the page needs to draw itself: the language, the features this DMS has turned on, the
        address of the Builder, the limits. The page asks for it once, when it opens."""
        from . import ntlm, validation
        # the drive letters of the PC that runs the DMS belong to that PC only: another PC gets the path it
        # can open (DMS_CLIENT_ROOT), else the path as it is. Its own letters the page adds itself.
        short = ([[os.path.join(s.repository_root, k), v] for k, v in s.short_paths.items()] if ntlm.is_local(request)
                 else ([[os.path.join(s.repository_root, k), v] for k, v in s.client_short_paths.items()]
                       + ([[s.repository_root, s.client_root.rstrip("\\/")]] if s.client_root else [])))
        return {"authMode": s.auth_mode, "playground": s.sharepoint == "memory", "notify": s.approvals == "page" and s.notify, "fileService": s.file_service_seconds > 0, "firstLoadApprover": s.first_load_approver, "shareDays": s.ex_days, "softwareRevision": validation.state()["softwareRevision"], "version": version, "customersFolder": s.customers_folder, "employeesFolder": s.employees_folder, "employeeSkeleton": s.employee_skeleton, "root": s.repository_root, "shortPaths": short,
                "approvals": s.approvals, "fileLinker": bool(s.fl_check_url and s.fl_update_url),
                "site": s.site_url if s.sharepoint != "memory" else "", "tenantId": s.tenant_id, "clientId": s.spa_client_id,
                "scope": s.api_scope,
                "repositoryRoot": s.repository_root, "delegationDays": s.delegation_days}

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/dms/dms-page?lang=EN")

    @app.get("/dms/logo.png")
    def logo():
        """The company logo: put logo.png in dms_api/static (a drawn "rh" is shown without it)."""
        f = STATIC / "logo.png"
        if not f.exists():
            raise HTTPException(404)
        return FileResponse(f)

    @app.get("/favicon.ico", include_in_schema=False)
    @app.get("/dms/icon.png")
    def favicon():
        """The tab's icon: the logo on a white square that it fills, the shape a tab icon is drawn in. The wide
        logo itself is shrunk into a corner of the tab instead. Without any icon the browser shows whatever it
        likes - often the icon of the site that tab held before."""
        f = STATIC / "icon.png"
        if not f.exists():
            f = STATIC / "logo.png"
        if not f.exists():
            raise HTTPException(404)
        return FileResponse(f, media_type="image/png")

    @app.get("/api/files/link")
    def file_link(path: str, request: Request, user: User = Depends(current_user)):
        """A link to this file or folder that means something only inside the DMS: a short token, not the path
        on the file server. Pasted into File Explorer it leads nowhere; opened in the DMS it goes to the file,
        and what the person may see is decided there, by their own AD groups, as always."""
        full = files.resolve(s.repository_root, path)
        if not (files.is_file(full) or os.path.isdir(full)):
            raise HTTPException(404, "Not found")
        if not may_read(user, full):
            raise HTTPException(403, "You do not have access to this file")
        base = str(request.base_url).rstrip("/")
        return {"url": f"{base}/dms/go/{files.open_token(full)}", "name": os.path.basename(full)}

    @app.get("/dms/go/{token}")
    def open_by_link(token: str, lang: str = "", user: User = Depends(current_user)):
        """The other end of that link: the DMS page, standing at the file the token names."""
        from urllib.parse import quote as _q
        full = files.open_path(token)
        if not full:
            raise HTTPException(404, "This link is no longer known to the DMS")
        if not may_read(user, full):
            raise HTTPException(403, "You do not have access to this file")
        folder = full if os.path.isdir(full) else os.path.dirname(full)
        where = f"/dms/dms-page?lang={_q(lang or 'EN')}&path={_q(folder)}"
        if not os.path.isdir(full):
            where += f"&name={_q(os.path.basename(full))}"
        return RedirectResponse(where)

    @app.get("/dms/dms-page")
    def page():
        """The DMS page itself: one HTML file, served to the signed-in browser."""
        # Never cached. The page is the whole application, and a browser that keeps yesterday's copy shows a
        # DMS that behaves by yesterday's rules - which looks like a change that was never installed.
        return FileResponse(STATIC / "dms-page.html", media_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"})

    # ------------------------------------------------------------------ signed in
    def customers_root() -> str:
        return os.path.join(s.repository_root, s.customers_folder)

    def search_roots() -> list[str]:
        """The user areas of the repository (01_General, 02_Customers, ...), without the system folders."""
        try:
            return [e.path for e in sorted(os.scandir(s.repository_root), key=lambda e: e.name)
                    if e.is_dir() and e.name not in blueprint.HIDDEN_AT_ROOT and not files.is_hidden(e)]
        except OSError:
            return [customers_root()]

    def doc_path(d: dict) -> str | None:
        return d.get("currentUncPath") or d.get("workingUncPath")

    def visible(d: dict, user: User) -> bool:
        p = doc_path(d)
        try:
            return bool(p) and user.can(files.resolve(s.repository_root, p))
        except files.PathNotAllowed:
            return False

    def only_admin(user: User, what: str) -> None:
        """Refuse, and say the thing that is usually the answer: a super user who is acting as somebody else
        is that somebody for as long as it lasts - that is the point of it - so the command is theirs to run
        again once they stop."""
        if is_admin(user):
            return
        acting = f" You are acting as {user.email}: stop acting as them (\u22EE menu) and try again." \
            if user.acting_from else ""
        raise HTTPException(403, f"Only a DMS super user can {what}.{acting}")

    def is_admin(user: User) -> bool:
        return user.email in s.admins or pilot_owner(user.email)

    def pilot_owner(email: str) -> bool:
        """The live pilot on a PC (dev mode, real SharePoint): the person who runs the DMS is always a super user."""
        return s.auth_mode == "dev" and s.sp_auth == "interactive" and email == (s.dev_user or "").lower()

    @app.get("/api/diagnostics/access")
    def access_check(path: str, account: str = "", user: User = Depends(current_user)):
        """Why may this person not save here? What Windows answered for them on that folder, bit by bit,
        beside what the DMS asked for - and what the DMS itself forbids there whatever AD says (a workflow
        folder, a blueprint folder). Open it in the browser:
        /api/diagnostics/access?path=<folder>. It answers for whoever is signed in and reads nothing else."""
        full = files.resolve(s.repository_root, path)
        if account:
            # What AD alone gives somebody else on this folder - no sign-in of theirs, nothing on their PC.
            # A super user asks it about an account they are looking into (dms-lab, an approver), which is
            # the honest way to answer "would this person find the superseded revisions here".
            only_admin(user, "ask about another account")
            said = {a: security.may_see(account, full, a) for a in ("read", "write", "modify")}
            return {"path": full, "user": account, "rightsAre": f"{account}, by their AD groups alone",
                    "how": "AD groups (AuthZ)" if said["read"] is not None else
                           "the question cannot be answered here (not Windows, no domain, or no such account)",
                    "read": said["read"], "write": said["write"], "modify": said["modify"],
                    "findsObsoleteRevisions": bool(said["modify"]),
                    "dmsManaged": files.in_workflow_folder(s.repository_root, full),
                    "exists": files.exists(full)}
        granted = security.granted_mask(user, full)
        bits = {"read data / list": 0x1, "write data / add file": 0x2, "append data / add folder": 0x4,
                "read extended attributes": 0x8, "write extended attributes": 0x10, "traverse / execute": 0x20,
                "delete child": 0x40, "read attributes": 0x80, "write attributes": 0x100,
                "delete": 0x10000, "read permissions": 0x20000, "change permissions": 0x40000,
                "take ownership": 0x80000, "synchronize": 0x100000}
        rel = rel_parts(full)
        kind = (blueprint.describe(rel) or {}).get("kind")
        return {"path": full, "user": user.email, "exists": files.exists(full),
                "how": "AD groups (AuthZ)" if user.ad is not None else
                       ("the user's Windows token" if user.token is not None else "no AD check in this DMS run"),
                "granted": hex(granted), "has": sorted(n for n, b in bits.items() if granted & b),
                "needs": {k: hex(v) for k, v in security.NEEDED.items()},
                "read": user.can(full, "read"), "write": user.can(full, "write"),
                "modify": user.can(full, "modify"),
                "dmsManaged": files.in_workflow_folder(s.repository_root, full),
                "blueprintKind": kind or "", "canWriteHere": files.list_folder(s.repository_root, full,
                                                                              user.can).get("canWrite"),
                # Why a search does or does not hand this person the superseded revisions kept beside the
                # document: Modify on the folder the document lives in, and nothing else.
                "findsObsoleteRevisions": found_obsolete(os.path.join(full, files.OBSOLETE, "x"), user),
                "mayEditStructure": may_shape(user),
                "rightsAre": (f"{user.email}, who a super user is acting as" if user.acting_from else user.email)
                             + ("; a DMS super user is not held to AD here" if is_admin(user) else "")}

    @app.get("/api/diagnostics/file")
    def file_check(path: str, user: User = Depends(current_user)):
        """Why can this person not edit this file? Every answer the row is drawn from, in one place: what the
        DMS knows about the file, what AD gives this person on it, what the register says, and whether a copy
        of it is out in SharePoint. Open it in the browser:
        /api/diagnostics/file?path=<the file>. It answers for whoever is signed in."""
        full = files.resolve(s.repository_root, path)
        if not files.is_file(full):
            raise HTTPException(404, "File not found")
        doc = find_registered(full, register_index())
        st = checkout_state(full, user)
        can = ((not read_only_file(full) and not doc_locked(doc) or editable_in_approval(user, full, doc))
               and may_write(user, full))
        return {"path": full, "user": user.email, "canEdit": can,
                "readOnlyFlag": files.is_read_only(full), "releasedByDms": read_only_file(full),
                "inWorkflowFolder": files.in_workflow_folder(s.repository_root, full),
                "registered": bool(doc), "status": (doc or {}).get("lifecycleStatus") or "",
                "statusKey": with_key(doc)["statusKey"] if doc else "",
                "lockedByStatus": doc_locked(doc), "waitingForYou": editable_in_approval(user, full, doc),
                "adWrite": user.can(full, "write"), "mayWrite": may_write(user, full),
                "bridge": review_on(), "checkedOut": st,
                "checkedOutFile": os.path.join(s.repository_root, checkout.FILE),
                # what will happen to it when it is approved: text for the AI, or a card naming it
                "markdown": {**markdown.can_read(full),
                             "file": markdown.path_for(full, existing=True) or markdown.path_for(full)},
                "lastSharePointError": last_sp_error()}

    @app.post("/api/blueprint/learn")
    def learn_blueprint(write: bool = Query(True, description="false: only say what it would learn"),
                        depth: int = Query(6, ge=1, le=12), user: User = Depends(current_user)):
        """Super users: learn the structure this company really has.

        The blueprint the DMS ships with is a starting shape. The departments somebody really made under
        General, and the folders inside them, are the structure too - they should be grey in the page, kept
        from being renamed or deleted from a row, and each department should have its KPIs folder. This
        reads the file server, writes what it finds beside the repository, and takes it into account at
        once: no restart, and nothing to run on the server."""
        only_admin(user, "learn the structure of the repository")
        from . import learn as _learn
        found = _learn.read(s.repository_root, depth=depth, skeleton=s.customer_skeleton)
        new = _learn.what_is_new(found)
        added = 0
        if write and new:
            _learn.write(s.repository_root, found)
            added = blueprint.learn(s.repository_root)
            log(user, "blueprint", f"learned {added} folder(s) of this company's structure")
        return {"new": new, "added": added, "written": bool(write and new),
                "departments": len(found.get("general") or {}),
                "customerFolders": len(found.get("customer") or {})}

    @app.get("/api/diagnostics/dashboard")
    def dashboard_check(name: str = "dashboard_DB.html"):
        """Does this DMS know what a dashboard page is, and does it see this name as one? A name that comes
        back false is released into Current_ReadOnly like any other file - and a DMS that answers 404 here is
        running a build from before the rule. Open /api/diagnostics/dashboard?name=<the file name>."""
        return {"name": name, "dashboard": files.is_dashboard(name),
                "means": "saved in the folder it is dropped on, writable, never released into Current_ReadOnly"
                         if files.is_dashboard(name) else "an ordinary file: released like any other"}

    @app.get("/api/diagnostics/sharepoint")
    def sp_check(user: User = Depends(current_user)):
        """Super users: the DMS lists in SharePoint (exists, items, may this account add), and the last errors."""
        only_admin(user, "run the SharePoint check")
        from .sharepoint import AUDIT, DECISIONS, DELEGATIONS, MATRIX, NOTIFY, REGISTER
        lists = [sp().list_info(rel) for rel in (REGISTER, AUDIT, MATRIX, NOTIFY, DECISIONS, DELEGATIONS)]
        return {"site": s.site_url if s.sharepoint != "memory" else "memory (playground)", "account": user.email,
                "auth": s.sp_auth, "certDaysLeft": cert_days_left(sp()), "lists": lists, "errors": list(app.state.sp_errors),
                "notifications": {"on": s.approvals == "page" and s.notify, "approvals": s.approvals, "notify": s.notify,
                                  "pageUrl": s.page_url, "last": list(app.state.notify_log)},
                "review": {"on": review_on(), "library": s.review_library, "site": getattr(sp(), "review_site", lambda: "")() if review_on() else "",
                           "openForApproval": [{"documentId": k, **v} for k, v in REVIEW.items()],
                           "checkedOut": list(checkout.read(s.repository_root).values()),
                           "checkoutHours": s.checkout_hours}}

    @app.post("/api/diagnostics/clear-errors")
    def clear_errors(user: User = Depends(current_user)):
        """Super users: empty the list of last SharePoint errors (it also empties at every restart)."""
        only_admin(user, "clear the errors")
        app.state.sp_errors.clear()
        return {"errors": 0}

    @app.post("/api/diagnostics/notify-test")
    def notify_test(user: User = Depends(current_user)):
        """Super users: write one test row to DMS Notifications, addressed to themselves (the DC-P2 flow sends it)."""
        only_admin(user, "send a test notification")
        subject, body, link = notify_text("test", "TEST", "")
        sp().notify(to=[user.email], subject=subject, body=body, link=link, ref="TEST")
        app.state.notify_log.appendleft({"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": "test",
                                         "doc": "TEST", "to": [user.email], "result": "written to DMS Notifications"})
        return {"to": user.email}

    @app.get("/api/people")
    def people(q: str = Query(..., min_length=2), _: User = Depends(current_user)):
        """People in the company directory, for choosing approvers (SharePoint people picker)."""
        return sp().people(q)

    @app.get("/api/people/list")
    def people_list(_: User = Depends(current_user)):
        """The list to choose approvers from: all RH Microsoft 365 users (people search); if the directory
        cannot be read, the people of the DocumentControl site. The DMS super users are always in it."""
        try:
            people = sp().directory_people()
        except Exception as e:  # noqa: BLE001 - fall back to the site's people
            logger.warning("directory people not read: %s", e)
            sp_error("Company directory (people search)", e)
            people = []
        if not people:
            people = sp().site_people()
        out = {p["email"]: p for p in people}
        for a in s.admins:
            out.setdefault(a, {"email": a, "name": a.split("@")[0], "title": ""})
        return sorted(out.values(), key=lambda p: p["name"].lower())

    @app.get("/api/approver-rule")
    def approver_rule_view(documentType: str, _: User = Depends(current_user)):
        """Who the Approver Matrix sends this document type to (the default when nobody is chosen)."""
        r = rule_for(documentType)
        return {"mandatory": (r or {}).get("mandatory", []), "final": (r or {}).get("final"), "fallback": bool((r or {}).get("fallback"))}

    @app.get("/api/me")
    def me(user: User = Depends(current_user)):
        """Who the DMS thinks you are: the account AD gave it, your name, and whether you are a super user
        (and, when a super user is acting as somebody, who that is)."""
        held = app.state.held.get(user.email.lower()) or {}
        out = {"email": user.email, "name": user.name, "admin": is_admin(user), "actingFrom": user.acting_from,
               # the folder this person took for pasting, if they took one
               "held": held.get("path", ""), "heldCut": bool(held.get("cut")),
               "heldName": os.path.basename(held.get("path", "")),
               # While the DMS is being set up, one named account may change the structure itself.
               "mayEditStructure": may_shape(user)}
        if is_admin(user):
            out["certDaysLeft"] = cert_days_left(app.state.sp)  # the page warns before SharePoint stops working
        if (is_admin(user) or user.acting_from) and s.acting_as:   # super users: "Acting as" in the ⋮ menu
            real = user.acting_from or user.email
            out["actingUsers"] = [real, *[u for u in s.dev_users if u != real]]
        return out

    @app.get("/api/options")
    def options(_: User = Depends(current_user)):
        """The choices the Document Register offers - document types, areas, lifecycle states - as SharePoint
        holds them, so the page shows the same words the register stores."""
        return {f: sp().choices(f) for f in ("DocumentType", "DocumentArea", "ControlMode")}

    def classify(folder: str) -> dict:
        """Document type, area and control mode inherited from the blueprint folder, as the site's choice values."""
        bp = blueprint.classify(rel_parts(folder))
        typ = blueprint.choice(bp["type"], sp().choices("DocumentType"))
        mode = blueprint.choice("Workflow Required", sp().choices("ControlMode")) if typ else None
        return {"documentType": typ, "documentArea": blueprint.choice(bp["area"], sp().choices("DocumentArea")), "controlMode": mode}

    @app.get("/api/classify")
    def classify_folder(path: str, _: User = Depends(current_user)):
        """What a file saved in this folder (or this file) inherits from the blueprint."""
        full = files.resolve(s.repository_root, path)
        out = dict(classify(full if os.path.isdir(full) else os.path.dirname(full)))
        if not os.path.isdir(full):
            # What the file's own name says its revision is (v21, Rev.7, version 3). The page offers it and
            # the person confirms it - a guess from a file name is a suggestion, never a decision.
            base, rev, _ext = files.parse_revision(os.path.basename(full))
            out["revision"] = f"{rev:02d}" if rev is not None else ""
            out["revisionFrom"] = os.path.basename(full) if rev is not None else ""
            out["title"] = base
        return out

    @app.get("/api/customers")
    def customers(q: str = "", user: User = Depends(current_user)):
        """Customer folders the user may open (AD), optionally filtered by name."""
        try:
            listing = files.list_folder(s.repository_root, customers_root(), listing_access(user))
        except (FileNotFoundError, PermissionError):
            return []
        return [{"name": f["name"], "path": f["path"]} for f in listing["folders"]
                if q.lower() in f["name"].lower() and not is_skeleton(f["name"])]

    def rel_parts(path: str) -> list[str]:
        rel = os.path.relpath(path, s.repository_root)
        return [] if rel == "." else [x for x in rel.replace("\\", "/").split("/") if x]

    def context_of(parts: list[str]) -> dict:
        """The customer and project folders a path is in (blueprint: 02_Customers\\<c>\\Projects\\<p>)."""
        ctx = {"customer": None, "project": None}
        if len(parts) >= 2 and parts[0].lower() == s.customers_folder.lower():
            ctx["customer"] = {"name": parts[1], "path": os.path.join(s.repository_root, *parts[:2])}
            k = blueprint.product_index(parts)
            if k is not None:
                ctx["project"] = {"name": parts[k], "path": os.path.join(s.repository_root, *parts[:k + 1])}
        return ctx

    def child_folders(parts: list[str], user: User) -> list[dict]:
        """Subfolders of a folder for the cascading selectors: AD-filtered, in blueprint order,
        without system and workflow folders."""
        folder = os.path.join(s.repository_root, *parts)
        try:
            entries = [e for e in os.scandir(folder) if e.is_dir() and not files.is_hidden(e)]
        except OSError:
            return []
        rank = {n.lower(): i for i, n in enumerate(blueprint.order(parts))}
        out = [{"name": e.name, "path": e.path, "label": blueprint.describe(parts + [e.name])} for e in entries
               if e.name not in WORKFLOW_FOLDERS and not (not parts and e.name in blueprint.HIDDEN_AT_ROOT) and user.can(e.path)]
        return sorted(out, key=lambda f: (rank.get(f["name"].lower(), len(rank)), f["name"].lower()))

    # ------------------------------------------------------------------ path finder (blueprint, including missing folders)
    def _node_missing(parts: list[str]) -> bool:
        """True when a path that does not exist is not a blueprint path either."""
        return blueprint.describe(parts) is None and not all(
            p.lower() in [n.lower() for n in blueprint.order(parts[:i])] for i, p in enumerate(parts) if i)
    @app.get("/api/pathfinder")
    def pathfinder(path: str | None = None, user: User = Depends(current_user)):
        """The options for the next level under `path`: the folders that exist (AD-filtered) plus the
        blueprint folders that do not exist yet ("exists": false). Customers and projects (the "*"
        levels of the blueprint) are offered only when they exist."""
        parts = rel_parts(files.resolve(s.repository_root, path)) if path else []
        folder = os.path.join(s.repository_root, *parts)
        exists = not parts or os.path.isdir(folder)
        if not exists and _node_missing(parts):
            raise HTTPException(404, "Not a blueprint folder")
        existing = {f["name"].lower(): f for f in child_folders(parts, user)} if exists else {}
        out = list(existing.values())
        for name in blueprint.order(parts):
            if name.lower() not in existing and not (not parts and name in blueprint.HIDDEN_AT_ROOT):
                out.append({"name": name, "path": os.path.join(folder, name), "label": blueprint.describe(parts + [name]), "exists": False})
        for f in out:
            f.setdefault("exists", True)
        rank = {n.lower(): i for i, n in enumerate(blueprint.order(parts))}
        out.sort(key=lambda f: (rank.get(f["name"].lower(), len(rank)), f["name"].lower()))
        node = blueprint.describe(parts) if parts else None
        return {"path": folder, "relative": os.path.relpath(folder, s.repository_root) if parts else "", "node": node,
                "exists": exists, "canWrite": exists and may_add(user, folder), "options": out}

    @app.post("/api/pathfinder/create", status_code=201)
    def pathfinder_create(path: str, user: User = Depends(current_user)):
        """Create the missing folders of a blueprint path. Every new folder must be one the blueprint
        expects at its level, and the user needs write permission on the deepest folder that exists."""
        full = files.resolve(s.repository_root, path)
        parts = rel_parts(full)
        existing = s.repository_root
        for i, p in enumerate(parts):
            nxt = os.path.join(existing, p)
            if os.path.isdir(nxt):
                existing = nxt
                continue
            for j in range(i, len(parts)):
                if parts[j].lower() not in [n.lower() for n in blueprint.order(parts[:j])]:
                    raise HTTPException(400, f"'{parts[j]}' is not a blueprint folder at this level")
            break
        if not may_add(user, existing):
            raise HTTPException(403, "You do not have permission to create folders here")
        if in_skeleton(full):
            raise HTTPException(403, "The customer skeleton is not changed from here")
        os.makedirs(full, exist_ok=True)
        log(user, "new-folder", full)
        return {"path": full, "canWrite": may_add(user, full)}

    @app.get("/api/levels")
    def levels(path: str | None = None, user: User = Depends(current_user)):
        """One selector per level of the tree, from the root down to `path`, plus the next level:
        [{selected, options}]. Choosing an option in one level gives the options of the next."""
        parts = rel_parts(files.resolve(s.repository_root, path)) if path else []
        out = []
        for i in range(len(parts) + 1):
            options = child_folders(parts[:i], user)
            if not options:
                break
            out.append({"selected": parts[i] if i < len(parts) else None, "options": options})
        return out

    def holds_share_log(full: str) -> bool:
        """The customer's share log (02_Customers\\<c>\\Shared\\DMS-Shared-Log.csv), or a folder holding it:
        kept by the DMS, read only for everyone (no rename, delete, overwrite or workflow)."""
        if not s.shared_log:
            return False
        parts = s.shared_log.replace("\\", "/").split("/")
        if os.path.basename(full).lower() == parts[-1].lower():
            p = rel_parts(full)
            return len(p) == 2 + len(parts) and (p[0].lower() == s.customers_folder.lower()
                                                  or [x.lower() for x in p[:2]] == ["01_general", "hr"])
        return os.path.isdir(full) and any(files.is_file(os.path.join(full, *parts[i:])) for i in range(len(parts)))

    def in_shared_folder(full: str) -> bool:
        """Inside a Shared folder, wherever the DMS keeps one: copies already sent and their log.

        There are three places, and all three are the DMS's: a customer's own (02_Customers\\<c>\\Shared),
        HR's (01_General\\HR\\Shared), and the one directly under the customers folder - where a share to
        somebody who is not a customer of their own is logged. That last one was not recognised, so the
        page greyed Delete in one list and offered it in the other for the very same folder.
        """
        if not s.shared_log or "/" not in s.shared_log.replace("\\", "/"):
            return False
        shared = s.shared_log.replace("\\", "/").split("/")[0].lower()
        p = [x.lower() for x in rel_parts(full)]
        customers = s.customers_folder.lower()
        if len(p) >= 2 and p[0] == customers and p[1] == shared:
            return True                                  # 02_Customers\Shared: the log of shares to anybody else
        return len(p) >= 3 and p[2] == shared and (p[0] == customers or p[:2] == ["01_general", "hr"])

    ARCHIVE = ("The HR archive is kept by the DMS (read only): a file that was moved there is a record")

    def in_hr_archive(full: str) -> bool:
        """Inside the HR archives: the file of somebody who left, or a candidate who was not hired. The DMS
        moved the whole folder there and made it read only; it is kept as a record, not worked in. A rehire
        is the one way back, and that goes through the API, not through the page."""
        here = os.path.normcase(full)
        for folder in (s.employees_obsolete, s.candidates_obsolete):
            if not folder:
                continue
            root = os.path.normcase(os.path.join(s.repository_root, *folder.replace("/", "\\").split("\\")))
            if here == root or here.startswith(root + os.sep):
                return True
        return False

    @app.get("/api/browse")
    def browse(path: str | None = None, user: User = Depends(current_user)):
        """One folder of the repository: its folders and its files, with what may be done to each.

        Only what AD lets this person see is in the answer, and every row says how it opens (in Office, in
        SharePoint, as a PDF), whether it may be edited and - when it may not - why."""
        try:
            result = files.list_folder(s.repository_root, path, listing_access(user))
        except FileNotFoundError:
            raise HTTPException(404, "Folder not found") from None
        except PermissionError:
            raise HTTPException(403, "You do not have access to this folder") from None
        parts = rel_parts(result["path"])
        if not parts:
            result["folders"] = [f for f in result["folders"] if f["name"] not in blueprint.HIDDEN_AT_ROOT]
        rank = {n.lower(): i for i, n in enumerate(blueprint.order(parts))}
        for f in result["folders"]:
            f["label"] = blueprint.describe(parts + [f["name"]])
        result["folders"].sort(key=lambda f: (rank.get(f["name"].lower(), len(rank)), f["name"].lower()))
        result["node"] = blueprint.describe(parts)
        result["trail"] = [{"name": p, "path": os.path.join(s.repository_root, *parts[: i + 1]),
                            "label": blueprint.describe(parts[: i + 1])} for i, p in enumerate(parts)]
        result["context"] = context_of(parts)
        idx = register_index()
        from . import noworkflow
        nw = noworkflow.marked(s.repository_root)
        from .file_service import _set_read_only, to_root
        for f in result["files"]:
            # Released means read only on the file server, whoever opens it and whatever AD gives them.
            # View hands Word / Excel the file itself and the "view" in that address is only a request:
            # the read-only attribute is what refuses the save. A file that reached Current_ReadOnly /
            # Obsolete_ReadOnly without it - copied there by hand, restored from a backup, written by a
            # tool that cleared the flag - is flagged here, at the first look, instead of staying editable
            # until somebody notices that View let them save.
            if os.path.basename(os.path.dirname(f["path"])) in WORKFLOW_FOLDERS[2:] and not f.get("readOnly"):
                try:
                    _set_read_only(f["path"], True)
                    f["readOnly"] = True
                except OSError as exc:
                    logger.warning("could not make the released file %s read only: %s", f["path"], exc)
            d = find_registered(f["path"], idx)
            f["document"] = with_key(d) if d else None
            if d and f["document"]["statusKey"] in ("Working", "Submitted") and os.path.normcase(os.path.normpath(
                    to_root(s.repository_root, d.get("currentUncPath")) or "")) == os.path.normcase(os.path.normpath(f["path"])):
                # the approved revision of a document whose next revision is in work: still approved, shareable
                f["document"] = {**f["document"], "statusKey": "Approved_ReadOnly", "lifecycleStatus": s.choices["Approved_ReadOnly"],
                                 "nextRevision": {"status": d.get("lifecycleStatus"), "revision": d.get("draftRevision")}}
            if noworkflow.is_marked(s.repository_root, f["path"], nw):
                f["noWorkflow"] = True
            if holds_share_log(f["path"]) or in_shared_folder(f["path"]):
                f.update(readOnly=True, system=True, noWorkflow=True)   # open (view), download, copy path only
            elif (f.get("officeUri") and not f.get("readOnly") and user.can(f["path"], "write")
                  and ((not files.in_workflow_folder(s.repository_root, f["path"])
                        and (not d or d.get("lifecycleStatus") == s.choices["Working"]))
                       # ...or it is waiting for this person's answer: the row in the file list opens it for
                       # writing exactly as the approvals row does, so an approver does not have to find the
                       # other page to answer a remark in the document itself
                       or editable_in_approval(user, f["path"], d))):
                # not yet registered (or still in Working): opens in Word / Excel / PowerPoint for editing
                f.update(officeUri=files.open_uri(f["path"], edit=True), viewUri=files.open_uri(f["path"]), editable=True)
        for f in result["files"]:
            # Why this file cannot be opened for editing, whichever way the DMS opens files here. The page
            # prints it where the pencil would have been: a greyed command with no reason is the slowest
            # thing in this pilot.
            f["willBeIndexed"] = markdown.can_read(f["path"])["readable"]
            if not f.get("editable"):
                doc = f.get("document") or {}
                f["editWhy"] = (
                    "it is released by the DMS (read only)" if read_only_file(f["path"])
                    else f"its state is {doc.get('lifecycleStatus') or ''}: this revision is the record"
                    if doc_locked(doc) else "AD gives you no Modify on this file"
                    if not may_write(user, f["path"]) else
                    "it sits in a folder the DMS keeps (Submitted / Current_ReadOnly / Obsolete_ReadOnly)"
                    if files.in_workflow_folder(s.repository_root, f["path"])
                    else "this PC has no program the DMS can open it with"
                    if not f.get("officeUri") else "")
        if review_on():
            # nobody but the DMS has rights on the file server: a document is looked at, and changed, in SharePoint
            reg = checkout.read(s.repository_root)
            for f in result["files"]:
                st = checkout_state(f["path"], user, reg)
                f["bridge"] = True
                f["checkedOut"] = st
                f["canEdit"] = ((not read_only_file(f["path"]) and not doc_locked(f.get("document"))
                                 or editable_in_approval(user, f["path"], f.get("document")))
                                and may_write(user, f["path"]))
                if f["canEdit"]:
                    f.pop("editWhy", None)      # the bridge opens it after all
                else:
                    # ...and when it is not, why. A greyed pencil with no reason has cost this pilot days:
                    # the answer is one of four, and the row says which.
                    doc, who = f.get("document") or {}, (st or {}).get("by") or ""
                    f["editWhy"] = (
                        f"{who} has it out for editing" if st and st.get("edit") and not st.get("mine")
                        else "it is released by the DMS (read only)" if read_only_file(f["path"])
                        else f"its state is {doc.get('lifecycleStatus') or doc.get('statusKey')}: "
                             "this revision is the record" if doc_locked(doc)
                        else "AD gives you no Modify on this folder")
                if st and st.get("url"):
                    f.update(officeUri=st["url"], editable=bool(st.get("edit")))
        if in_shared_folder(os.path.join(result["path"], "x")):
            result.update(noWorkflow=True, canWrite=False, sharedNote=True)
        if in_skeleton(result["path"]):
            # Folders may be added here - that is how the shape is changed - but no documents.
            result.update(noWorkflow=True, skeletonNote=True)
            # ...unless the DMS is still being set up and a super user is holding the structure together.
            if may_shape(user):
                result["shapeEditable"] = True
        # Which of these is a KPIs folder of the skeleton, and which is one KPI inside one: the page offers
        # Add New KPI on the first and Edit KPI on the second, and nothing of the sort anywhere else.
        # Standing in the customers folder, a new folder is a new customer: the page says so.
        result["customersRoot"] = os.path.normcase(os.path.normpath(result["path"])) == \
            os.path.normcase(os.path.normpath(customers_root()))
        # A drop asks AD for Modify on this folder, whatever else the DMS is willing to do for the person.
        result["canDrop"] = bool(result.get("canWrite")) and may_write(user, result["path"]) \
            and (not in_skeleton(result["path"]) or bool(result.get("shapeEditable")))
        kpis = files.kpis_folder(s.repository_root, result["path"])
        same = lambda a, b: os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))
        result["kpis"] = bool(kpis) and same(kpis, result["path"])
        result["kpi"] = bool(kpis) and not result["kpis"]
        result["kpiBuilder"] = bool(s.kpi_builder_url)
        # The account holding the structure together while the DMS is set up: the page offers it Rename and
        # Delete on a blueprint folder too, instead of showing them greyed with a lock.
        result["mayEditStructure"] = may_shape(user)
        from . import skeleton as _shape
        # Standing in a shape: what is offered here makes a folder beside it, never inside it.
        result["shape"] = _shape.looks_like_skeleton(os.path.basename(result["path"].rstrip("\\/")))
        if result["shape"]:
            result["mayCut"] = user.can(os.path.dirname(result["path"].rstrip("\\/")), "modify")
        for f in result["folders"]:
            f["customersRoot"] = os.path.normcase(os.path.normpath(f["path"])) == \
                os.path.normcase(os.path.normpath(customers_root()))
            from . import skeleton as _skeleton
            f["skeleton"] = len(rel_parts(f["path"])) == 2 and \
                rel_parts(f["path"])[0].lower() == s.customers_folder.lower() and is_skeleton(f["name"])
            # Any other skeleton - a potential customer, an opportunity, whatever shape somebody keeps.
            # The folders beside it are cut from it, and that is offered to whoever owns this folder.
            f["shape"] = (not f["skeleton"]) and _skeleton.looks_like_skeleton(f["name"])
            if f["shape"]:
                f["mayCut"] = user.can(result["path"], "modify")
            under = files.kpis_folder(s.repository_root, f["path"])
            f["kpis"] = bool(under) and same(under, f["path"])
            f["kpi"] = bool(under) and not f["kpis"]
        return result

    @app.get("/api/areas")
    def areas(user: User = Depends(current_user)):
        """The top of the tree the user may open: Customers and Management."""
        out = []
        for key in blueprint.ROOT:
            path = os.path.join(s.repository_root, key)
            if os.path.isdir(path) and user.can(path):
                out.append({"name": key, "path": path, "label": blueprint.describe([key])})
        return out

    @app.get("/api/projects")
    def projects(customer: str, user: User = Depends(current_user)):
        """Project folders of one customer that the user may open."""
        folder = os.path.join(files.resolve(s.repository_root, customer), *blueprint.PRODUCTS)
        try:
            listing = files.list_folder(s.repository_root, folder, listing_access(user))
        except (FileNotFoundError, PermissionError):
            return []
        return [{"name": f["name"], "path": f["path"]} for f in listing["folders"]]

    @app.get("/api/guide")
    def guide(_: User = Depends(current_user)):
        """"What are you saving?" - the document kinds and where each belongs in the blueprint tree."""
        out = []
        for k, en, he, t in blueprint.SAVE_GUIDE:
            # where it lands, and what that folder is for, so the page can say it before taking anyone there
            rest = [p for p in t.split("/")[1:] if p]
            under = [s.customers_folder, "*"] + ([*blueprint.PRODUCTS, "*"] if t.startswith("{p}") else [])
            label = blueprint.describe(under + rest) or {}
            out.append({"key": k, "en": en, "he": he, "needsProject": t.startswith("{p}"),
                        "folder": "\\".join(rest), "hintEn": label.get("hintEn", ""), "hintHe": label.get("hintHe", "")})
        return out

    @app.get("/api/guide/target")
    def guide_target(key: str, customer: str, project: str | None = None, user: User = Depends(current_user)):
        """The folder for one kind of document, for a customer (and project). It may not exist yet."""
        entry = next((g for g in blueprint.SAVE_GUIDE if g[0] == key), None)
        if not entry:
            raise HTTPException(404, "Unknown document kind")
        template = entry[3]
        if template.startswith("{p}") and not project:
            raise HTTPException(400, "Choose a project first")
        base = files.resolve(s.repository_root, project if template.startswith("{p}") else customer)
        target = files.resolve(s.repository_root, os.path.join(base, *template[4:].split("/")))
        exists = os.path.isdir(target)
        return {"path": target, "exists": exists, "canWrite": exists and may_add(user, target)}

    @app.get("/api/search")
    def search(q: str = Query(..., min_length=2), scope: str = Query("all", description="all | customer | project | document | file | quick (customers, folders, documents)"),
               customer: str | None = Query(None, description="Customer folder path, to search inside one customer"),
               limit: int | None = Query(None, ge=1, le=500, description="At most this many results (suggestions while typing)"),
               user: User = Depends(current_user)):
        """Customers, folders, registered documents (Document ID, title, type, file name) and file names the
        user may see, in the whole repository. Several words match in any order. An exact Document ID comes first."""
        out: list[dict] = []
        cap = min(limit or s.search_limit, s.search_limit)
        words = q.lower().split()
        seen: set[str] = set()
        if scope in ("all", "customer", "quick"):
            out += [{"kind": "customer", **c} for c in customers(q, user)]
        if scope in ("all", "document", "quick"):
            docs = []
            for d in sp().documents():
                if d.get("lifecycleStatus") == s.choices["Archived"]:
                    continue
                path = doc_path(d) or ""
                hay = " ".join([d.get("documentId") or "", d.get("title") or "", d.get("documentType") or "",
                                os.path.basename(path.replace("\\", "/"))]).lower()
                if all(w in hay for w in words) and visible(d, user) and found_obsolete(path, user):
                    exact = (d.get("documentId") or "").lower() == q.strip().lower()
                    docs.append((not exact, {"kind": "document", "name": d.get("title"), "path": path, "document": with_key(d)}))
                    seen.add(os.path.normcase(path))
            out += [x for _, x in sorted(docs, key=lambda t: t[0])]
        starts = [files.resolve(s.repository_root, customer)] if customer else search_roots()
        if scope in ("all", "project", "file", "quick"):
            idx = register_index()
            left = cap - len(out)
            for start in [p for p in starts if os.path.isdir(p)]:
                for hit in files.walk_search(start, q, user.can, left, folders_only=scope == "project"):
                    left -= 1
                    if hit["isFolder"]:
                        out.append({"kind": "folder", **hit})
                    elif os.path.normcase(hit["path"]) not in seen:
                        d = find_registered(hit["path"], idx)
                        out.append({"kind": "file", **hit, **open_fields(hit["path"], user, d),
                                    "document": with_key(d) if d else None})
                if left <= 0:
                    break
        return out[:cap]

    def found_obsolete(path: str, user: User) -> bool:
        """A record whose file sits in Obsolete_ReadOnly is a search result only for someone with Modify on
        the folder the document lives in - the same rule the file walk follows. Read and Execute on the
        folder lets a person read what is in force, not be handed what was withdrawn."""
        if not path:
            return True
        parts = os.path.normpath(path.replace("\\", os.sep)).split(os.sep)
        if files.OBSOLETE not in parts:
            return True
        return files.may_see_obsolete(os.sep.join(parts[:parts.index(files.OBSOLETE)]), user.can)

    @app.post("/api/guide/create", status_code=201)
    def guide_create(key: str, customer: str, project: str | None = None, user: User = Depends(current_user)):
        """Create the blueprint folder for a document kind when it is missing (the user needs write
        permission on the deepest folder that exists)."""
        t = guide_target(key, customer, project, user)
        if t["exists"]:
            return t
        existing = t["path"]
        while not os.path.isdir(existing):
            existing = os.path.dirname(existing)
        if not may_add(user, existing):
            raise HTTPException(403, "You do not have permission to create this folder")
        os.makedirs(t["path"], exist_ok=True)
        log(user, "new-folder", t["path"])
        return {"path": t["path"], "exists": True, "canWrite": may_add(user, t["path"])}

    @app.post("/api/files/upload", status_code=201)
    def upload(folder: str = Form(...), file: UploadFile = File(...), overwrite: bool = Form(False),
               noWorkflow: bool = Form(False), dropped: bool = Form(False), modified: float = Form(0),
               user: User = Depends(current_user)):
        """Save a file from the user's PC into a folder of the repository (the user needs write access there).

        modified: when the file itself was last written, in milliseconds, as the PC has it. A document that
        goes straight to approved keeps the date it was written - what it says about itself (approved 2019)
        and what the folder says have to agree, or nobody can tell when a work instruction last changed."""
        target_dir = files.resolve(s.repository_root, folder)
        if not os.path.isdir(target_dir):
            raise HTTPException(404, "Folder not found")
        if files.in_workflow_folder(s.repository_root, target_dir):
            raise HTTPException(403, "Workflow folders are managed by the DMS")
        if not may_add(user, target_dir):
            raise HTTPException(403, "You do not have permission to save files in this folder")
        # Dragging a file onto a folder is the file server's own gesture, and it asks the file server's own
        # question: AD must give this person Modify there. The DMS writes the file either way, but it does
        # not stand in for a right the person does not have.
        if dropped and not may_write(user, target_dir):
            raise HTTPException(403, "Dropping files into this folder needs Modify on it in AD. "
                                     "Ask IT for it, or use a folder you may change.")
        if in_shared_folder(os.path.join(target_dir, "x")):
            raise HTTPException(403, "The customer's Shared folder is kept by the DMS (read only)")
        if in_hr_archive(target_dir):
            raise HTTPException(403, f"{ARCHIVE} and nothing is filed in it")
        no_files_in_skeleton(target_dir, user)
        from . import noworkflow
        # A dashboard page is a tool, not a document: it is saved where it was dropped, left writable so it
        # can be replaced by a newer one, and never released into Current_ReadOnly.
        if files.is_dashboard(file.filename or ""):
            noWorkflow, overwrite = False, True        # a newer one replaces the one that is there
        # A KPI package dropped into a departmental (or customer) KPIs folder: one KPI, one subfolder named
        # after it. The page that runs the KPI stays at the root of that subfolder, writable, so a newer
        # build replaces it; its definition and data are released into Current_ReadOnly beside it, read only
        # and approved, under the DMS's ordinary rules for a released document.
        kpi = files.kpi_place(s.repository_root, target_dir, file.filename or "")
        if kpi:
            target_dir, noWorkflow = kpi[0], kpi[1]
            overwrite = overwrite or not noWorkflow
            if not os.path.isdir(target_dir):
                os.makedirs(target_dir, exist_ok=True)
                log(user, "kpi", f"folder made for a KPI: {target_dir}")
        if noWorkflow:                                             # straight to Current_ReadOnly: never over a controlled document
            there = os.path.join(target_dir, "Current_ReadOnly", os.path.basename((file.filename or "").replace("\\", "/")))
            if os.path.exists(there) and find_registered(there, register_index()) and not noworkflow.is_marked(s.repository_root, there):
                raise HTTPException(409, "A controlled document with this name is in Current_ReadOnly: use New revision")
        # A Current_ReadOnly the upload itself creates has to be made read only like any other: until now only
        # the ones the workflow made (or Protect-DmsReadOnly.ps1) were, so a folder born of a drag left its
        # files writable - the flag on the file could simply be cleared by whoever dropped them.
        fresh = noWorkflow and not os.path.isdir(os.path.join(target_dir, "Current_ReadOnly"))
        try:
            path = files.save_upload(s.repository_root, target_dir, file.filename or "", file.file,
                                     s.max_upload_mb * 1024 * 1024, overwrite, released=noWorkflow)
        except FileExistsError:
            raise HTTPException(409, "A file with this name already exists in the folder") from None
        except (ValueError, PermissionError) as e:
            raise HTTPException(400, str(e)) from None
        files.keep_modified(path, modified)                        # the date the file came with, not today
        if fresh:
            try:
                from .file_service import _protect
                _protect(os.path.dirname(path))
            except Exception as e:  # noqa: BLE001 - the file is saved; say so and let the upkeep pass try again
                logger.warning("%s was not made read only: %s", os.path.dirname(path), e)
        traced = None
        if noWorkflow:
            noworkflow.mark(s.repository_root, path)               # released as is, read only: no Start workflow for it
            try:                                                   # traced in SharePoint: Document Register + Control Audit
                noworkflow.release(sp(), s, path, user.email, "Save file (no workflow) on the DMS page", classify)
            except Exception as e:  # noqa: BLE001 - the file is saved; the trace error is reported
                traced = str(e)
                logger.warning("no-workflow trace failed for %s: %r", path, e)
        log(user, "upload", path + (" (no workflow)" if noWorkflow else "")
            + (" (dashboard page: kept in the folder)" if files.is_dashboard(path) else ""))
        d = find_registered(path, register_index())
        if noWorkflow:
            markdown_beside(path, d)                               # released: the AI can read it from now
        return {"name": os.path.basename(path), "path": path, "document": with_key(d) if d else None,
                **({"traceError": traced} if traced else {})}

    def registered_inside(path: str) -> dict | None:
        """A registered document at this path or below it (a folder holding controlled files)."""
        base = os.path.normcase(os.path.normpath(path))
        for d in sp().documents():
            for p in (d.get("workingUncPath"), d.get("currentUncPath")):
                n = os.path.normcase(os.path.normpath(p)) if p else ""
                if n and (n == base or n.startswith(base + os.sep)):
                    return d
        return None

    FILE_OPS = {"upload", "new-folder", "rename", "delete"}
    AI_OPS = {"ai-ask", "ai-find", "ai-chat", "ai-rag"}      # AI Insights questions, CorrelationId AI

    def log(user: User, action: str, detail: str) -> None:
        """Service log; repository changes (upload, new folder, rename, delete) also go to Control Audit
        in SharePoint (CorrelationId FS), so every change is kept there with who and when."""
        logger.info("%s %s %s", user.email, action, detail)
        if action in FILE_OPS or action in AI_OPS:
            root = s.repository_root.rstrip("\\/")
            short = detail.replace(root + os.sep, "").replace(root + "/", "").replace(root + "\\", "")
            try:
                sp().audit(document_id="AI" if action in AI_OPS else "FS", event=s.choices["FileDone"], from_status="",
                           to_status="", actor=user.email, details=f"{action}: {short}")
            except Exception as e:  # noqa: BLE001 - the change itself is done; do not fail the request
                logger.warning("audit row not written for %s: %s", action, e)
                sp_error(f"Control Audit row ({action})", e)

    def release_working(d: dict, full: str, user: User) -> dict:
        """A document In Work (registered, not submitted) released without workflow on its record: the file goes to
        Current_ReadOnly (without _DRAFT), the record becomes approved by DMS (Collaboration, SHA-256, Control Audit);
        for a new revision draft the previous approved file goes to Obsolete_ReadOnly."""
        import re as _re
        from datetime import datetime, timezone
        from . import noworkflow
        from .file_service import _move, _set_read_only, _sha256, to_root
        c = s.choices
        status = d.get("lifecycleStatus")
        if status not in (c["Working"], c["Submitted"]):
            raise ValueError("already approved: use New revision")
        cur = to_root(s.repository_root, d.get("currentUncPath"))
        if cur and os.path.normcase(os.path.normpath(cur)) == os.path.normcase(os.path.normpath(full)):
            raise ValueError("this is the approved file: use New revision")   # matched as the record's working file otherwise
        if (d.get("ownerEmail") or "").lower() != user.email and not is_admin(user):
            raise ValueError("only the document owner (or a DMS super user) can release it")
        parent = os.path.dirname(full)
        folder = os.path.dirname(parent) if os.path.basename(parent) in WORKFLOW_FOLDERS else parent
        name = _re.sub(r"_DRAFT(?=\.[^.]+$|$)", "", os.path.basename(full), flags=_re.I)
        target = os.path.join(folder, "Current_ReadOnly", name)
        old = to_root(s.repository_root, d.get("currentUncPath"))
        obsolete = None
        if old and files.is_file(old):                           # a new revision: the approved one becomes obsolete
            obsolete = _move(old, os.path.join(folder, "Obsolete_ReadOnly", os.path.basename(old)))
            markdown.move_beside(old, obsolete)        # the AI's copy goes with it, never left behind
            _set_read_only(obsolete, True)
            from .file_service import _drop_markdown
            _drop_markdown(old)                # the AI never quotes a revision that is no longer in force
        if os.path.exists(target):
            raise ValueError("a file with this name is already in Current_ReadOnly")
        target = _move(full, target)
        _set_read_only(target, True)
        markdown_beside(target, d)
        sha = _sha256(target)
        values = {"LifecycleStatus": c["Approved_ReadOnly"], "CurrentUncPath": target, "WorkingUncPath": "", "CurrentSHA256": sha,
                  "LastApprovedUtc": datetime.now(timezone.utc).isoformat(),
                  "ControlMode": blueprint.choice("Collaboration", sp().choices("ControlMode"))}
        if d.get("draftRevision"):
            values.update(CurrentRevision=d["draftRevision"], DraftRevision="")
        sp().update(d["id"], {k: v for k, v in values.items() if v is not None})
        noworkflow.mark(s.repository_root, target)
        rel = os.path.relpath(target, s.repository_root)
        sp().audit(document_id=d.get("documentId") or f"ID {d['id']}", event=c["ApprovedEvent"], from_status=status,
                   to_status=c["Approved_ReadOnly"], actor=noworkflow.DMS_APPROVER,
                   details=f"Approved by DMS - released without workflow by {user.email}"
                           + (" (the approval workflow was stopped)" if status == c["Submitted"] else "") + f": {rel} [file SHA-256 {sha}]"
                           + (f". Previous revision -> {os.path.relpath(obsolete, s.repository_root)}" if obsolete else ""),
                   source=c["WorkflowService"])
        log(user, "release", target)
        return {"ok": True, "documentId": d.get("documentId"), "target": target}

    def markdown_beside(target: str, d: dict | None = None) -> None:
        """The document as Markdown, beside it on the file server, at the moment it is released - not on the
        next pass of the upkeep. Until the file has one, the company's AI cannot read that document at all."""
        try:
            from . import markdown
            wrote = markdown.write_beside(target, d or find_registered(target, register_index()) or {})
            logger.info("Markdown %s", wrote or f"was not written beside {target} (nothing to read in the file)")
        except Exception as e:  # noqa: BLE001 - a release is never held up by its Markdown
            logger.info("%s has no Markdown beside it: %s", target, e)

    @app.post("/api/files/release")
    def release_files(req: ReleaseRequest, user: User = Depends(current_user)):
        """Selected files released without workflow, like Save file (no workflow): each goes to Current_ReadOnly in
        its folder, read only, registered in SharePoint (approved by DMS, Collaboration, SHA-256); can be shared."""
        from . import noworkflow
        from .file_service import _move, _set_read_only
        idx = register_index()
        out = []
        for p in req.paths:
            full = files.resolve(s.repository_root, p)
            folder, name = os.path.dirname(full), os.path.basename(full)
            try:
                if not files.is_file(full):
                    raise ValueError("file not found")
                d = find_registered(full, idx)
                if d:                                               # In Work or Submitted: released on its own record
                    out.append({"path": p, **release_working(d, full, user)})
                    continue
                if os.path.basename(folder) in WORKFLOW_FOLDERS or files.in_workflow_folder(s.repository_root, folder):
                    raise ValueError("already in a DMS workflow folder")
                if files.is_dashboard(name):
                    raise ValueError("a dashboard page is a tool, not a document: it stays where it is")
                if in_skeleton(full):
                    raise ValueError("the customer skeleton keeps no documents")
                if not (user.can(full, "write") and user.can(folder, "write")):
                    raise ValueError("no permission")
                target = os.path.join(folder, "Current_ReadOnly", name)
                if os.path.exists(target):
                    raise ValueError("a file with this name is already in Current_ReadOnly")
                target = _move(full, target)
                _set_read_only(target, True)
                try:
                    noworkflow.mark(s.repository_root, target)
                    doc = noworkflow.release(sp(), s, target, user.email, "Released without workflow on the DMS page", classify)
                except Exception as e:  # noqa: BLE001 - not registered: the file goes back where it was
                    _set_read_only(target, False)
                    _move(target, full)
                    noworkflow.moved(s.repository_root, target, None)
                    if isinstance(e, SharePointError):
                        sp_error("POST /api/files/release", e)       # listed under Last SharePoint errors
                    raise ValueError(f"not registered in SharePoint, the file stays where it was: {e}") from e
                markdown_beside(target, doc)
                log(user, "release", target)
                out.append({"path": p, "ok": True, "documentId": doc.get("documentId"), "target": target})
            except (ValueError, OSError, SharePointError) as e:
                out.append({"path": p, "ok": False, "error": str(e)})
        return {"results": out}

    @app.post("/api/folders", status_code=201)
    def new_folder(req: NewFolderRequest, user: User = Depends(current_user)):
        """Make a folder. Workflow folders, the customer skeleton and the customer's Shared folder are not
        places to make one; a new folder under the customers folder is a new customer, cut from the skeleton."""
        parent = files.resolve(s.repository_root, req.parent)
        if files.in_workflow_folder(s.repository_root, parent):
            raise HTTPException(403, "Workflow folders are managed by the DMS")
        if in_shared_folder(os.path.join(parent, "x")):
            raise HTTPException(403, "The customer's Shared folder is kept by the DMS (read only)")
        if in_hr_archive(parent):
            raise HTTPException(403, f"{ARCHIVE} and no folder is made in it")
        if not may_add(user, parent):
            raise HTTPException(403, "You do not have permission to create folders here")
        if _any_skeleton_beside(parent) and not user.can(parent, "modify"):
            # Cutting a new folder from a skeleton is not filing a document: it makes a place that carries
            # the skeleton's own permissions. Whoever does it owns the folder it is made in - Modify there,
            # as Explorer ticks it - and not merely the right to add something.
            raise HTTPException(403, "Making a folder from the skeleton here needs Modify on this folder "
                                     "in AD. Ask IT for it, or ask somebody who has it.")
        shape = in_skeleton(parent)
        if shape and keeps_the_shape(user, f"Folder {req.name!r} added inside the shape {shape}: "
                                           f"{chr(92).join(rel_parts(parent))}"):
            shape = ""
        if shape:
            what, where = "customer", s.customers_folder
            if is_employee_skeleton(shape):
                what, where = "employee file", s.employees_folder
            elif is_candidate_skeleton(shape):
                what, where = "candidate folder", s.candidates_folder
            elif not is_skeleton(shape):
                what = re.sub(r"[ _-]?skel(?:e|a)?(?:t|th)on$", "", shape, flags=re.I).replace("_", " ").strip().lower() or "folder"
                where = "beside the shape"
            raise HTTPException(403, f"{shape} is the shape every new {what} is cut from, and it is not "
                                     f"changed from here: a new {what} goes {where if where.startswith('beside') else 'under ' + where}, "
                                     f"and the shape itself is changed on the file server.")
        try:
            path = files.make_folder(s.repository_root, parent, req.name)
        except FileExistsError:
            raise HTTPException(409, "A folder with this name already exists") from None
        except FileNotFoundError:
            raise HTTPException(404, "Folder not found") from None
        # a new customer or a new project gets its blueprint folders at once (Appendix A)
        parts, sub, how = rel_parts(path), [], ""
        cut_from = _any_skeleton_beside(parent, path)
        if len(parts) == 2 and parts[0].lower() == s.customers_folder.lower():
            sub = blueprint.leaves(blueprint.CUSTOMER)
            # A customer is cut from the skeleton when there is one: the same folders, and the same AD
            # permissions on them, which the blueprint cannot carry because they live on the folders.
            from . import skeleton as _skeleton
            shape = _skeleton.find(s.repository_root, s.customers_folder, s.customer_skeleton)
            if shape and os.path.normcase(shape) != os.path.normcase(path):
                count, how = _skeleton.copy(shape, path)
                log(user, "new-customer", f"{path} from {os.path.basename(shape)}: {count} folders, {how}")
        elif os.path.normcase(os.path.dirname(path)) == os.path.normcase(employees_root()):
            # An employee file, cut from the employee skeleton exactly as a customer is from theirs
            sub = blueprint.leaves(blueprint.EMPLOYEE)
            from . import skeleton as _skeleton
            shape = _skeleton.find(s.repository_root, s.employees_folder, s.employee_skeleton,
                                   _skeleton.EMPLOYEE_LOOKS_LIKE)
            if shape and os.path.normcase(shape) != os.path.normcase(path):
                count, how = _skeleton.copy(shape, path)
                log(user, "new-employee", f"{path} from {os.path.basename(shape)}: {count} folders, {how}")
                sub = []
        elif blueprint.product_index(parts) == len(parts) - 1:
            sub = blueprint.leaves(blueprint.PROJECT)
        elif cut_from:
            # Any other skeleton: a potential customer, an opportunity, whatever shape somebody keeps there.
            # The folder is cut from it with its permissions, and a skeleton inside the shape is copied as it
            # is - so the new customer carries its own Opportunity_Skelton, and the next folder is cut from
            # that one in turn.
            from . import skeleton as _skeleton
            count, how = _skeleton.copy(cut_from, path)
            log(user, "new-from-skeleton",
                f"{path} from {os.path.basename(cut_from)}: {count} folders, {how}")
            # The shape is the structure of this place: once a folder is cut from it, what is inside is
            # blueprint - grey, not renamed or deleted from a row - for this one and for every later one.
            # Written as "any folder here looks like this", so the file does not grow a copy per folder.
            try:
                from . import learn as _learn
                if _learn.learn_shape(s.repository_root, parent, cut_from):
                    blueprint.learn(s.repository_root)        # in force now, without a restart
                    log(user, "blueprint", f"the shape of {os.path.basename(cut_from)} is structure here")
            except Exception as e:  # noqa: BLE001 - the folder is made; the blueprint catches up on the pass
                logger.warning("the shape of %s was not learned: %s", cut_from, e)
        for rel in sub:
            os.makedirs(os.path.join(path, *rel), exist_ok=True)
        if s.access_script and len(parts) == 2 and sub:          # the new customer's department folders: AD groups
            access.new_customer(s.repository_root, parts[1])
        log(user, "new-folder", f"{path}" + (f" (+{len(sub)} blueprint folders)" if sub else ""))
        return {"name": os.path.basename(path), "path": path, "blueprintFolders": len(sub),
                **({"fromSkeleton": how} if how else {})}

    @app.post("/api/items/hold")
    def hold_folder(req: CopyFolderRequest, user: User = Depends(current_user)):
        """Hold a folder for pasting, or let go of it (an empty path).

        The DMS holds it, not the browser: a window that keeps no site data, a page reloaded, another
        machine - the folder a person took is still the one waiting for them. It is theirs alone and it is
        forgotten when the DMS restarts; nothing is copied until they say where."""
        if not may_shape(user):
            raise HTTPException(403, "Copying a folder is for whoever maintains the structure.")
        if not req.path:
            app.state.held.pop(user.email.lower(), None)
            return {"held": "", "cut": False}
        full = files.resolve(s.repository_root, req.path)
        if not os.path.isdir(full):
            raise HTTPException(404, "Folder not found")
        if not user.can(full):
            raise HTTPException(403, "You do not have access to this folder")
        app.state.held[user.email.lower()] = {"path": full, "cut": bool(req.withFiles)}
        return {"held": full, "cut": bool(req.withFiles), "name": os.path.basename(full)}

    @app.post("/api/items/copy", status_code=201)
    def copy_folder(req: CopyFolderRequest, user: User = Depends(current_user)):
        """Copy a folder, with everything under it, to another place - the structure account's command.

        The shape is what is copied: every folder under it, and on Windows the AD permissions each one
        carries, the way a new customer is cut from the skeleton. Documents stay where they are unless
        withFiles is asked for, because a controlled document has one place and one record, and a second
        copy of it in another folder is not a document but a confusion.

        What the DMS makes itself is never copied: the workflow folders (Working, Submitted,
        Current_ReadOnly, Obsolete_ReadOnly) are left out of the copy wherever they sit in the tree."""
        import shutil
        from . import skeleton as _skeleton
        src = files.resolve(s.repository_root, req.path)
        into = files.resolve(s.repository_root, req.toParent)
        if not os.path.isdir(src):
            raise HTTPException(404, "Folder not found")
        if not os.path.isdir(into):
            raise HTTPException(404, "The folder it would be copied into was not found")
        if not may_shape(user):
            raise HTTPException(403, "Copying a folder is for whoever maintains the structure "
                                     "(DMS_STRUCTURE_ADMINS).")
        # Reading both is enough: the folders the DMS keeps for itself - a shape, a released folder - give
        # Modify to the DMS account and to nobody else, and the copy is written by the DMS, as every other
        # write of the DMS is. What the person may see is still the limit.
        if not (user.can(src) and user.can(into)):
            raise HTTPException(403, "You do not have access to one of these folders")
        if files.in_workflow_folder(s.repository_root, into) or os.path.basename(into) in WORKFLOW_FOLDERS:
            raise HTTPException(403, "Workflow folders are managed by the DMS")
        name = files.valid_name(req.name or os.path.basename(src.rstrip("\\/")))
        target = os.path.join(into, name)
        if os.path.normcase(os.path.normpath(target)).startswith(
                os.path.normcase(os.path.normpath(src)) + os.sep):
            raise HTTPException(400, "A folder cannot be copied into itself")
        if os.path.exists(target):
            raise HTTPException(409, "A folder with this name is already there")
        try:
            if req.withFiles:
                shutil.copytree(src, target, ignore=shutil.ignore_patterns(*WORKFLOW_FOLDERS))
                made = len(_skeleton.folders_of(target)) + 1
                how = "folders and files"
                if os.name == "nt":
                    how = f"folders and files; {_skeleton.permissions(src, target)}"
            else:
                made, how = _skeleton.copy(src, target, wait=True)
                made += 1
        except (OSError, shutil.Error) as e:
            raise HTTPException(400, f"The folder was not copied: {e}") from None
        app.state.held.pop(user.email.lower(), None)
        keeps_the_shape(user, f"Folder copied: {chr(92).join(rel_parts(src))} -> "
                              f"{chr(92).join(rel_parts(target))} ({how})")
        log(user, "copy-folder", f"{src} -> {target}: {made} folders, {how}")
        return {"path": target, "name": name, "folders": made, "how": how}

    @app.post("/api/items/move")
    def move_folder(req: CopyFolderRequest, user: User = Depends(current_user)):
        """Move a folder, with everything under it, to another place - the structure account's command.

        Unlike a copy this takes the documents with it, because they are the same documents: the register
        is corrected afterwards, so every record points at where its file now is. The folders the DMS makes
        beside a document (Working, Submitted, Current_ReadOnly, Obsolete_ReadOnly) move with it as they
        are - they belong to the document, not to the place."""
        import shutil
        src = files.resolve(s.repository_root, req.path)
        into = files.resolve(s.repository_root, req.toParent)
        if not os.path.isdir(src):
            raise HTTPException(404, "Folder not found")
        if not os.path.isdir(into):
            raise HTTPException(404, "The folder it would be moved into was not found")
        if not may_shape(user):
            raise HTTPException(403, "Moving a folder is for whoever maintains the structure "
                                     "(DMS_STRUCTURE_ADMINS).")
        if not (user.can(src) and user.can(into)):          # as above: the DMS does the writing
            raise HTTPException(403, "You do not have access to one of these folders")
        if len(rel_parts(src)) <= 1:
            raise HTTPException(403, "The folders of the company structure are not moved")
        if files.in_workflow_folder(s.repository_root, into) or os.path.basename(into) in WORKFLOW_FOLDERS:
            raise HTTPException(403, "Workflow folders are managed by the DMS")
        name = files.valid_name(req.name or os.path.basename(src.rstrip("\\/")))
        target = os.path.join(into, name)
        here, there = os.path.normcase(os.path.normpath(src)), os.path.normcase(os.path.normpath(target))
        if there == here:
            raise HTTPException(400, "It is already there")
        if there.startswith(here + os.sep):
            raise HTTPException(400, "A folder cannot be moved into itself")
        if os.path.exists(target):
            raise HTTPException(409, "A folder with this name is already there")
        try:
            shutil.move(src, target)
        except (OSError, shutil.Error) as e:
            raise HTTPException(400, f"The folder was not moved: {e}") from None
        register_follows(src, target)                  # every record points at where its file now is
        from .file_service import forget_found
        forget_found()                                 # and the page looks for the files afresh
        app.state.held.pop(user.email.lower(), None)
        keeps_the_shape(user, f"Folder moved: {chr(92).join(rel_parts(src))} -> "
                              f"{chr(92).join(rel_parts(target))}")
        log(user, "move-folder", f"{src} -> {target}")
        return {"path": target, "name": name}

    @app.post("/api/items/rename")
    def rename(req: RenameRequest, user: User = Depends(current_user)):
        """Rename a file or a folder (the user needs write access, and a registered document is renamed
        through its own record so the register follows)."""
        full = files.resolve(s.repository_root, req.path)
        if not (user.can(full, "write") and user.can(os.path.dirname(full), "write")):
            raise HTTPException(403, "You do not have permission to rename this item")
        no_folder_changes(full, user, "renamed")
        if os.path.exists(full):
            # A super user holding the structure together may rename a folder of the structure; the roots
            # themselves (01_General, 02_Customers...) are nobody's to rename.
            files.check_editable(s.repository_root, full,
                                 1 if may_shape(user) else s.protected_depth, may_shape(user))
        # one row per change: a blueprint folder is noted by the check below, which says what it is
        if len(rel_parts(full)) <= s.protected_depth and may_shape(user) \
                and (blueprint.describe(rel_parts(full)) or {}).get("kind") in (None, "project"):
            keeps_the_shape(user, f"Structure folder renamed to {req.newName!r}: " + chr(92).join(rel_parts(full)))
        if holds_share_log(full) or in_shared_folder(full):
            raise HTTPException(403, "The customer's Shared folder is kept by the DMS (read only) and cannot be renamed")
        if in_hr_archive(full):
            raise HTTPException(403, f"{ARCHIVE} and cannot be renamed")
        if (blueprint.describe(rel_parts(full)) or {}).get("kind") not in (None, "project") \
                and not keeps_the_shape(user, f"Blueprint folder renamed to {req.newName!r}: " + chr(92).join(rel_parts(full))):
            raise HTTPException(403, "This folder is part of the company skeleton (blueprint) and cannot be renamed. Its content can.")
        d = registered_inside(full)
        if d:
            raise HTTPException(409, f"It holds a controlled document ({d.get('documentId')}) and cannot be renamed")
        try:
            path = files.rename_item(s.repository_root, full, req.newName,
                                     1 if may_shape(user) else s.protected_depth, may_shape(user))
            from . import noworkflow
            noworkflow.moved(s.repository_root, full, path)
        except FileExistsError:
            raise HTTPException(409, "An item with this name already exists") from None
        except FileNotFoundError:
            raise HTTPException(404, "Not found") from None
        except PermissionError as e:
            raise HTTPException(409, str(e)) from None
        log(user, "rename", f"{full} -> {path}")
        return {"name": os.path.basename(path), "path": path}

    def retire(d: dict, full: str, user: User) -> dict:
        """The owner takes their approved document out of Current_ReadOnly. It is not deleted: it goes to
        Obsolete_ReadOnly beside it - the folder is made if it is not there - read only, where it can still be
        found. Its Markdown does not go with it: the AI reads what is in force, and that lives in
        Current_ReadOnly only, so the Markdown of a revision that leaves is removed."""
        from .file_service import _drop_markdown, _move, _set_read_only
        c = s.choices
        folder = os.path.dirname(os.path.dirname(full))          # the document's own folder, above Current_ReadOnly
        _drop_markdown(full)                                     # before the move: it is named after the file
        target = _move(full, os.path.join(folder, "Obsolete_ReadOnly", os.path.basename(full)))
        markdown.move_beside(full, target)             # the AI's copy goes with it, never left behind
        _set_read_only(target, True)
        try:
            sp().update(d["id"], {"CurrentUncPath": "", "LifecycleStatus": c["Archived"]})
            sp().audit(document_id=d.get("documentId") or "", event=c["StatusChanged"],
                       from_status=d.get("lifecycleStatus") or "", to_status=c["Archived"], actor=user.email,
                       details=f"The owner took the approved revision out of Current_ReadOnly: "
                               f"{full} -> {target}")
        except Exception as e:                                   # the file has already moved: say so, do not fail
            logger.warning("retire: the register was not updated for %s: %s", d.get("documentId"), e)
        log(user, "retire", f"{full} -> {target}")
        return {"deleted": full, "movedTo": target, "obsolete": True}

    @app.post("/api/items/delete")
    def delete(req: DeleteRequest, user: User = Depends(current_user)):
        """Moves the file or folder to the recycle folder (04_Workflow_System\\Recycle), never erases it."""
        full = files.resolve(s.repository_root, req.path)
        # The approved revision in force. Only the person whose document it is may take it out of there - not a
        # colleague, and not a DMS super user acting for themselves. It is answered first, before the checks that
        # keep everyone out of a workflow folder: the owner has no write rights there either, and does not need
        # them, because the DMS is the one that moves the file. The record stays, and so does the audit.
        parts = [p.lower() for p in os.path.normpath(full).replace("/", "\\").split("\\")]
        if "current_readonly" in parts and files.is_file(full):
            if not user.can(full, "read"):
                raise HTTPException(403, "You do not have permission to see this item")
            held = find_registered(full, register_index())
            owner = ((held or {}).get("ownerEmail") or "").lower()
            if not held:
                raise HTTPException(403, "This file sits in Current_ReadOnly and the DMS does not know it: "
                                         "it cannot be deleted from here")
            if owner != user.email:
                raise HTTPException(403, f"Only {owner or 'the document owner'} can delete this approved document")
            return retire(held, full, user)       # not deleted: put aside, where it can still be found
        # a DMS super user may also remove a released file (Obsolete_ReadOnly / Submitted): it goes to the
        # recycle folder like any other deletion, and its record in SharePoint stays
        boss = is_admin(user) and files.is_file(full)
        if not (user.can(full, "write") and user.can(os.path.dirname(full), "write")) and not boss:
            raise HTTPException(403, "You do not have permission to delete this item")
        no_folder_changes(full, user, "deleted")
        if os.path.exists(full) and not boss:
            files.check_editable(s.repository_root, full,
                                 1 if may_shape(user) else s.protected_depth, may_shape(user))
        # one row per change: a blueprint folder is noted by the check below, which says what it is
        if len(rel_parts(full)) <= s.protected_depth and may_shape(user) \
                and (blueprint.describe(rel_parts(full)) or {}).get("kind") in (None, "project"):
            keeps_the_shape(user, "Structure folder deleted: " + chr(92).join(rel_parts(full)))
        if holds_share_log(full) or in_shared_folder(full):
            raise HTTPException(403, "The customer's Shared folder is kept by the DMS (read only) and cannot be deleted")
        if in_hr_archive(full):
            raise HTTPException(403, f"{ARCHIVE} and is not deleted from here "
                                     f"(a candidate folder goes by the retention period, an employee file never)")
        if (blueprint.describe(rel_parts(full)) or {}).get("kind") not in (None, "project") \
                and not keeps_the_shape(user, "Blueprint folder deleted: " + chr(92).join(rel_parts(full))):
            raise HTTPException(403, "This folder is part of the company skeleton (blueprint) and cannot be deleted. Its content can.")
        d = registered_inside(full)
        if d and not boss:
            raise HTTPException(409, f"It holds a controlled document ({d.get('documentId')}) and cannot be deleted")
        try:
            if files.is_file(full):
                from .file_service import _drop_markdown
                _drop_markdown(full)          # the AI must not answer from a document that is gone
            moved = files.delete_item(s.repository_root, full,
                                      1 if may_shape(user) else s.protected_depth, user.email,
                                      force=boss or may_shape(user))
            from . import noworkflow
            noworkflow.moved(s.repository_root, full, None)
        except FileNotFoundError:
            raise HTTPException(404, "Not found") from None
        except PermissionError as e:
            raise HTTPException(409, str(e)) from None
        log(user, "delete", f"{full} -> {moved}" + (" (super user: a released file)" if boss and d else ""))
        if d:                                                   # the document keeps its record; the file is gone
            sp().audit(document_id=d.get("documentId") or "", event=s.choices["StatusChanged"],
                       from_status=d.get("lifecycleStatus") or "", to_status=d.get("lifecycleStatus") or "",
                       actor=user.email, details=f"The file was deleted by a DMS super user: {full} -> {moved}")
        return {"deleted": full, "recycledTo": moved}

    # ------------------------------------------------------------------ approvals on the page (DMS_APPROVALS=page)
    def events_by_doc() -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for e in sp().audit_events():
            out.setdefault(e["documentId"] or "", []).append(e)
        return out

    def file_back(d: dict, status: str) -> None:
        """Withdrawn or rejected: the file returns to its place now (not at the next file service run),
        so it can be edited and submitted again under the same name."""
        from .file_service import _set_read_only, return_to_working, to_root
        try:
            details = return_to_working(s.repository_root, d.get("workingUncPath"))
        except OSError as e:
            logger.warning("file not returned to Working for %s: %s", d.get("documentId"), e)
            return
        working = to_root(s.repository_root, d.get("workingUncPath"))
        if working and files.is_file(working):
            try:                                            # back with the owner: theirs to change again
                _set_read_only(working, False)
            except OSError as e:
                logger.info("%s stayed read only: %s", working, e)
        if details:
            sp().audit(document_id=d.get("documentId") or f"ID {d.get('id')}", event=s.choices["FileDone"], from_status=status,
                       to_status=status, actor="RH-DMS-Workflow-Service", details=details, source=s.choices["WorkflowService"])

    DELEGATED = "Delegated: "

    def valid_to(start: date) -> date:
        """The last day of a delegation: start + DMS_DELEGATION_DAYS working days (the weekend not counted)."""
        d, left = start, s.delegation_days
        while left > 0:
            d += timedelta(days=1)
            if d.weekday() not in s.weekend:
                left -= 1
        return d

    def delegations(cycle: list[dict]) -> dict[str, str]:
        """'who -> instead of whom' from the Control Audit rows of the current cycle (oldest first). A delegation
        past its last day no longer counts: the approval returns to the original approver."""
        out: dict[str, str] = {}
        today = datetime.now().date()
        for e in reversed(cycle):
            details = e.get("details") or ""
            try:
                started = datetime.fromisoformat((e.get("utc") or "").replace("Z", "+00:00")).astimezone().date()
            except ValueError:
                started = today
            if valid_to(started) < today:
                continue
            if e["event"] == s.choices["PermissionChanged"] and details.startswith(DELEGATED):
                pair = details[len(DELEGATED):].split(":")[0]
                if " -> " in pair:
                    a, b = (x.strip().lower() for x in pair.split(" -> ", 1))
                    if a and b:
                        out[a] = b.split()[0]                   # "(by …)" after the address is a note
        return out

    def _follow(delegated: dict[str, str], person: str) -> str:
        seen = set()
        while person in delegated and person not in seen:     # a delegate may delegate again
            seen.add(person)
            person = delegated[person]
        return person

    CHOSEN = "Approvers (chosen): "

    def chosen_approvers(submitted: dict | None) -> list[str]:
        """The approvers chosen at submission, kept in the Control Audit 'submitted' row."""
        details = (submitted or {}).get("details") or ""
        if CHOSEN not in details:
            return []
        part = details.split(CHOSEN, 1)[1].split("\n")[0]
        return [x.strip().lower() for x in part.split(";") if "@" in x]

    def clean_approvers(emails: list[str] | None) -> list[str]:
        out = []
        for e in emails or []:
            e = (e or "").strip().lower()
            if "@" not in e and "\\" in e:
                # A domain account (RH\name) is the same person as their address: the DMS knows people by
                # email, and asking the caller to know which spelling is wanted is how a script is refused
                # for naming the account that signs in everywhere else.
                from .security import upn_of
                e = (upn_of(e) or e).strip().lower()
            if not re.fullmatch(r"[^@\s;]+@[^@\s;]+\.[^@\s;]+", e):
                raise HTTPException(400, f"Not an email address: {e!r}")
            if e not in out:
                out.append(e)
        return out[:20]

    def rule_for(document_type: str) -> dict | None:
        """The Approver Matrix rule; a type without an active rule is approved by the super users (pilot)."""
        rule = sp().approver_rule(document_type)
        if not rule and s.admins:
            rule = {"mandatory": [], "final": s.admins[0], "fallback": True}
        return rule

    RETURNED = "Stage 1 returned with remarks: "

    def approval_state(d: dict, events: list[dict], rules: dict) -> dict:
        """Where a submitted document stands, by the DC-P1 rules: stage 1 = every mandatory approver,
        stage 2 = the final approver. Decisions of the current cycle are the audit rows after the last submission."""
        c = s.choices
        cycle, submitted = [], None
        for e in events:                                        # newest first
            if e["event"] in (c["SubmittedEvent"], c["RejectedEvent"], c["Cancelled"]):
                submitted = e if e["event"] == c["SubmittedEvent"] else None
                break
            cycle.append(e)
        chosen = chosen_approvers(submitted)
        t = d.get("documentType") or ""
        if chosen:                                              # chosen at submission: all of them, one stage
            rule = {"mandatory": chosen, "final": None, "chosen": True}
        else:
            if t not in rules:
                rules[t] = rule_for(t)
            rule = rules[t]
        if not rule:
            return {"stage": None, "pending": [], "approved": [], "rule": False}
        delegated = delegations(cycle)
        if delegated:                                           # a delegate approves instead, in this cycle
            sub = lambda p: _follow(delegated, p)  # noqa: E731
            rule = {**rule, "mandatory": list(dict.fromkeys(sub(m) for m in rule["mandatory"])),
                    "final": sub(rule["final"]) if rule.get("final") else rule.get("final")}
        approvals = [e for e in cycle if e["event"] == c["ApprovedEvent"]]
        stage1 = {e["actor"] for e in approvals if (e.get("details") or "").startswith("Stage 1")}
        su = any((e.get("details") or "").startswith("Stage 1 (super user)") for e in approvals)
        returned = [{"by": e["actor"], "comment": (e.get("details") or "")[len(RETURNED):].split(" [file SHA-256")[0]}
                    for e in reversed(cycle) if e["event"] == c["StatusChanged"] and (e.get("details") or "").startswith(RETURNED)]
        answered = stage1 | {r["by"] for r in returned}
        pending1 = [] if su else [m for m in rule["mandatory"] if m not in answered]
        extra = {"chosen": bool(rule.get("chosen")), "final": rule.get("final"), "returned": returned,
                 "delegated": [{"from": a, "to": b} for a, b in delegated.items()]}
        if pending1:
            return {"stage": 1, "pending": pending1, "approved": sorted(stage1), "rule": True, **extra}
        return {"stage": 2, "pending": [rule["final"]] if rule["final"] else [], "approved": sorted(stage1), "rule": True, **extra}

    def decision_row(d: dict, approver: str, stage: int, decision: str, comment: str, delegated_from: str | None = None,
                     final: bool = False) -> None:
        """Approval Decisions: one row per decision on the page (the production flow DC-P1 writes the same list)."""
        doc_id = d.get("documentId") or f"ID {d.get('id')}"
        submitted = next((e for e in events_by_doc().get(doc_id, []) if e["event"] == s.choices["SubmittedEvent"]), None)
        stamp = re.sub(r"[^0-9T]", "", (submitted or {}).get("utc") or "")[:13]
        try:
            sp().log_decision(workflow_id=f"{doc_id}-{stamp}" if stamp else doc_id, document_id=doc_id,
                              revision=d.get("draftRevision") or d.get("currentRevision") or "01", approver=approver,
                              role="Final" if final else "Mandatory", stage=stage, decision=decision, comment=comment,
                              delegated_from=delegated_from)
        except Exception as e:  # noqa: BLE001 - the decision itself is done (Control Audit)
            logger.warning("decision not logged in Approval Decisions: %s", e)
            sp_error("Approval Decisions row", e)

    def person(email: str) -> str:
        """A name to put in a notification: what AD calls them, else the part before the @."""
        if not email:
            return ""
        try:
            from .security import AdUser
            name = getattr(AdUser.get(email), "name", "") or ""
        except Exception:  # noqa: BLE001 - a name is never worth failing a notification for
            name = ""
        return name or email.split("@")[0].replace(".", " ").replace("_", " ").title()

    def notify_text(kind: str, doc_id: str, title: str, comment: str = "", who: str = "") -> tuple[str, str, str]:
        """Subject, body and link of a notification, in the language the user chose on the page.

        The mail itself comes from the account the notification flow runs under, which is one person for the
        whole company: without a name in the text, every approver reads the document as that person's. So
        the person it is really about - who submitted it, who approved, who returned it - is in the subject
        and in the body."""
        lang = PAGE_LANG.get()
        subject, view, body = NOTIFY_TEXT[lang][kind]
        said = person(who)
        fill = {"id": doc_id, "title": title, "comment": comment, "who": said or ("DMS" if lang == "EN" else "DMS"),
                "from_": (f" Submitted by {said}." if lang == "EN" else f" הוגש על ידי {said}.") if said else "",
                "by": (f" ({said})" if lang == "EN" else f" ({said})") if said else ""}
        base = re.sub(r"([?&])lang=[A-Za-z]+&?", r"\1", s.page_url or "/dms/dms-page").rstrip("?&")
        link = base + ("&" if "?" in base else "?") + f"lang={lang}" + (f"&view={view}" if view else "")
        body = body.format(**fill)
        if lang == "HE":                                        # right to left in Outlook and Teams
            body = f'<div dir="rtl" style="text-align:right">{body}</div>'
        return subject.format(**fill), body, link

    def notify(kind: str, d: dict, to: list[str], comment: str = "", about: str = "") -> None:
        """Pilot (page approvals): tell people by email and Teams through DMS Notifications + DC-P2."""
        to = sorted({t for t in to if t})
        doc_id, title = d.get("documentId") or "", d.get("title") or ""
        entry = {"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind, "doc": doc_id, "to": to}
        app.state.notify_log.appendleft(entry)
        if s.approvals != "page" or not s.notify or not to:
            entry["result"] = ("skipped - approvals are in Teams (DMS_APPROVALS=flow)" if s.approvals != "page" else
                               "skipped - notifications are off (DMS_NOTIFY=0)" if not s.notify else "skipped - nobody to notify")
            return
        # who the notification is about: the owner of the document for an approval, the person who answered
        # for a decision. The flow's own sender says nothing about either.
        whose = about or d.get("ownerEmail") or ""
        subject, body, link = notify_text(kind, doc_id, title, comment, whose)
        try:
            sp().notify(to=to, subject=subject, body=body, link=link, ref=doc_id,
                        who=person(whose), who_email=whose)
            entry["result"] = "written to DMS Notifications"
        except Exception as e:  # noqa: BLE001 - a notification must never block the workflow
            logger.warning("notification not written (%s): %s", kind, e)
            sp_error(f"DMS Notifications row ({kind})", e)
            entry["result"] = f"failed - {str(e)[:200]}"

    def notify_stage(d: dict) -> None:
        """Tell the approvers of the current stage of a submitted document."""
        st = approval_state(d, events_by_doc().get(d.get("documentId") or "", []), {})
        notify("waiting", d, st["pending"])

    @app.get("/api/audit")
    def audit_rows(documentId: str = Query("", description="Only this document's rows (STRUCTURE for the "
                                                           "structure changes); empty for everything"),
                   limit: int = Query(50, ge=1, le=500), user: User = Depends(current_user)):
        """The Control Audit, newest first: who did what and when.

        A super user asks for the whole log; anybody else is answered their own rows, because the audit is
        not a window on what other people are doing. The rows live in SharePoint and are only read here."""
        rows = sp().audit_events()
        if documentId:
            rows = [r for r in rows if (r.get("documentId") or "") == documentId]
        if not is_admin(user):
            rows = [r for r in rows if (r.get("actor") or "").lower() == user.email.lower()]
        return rows[:limit]

    @app.get("/api/approvals")
    def approvals(everyone: bool = Query(False, description="Super users: every pending approval"), user: User = Depends(current_user)):
        """Documents waiting for this user's approval (DMS_APPROVALS=page)."""
        if s.approvals != "page":
            return []
        began, by_doc, rules, out = time.time(), events_by_doc(), {}, []
        wanted = []
        for d in sp().documents():
            if d.get("lifecycleStatus") != s.choices["Submitted"]:
                continue
            events = by_doc.get(d.get("documentId") or "", [])
            st = approval_state(d, events, rules)
            if user.email in st["pending"] or (everyone and is_admin(user)):
                wanted.append((d, events, st))
        # Each row needs SharePoint: where its copy is, and whether somebody edited it there. One after the
        # other that is a round trip per row and the page waits for all of them; together it is one wait.
        ready = review_ready(wanted)
        for d, events, st in wanted:
                submitted = next((e for e in events if e["event"] == s.choices["SubmittedEvent"]), None)
                file, kept = ready.get(d.get("documentId") or "", ("", {}))
                out.append({**with_key(d), **st, "submittedUtc": submitted["utc"] if submitted else None,
                            "submittedBy": submitted["actor"] if submitted else None, "file": file,
                            # read only, always: an approval never changes the document, and an approver's
                            # remarks are a file of their own beside it
                            # in SharePoint while it is approved: Office Online opens it with the person's own
                            # Microsoft account, so nobody needs rights on the file server
                            # In SharePoint while it is approved: Office Online opens the copy with the
                            # person's own Microsoft account. Without the bridge, the file itself - for
                            # someone AD gives Modify, which is the same rule as everywhere else.
                            # The copy in SharePoint when there is one; the file itself when there is not -
                            # a person AD gives Modify should not be left with nothing to open because
                            # SharePoint refused to make a copy.
                            "officeUri": (office := kept.get("url") or (
                                files.open_uri(file, edit=True)
                                if (file and s.submitted_editable
                                    and (user.email in st["pending"]
                                         or (d.get("ownerEmail") or "").lower() == user.email)
                                    # the file itself, so AD must really give them Modify - the standing
                                    # permission an approval carries is for the copy in SharePoint, not for
                                    # the file server
                                    and user.can(file, "write")) else None)),
                            # View makes a PDF copy for this reader (the bridge). The copy the approvers edit
                            # is never View: a standing permission on that library beats the "view" in its
                            # address, and Excel ignores it outright. Without the bridge it is the file itself,
                            # for someone who has rights on the file server.
                            "viewPdf": review_on() and bool(file),
                            # Never derived from officeUri: that one is an edit address now, and View is
                            # read only by policy. Either SharePoint's own view link or the file opened for
                            # reading - nothing else.
                            "viewUri": None if (review_on() and file) else (
                                kept.get("viewUrl") or read_only_uri(kept.get("url"))
                                or (files.open_uri(file) if file and user.can(file) else None)),
                            "viaDms": bool(file) and not user.can(file),   # no rights on the file server: the DMS serves it
                            "remarks": remarks_of(d.get("documentId") or ""),
                            # Who may write in a document that is waiting for an answer: the people it waits
                            # on and its owner, while DMS_SUBMITTED_EDITABLE allows it. It was read from a
                            # map the DMS keeps in memory, so a restart left an approver with nothing but
                            # View on a document they were being asked about - and the one submitted after
                            # the restart was editable, which is how it was noticed.
                            "editable": (editable := bool(office) and s.submitted_editable
                                         and (user.email in st["pending"]
                                              or (d.get("ownerEmail") or "").lower() == user.email
                                              or is_admin(user))),
                            # ...and when it is not, why. A greyed command with no reason has cost this
                            # pilot days: the answer is one of four, and the row says which.
                            "editWhy": "" if editable else (
                                "DMS_SUBMITTED_EDITABLE is off" if not s.submitted_editable
                                else "this document is not waiting for you" if not (
                                    user.email in st["pending"]
                                    or (d.get("ownerEmail") or "").lower() == user.email or is_admin(user))
                                else "there is no copy of it in SharePoint to open, and AD gives you no "
                                     "Modify on the file itself"
                                     + (f". The DMS last heard from SharePoint: {last_sp_error()}"
                                        if last_sp_error() else "")),
                            "mine": user.email in st["pending"]})
        if wanted:
            logger.info("approvals: %d row(s) for %s in %.1fs", len(out), user.email, time.time() - began)
        return sorted(out, key=lambda x: x.get("submittedUtc") or "")

    def review_ready(rows: list[tuple]) -> dict[str, tuple[str, dict]]:
        """The SharePoint side of every row of Approvals, for all of them at once: where the copy is, and
        what came back from it. One document at a time, the page waited for one round trip after another -
        with half a dozen waiting approvals that is the ten seconds people were seeing."""
        def one(row: tuple) -> tuple[str, tuple[str, dict]]:
            d = row[0]
            doc_id = d.get("documentId") or ""
            file = submitted_file(d)
            kept = review_ensure(d) or {}
            if review_on() and not kept.get("url"):
                logger.warning("no copy in SharePoint for %s: an approver cannot open it to write in it",
                               doc_id or d.get("id"))
            if file and kept.get("name"):   # closed in Word for the web: it is back here before the row is drawn
                review_pull(doc_id, kept["name"], file, doc_id=doc_id)
            return doc_id, (file, kept)

        if len(rows) < 2 or not review_on():
            return dict(one(r) for r in rows)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(rows)), thread_name_prefix="dms-approvals") as pool:
            return dict(pool.map(one, rows))

    CHANGED_IN_REVIEW = "The document was changed in SharePoint while it was being approved"

    def review_pull(key: str, name: str, target: str, *, by: str = "", doc_id: str = "", now: bool = False) -> bool:
        """What is in SharePoint comes back to the file server as soon as it is newer than the file here, so a
        document closed in Word for the web is in the DMS at the next look, without waiting for the approval
        to end. Returns True when something came back."""
        if not review_on() or not target or not files.is_file(target):
            return False
        # Asking SharePoint whether the copy is newer is a round trip, and Approvals asks for every document
        # it draws, every time the page is opened. Once every DMS_REVIEW_PULL_SECONDS per document is enough
        # to catch a document closed in Word for the web; the approval itself always pulls, through
        # review_fetch, so nothing an approver wrote is ever lost to this.
        when = time.time()
        if not now and PULLED.get(key, 0) > when:
            return False
        PULLED[key] = when + s.review_pull_seconds
        try:
            info = sp().review_info(document_id=key, name=name)
            when = (info or {}).get("modified")
            if not when:
                return False
            there = datetime.fromisoformat(when.replace("Z", "+00:00"))
            here = datetime.fromtimestamp(os.path.getmtime(target), timezone.utc)
            # the clock of SharePoint is not the clock of this server, and writing the copy takes a moment:
            # a minute of slack, so only a real edit counts as newer
            if there <= here + timedelta(seconds=120):
                return False
            data = sp().review_get(document_id=key, name=name)
            if not data:
                return False
            with open(target, "wb") as f:
                f.write(data)
            logger.info("%s came back from SharePoint (%d bytes)", target, len(data))
            if doc_id:              # a document under approval: the change is part of its record, and it
                try:                # cannot be approved as it stands - it goes back to its owner
                    sp().audit(document_id=doc_id, event=s.choices["StatusChanged"],
                               from_status=s.choices["Submitted"], to_status=s.choices["Submitted"],
                               actor=by or "DMS", details=f"{CHANGED_IN_REVIEW} ({len(data)} bytes)")
                except Exception as e:  # noqa: BLE001
                    logger.info("The change of %s was not written to Control Audit: %s", doc_id, e)
            return True
        except Exception as e:  # noqa: BLE001 - a listing must never fail on this
            logger.info("%s did not come back from SharePoint: %s", target, e)
            return False

    LOCKED_STATES = ("Approved_ReadOnly", "Submitted", "Archived")   # not the owner's to change from a row

    def doc_locked(doc: dict | None) -> bool:
        """An approved (or submitted, or archived) document is never edited from a row, whatever the file's own
        flags say: the approved revision is the record, and a submitted one belongs to its approval."""
        if not doc:
            return False
        key = doc.get("statusKey") or next((k for k, v in s.choices.items() if v == doc.get("lifecycleStatus")), "")
        return key in LOCKED_STATES

    def doc_submitted(doc: dict | None) -> bool:
        if not doc:
            return False
        key = doc.get("statusKey") or next((k for k, v in s.choices.items() if v == doc.get("lifecycleStatus")), "")
        return key == "Submitted"

    def in_this_approval(user: User, path: str, doc: dict | None = None) -> bool:
        """The people a submitted document is waiting on: whoever still has to answer for it, and its owner."""
        if (doc or {}).get("ownerEmail", "").lower() == user.email:
            return True
        return os.path.normcase(os.path.normpath(path)) in awaiting_approval(user)

    def editable_in_approval(user: User, path: str, doc: dict | None = None) -> bool:
        """A document waiting for an answer is open to the people it waits on and to its owner, while
        DMS_SUBMITTED_EDITABLE allows it - an approver writes their remarks in the file itself. The same
        rule wherever a file is shown: the approver who found the document in the file list was told it is
        released by the DMS and could not open it at all, while the approvals row let them."""
        return bool(s.submitted_editable and doc_submitted(doc) and in_this_approval(user, path, doc))

    def may_change(user: User, path: str, doc: dict | None = None) -> bool:
        """Who may change this document. Rights on the file server say yes, and so does being its owner: with
        the SharePoint bridge the DMS is the one that writes the file, and an owner who has no rights on
        \\\\RHFS02 still owns their document - otherwise a document returned to them could never be fixed."""
        if may_write(user, path):
            return True
        return bool(doc) and ((doc.get("ownerEmail") or "").lower() == user.email or is_admin(user))

    WORKING_STATES = ("Working", "Rejected")        # back with its owner: theirs to change and submit again

    def doc_in_work(doc: dict | None) -> bool:
        if not doc:
            return False
        key = doc.get("statusKey") or next((k for k, v in s.choices.items() if v == doc.get("lifecycleStatus")), "")
        return key in WORKING_STATES

    def open_fields(path: str, user: User, doc: dict | None = None) -> dict:
        """How any row opens its file, by one rule wherever a file is shown (browse, search, suggestions):
        through SharePoint when the bridge is on - a released document read only, never for editing - and
        otherwise the file itself, for someone who has rights on the file server."""
        from .file_service import find_file
        # a record keeps the path the file had when it was written, and the file moves on its own: an approval
        # takes it to Current_ReadOnly, a submission to Submitted. The row follows it rather than losing it.
        found = find_file(s.repository_root, path) or find_file(s.repository_root, (doc or {}).get("currentUncPath"))
        if not found:                                        # a record pointing at a file that is gone
            return {}
        path = found
        if path.lower().endswith((".zip", ".kpi")):
            # An archive is the DMS's to open: Office answers "we can't open this file" for one, and the
            # page reads what is inside it instead.
            return {}
        try:
            # a document returned to its owner is theirs to change, even when the file still carries the
            # read-only flag it was given while it was submitted: the DMS clears that when they open it
            released = doc_locked(doc) or (read_only_file(path) and not doc_in_work(doc))
            # ...and a document waiting for an answer is open to the people it is waiting on: an approver
            # writes their remarks in the file itself (track changes, comments) and the owner may fix what
            # they were asked to fix without the approval being withdrawn first. DMS_SUBMITTED_EDITABLE=0
            # turns that off, and then a submitted document is read only for everyone.
            if released and s.submitted_editable and doc_submitted(doc) and in_this_approval(user, path, doc):
                released = False
            may_edit = not released and may_change(user, path, doc)
            if review_on():
                return {"bridge": True, "canEdit": may_edit, "checkedOut": checkout_state(path, user)}
            return {"officeUri": files.open_uri(path, edit=may_edit), "viewUri": files.open_uri(path),
                    "editable": may_edit}
        except Exception as e:  # noqa: BLE001 - the share or the rights answered badly: never fail a whole list
            logger.info("How to open %s could not be decided: %s", path, e)
            return {}

    def read_only_uri(uri: str | None) -> str | None:
        """The same address in SharePoint, opened for reading: View and Open to edit are one mechanism."""
        return uri.replace("action=edit", "action=view") if uri and "action=edit" in uri else None

    def review_on() -> bool:
        """The SharePoint review is on when a library is named and this SharePoint can do it (the playground
        register in memory cannot, and says so by not having the calls)."""
        return bool(s.review_library) and hasattr(sp(), "review_put")

    REVIEW: dict[str, dict] = {}            # documentId -> {"name": ..., "url": ...} while it is being approved
    PULLED: dict[str, float] = {}           # documentId -> when SharePoint may be asked again about its copy
    PUT_OFF: dict[str, float] = {}          # documentId -> when a copy may be put there again, after a failure

    def share_link(key: str, name: str, people: list[str], *, edit: bool, subject: str = "") -> str | None:
        """Open that one copy to whoever the DMS sends to it. The DMS account makes a company link, so anyone
        in RH who gets the link from the DMS opens the document with their own Microsoft account and needs
        nothing on the site; where the tenant does not allow such a link, the named people get it instead."""
        try:
            link = sp().review_link(document_id=key, name=name, edit=edit)
        except Exception as e:  # noqa: BLE001
            logger.info("No company link for %s: %s", name, e)
            sp_error(f"Company link for {name}", e)      # the SharePoint check says why the link was refused
            link = None
        if not link and people:
            try:
                sp().review_share(document_id=key, name=name, emails=people, subject=subject, message="", edit=edit)
            except Exception as e:  # noqa: BLE001 - say so in the check, never fail the list the person asked for
                logger.warning("%s was not shared with %s: %s", name, ", ".join(people), e)
                sp_error(f"Sharing {name}", e)
        return link

    def review_start(d: dict, approvers: list[str]) -> None:
        """A submitted document is opened and edited by its approvers in SharePoint, with their own Microsoft
        account: the DMS (which alone may touch the file server) puts a copy there, gives those people edit on
        that one file, and the page's Open link points at it. Nobody needs rights on the file server."""
        if not review_on():
            return
        doc_id, file = d.get("documentId") or "", submitted_file(d)
        if not doc_id or not file:
            return
        out = checkout.of(s.repository_root, file)       # taken out for editing: it comes back before it is
        if out:                                          # copied for the approvers, so only one copy exists
            checkout_return(out)
        try:
            put = sp().review_put(local_path=file, document_id=doc_id)
            os.utime(file, None)    # the copy was written in SharePoint just now: from here on, "newer there"
            link = share_link(doc_id, put["name"], approvers, edit=True, subject=f"{doc_id} {d.get('title') or ''}")
            view = share_link(doc_id, put["name"], [], edit=False) if link else None   # the same copy, to read
            REVIEW[doc_id] = {"name": put["name"], "url": link or put["url"], "viewUrl": view}
            sp().audit(document_id=doc_id, event=s.choices["StatusChanged"], from_status=s.choices["Submitted"],
                       to_status=s.choices["Submitted"], actor="DMS",
                       details=f"Opened for approval in SharePoint: {put['url']} ({', '.join(approvers)})")
        except Exception as e:  # noqa: BLE001 - the approval itself must not fail on this
            logger.warning("Review copy of %s: %s", doc_id, e)
            sp_error(f"Review copy of {doc_id}", e)

    def review_ensure(d: dict) -> dict | None:
        """Where this document is open for approval. A document submitted before the SharePoint review existed
        (or still waiting after the DMS restarted) joins it here, and one already there is never overwritten:
        the copy in SharePoint is the document while the approval runs."""
        if not review_on():
            return None
        doc_id, file = d.get("documentId") or "", submitted_file(d)
        if not doc_id or not file:
            return None
        if doc_id in REVIEW:
            return REVIEW[doc_id]
        try:
            there = sp().review_url(document_id=doc_id, name=os.path.basename(file))
        except Exception:  # noqa: BLE001
            there = None
        if there:
            # already in SharePoint (put there before, or before the DMS restarted): open it to the company now,
            # so the people the DMS sends the link to can open it even when the copy is older than this
            name = os.path.basename(file)
            st = approval_state(d, events_by_doc().get(doc_id, []), {})
            link = share_link(doc_id, name, st["pending"], edit=True, subject=f"{doc_id} {d.get('title') or ''}")
            view = share_link(doc_id, name, [], edit=False) if link else None
            REVIEW[doc_id] = {"name": name, "url": link or there, "viewUrl": view}
            return REVIEW[doc_id]
        if PUT_OFF.get(doc_id, 0) > time.time():
            return REVIEW.get(doc_id)      # it did not work a moment ago: not again on this page load
        PUT_OFF[doc_id] = time.time() + s.review_pull_seconds
        st = approval_state(d, events_by_doc().get(doc_id, []), {})
        review_start(d, st["pending"])
        return REVIEW.get(doc_id)

    def review_fetch(d: dict) -> None:
        """The approval ended: what the approvers left in SharePoint comes back to the file server, and the
        copy (with the permissions on it) goes away."""
        if not review_on():
            return
        doc_id = d.get("documentId") or ""
        kept, file = REVIEW.pop(doc_id, None), submitted_file(d)
        if not file:
            return
        # after a restart the DMS no longer remembers the copy, but SharePoint still holds it: the name of the
        # file says where it is, so it still comes back and is still removed - no copy is ever left behind
        name = (kept or {}).get("name") or os.path.basename(file)
        try:
            data = sp().review_get(document_id=doc_id, name=name)
            if data:
                with open(file, "wb") as f:
                    f.write(data)
                sp().audit(document_id=doc_id, event=s.choices["StatusChanged"], from_status=s.choices["Submitted"],
                           to_status=s.choices["Submitted"], actor="DMS",
                           details=f"The document came back from SharePoint as the approvers left it ({len(data)} bytes)")
        except Exception as e:  # noqa: BLE001
            logger.warning("The review copy of %s did not come back: %s", doc_id, e)
            sp_error(f"Review copy of {doc_id} (back)", e)
        finally:
            try:
                sp().review_done(document_id=doc_id)
            except Exception as e:  # noqa: BLE001
                logger.info("Review copy of %s not removed: %s", doc_id, e)

    # ------------------------------------------------ a file taken out to SharePoint, to look at it or change it
    def read_only_file(full: str) -> bool:
        """Released by the DMS: Current_ReadOnly / Obsolete_ReadOnly, the read-only flag, or a folder the DMS
        keeps. A file that is not there (a record pointing at an older place) is never ours to edit either."""
        try:
            flagged = files.is_read_only(full)
        except OSError:
            return True
        return (flagged or os.path.basename(os.path.dirname(full)) in WORKFLOW_FOLDERS[2:]
                or holds_share_log(full) or in_shared_folder(full) or in_hr_archive(full))

    def checkout_state(full: str, user: User, data: dict | None = None) -> dict | None:
        """What the page shows on the row: who has the document out for editing, and, for this person's own copy,
        the address to open it in SharePoint."""
        root = s.repository_root
        reg = checkout.read(root) if data is None else data
        entry = reg.get(checkout.key_of(root, full)) or reg.get(checkout.key_of(root, full, user.email))
        if not entry:
            return None
        own = (entry.get("by") or "").lower() == user.email
        return {"by": entry.get("by"), "mine": own, "edit": bool(entry.get("edit")),
                "url": entry.get("url") if own else None, "utc": entry.get("utc")}

    def checkout_return(entry: dict, *, bring_back: bool = True) -> None:
        """The person is done (or the time ran out): what they changed comes back to the file server, and the copy,
        with the permission on it, goes away. A document only looked at brings nothing back."""
        root, path = s.repository_root, entry.get("path") or ""
        key = entry.get("key") or checkout.key_of(root, path, "" if entry.get("edit") else (entry.get("by") or ""))
        name = entry.get("name") or os.path.basename(path)
        try:
            if bring_back and entry.get("edit") and files.is_file(path) and not read_only_file(path):
                data = sp().review_get(document_id=key, name=name)
                if data:
                    with open(path, "wb") as f:
                        f.write(data)
                    logger.info("%s came back from SharePoint as %s left it (%d bytes)", path, entry.get("by"), len(data))
        except Exception as e:  # noqa: BLE001 - the copy must go away even when nothing came back
            logger.warning("%s did not come back from SharePoint: %s", path, e)
            sp_error(f"Editing copy of {name} (back)", e)
        finally:
            try:
                sp().review_done(document_id=key)
            except Exception as e:  # noqa: BLE001
                logger.info("Editing copy of %s not removed: %s", name, e)
            checkout.drop(root, key)
            if entry.get("edit"):
                drop_reading_copies(path)       # what people were reading is a revision behind now

    def drop_reading_copies(path: str) -> None:
        """The reading copies of a document that has just changed. A copy made to read is a picture of the
        document as it was; once the file on the server is newer, that picture is a revision behind, and the
        next View must make it again rather than show what was there before."""
        same = os.path.normcase(os.path.normpath(path or ""))
        for e in list(checkout.read(s.repository_root).values()):
            if e.get("edit") or os.path.normcase(os.path.normpath(e.get("path") or "")) != same:
                continue
            try:
                sp().review_done(document_id=e.get("key") or "")
            except Exception as ex:  # noqa: BLE001 - the entry goes either way: the copy expires on its own
                logger.info("Reading copy of %s not removed: %s", e.get("name"), ex)
            checkout.drop(s.repository_root, e.get("key") or "")

    def checkout_sweep() -> None:
        """Anything forgotten in SharePoint longer than DMS_CHECKOUT_HOURS comes back by itself: no document
        stays out for ever. Before that: a document whose editor has closed it comes back at once."""
        if not review_on():
            return
        for entry in checkout.due(s.repository_root, s.checkout_hours, s.view_minutes / 60):
            checkout_return(entry)
        finished_editing()

    def finished_editing() -> None:
        """"Done editing" without being pressed. Office for the web holds a lock on the copy while someone has
        it open and lets it go a few minutes after they close it, so an editing copy that is no longer locked
        and was changed is work that is finished: it comes back to the file server and the copy goes away.
        A copy that was opened and not changed is left alone - the person may still be reading it."""
        changed = getattr(sp(), "review_lock", None)
        if not changed:
            return
        for entry in list(checkout.read(s.repository_root).values()):
            if not entry.get("edit") or not entry.get("name"):
                continue
            try:
                lock = sp().review_lock(document_id=entry.get("key") or "", name=entry["name"])
                if not lock or lock.get("locked"):
                    continue                                   # still open in Office: leave them to it
                if not _edited_since(entry, lock.get("modified")):
                    continue                                   # opened and not changed: nothing to bring back
                logger.info("%s was closed in SharePoint by %s: bringing it back", entry.get("path"), entry.get("by"))
                checkout_return(entry)
            except Exception as e:  # noqa: BLE001 - one copy never stops the sweep
                logger.info("Could not tell whether %s is still open: %s", entry.get("name"), e)

    def _edited_since(entry: dict, modified: str | None) -> bool:
        """Was the copy written after it was made? SharePoint keeps the time it was last written; the entry
        keeps the time the DMS put it there."""
        try:
            put = datetime.fromisoformat((entry.get("utc") or "").replace("Z", "+00:00"))
            last = datetime.fromisoformat((modified or "").replace("Z", "+00:00"))
        except ValueError:
            return False
        return last > put + timedelta(seconds=5)

    @app.post("/api/files/checkout")
    def take_out(req: CheckoutRequest, user: User = Depends(current_user)):
        """Open this file in SharePoint, with the person's own Microsoft account: the DMS (the only account with
        rights on the file server) puts a copy there and gives that one person edit, or read only when the
        document is released. A released (read-only) document is never opened for editing."""
        if not review_on():
            raise HTTPException(503, "Opening a document in SharePoint is not set up here")
        full = files.resolve(s.repository_root, req.path)
        if not files.is_file(full):
            raise HTTPException(404, "File not found")
        if not may_read(user, full):
            raise HTTPException(403, "You do not have access to this file")
        checkout_sweep()
        edit = bool(req.edit)
        reg = find_registered(full, register_index())
        if edit and (doc_locked(reg) or (read_only_file(full) and not doc_in_work(reg))) \
                and not editable_in_approval(user, full, reg):
            raise HTTPException(403, "This document is released by the DMS (read only): it can be viewed, not edited")
        if edit and not may_change(user, full, reg):
            raise HTTPException(403, "You do not have permission to change this file")
        if edit and doc_in_work(reg) and files.is_read_only(full):
            from .file_service import _set_read_only
            _set_read_only(full, False)        # it came back from an approval: its owner edits it again
        held = checkout.of(s.repository_root, full)
        if held and (held.get("by") or "").lower() != user.email:
            raise HTTPException(409, f"{held.get('by')} has this document out for editing")
        mine = held if held and edit else checkout.of(s.repository_root, full, user.email)
        key = checkout.key_of(s.repository_root, full, "" if edit else user.email)
        lib = getattr(sp(), "library_of", lambda _: "")(key)
        # a copy to read that is not a PDF was made under an older rule (a spreadsheet used to go up as it is,
        # and Excel lets a reader type into it): it is made again as a PDF
        flat = not edit and full.lower().endswith(tuple(getattr(sp(), "AS_PDF", ()))) and not (
            (mine or {}).get("name") or "").lower().endswith(".pdf")
        # a copy to read that was made before the document last changed shows the revision before it
        if mine and not edit and not flat:
            try:
                put = datetime.fromisoformat((mine.get("utc") or "").replace("Z", "+00:00")).timestamp()
                flat = os.path.getmtime(full) > put + 5
            except (ValueError, OSError):
                pass
        # a copy made before the DMS knew which library it belongs in is made again, in the right one
        if mine and bool(mine.get("edit")) == edit and mine.get("library") == lib and not flat:
            return {"path": full, "url": mine.get("url"), "edit": bool(mine.get("edit")), "by": mine.get("by")}
        try:
            # only to be read: it goes up as a PDF, so there is nothing to type into even by mistake
            put = sp().review_put(local_path=full, document_id=key, edit=edit, as_pdf=not edit)
            link = share_link(key, put["name"], [user.email], edit=edit, subject=os.path.basename(full))
        except Exception as e:  # noqa: BLE001
            sp_error(f"Editing copy of {os.path.basename(full)}", e)
            raise HTTPException(502, f"The document could not be opened in SharePoint: {e}") from None
        entry = checkout.add(s.repository_root, full, by=user.email, name=put["name"],
                             url=link or put["url"], edit=edit, library=lib)
        log(user, "checkout" if edit else "view-sharepoint", full)
        return {"path": full, "url": entry["url"], "edit": edit, "by": entry["by"]}

    def pdf_of(full: str, who: str = "") -> bytes:
        """The document as a PDF, made by SharePoint and fetched back, with the copy removed at once. This is
        how a reader sees a document, and how a format nothing here can read still reaches the company's AI."""
        if not review_on():
            return b""
        key = "pdf-" + checkout.key_of(s.repository_root, full, who or "dms")[5:]
        try:
            put = sp().review_put(local_path=full, document_id=key, edit=False, as_pdf=True)
            return sp().review_get(document_id=key, name=put["name"]) or b""
        finally:
            try:
                sp().review_done(document_id=key)
            except Exception as e:  # noqa: BLE001
                logger.info("Reading copy of %s not removed: %s", os.path.basename(full), e)

    from . import markdown as _markdown
    _markdown.PDF_OF[0] = pdf_of          # a .doc, a .ppt: laid out by SharePoint, read from the pages

    # A page served into a sandbox has no account of its own: it cannot send the person's sign-in, and the
    # DMS would refuse it if it could, because a page that arrives from a shared folder is not trusted to act
    # as whoever opens it. So the DMS hands the page a key when it opens it: good for a few hours, for that
    # one folder, for reading only, and in the name of the person who opened the page - their AD rights are
    # checked again on every call. The page reads it from its own address (?t=...).
    KPI_KEYS: dict[str, tuple[str, str, float]] = {}

    # The same idea for the company's AI: a ticket in the name of the person who asked. The RAG indexes
    # what it is about to answer from (just in time), and it must see exactly what that person may see -
    # not what a service account may. The ticket says who asked, is good for a few hours, reads only, and
    # the AD rights of that person are asked again on every file, every call.
    AI_TICKETS: dict[str, tuple[str, float]] = {}

    def ai_ticket(email: str) -> str:
        import secrets
        now = time.time()
        for k, (_e, until) in list(AI_TICKETS.items()):
            if until < now:
                AI_TICKETS.pop(k, None)
        token = secrets.token_urlsafe(24)
        AI_TICKETS[token] = (email, now + s.page_key_hours * 3600)
        return token

    def ai_ticket_user(token: str) -> str:
        """Whose ticket this is. Expired or unknown: nothing, and the caller is told to ask for a new one."""
        email, until = AI_TICKETS.get((token or "").strip(), ("", 0.0))
        if not email or until < time.time():
            raise HTTPException(403, "This indexing ticket has expired or is not known. Ask the DMS for a "
                                     "new one (/api/ai/index-ticket), from the person who is asking.")
        return email

    def kpi_key(folder: str, email: str) -> str:
        import secrets
        now = time.time()
        for k, (_f, _e, until) in list(KPI_KEYS.items()):
            if until < now:
                KPI_KEYS.pop(k, None)
        key = secrets.token_urlsafe(24)
        KPI_KEYS[key] = (os.path.normcase(os.path.normpath(folder)), email, now + s.page_key_hours * 3600)
        return key

    def kpi_scope(token: str, path: str) -> str:
        """The file that key opens, or a refusal. The key names a folder; nothing outside it is reachable,
        and the person it was given to must still be allowed to see the file."""
        folder, email, until = KPI_KEYS.get(token or "", ("", "", 0.0))
        if not folder or until < time.time():
            raise HTTPException(403, "This page's key has expired: open the page again from the DMS")
        full = files.resolve(s.repository_root, path or folder)
        here = os.path.normcase(os.path.normpath(full))
        if here != folder and not here.startswith(folder + os.sep):
            raise HTTPException(403, "This page may only read the folder it was opened from")
        if not os.path.exists(files.extended(full)):
            # Windows answers "no access" for a path that is not there at all, and the page then shows the
            # person a permissions message about a file nobody has. Say what is true instead.
            raise HTTPException(404, f"{os.path.basename(full) or full} is not there: this page asked for "
                                     f"{full}")
        if security.may_see(email, full) is False:
            raise HTTPException(403, "You do not have access to this file")
        return full

    OPEN_TO_THE_PAGE = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"}

    @app.post("/api/kpi/open")
    def kpi_open(req: KpiOpen, user: User = Depends(current_user)):
        """Where to send this person to make a KPI, or to change one. The page asks for this rather than
        building the address itself: the folder is checked here - that it is a KPIs folder of the skeleton,
        and that this person may add to it - so a folder named in a browser grants nothing (DMS-005)."""
        full = files.resolve(s.repository_root, req.folder)
        kpis = files.kpis_folder(s.repository_root, full)
        if not kpis:
            raise HTTPException(400, "This is not a KPIs folder")
        if not may_add(user, kpis):
            raise HTTPException(403, "You do not have permission to add a KPI here")
        if not s.kpi_builder_url:
            raise HTTPException(503, "WidgetBuilder is not set up here (DMS_WIDGET_BUILDER_URL)")
        from urllib.parse import quote as _q, urlencode
        here = os.path.normcase(os.path.normpath(full))
        kpi = req.kpi or ("" if here == os.path.normcase(os.path.normpath(kpis)) else os.path.basename(full))
        parts = rel_parts(kpis)
        args = {"mode": "edit" if kpi else "create", "folder": kpis, "folderId": kpis,
                "owner": parts[1] if len(parts) > 1 else "", "user": user.email,
                "dms": s.page_url or "", "api": "/api/kpi"}
        if kpi:
            args["kpi"] = kpi
        url = s.kpi_builder_url + ("&" if "?" in s.kpi_builder_url else "?") + urlencode(args)
        log(user, "kpi", f"{'edit' if kpi else 'new'} KPI in {kpis}" + (f" ({kpi})" if kpi else ""))
        return {"url": url, "folder": kpis, "kpi": kpi, "mode": args["mode"]}

    @app.options("/api/kpi/{rest:path}")
    def kpi_preflight(rest: str):
        """A page that sends a header of its own (Accept, a language) makes the browser ask permission first.
        Unanswered, that question is the end of the call - whatever the DMS would have said to the call
        itself."""
        from fastapi.responses import Response
        return Response(status_code=204, headers={**OPEN_TO_THE_PAGE,
                                                  "Access-Control-Allow-Methods": "GET, OPTIONS",
                                                  "Access-Control-Allow-Headers": "*",
                                                  "Access-Control-Max-Age": "600"})

    # ---- the machine API: a caller that is an application, not a person --------------------------------
    # A browser signs in with Windows and sees what AD lets that person see. An application has no sign-in
    # and no AD rights: it is given a key, and the key is an identity - a name, what it may read, and a line
    # in the log for every call it makes. The key never appears in the log or in an answer.

    def api_caller(request: Request, scope: str | tuple[str, ...]) -> dict:
        from . import apikeys
        sent = (request.headers.get("X-DMS-Api-Key") or "").strip()
        if not sent:
            auth = (request.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                sent = auth[7:].strip()
        who = apikeys.caller(s.api_keys, sent)
        if not who:
            logger.info("machine API refused: %s %s (no key, or one the DMS does not know)",
                        request.method, request.url.path)
            raise HTTPException(401, "This call needs the key of an application known to the DMS "
                                     "(X-DMS-Api-Key). Ask IT for one.")
        wanted = (scope,) if isinstance(scope, str) else tuple(scope)
        if not any(x in who["scopes"] for x in wanted):
            raise HTTPException(403, f"{who['name']} may not read {' or '.join(wanted)}")
        if not who.get("as"):
            raise HTTPException(403, f"{who['name']} names no AD account to act as. An application is not a "
                                     f"super user: the DMS answers it only what that account may see, so a "
                                     f"key without one is told nothing. Add it to the key's line in .env.")
        return who

    def api_reader(request: Request, scope: str | tuple[str, ...], ticket: str = "") -> dict:
        """Who is asking: an application with its own key and its own AD account, or the company's AI with
        a ticket in the name of the person it is about to answer. A ticket carries that person, and every
        folder and every file is then measured against their AD rights - which is the whole point of it."""
        sent = (ticket or request.headers.get("X-DMS-Index-Ticket") or "").strip()
        if not sent:
            return api_caller(request, scope)
        email = ai_ticket_user(sent)
        logger.info("indexing ticket of %s: %s %s", email, request.method, request.url.path)
        from . import apikeys
        return {"name": f"the AI for {email}", "scopes": list(apikeys.SCOPES), "as": email, "for": email}

    def stamp(path: str) -> dict:
        """When a file last changed, how big it is, and a tag that changes only when it does. An index that
        keeps these skips what it has already read, which is most of a repository on most runs."""
        try:
            st = os.stat(path)
        except OSError:
            return {"size": 0, "modifiedUtc": "", "etag": ""}
        when = datetime.fromtimestamp(st.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tag = hashlib.sha1(f"{os.path.normcase(path)}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:16]
        return {"size": st.st_size, "modifiedUtc": when, "etag": f'"{tag}"'}

    def fetch_url(path: str, ticket: str = "") -> str:
        """Where the AI fetches that file from: the DMS itself. It never needs an account on the file
        server, and the rights of whoever the ticket names are asked again when it calls."""
        from urllib.parse import quote as _q
        if not path:
            return ""
        base = (s.page_url.split("/dms/")[0] if s.page_url else "").rstrip("/")
        return (f"{base}/api/v1/file?path={_q(path)}" + (f"&ticket={_q(ticket)}" if ticket else ""))

    def api_may_see(who: dict, path: str) -> bool:
        """What this caller's AD account may see - the same question the DMS asks of a person, asked of the
        account the application acts as. None means the question cannot be answered here (not a domain
        machine), and then it is let through, as everywhere else in the DMS."""
        return security.may_see(who.get("as") or "", path) is not False

    @app.get("/api/v1/customers")
    def api_customers(request: Request, q: str = "", with_projects: bool = False,
                      ticket: str = Query("", description="An indexing ticket (/api/ai/index-ticket): the "
                                                          "answer is then what that person may see")):
        """The customers the DMS knows: what is under the customers folder of the repository, by name.

        For an application, not for a person - see /api/customers for the signed-in page. The skeleton that
        new customers are cut from is not one of them."""
        from fastapi.responses import JSONResponse
        who = api_reader(request, ("customers", "kpi"), ticket)
        base = customers_root()
        out = []
        try:
            with os.scandir(base) as it:
                for e in it:
                    if not e.is_dir() or is_skeleton(e.name) or e.name.startswith("."):
                        continue
                    if not api_may_see(who, e.path):      # AD decides, for an application as for a person
                        continue
                    if q and q.lower() not in e.name.lower():
                        continue
                    kpis = os.path.join(e.path, "KPIs")
                    item = {"name": e.name, "path": e.path, "kpis": kpis, "kpisExists": os.path.isdir(kpis)}
                    if with_projects:
                        item["products"] = sorted(
                            p.name for p in os.scandir(os.path.join(e.path, *blueprint.PRODUCTS))
                            if p.is_dir()) if os.path.isdir(os.path.join(e.path, *blueprint.PRODUCTS)) else []
                    out.append(item)
        except OSError as e:
            raise HTTPException(503, f"The repository could not be read: {e}") from None
        out.sort(key=lambda x: x["name"].lower())
        log_line = f"api {who['name']} GET /api/v1/customers -> {len(out)}"
        logger.info(log_line)
        return JSONResponse({"customers": out, "count": len(out)},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/departments")
    def api_departments(request: Request, q: str = "",
                        ticket: str = Query("", description="An indexing ticket (/api/ai/index-ticket): the "
                                                            "answer is then what that person may see")):
        """The departments of the company: the folders under General, with the name the page shows and the
        KPIs folder of each.

        For an application, not for a person. AD decides here as everywhere: a department the key's account
        may not see is not in the answer."""
        from fastapi.responses import JSONResponse
        who = api_reader(request, ("customers", "kpi"), ticket)
        out = []
        base = os.path.join(s.repository_root, "01_General")
        try:
            with os.scandir(base) as it:
                for e in sorted(it, key=lambda x: x.name.lower()):
                    if not e.is_dir() or e.name.startswith(".") or e.name in WORKFLOW_FOLDERS:
                        continue
                    if not api_may_see(who, e.path):
                        continue
                    d = blueprint.describe(["01_General", e.name]) or {}
                    if q and q.lower() not in f"{e.name} {d.get('en') or ''} {d.get('he') or ''}".lower():
                        continue
                    kpis = os.path.join(e.path, "KPIs")
                    out.append({"name": d.get("en") or e.name, "folderName": e.name, "he": d.get("he") or "",
                                "path": e.path, "kpis": kpis, "kpisExists": os.path.isdir(kpis)})
        except OSError as e:
            raise HTTPException(503, f"The repository could not be read: {e}") from None
        logger.info("api %s GET /api/v1/departments -> %d", who["name"], len(out))
        return JSONResponse({"departments": out, "count": len(out)}, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/documents")
    def api_documents(request: Request, customer: str = "", q: str = "", since: str = "",
                      with_markdown: bool = True, with_obsolete: bool = False):
        """Every approved document the DMS holds, with the file that is in force and the Markdown beside it.

        This is what the company's AI reads from: it asks the DMS which documents are approved and where
        their files are, instead of being pointed at a folder and left to guess what in it is current. A
        revision that has been replaced is not here; nor is anything still in work."""
        from fastapi.responses import JSONResponse
        from . import file_service
        who = api_caller(request, "documents")
        approved = s.choices["Approved_ReadOnly"]
        out, missing = [], 0
        for d in sp().documents():
            state = d.get("lifecycleStatus") or ""
            # The revision in force is the file in Current_ReadOnly, not the state of the record: a document
            # whose next revision is being written is still approved, and the DMS says so everywhere else.
            # A document only in work has no revision in force, and is not one of these.
            if not (d.get("currentUncPath") or ""):
                continue
            path = file_service.find_file(s.repository_root, d.get("currentUncPath"))
            if not path:
                missing += 1
                continue
            if not api_may_see(who, path):                # the account it acts as, folder by folder
                continue
            parts = rel_parts(path)
            of_customer = parts[1] if len(parts) > 2 and parts[0].lower() == s.customers_folder.lower() else ""
            if customer and of_customer.lower() != customer.lower():
                continue
            title = d.get("title") or os.path.splitext(os.path.basename(path))[0]
            if q and q.lower() not in f"{title} {d.get('documentId') or ''} {os.path.basename(path)}".lower():
                continue
            approved_utc = (d.get("lastApprovedUtc") or "")
            if since and approved_utc and approved_utc < since:
                continue
            item = {"documentId": d.get("documentId") or "", "title": title,
                    "revision": d.get("currentRevision") or "", "type": d.get("documentType") or "",
                    "area": d.get("documentArea") or "", "owner": d.get("ownerEmail") or "",
                    "customer": of_customer,
                    "status": approved,
                    "nextRevision": d.get("draftRevision") if state != approved else "",
                    "approvedUtc": approved_utc,
                    "path": path, "sha256": d.get("currentSHA256") or "",
                    "folder": os.path.dirname(path)}
            if with_markdown:
                md = markdown.path_for(path, existing=True)
                item["markdown"] = md if md and files.is_file(md) else ""
            out.append(item)
        # The superseded revisions, for a RAG index that is asked what a document said before it was
        # changed. They carry needsModify: only somebody with Modify on the folder the document lives in
        # may be answered from them, which is the rule the DMS itself follows on its own page.
        obsolete = []
        if with_obsolete:
            for d in list(out):
                folder = os.path.join(d["folder"], "..", files.OBSOLETE)
                folder = os.path.normpath(folder)
                if not os.path.isdir(folder) or not api_may_see(who, folder):
                    continue
                for e in sorted(os.scandir(folder), key=lambda x: x.name.lower()):
                    if not e.is_file() or markdown.is_beside(e.path):
                        continue
                    rev = files.parse_revision(e.name)[1]
                    md = markdown.path_for(e.path, existing=True) if with_markdown else None
                    obsolete.append({"documentId": d["documentId"], "title": d["title"],
                                     "revision": f"{rev:02d}" if rev is not None else "",
                                     "type": d["type"], "area": d["area"], "customer": d["customer"],
                                     "status": "Obsolete_ReadOnly", "inForce": False,
                                     "needsModify": os.path.dirname(folder),
                                     "supersededBy": d["revision"], "path": e.path,
                                     "folder": folder, "markdown": md if md and files.is_file(md) else ""})
        out.sort(key=lambda x: (x["customer"].lower(), x["title"].lower()))
        logger.info("api %s GET /api/v1/documents -> %d, %d with no file, %d superseded",
                    who["name"], len(out), missing, len(obsolete))
        return JSONResponse({"documents": out, "count": len(out), "withoutFile": missing,
                             **({"obsolete": obsolete, "obsoleteCount": len(obsolete)} if with_obsolete else {})},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/search")
    def api_search(request: Request, q: str = Query(..., min_length=2),
                   scope: str = Query("all", description="all | customer | project | document | file | quick"),
                   customer: str | None = Query(None, description="Search inside one customer's folder"),
                   limit: int | None = Query(None, ge=1, le=500),
                   ticket: str = Query("", description="An indexing ticket (/api/ai/index-ticket): the answer "
                                                       "is then what that person may see")):
        """Search the repository for an application, or for the company's AI in the name of a person.

        The same search the page does - customers, folders, registered documents and file names - answered
        for the AD account behind the call: the key's own account, or, with a ticket, the person who asked.
        Nothing is in the answer that that account may not see."""
        from fastapi.responses import JSONResponse
        who = api_reader(request, "documents", ticket)
        found = search(q=q, scope=scope, customer=customer, limit=limit, user=api_user(who))
        logger.info("api %s GET /api/v1/search %r -> %d", who["name"], q, len(found))
        return JSONResponse(found, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/structure")
    def api_structure(request: Request, q: str = "",
                      ticket: str = Query("", description="An indexing ticket (/api/ai/index-ticket): the "
                                                          "answer is then what that person may see")):
        """Where documents live: the departments of the company and the customers, in one answer.

        Each carries its folder and its KPIs folder (and whether that folder has been made yet), so an
        application knows where it may publish and an index knows what it is walking. AD decides here as
        everywhere: what the account behind the call may not see is not in the answer."""
        from fastapi.responses import JSONResponse
        import json as _json
        who = api_reader(request, ("customers", "kpi", "documents"), ticket)
        departments = _json.loads(bytes(api_departments(request, q=q, ticket=ticket).body))
        customers = _json.loads(bytes(api_customers(request, q=q, ticket=ticket).body))
        logger.info("api %s GET /api/v1/structure -> %d department(s), %d customer(s)", who["name"],
                    departments.get("count", 0), customers.get("count", 0))
        return JSONResponse({"departments": departments.get("departments", []),
                             "customers": customers.get("customers", []),
                             "counts": {"departments": departments.get("count", 0),
                                        "customers": customers.get("count", 0)}},
                            headers={"Cache-Control": "no-store"})

    # ---- the employee files, for HRPortal -------------------------------------------------------------
    SYNEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

    def synel_id(value: str) -> str:
        """An employee's Synel id as a folder name: letters, digits, - and _, leading zeros kept, and never
        the skeleton's own name. A name, a path or a dot is not an id and never becomes a folder."""
        one = (value or "").strip()
        if not SYNEL_ID.match(one) or is_employee_skeleton(one):
            raise HTTPException(400, f"{value!r} is not a Synel employee id")
        return one

    @app.get("/api/v1/employees/folders")
    def api_employee_folders(request: Request,
                             ticket: str = Query("", description="An indexing ticket, instead of a key")):
        """The employee files the DMS holds, by Synel id. The skeleton is not one of them.

        For HRPortal: it asks after each Synel sync which files exist, and reports a folder that matches no
        employee to HR rather than touching it. AD decides here as everywhere - an account that may not read
        the Employees folder is told nothing."""
        from fastapi.responses import JSONResponse
        who = api_reader(request, ("employees", "documents"), ticket)
        base = employees_root()
        if not os.path.isdir(base):
            return JSONResponse({"folder": base, "exists": False, "employees": [], "skeleton": None},
                                headers={"Cache-Control": "no-store"})
        if not api_may_see(who, base):
            raise HTTPException(403, "That account may not read the employee files")
        found, shape = [], None
        with os.scandir(base) as it:
            for e in sorted(it, key=lambda x: x.name.lower()):
                if not e.is_dir() or e.name.startswith("."):
                    continue
                if is_employee_skeleton(e.name):
                    shape = e.name
                    continue
                if api_may_see(who, e.path):
                    found.append(e.name)
        logger.info("api %s GET /api/v1/employees/folders -> %d", who["name"], len(found))
        _shape, shape_folders = employee_shape()
        return JSONResponse({"folder": base, "exists": True, "employees": found, "skeleton": shape,
                             "structure": ["\\".join(r) for r in shape_folders]},
                            headers={"Cache-Control": "no-store"})

    def employee_shape() -> tuple[str, list[tuple[str, ...]]]:
        """The folders every employee file must have: the skeleton's, or the blueprint's where there is no
        skeleton on the file server. Workflow folders are never part of it - the DMS makes those itself."""
        from . import skeleton as _skeleton
        shape = _skeleton.find(s.repository_root, s.employees_folder, s.employee_skeleton,
                               _skeleton.EMPLOYEE_LOOKS_LIKE)
        if shape:
            return shape, _skeleton.folders_of(shape)
        return "", [tuple(rel) for rel in blueprint.leaves(blueprint.EMPLOYEE)]

    def employee_missing(here: str, shape_folders: list[tuple[str, ...]]) -> list[str]:
        """What this employee file has not got of the shape, as paths relative to it, parents first."""
        return ["\\".join(rel) for rel in shape_folders if not os.path.isdir(os.path.join(here, *rel))]

    @app.get("/api/v1/employees/{employee}/folder")
    def api_employee_folder(request: Request, employee: str,
                            ticket: str = Query("", description="An indexing ticket, instead of a key")):
        """Whether this employee has a file in the DMS, and where it is.

        A file that is there but empty answers exists=true - which the released-documents list cannot say,
        and is what HRPortal needs to know before onboarding. A file that is not there is answered 200 with
        exists=false, never 404: a 404 means to HRPortal that this DMS does not have the endpoint at all."""
        from fastapi.responses import JSONResponse
        who = api_reader(request, ("employees", "documents"), ticket)
        one = synel_id(employee)
        base = employees_root()
        if os.path.isdir(base) and not api_may_see(who, base):
            raise HTTPException(403, "That account may not read the employee files")
        here = os.path.join(base, one)
        there = os.path.isdir(here)
        if not there and os.path.isdir(os.path.join(hr_obsolete_root(), one)):
            # Moved to the archive when they left. Not 404: that would read as "this DMS has no employees".
            return JSONResponse({"synelEmployeeId": one, "exists": False, "obsolete": True, "folder": "",
                                 "structure": [], "missing": [], "complete": False},
                                headers={"Cache-Control": "no-store"})
        shape, shape_folders = employee_shape()
        missing = employee_missing(here, shape_folders) if there else ["\\".join(r) for r in shape_folders]
        return JSONResponse({"synelEmployeeId": one, "exists": there, "folder": here if there else "",
                             "skeleton": os.path.basename(shape) if shape else None,
                             "structure": ["\\".join(r) for r in shape_folders],
                             "missing": missing, "complete": there and not missing},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/employees/{employee}/folder", status_code=201)
    def api_make_employee_folder(request: Request, employee: str):
        """Make this employee's file, cut from the employee skeleton: its folders and the AD permissions on
        them, and no documents. Asking twice is not an error - the second time answers 200 and changes
        nothing, which is what a job that runs every fifteen minutes needs."""
        from fastapi.responses import JSONResponse
        from . import skeleton as _skeleton
        who = api_caller(request, "employees")
        one = synel_id(employee)
        base = employees_root()
        if not os.path.isdir(base):
            raise HTTPException(409, f"There is no employee folder on this DMS yet ({base}). Run "
                                     f"scripts\\New-DmsFileServerTree.ps1 on the server to make the "
                                     f"blueprint folders, or make {base} by hand.")
        here = os.path.join(base, one)
        gone = os.path.join(hr_obsolete_root(), one)
        if not os.path.isdir(here) and os.path.isdir(gone):
            # A rehire: the file is in the obsolete tree, with everything that was ever filed in it. It
            # comes back as it is - nothing is cut afresh, nothing of theirs is lost - and the skeleton's
            # permissions are put back on it, because the obsolete tree took them away.
            _skeleton.wait_for(gone)
            os.replace(gone, here)
            shape = _skeleton.find(s.repository_root, s.employees_folder, s.employee_skeleton,
                                   _skeleton.EMPLOYEE_LOOKS_LIKE)
            unprotect(here)
            if shape:
                import threading as _threading
                _threading.Thread(target=_skeleton.permissions, args=(shape, here), daemon=True,
                                  name="dms-employee").start()
            audit_hr(who, f"HR-{one}", f"Employee file restored from the archive: {here}")
            logger.info("api %s POST /api/v1/employees/%s/folder -> restored from obsolete", who["name"], one)
            return JSONResponse({"synelEmployeeId": one, "folder": here, "created": False, "added": 0,
                                 "complete": True, "how": "restored from obsolete"},
                                status_code=200, headers={"Cache-Control": "no-store"})
        if os.path.isdir(here):
            # It is there: bring it up to the shape. A folder added to the skeleton after the file was cut
            # (a new kind of HR document) is otherwise missing from every file made before it, and HRPortal
            # would have nowhere to file that document. The permissions come with it, as at the cut.
            shape, shape_folders = employee_shape()
            missing = employee_missing(here, shape_folders)
            if not missing:
                return JSONResponse({"synelEmployeeId": one, "folder": here, "created": False, "added": 0,
                                     "complete": True, "how": "it was already there, with every folder of "
                                     f"{os.path.basename(shape) or 'the blueprint'}"},
                                    status_code=200, headers={"Cache-Control": "no-store"})
            if security.may_see(who.get("as") or "", here, security.WRITE) is False:
                raise HTTPException(403, f"{who['name']} acts as {who.get('as')}, who may not add to {here}")
            for rel in missing:
                os.makedirs(os.path.join(here, *rel.split("\\")), exist_ok=True)
            how = f"{len(missing)} folder(s) added from {os.path.basename(shape) or 'the blueprint'}: {', '.join(missing)}"
            if shape:
                import threading as _threading
                _threading.Thread(target=_skeleton.permissions, args=(shape, here), daemon=True,
                                  name="dms-employee").start()
                how += "; their permissions are being copied"
            logger.info("api %s POST /api/v1/employees/%s/folder -> %s", who["name"], one, how)
            try:
                sp().audit(document_id=f"HR-{one}", event=s.choices["PermissionChanged"], from_status="",
                           to_status="", actor=who.get("as") or who["name"],
                           details=f"Employee file brought up to the shape: {here} ({how})")
            except Exception as e:  # noqa: BLE001 - the folders are there; the audit is not worth failing it
                logger.info("the employee file of %s was not written to the Control Audit: %s", one, e)
            return JSONResponse({"synelEmployeeId": one, "folder": here, "created": False,
                                 "added": len(missing), "complete": True, "how": how},
                                status_code=200, headers={"Cache-Control": "no-store"})
        if security.may_see(who.get("as") or "", base, security.WRITE) is False:
            raise HTTPException(403, f"{who['name']} acts as {who.get('as')}, who may not add to {base}")
        shape = _skeleton.find(s.repository_root, s.employees_folder, s.employee_skeleton,
                               _skeleton.EMPLOYEE_LOOKS_LIKE)
        if shape:
            count, how = _skeleton.copy(shape, here)
            how = f"{count} folders from {os.path.basename(shape)}; {how}"
        else:
            # No skeleton on this file server: the blueprint still knows the shape, but the permissions
            # live on the folders and there is nothing to copy them from. Say so rather than pretend.
            made = blueprint.leaves(blueprint.EMPLOYEE)
            os.makedirs(here, exist_ok=True)
            for rel in made:
                os.makedirs(os.path.join(here, *rel), exist_ok=True)
            how = (f"{len(made)} folders from the blueprint; there is no {s.employee_skeleton} on the file "
                   f"server, so no permissions were copied")
        logger.info("api %s POST /api/v1/employees/%s/folder -> %s", who["name"], one, how)
        sp_log = f"{one}: {how}"
        try:
            sp().audit(document_id=f"HR-{one}", event=s.choices["PermissionChanged"], from_status="",
                       to_status="", actor=who.get("as") or who["name"],
                       details=f"Employee file made in the DMS: {here} ({how})")
        except Exception as e:  # noqa: BLE001 - the folder is made; the audit is not worth failing it
            logger.info("the employee file of %s was not written to the Control Audit: %s", one, e)
        logger.info("new-employee %s", sp_log)
        return JSONResponse({"synelEmployeeId": one, "folder": here, "created": True, "how": how},
                            status_code=201, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/employees/{employee}/folder/obsolete")
    def api_employee_folder_obsolete(request: Request, employee: str):
        """An employee has left: their file moves whole to the archive and becomes read only.

        Nothing is deleted, ever - an employee file is a record of the company's obligations as much as of
        the person. A rehire brings the same folder back (POST .../folder), with everything in it."""
        from fastapi.responses import JSONResponse
        who = api_caller(request, "employees")
        one = synel_id(employee)
        here = os.path.join(employees_root(), one)
        gone = os.path.join(hr_obsolete_root(), one)
        if not os.path.isdir(here):
            there = os.path.isdir(gone)
            return JSONResponse({"synelEmployeeId": one, "path": gone if there else "", "moved": False,
                                 "exists": there}, headers={"Cache-Control": "no-store"})
        if security.may_see(who.get("as") or "", employees_root(), security.WRITE) is False:
            raise HTTPException(403, f"{who['name']} acts as {who.get('as')}, who may not change the employee files")
        moved = move_to_archive(here, gone, who, f"HR-{one}", "Employee file moved to the archive")
        logger.info("api %s POST /api/v1/employees/%s/folder/obsolete -> %s", who["name"], one, moved)
        return JSONResponse({"synelEmployeeId": one, "path": gone, "moved": True, "exists": True},
                            headers={"Cache-Control": "no-store"})

    # ---- the candidate folders, for HRPortal ----------------------------------------------------------
    # A candidate is not an employee yet: no Synel number, so no employee file. Their CV came FROM them and
    # must not sit in HR\Shared, whose files are shared OUT by link. On the day they are hired what was
    # filed here moves into their employee file; rejected, the folder is archived whole.
    CANDIDATE_ID = re.compile(r"^CAND-[0-9]{4,8}$")

    def candidate_id(value: str) -> str:
        one = (value or "").strip()
        if not CANDIDATE_ID.match(one) or is_candidate_skeleton(one):
            raise HTTPException(400, f"{value!r} is not a candidate number (CAND-0001)")
        return one

    def released_in(folder: str) -> list[dict]:
        """The documents of that folder whose revision is released - what HRPortal may act on. A draft or
        one still waiting for an approver is not in the answer: it is not approved yet."""
        out, key = [], os.path.normcase(folder) + os.sep
        for d in sp().documents():
            if d.get("lifecycleStatus") != s.choices["Approved_ReadOnly"]:
                continue
            current = d.get("currentUncPath") or ""
            if not current or not os.path.normcase(current).startswith(key):
                continue
            out.append({"documentId": d.get("documentId") or "", "revision": d.get("currentRevision") or "",
                        "title": d.get("title") or os.path.basename(current),
                        "releasedAt": d.get("modified") or "", "file": current})
        return sorted(out, key=lambda x: x["documentId"])

    @app.get("/api/v1/candidates/{candidate}/folder")
    def api_candidate_folder(request: Request, candidate: str,
                             ticket: str = Query("", description="An indexing ticket, instead of a key")):
        """Whether this candidate has a folder, and what is released in each part of it.

        HRPortal opens "Start evaluation" when 01_CV holds a released document, and "Approve hiring" when
        03_Approval does. A folder that is not there is 200 with exists=false, never 404."""
        from fastapi.responses import JSONResponse
        who = api_reader(request, ("employees", "documents"), ticket)
        one = candidate_id(candidate)
        base = candidates_root()
        if os.path.isdir(base) and not api_may_see(who, base):
            raise HTTPException(403, "That account may not read the candidate folders")
        here = os.path.join(base, one)
        there = os.path.isdir(here)
        shape, shape_folders = candidate_shape()
        parts = [r[0] for r in shape_folders if len(r) == 1]
        released = {name: (released_in(os.path.join(here, name)) if there else []) for name in parts}
        if not there and os.path.isdir(os.path.join(candidates_obsolete_root(), one)):
            return JSONResponse({"candidateId": one, "exists": False, "obsolete": True, "folder": "",
                                 "released": released}, headers={"Cache-Control": "no-store"})
        return JSONResponse({"candidateId": one, "exists": there, "folder": here if there else "",
                             "skeleton": os.path.basename(shape) if shape else None,
                             "structure": ["\\".join(r) for r in shape_folders], "released": released},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/candidates/{candidate}/folder", status_code=201)
    def api_make_candidate_folder(request: Request, candidate: str):
        """Make this candidate's folder, cut from the candidate skeleton: its folders and the AD
        permissions on them, and no documents. Asking twice answers 200 and changes nothing."""
        from fastapi.responses import JSONResponse
        from . import skeleton as _skeleton
        who = api_caller(request, "employees")
        one = candidate_id(candidate)
        base = candidates_root()
        if not os.path.isdir(base):
            raise HTTPException(409, f"There is no candidates folder on this DMS yet ({base}). Run "
                                     f"scripts\\New-DmsFileServerTree.ps1 on the server to make the "
                                     f"blueprint folders, or make {base} by hand.")
        here = os.path.join(base, one)
        if os.path.isdir(here):
            return JSONResponse({"candidateId": one, "folder": here, "created": False,
                                 "how": "it was already there"}, status_code=200,
                                headers={"Cache-Control": "no-store"})
        if security.may_see(who.get("as") or "", base, security.WRITE) is False:
            raise HTTPException(403, f"{who['name']} acts as {who.get('as')}, who may not add to {base}")
        shape = _skeleton.find(s.repository_root, s.candidates_folder, s.candidate_skeleton,
                               _skeleton.CANDIDATE_LOOKS_LIKE)
        if shape:
            count, how = _skeleton.copy(shape, here)
            how = f"{count} folders from {os.path.basename(shape)}; {how}"
        else:
            made = blueprint.leaves(blueprint.CANDIDATE)
            os.makedirs(here, exist_ok=True)
            for rel in made:
                os.makedirs(os.path.join(here, *rel), exist_ok=True)
            how = (f"{len(made)} folders from the blueprint; there is no {s.candidate_skeleton} on the file "
                   f"server, so no permissions were copied")
        audit_hr(who, f"HR-{one}", f"Candidate folder made in the DMS: {here} ({how})")
        logger.info("api %s POST /api/v1/candidates/%s/folder -> %s", who["name"], one, how)
        return JSONResponse({"candidateId": one, "folder": here, "created": True, "how": how},
                            status_code=201, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/candidates/{candidate}/hire")
    def api_candidate_hired(request: Request, candidate: str, req: HireRequest):
        r"""The candidate was hired: what was filed about them becomes part of their employee file.

        Every document moves into Employees\<SynelId>\02_Employment - the files themselves, their
        workflow folders and their records, which are corrected so the register follows - and the emptied
        candidate folder goes to the archive. Asked again it moves nothing and says so."""
        from fastapi.responses import JSONResponse
        who = api_caller(request, "employees")
        one = candidate_id(candidate)
        synel = synel_id(req.synelEmployeeId)
        here = os.path.join(candidates_root(), one)
        employee = os.path.join(employees_root(), synel, "02_Employment")
        if not os.path.isdir(os.path.join(employees_root(), synel)):
            raise HTTPException(409, f"There is no employee file for {synel} yet: ask for it first "
                                     f"(POST /api/v1/employees/{synel}/folder)")
        if not os.path.isdir(here):
            return JSONResponse({"candidateId": one, "synelEmployeeId": synel, "moved": 0, "to": employee,
                                 "exists": False}, headers={"Cache-Control": "no-store"})
        if security.may_see(who.get("as") or "", employees_root(), security.WRITE) is False:
            raise HTTPException(403, f"{who['name']} acts as {who.get('as')}, who may not change the employee files")
        os.makedirs(employee, exist_ok=True)
        moved = move_tree_contents(here, employee)
        if moved:
            register_follows(here, employee)
        gone = os.path.join(candidates_obsolete_root(), one)
        move_to_archive(here, gone, who, f"HR-{one}",
                        f"Candidate hired as {synel}: {moved} item(s) moved to {employee}")
        logger.info("api %s POST /api/v1/candidates/%s/hire -> %d item(s) to %s", who["name"], one, moved, employee)
        return JSONResponse({"candidateId": one, "synelEmployeeId": synel, "moved": moved, "to": employee,
                             "exists": True}, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/candidates/{candidate}/folder/obsolete")
    def api_candidate_folder_obsolete(request: Request, candidate: str):
        """Rejected, or the hiring was cancelled: the folder moves whole to the archive, read only. It is
        deleted only by the retention job, and only when HR has set a retention period."""
        from fastapi.responses import JSONResponse
        who = api_caller(request, "employees")
        one = candidate_id(candidate)
        here = os.path.join(candidates_root(), one)
        gone = os.path.join(candidates_obsolete_root(), one)
        if not os.path.isdir(here):
            there = os.path.isdir(gone)
            return JSONResponse({"candidateId": one, "path": gone if there else "", "moved": False,
                                 "exists": there}, headers={"Cache-Control": "no-store"})
        if security.may_see(who.get("as") or "", candidates_root(), security.WRITE) is False:
            raise HTTPException(403, f"{who['name']} acts as {who.get('as')}, who may not change the candidate folders")
        move_to_archive(here, gone, who, f"HR-{one}", "Candidate folder moved to the archive")
        logger.info("api %s POST /api/v1/candidates/%s/folder/obsolete", who["name"], one)
        return JSONResponse({"candidateId": one, "path": gone, "moved": True, "exists": True},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/file")
    def api_file(request: Request, path: str,
                 markdown_only: bool = Query(False, alias="markdown",
                                             description="The Markdown written beside the document, rather "
                                                         "than the document itself"),
                 ticket: str = Query("", description="An indexing ticket (/api/ai/index-ticket)")):
        """One released file, served by the DMS itself - the content, not a path on the file server.

        This is how the company's AI reads a document without an account on the file server: it asks for the
        file, and the DMS answers only if the AD account behind the call may see it - the key's own account,
        or, with a ticket, the person who asked. Only what is released (Current_ReadOnly) is served, so an
        index built from this holds the revisions in force and nothing in work.
        """
        from fastapi.responses import Response
        who = api_reader(request, "documents", ticket)
        full = files.resolve(s.repository_root, path)
        if not files.is_file(full):
            raise HTTPException(404, "There is no such file")
        if os.path.basename(os.path.dirname(full)).lower() != "current_readonly":
            raise HTTPException(403, "Only released files are served here (Current_ReadOnly)")
        if not api_may_see(who, full):
            raise HTTPException(403, "That account may not see this file")
        if markdown_only:
            md = markdown.path_for(full, existing=True)
            if not md:
                raise HTTPException(404, "There is no Markdown beside this file")
            full = md
        from urllib.parse import quote as _q
        mark = stamp(full)
        if (request.headers.get("if-none-match") or "").strip() == mark["etag"]:
            return Response(status_code=304)      # the index has this one already: nothing is read or sent
        logger.info("api %s GET /api/v1/file %s", who["name"], full)
        with open(full, "rb") as fh:
            body = fh.read()
        kind = "text/markdown; charset=utf-8" if full.lower().endswith(".md") else "application/octet-stream"
        return Response(body, media_type=kind, headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{_q(os.path.basename(full))}",
            "ETag": mark["etag"], "Last-Modified": mark["modifiedUtc"],
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @app.get("/api/ai/index-ticket")
    def ai_index_ticket(request: Request, user: User = Depends(current_user)):
        """A ticket the company's AI uses to index what this person may read, just before it answers them.

        The RAG is given it by the page when the person asks AI Insights, and calls
        /api/v1/approved-documents with it. Everything it gets back is filtered by that person's own AD
        rights, file by file - an application key names a service account and would answer the same list to
        everybody, which is exactly what must not happen here."""
        token = ai_ticket(user.email)
        base = str(request.base_url).rstrip("/")
        log(user, "ai-ticket", f"indexing ticket for {user.email}")
        # Whose ticket it is stays here, in the DMS. The AI is given a ticket and nothing else: it cannot
        # read the person out of it, cannot name another one, and cannot keep a list of who asked what.
        return {"ticket": token, "hours": s.page_key_hours,
                "documents": f"{base}/api/v1/approved-documents?ticket={token}",
                "search": f"{base}/api/v1/search?ticket={token}&q=",
                "header": "X-DMS-Index-Ticket"}

    @app.get("/api/v1/approved-documents")
    def api_approved_documents(request: Request, customer: str = "", q: str = "",
                               ticket: str = Query("", description="An indexing ticket (/api/ai/index-ticket): "
                                                                   "the answer is then what that person may "
                                                                   "see, not what a service account may"),
                               since: str = Query("", description="Only files changed after this moment "
                                                                  "(2026-11-15T08:00:00Z): what an index "
                                                                  "needs on a second run"),
                               inline: bool = Query(False, description="Carry the Markdown itself in the "
                                                                       "answer, so an index needs no second "
                                                                       "call per document (a few KB each, "
                                                                       "and a budget it stops at)"),
                               budget: int = Query(2_000_000, ge=1000, le=20_000_000,
                                                   description="How many characters of Markdown this answer "
                                                               "may carry with inline=true"),
                               all: bool = Query(False, description="Also the released files that have no "
                                                                    "Markdown of their own (a drawing, a picture)"),
                               readable: bool = Query(False, description="Only documents with text in them - "
                                                                          "an index built on an LLM has "
                                                                          "nothing to do with a drawing's "
                                                                          "card"),
                               format: str = Query("json", pattern="^(json|ndjson)$",
                                                   description="ndjson streams one document per line, so a "
                                                               "repository of thousands is read as it is "
                                                               "built, at a flat memory cost on both sides"),
                               obsolete: bool = Query(False, description="Also the superseded revisions in "
                                                                         "the Obsolete_ReadOnly folders, with "
                                                                         "the Markdown beside each. They carry "
                                                                         "inForce false and needsModify: only "
                                                                         "somebody with Modify on that folder "
                                                                         "may be answered from them, which is "
                                                                         "what a question about what a "
                                                                         "document said before needs"),
                               manifest: bool = Query(False, description="Only the shape of the answer - how "
                                                                         "many documents, how many bytes, "
                                                                         "and the tag of the whole set - so "
                                                                         "an index knows in one cheap call "
                                                                         "whether anything changed")):
        """The Markdown of every approved document, as it lies in the Current_ReadOnly folders.

        Four things per file: the document's id, its name, its revision and where the Markdown is. This is
        the AI's list - it reads these files - so it is taken from the folders themselves and not only from
        the register: a document released by hand is in Current_ReadOnly with its Markdown beside it, and the
        AI should read that too. What the register knows fills in the id and the revision; what it does not
        know is read from the Markdown's own first lines, which the DMS wrote when it made the file."""
        from fastapi.responses import JSONResponse
        who = api_reader(request, "documents", ticket)
        known = {}
        for d in sp().documents():
            for key in ("currentUncPath", "workingUncPath"):
                p = d.get(key)
                if p:
                    known[os.path.normcase(os.path.normpath(p))] = d
        out, seen = [], set()
        want = ("current_readonly", "obsolete_readonly") if obsolete else ("current_readonly",)
        for folder, dirs, names in os.walk(s.repository_root):
            if os.path.basename(folder).lower() not in want:
                dirs[:] = [x for x in dirs if not x.startswith(".")]
                continue
            superseded = os.path.basename(folder).lower() == "obsolete_readonly"
            if not api_may_see(who, folder):              # the account the application acts as, folder first
                continue
            # One entry per released file, each with the Markdown that was written for it. Two documents
            # can share a folder and a base name (Procedure.docx and Procedure.xlsx), so they are listed by
            # the file and not by the name without the extension - otherwise one of them is left out. A
            # released file that has no Markdown (a drawing, a picture, a page) is still in Current_ReadOnly
            # and still the RAG's to know about: it says there is no Markdown rather than leaving it out.
            pairs = []            # (the released file, its Markdown) - either one can be missing
            taken = set()
            for name in sorted(n for n in names if not n.lower().endswith(".md")):
                its_md = markdown.path_for(os.path.join(folder, name), existing=True) or ""
                if its_md:
                    taken.add(os.path.normcase(its_md))
                pairs.append((name, its_md))
            # a Markdown with no document beside it: one written by hand, or whose file was removed
            pairs += [("", os.path.join(folder, n)) for n in sorted(n for n in names
                                                                    if n.lower().endswith(".md")
                                                                    and os.path.normcase(os.path.join(folder, n))
                                                                    not in taken)]
            for name, md in pairs:
                full = os.path.join(folder, name) if name else ""
                if not api_may_see(who, full or md):
                    continue
                key = os.path.normcase(os.path.normpath(full or md))
                if key in seen:
                    continue
                seen.add(key)
                base_name = os.path.splitext(name or os.path.basename(md))[0]
                d = known.get(key) or {}
                head = markdown.heading_of(md) if md else {}   # what the DMS wrote at the top of the file
                parts = rel_parts(md or full)
                of_customer = parts[1] if len(parts) > 2 and parts[0].lower() == s.customers_folder.lower() else ""
                if customer and of_customer.lower() != customer.lower():
                    continue
                group = ([name] if name else []) + ([os.path.basename(md)] if md else [])
                item = {"DocID": d.get("documentId") or head.get("Document ID") or "",
                        "DocName": d.get("title") or head.get("title") or base_name,
                        "DocRev": d.get("currentRevision") or head.get("Revision") or "",
                        "DocDMSpath": md,
                        # the released file itself, beside its Markdown: its name, where it is, how big
                        "DocFile": full,
                        "DocFileName": name,
                        "files": [{"name": n, "path": os.path.join(folder, n),
                                   "size": os.path.getsize(os.path.join(folder, n))
                                   if os.path.isfile(os.path.join(folder, n)) else 0} for n in group],
                        "folder": folder, "customer": of_customer,
                        "hasMarkdown": bool(md),
                        # A card stands for a file with no text in it (a drawing, a scan): the AI can name
                        # the document but there is nothing to read, so an index built on text skips it.
                        "readable": bool(md) and not str(head.get("Content", "")).startswith("not readable")}
                if superseded:
                    # A revision that is no longer in force. It is in the answer so that "what did this say
                    # before it was changed" can be answered at all; whether it may be used is the asking
                    # person's Modify on the folder the document lives in, named here so an index can tell.
                    item.update(inForce=False, needsModify=os.path.dirname(folder),
                                DocRev=item["DocRev"] or (f"{files.parse_revision(name)[1]:02d}"
                                                          if name and files.parse_revision(name)[1] is not None
                                                          else ""))
                    if ticket and not files.may_see_obsolete(os.path.dirname(folder),
                                                             lambda f, a="modify": security.may_see(
                                                                 who.get("as") or "", f, a) is not False):
                        continue                  # asked for a person: not theirs unless they have Modify
                # What an index needs to do its work without a second call: where to fetch each file from
                # (the DMS, with the same ticket), when it last changed, and a stamp that changes only when
                # the file does - so a run that has seen it already can skip it.
                item.update(stamp(full if name else md), url=fetch_url(full if name else md, ticket),
                            markdownUrl=fetch_url(md, ticket) if md else "")
                if since and item["modifiedUtc"] and item["modifiedUtc"] <= since:
                    continue          # an index asks for what changed since its last run, not for everything
                if not md and not all:
                    continue          # the RAG reads the Markdown: a file without one is asked for by all=true
                if readable and not item["readable"]:
                    continue          # text only, for an index that can do nothing with a card
                if q and q.lower() not in f"{item['DocID']} {item['DocName']} {item['DocFileName']}".lower():
                    continue
                out.append(item)
        out.sort(key=lambda x: (x["DocID"], x["DocName"].lower()))

        # The whole set in one tag: an index asks for it, keeps it, and sends it back as If-None-Match.
        # Nothing has changed means 304 and nothing read - which is most runs, on most days.
        fingerprint = hashlib.sha1("|".join(f"{x['DocDMSpath'] or x['DocFile']}:{x['etag']}"
                                            for x in out).encode()).hexdigest()[:20]
        tag = f'"set-{fingerprint}"'
        if (request.headers.get("if-none-match") or "").strip() == tag:
            logger.info("api %s GET /api/v1/approved-documents -> 304 (%d unchanged)", who["name"], len(out))
            return Response(status_code=304, headers={"ETag": tag})
        counted = sum(x["size"] for x in out)
        head = {"ETag": tag, "Cache-Control": "no-store",
                "X-DMS-Documents": str(len(out)), "X-DMS-Bytes": str(counted)}
        if manifest:
            newest = max((x["modifiedUtc"] for x in out), default="")
            logger.info("api %s GET /api/v1/approved-documents (manifest) -> %d", who["name"], len(out))
            return JSONResponse({"count": len(out), "bytes": counted, "etag": tag, "newestUtc": newest,
                                 "since": since}, headers=head)

        def read_markdown(item: dict) -> str:
            try:
                with open(item["DocDMSpath"], encoding="utf-8", errors="replace") as fh:
                    return fh.read(budget)
            except OSError as e:
                logger.info("inline markdown of %s: %s", item["DocDMSpath"], e)
                return ""

        if format == "ndjson":
            # One document per line, written as it is read: the first line reaches the index in
            # milliseconds whether there are ten documents or ten thousand, and neither side ever holds
            # the whole repository in memory.
            def lines():
                import json as _json
                for item in out:
                    if inline and item.get("DocDMSpath"):
                        item = {**item, "markdown": read_markdown(item)}
                    yield _json.dumps(item, ensure_ascii=False) + "\n"
            logger.info("api %s GET /api/v1/approved-documents (ndjson) -> %d", who["name"], len(out))
            return StreamingResponse(lines(), media_type="application/x-ndjson", headers=head)

        if inline:
            # The Markdown is what the AI reads - a few KB of text per document, against megabytes for the
            # document itself. Carrying it here saves a call per document and means nothing downloads the
            # binaries at all. It stops at the budget and says so, rather than building an answer nobody
            # can hold.
            left = budget
            for item in out:
                if not item.get("DocDMSpath") or left <= 0:
                    item["markdownTruncated"] = bool(item.get("DocDMSpath"))
                    continue
                try:
                    with open(item["DocDMSpath"], encoding="utf-8", errors="replace") as fh:
                        text = fh.read(left + 1)
                except OSError as e:
                    logger.info("inline markdown of %s: %s", item["DocDMSpath"], e)
                    continue
                item["markdown"] = text[:left]
                item["markdownTruncated"] = len(text) > left
                left -= len(item["markdown"])
        logger.info("api %s GET /api/v1/approved-documents -> %d", who["name"], len(out))
        return JSONResponse({"documents": out, "count": len(out)}, headers=head)

    def api_user(who: dict) -> User:
        """The AD account an application acts as, as a user of the DMS. Everything it does is then asked of
        AD exactly as it is asked of a person: a key is a name and an account, never a super user."""
        account = (who.get("as") or "").strip()
        ad = None
        try:
            from .security import AdUser
            ad = AdUser.get(account)
        except Exception as e:  # noqa: BLE001 - not a domain machine (a playground): AD cannot be asked here
            logger.info("the AD rights of %s could not be read: %s", account, e)
        return User(email=account.lower(), name=who.get("name") or account, ad=ad)

    def kpis_of(department: str = "", customer: str = "") -> str:
        """The KPIs folder of a department (or of a customer), by name. The name is matched as it is written
        on the file server, as the page shows it in English, or in Hebrew - "Supply chain", "Supply_chain"
        and "שרשרת אספקה" are one department, and the caller should not have to know which spelling the
        folder uses."""
        want = re.sub(r"[\s_]+", " ", (department or customer).strip()).lower()
        if not want:
            raise HTTPException(400, "Name the department (or the customer) whose KPIs these are")
        base = os.path.join(s.repository_root, "01_General") if department else customers_root()
        try:
            names = sorted(e.name for e in os.scandir(base) if e.is_dir() and not e.name.startswith("."))
        except OSError as e:
            raise HTTPException(503, f"The repository could not be read: {e}") from None
        for name in names:
            d = blueprint.describe((["01_General"] if department else [s.customers_folder]) + [name]) or {}
            spellings = {re.sub(r"[\s_]+", " ", x).strip().lower()
                         for x in (name, d.get("en") or "", d.get("he") or "") if x}
            if want in spellings:
                if customer and is_skeleton(name):
                    raise HTTPException(400, f"{name} is the shape new customers are cut from, not a customer")
                return os.path.join(base, name, "KPIs")
        raise HTTPException(404, f"There is no {'department' if department else 'customer'} called "
                                 f"{department or customer!r}. /api/v1/departments and /api/v1/customers list them.")

    @app.post("/api/v1/kpi/publish", status_code=201)
    def api_kpi_publish(request: Request, department: str = Form("", description="The department these KPIs belong to"),
                        customer: str = Form("", description="...or the customer"),
                        kpi: str = Form("", description="The KPI's name; taken from the file names when it is not given"),
                        folder: str = Form("", description="A path instead of a name, from /api/v1/departments"),
                        files_in: list[UploadFile] = File(..., alias="files")):
        """The WidgetBuilder publishes one KPI of one department: its page and the data behind it, together.

            POST /api/v1/kpi/publish   department=Production  kpi=Yield
                                       files=@Yield.html  files=@Yield.json

        What it makes, under that department's KPIs folder:

            KPIs\\Yield\\Yield.html                      the page, writable - the next build replaces it
            KPIs\\Yield\\Current_ReadOnly\\Yield.json    the data, released: read only, in the register

        One KPI, one folder named after it, made on the first publish - and the KPIs folder itself made if
        the department has none yet. A page named dashboard_<something>.html is the department's dashboard
        rather than one KPI: it stays at the root of KPIs and its data is released into the KPIs folder's
        own Current_ReadOnly, which is where a dashboard layout belongs.

        The application acts as its AD account: that account needs Modify there, as a person would."""
        from fastapi.responses import JSONResponse
        who = api_caller(request, "kpi")
        actor = api_user(who)
        if sum(1 for x in (department, customer, folder) if x.strip()) != 1:
            raise HTTPException(400, "Name one of department, customer or folder")
        target = files.resolve(s.repository_root, folder) if folder.strip() else kpis_of(department, customer)
        if not files.kpis_folder(s.repository_root, target):
            raise HTTPException(400, "This is not a KPIs folder of the blueprint. /api/v1/departments and "
                                     "/api/v1/customers give the ones this account may see.")
        # The KPI's own folder, named by the caller or by the files themselves. A dashboard belongs to the
        # department and not to one KPI, so it is published into the KPIs folder itself.
        dash = any(files.is_dashboard(f.filename or "") for f in files_in)
        name = (kpi or "").strip() or ("" if dash else os.path.splitext(
            os.path.basename((next((f.filename for f in files_in
                                    if (f.filename or "").lower().endswith((".html", ".htm"))),
                                   files_in[0].filename) or "").replace("\\", "/")))[0])
        if name:
            try:
                target = os.path.join(target, files.valid_name(name))
            except files.PathNotAllowed as e:
                raise HTTPException(400, str(e)) from None
        made = []
        for folder_now in [p for p in (os.path.dirname(target), target) if not os.path.isdir(p)]:
            # The blueprint says a KPIs folder belongs in every department, and one KPI is one folder: the
            # first publish makes them rather than asking for twenty folders by hand.
            parent = os.path.dirname(folder_now)
            if not os.path.isdir(parent):
                raise HTTPException(404, f"{parent} is not there")
            if not may_write(actor, parent):
                raise HTTPException(403, f"{who['name']} acts as {who['as']}, and AD gives that account no "
                                         f"Modify on {parent}.")
            os.makedirs(folder_now, exist_ok=True)
            made.append(folder_now)
        if not may_write(actor, target):
            raise HTTPException(403, f"{who['name']} acts as {who['as']}, and AD gives that account no "
                                     f"Modify on {target}.")
        done, failed = [], []
        for one in files_in:
            try:
                done.append(upload(folder=target, file=one, overwrite=True, noWorkflow=False,
                                   dropped=False, user=actor))
            except HTTPException as e:
                failed.append({"name": one.filename, "error": e.detail})
        logger.info("api %s POST /api/v1/kpi/publish %s -> %d saved, %d failed%s",
                    who["name"], target, len(done), len(failed),
                    f", made {', '.join(made)}" if made else "")
        if failed and not done:
            raise HTTPException(409, "; ".join(f"{f['name']}: {f['error']}" for f in failed))
        return JSONResponse({"folder": target, "kpi": name, "created": made, "saved": done, "failed": failed},
                            status_code=201, headers={"Cache-Control": "no-store"})

    @app.get("/api/kpi/ping")
    def kpi_ping():
        """Can a page reach the DMS at all? This one answers without a key and without a sign-in, so it says
        which of the two is in the way: open it in the browser (/api/kpi/ping). A sign-in prompt or 401 means
        IIS is still asking for one on /api/kpi (scripts/Set-DmsKpiKeyAccess.ps1); an answer means the way is
        open and anything still failing is the key or the address."""
        from fastapi.responses import JSONResponse
        return JSONResponse({"ok": True, "version": version, "sandbox": s.page_sandbox,
                             "keys": len(KPI_KEYS)}, headers=OPEN_TO_THE_PAGE)

    @app.get("/api/kpi/files")
    def kpi_files(t: str, path: str = ""):
        """What is in the folder this page was opened from (and in the folders under it): name, size, when it
        was last written. The page asks for this instead of the DMS's own folder API, which answers only to a
        signed-in browser."""
        from fastapi.responses import JSONResponse
        full = kpi_scope(t, path)
        if not os.path.isdir(full):
            raise HTTPException(404, "Folder not found")
        folders, inside = [], []
        with os.scandir(full) as it:
            for e in it:
                try:
                    st = e.stat()
                except OSError:
                    continue
                item = {"name": e.name, "path": e.path, "folder": e.is_dir(),
                        "size": 0 if e.is_dir() else st.st_size,
                        "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat()}
                (folders if e.is_dir() else inside).append(item)
        for lst in (folders, inside):
            lst.sort(key=lambda x: x["name"].lower())
        # Folders and files apart, as the DMS's own folder call answers: a page written against that reads
        # this without being rewritten.
        return JSONResponse({"path": full, "parent": os.path.dirname(full), "folders": folders,
                             "files": inside}, headers=OPEN_TO_THE_PAGE)

    @app.get("/api/kpi/file")
    def kpi_file(t: str, path: str):
        """One file of that folder, as it is on disk. Reading only: there is no way back through this key."""
        from fastapi.responses import Response
        full = kpi_scope(t, path)
        if not files.is_file(full):
            raise HTTPException(404, "File not found")
        with open(files.extended(full), "rb") as f:
            body = f.read(s.max_upload_mb * 1024 * 1024)
        kind = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if full.lower().endswith((".md", ".txt", ".csv", ".json")):
            kind = {"md": "text/markdown", "txt": "text/plain", "csv": "text/csv",
                    "json": "application/json"}[full.rsplit(".", 1)[1].lower()] + "; charset=utf-8"
        return Response(body, media_type=kind, headers=OPEN_TO_THE_PAGE)

    @app.get("/api/kpi/data")
    def kpi_data(t: str, path: str):
        """A file of that folder as data a page can draw: a workbook as its sheets and rows, a JSON as what
        it says, anything else as its text. A browser cannot open an .xlsx by itself and the server may have
        no way out to fetch a library for it - the DMS reads workbooks anyway, for the AI."""
        from fastapi.responses import JSONResponse
        full = kpi_scope(t, path)
        if not files.is_file(full):
            raise HTTPException(404, "File not found")
        name = os.path.basename(full)
        if full.lower().endswith((".xlsx", ".xlsm", ".xls", ".csv")):
            from . import sheets
            try:
                return JSONResponse({"name": name, "kind": "sheets", "sheets": sheets.rows_of(full)},
                                    headers=OPEN_TO_THE_PAGE)
            except Exception as e:  # noqa: BLE001 - a workbook the DMS cannot open is said so, not a 500
                logger.info("%s was not read as a workbook: %s", full, e)
                raise HTTPException(415, f"This workbook could not be read here: {e}") from None
        with open(files.extended(full), "rb") as f:
            body = f.read(s.max_upload_mb * 1024 * 1024)
        text = body.decode("utf-8-sig", "replace")
        if full.lower().endswith(".json"):
            import json as _json
            try:
                return JSONResponse({"name": name, "kind": "json", "json": _json.loads(text)},
                                    headers=OPEN_TO_THE_PAGE)
            except ValueError as e:
                raise HTTPException(415, f"This file is not JSON: {e}") from None
        return JSONResponse({"name": name, "kind": "text", "text": text}, headers=OPEN_TO_THE_PAGE)

    @app.get("/api/files/dashboard")
    def dashboard(request: Request, path: str, t: str = "", user: User = Depends(current_user)):
        """An HTML page of the repository, served so that it runs in the browser - a dashboard, a report, a
        page somebody saved. It is served into a sandbox: the page may run its own scripts and draw itself,
        and it may not read the DMS's cookies or call the DMS as the person looking at it, because a page
        that arrives from a shared folder is not trusted with their account."""
        from fastapi.responses import Response
        full = files.resolve(s.repository_root, path)
        if not files.is_file(full) or not full.lower().endswith((".html", ".htm")):
            raise HTTPException(404, "Not an HTML page")
        if not may_read(user, full):
            raise HTTPException(403, "You do not have access to this file")
        # The page is sent to itself once, with its key in the address. A sandboxed page cannot send the
        # person's sign-in, so this is the only way it can read anything of the DMS - and all it can read is
        # the folder it lives in, for a few hours, in the name of whoever opened it.
        if not t:
            from urllib.parse import quote as _q
            # A page in a KPIs folder is given the whole of that folder: a KPI's page reads its own
            # Current_ReadOnly, and a dashboard reads the department's - which sits beside it, not under it.
            # Everything in there is released, approved material, and the person's AD rights are checked
            # again on every call; anywhere else the page is given its own folder and no more.
            scope = files.kpis_folder(s.repository_root, full) or os.path.dirname(full)
            return RedirectResponse(f"/api/files/dashboard?path={_q(path)}&t={kpi_key(scope, user.email)}")
        with open(files.extended(full), "rb") as f:
            body = f.read(s.max_upload_mb * 1024 * 1024)
        # A page written against the DMS's own addresses (/api/browse, /api/files/download) cannot reach them
        # from inside the sandbox: it has no sign-in to send. The DMS puts a few lines in front of the page
        # that send those calls to the key endpoints instead, so a page that was written for the DMS works
        # here without being rewritten. A page that already uses /api/kpi is left alone by it.
        body = BRIDGE.replace(b"__KEY__", t.encode()) + body
        log(user, "dashboard", full)
        rules = ("sandbox allow-scripts allow-popups allow-downloads allow-forms; " if s.page_sandbox else "")
        # The page may reach this server and nothing else: what it reads has no business leaving the company.
        # The DMS has to be named here, not written as 'self': in the sandbox the page's own origin is a
        # nameless one, so 'self' matches nothing at all - and every call it made was blocked before it left.
        home = str(request.base_url).rstrip("/")
        return Response(body, media_type="text/html; charset=utf-8", headers={
            "Content-Security-Policy": rules + f"default-src 'self' {home} data: blob: 'unsafe-inline' "
                                               f"'unsafe-eval'; connect-src 'self' {home}",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @app.get("/dms/page-test")
    def page_test(request: Request, t: str = "", user: User = Depends(current_user)):
        """A page of the DMS's own, served exactly as any HTML in the repository is: into the sandbox, with a
        key in its address and the bridge in front of it. It then asks the DMS three things and says what came
        back. If this page works and yours does not, the fault is in the page; if this one fails, it says
        which of the three steps failed and that is the DMS's side to fix."""
        from fastapi.responses import Response
        if not t:
            from urllib.parse import quote as _q
            return RedirectResponse(f"/dms/page-test?t={_q(kpi_key(s.repository_root, user.email))}")
        body = BRIDGE.replace(b"__KEY__", t.encode()) + PAGE_TEST
        rules = ("sandbox allow-scripts allow-popups allow-downloads allow-forms; " if s.page_sandbox else "")
        home = str(request.base_url).rstrip("/")
        return Response(body, media_type="text/html; charset=utf-8", headers={
            "Content-Security-Policy": rules + f"default-src 'self' {home} data: blob: 'unsafe-inline' "
                                               f"'unsafe-eval'; connect-src 'self' {home}",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @app.get("/api/files/view-pdf")
    def view_pdf(path: str, user: User = Depends(current_user)):
        """The document as a PDF, served by the DMS itself. SharePoint turns it into one - nothing has to be
        installed on the server for that - but the copy is fetched and removed at once, so there is no copy
        left anywhere for a reader to annotate and save. Reading leaves nothing behind."""
        from fastapi.responses import Response
        full = files.resolve(s.repository_root, path)
        if not files.is_file(full):
            # The file moved since the row was drawn: an approval renames it (the draft mark goes, the
            # revision arrives) and takes it to Current_ReadOnly. Every other command follows it; View used
            # to answer "file not found" for a document that is right there under its approved name.
            from .file_service import find_file, to_root
            moved = find_file(s.repository_root, full)
            if not moved:
                # the name changed too (the draft mark goes, the revision arrives): the register knows the
                # file under the path the row was drawn from, and says where that document is now
                known = find_registered(full, register_index()) or {}
                for where in (known.get("currentUncPath"), known.get("workingUncPath")):
                    here = to_root(s.repository_root, where) if where else ""
                    if here and files.is_file(here):
                        moved = here
                        break
            if not moved:
                raise HTTPException(404, f"{os.path.basename(full)} is not there any more. Refresh the page "
                                         f"(the logo): the row was drawn before the file moved.")
            logger.info("view: %s was asked for, %s was read", full, moved)
            full = moved
        if not may_read(user, full):
            raise HTTPException(403, "You do not have access to this file")
        from urllib.parse import quote as _q
        ext = os.path.splitext(full)[1].lower()
        if ext in (".pdf", ".txt", ".csv", ".md", ".log", ".json", ".xml", ".htm", ".html",
                   ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".svg"):
            # Nothing to convert: a drawing, a scan, a note or a picture is already something to look at.
            # Asking SharePoint to make a PDF of it was how View failed on an installation where the
            # reading copy is not set up - for files that never needed it.
            kinds = {".pdf": "application/pdf", ".csv": "text/csv", ".json": "application/json",
                     ".xml": "application/xml", ".htm": "text/html", ".html": "text/html",
                     ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
                     ".bmp": "image/bmp", ".svg": "image/svg+xml"}
            kind = kinds.get(ext, "text/plain; charset=utf-8")
            if ext in (".htm", ".html", ".svg"):        # somebody else's markup is never run in our origin
                kind = "text/plain; charset=utf-8"
            log(user, "view", full)
            with open(full, "rb") as fh:
                body = fh.read()
            return Response(body, media_type=kind, headers={
                "Content-Disposition": f"inline; filename*=UTF-8''{_q(os.path.basename(full))}",
                "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})
        if not review_on():
            raise HTTPException(503, "Reading an Office document as a PDF needs the reading copy: name the "
                                     "library in DMS_REVIEW_LIBRARY (and DMS_REVIEW_SITE_URL where it is "
                                     "its own site). A PDF, a picture or a text file is read without it.")
        try:
            data = pdf_of(full, user.email)
        except Exception as e:  # noqa: BLE001
            sp_error(f"Reading copy of {os.path.basename(full)}", e)
            raise HTTPException(502, f"The document could not be prepared for reading: {e}") from None
        if not data:
            raise HTTPException(502, "The document came back empty")
        log(user, "view", full)
        name = os.path.splitext(os.path.basename(full))[0] + ".pdf"
        return Response(data, media_type="application/pdf",
                        headers={"Content-Disposition": f"inline; filename*=UTF-8''{_q(name)}"})

    @app.post("/api/files/checkin")
    def bring_back(req: CheckoutRequest, user: User = Depends(current_user)):
        """Done editing: the DMS writes what the person changed back to the file server and removes the copy."""
        if not review_on():
            raise HTTPException(503, "Opening a document in SharePoint is not set up here")
        full = files.resolve(s.repository_root, req.path)
        entry = checkout.of(s.repository_root, full) or checkout.of(s.repository_root, full, user.email)
        if not entry:
            return {"path": full, "out": False}
        if (entry.get("by") or "").lower() != user.email and not is_admin(user):
            raise HTTPException(403, f"{entry.get('by')} has this document out: only they (or a DMS super user) can bring it back")
        checkout_return(entry)
        log(user, "checkin", full)
        return {"path": full, "out": False, "saved": bool(entry.get("edit"))}

    def awaiting_approval(user: User) -> set[str]:
        """The files this person is asked to approve right now. A document sent to someone for approval is
        opened, read and (with DMS_SUBMITTED_EDITABLE) written through the DMS itself, by its own account:
        an approver needs no rights at all on the file server, and the DMS is the one that decides, from the
        approval state, not from NTFS. It ends when the approval does."""
        out: set[str] = set()
        if s.approvals != "page":
            return out
        by_doc, rules = events_by_doc(), {}
        for d in sp().documents():
            if d.get("lifecycleStatus") != s.choices["Submitted"]:
                continue
            st = approval_state(d, by_doc.get(d.get("documentId") or "", []), rules)
            if user.email not in st["pending"]:
                continue
            f = submitted_file(d)
            if f:
                out.add(os.path.normcase(os.path.normpath(f)))
        return out

    def may_read(user: User, full: str) -> bool:
        """AD says yes, or the DMS is asking this person to approve exactly this file."""
        return user.can(full) or os.path.normcase(os.path.normpath(full)) in awaiting_approval(user)

    def may_write(user: User, full: str) -> bool:
        return user.can(full, "write") or (s.submitted_editable
                                           and os.path.normcase(os.path.normpath(full)) in awaiting_approval(user))

    def _any_skeleton_beside(parent: str, made: str = "") -> str | None:
        """The skeleton a folder made here is cut from: any folder whose name ends in skeleton, however it
        was spelt. The folder just made is never its own shape."""
        from . import skeleton as _skeleton
        found = _skeleton.beside(parent)
        if found and made and os.path.normcase(found) == os.path.normcase(made):
            return None
        return found

    def no_folder_changes(full: str, user: User, what: str) -> None:
        """The folders are the company's structure, not one person's filing: below the roots they are
        renamed and removed by the account that maintains the structure (DMS_STRUCTURE_ADMINS) and by
        nobody else. Documents are untouched by this - people file, revise and remove their own work as
        before - and a folder may still be made where the DMS allows one."""
        if not os.path.isdir(full) or may_shape(user):
            return
        raise HTTPException(403, f"A folder is not {what} from here: the folders are the company's "
                                 f"structure, kept by the people who maintain it. Ask them, or file your "
                                 f"work in the folder that is there.")

    def may_shape(user: User) -> bool:
        """May this person change the structure itself - rename, delete or add a blueprint folder, file a
        document inside a shape? Only the accounts named in DMS_STRUCTURE_ADMINS, which is nobody unless
        somebody is named: while the DMS is being set up, one person holds the structure together."""
        return bool(s.structure_admins) and user.email.lower() in s.structure_admins

    def keeps_the_shape(user: User, what: str) -> bool:
        """May this person change the structure itself - a blueprint folder, a shape, the folders the DMS
        draws? Nobody can, normally: they are the company's shape, not one person's folder. While the DMS is
        being set up, DMS_ADMIN_EDITS_STRUCTURE lets a DMS super user do it, and every such change is
        written to Control Audit under the structure's own name. AD still decides whether they may touch
        the folder at all; this only lifts the DMS's own refusal."""
        if not may_shape(user):
            return False
        try:
            sp().audit(document_id="STRUCTURE", event=s.choices["PermissionChanged"], from_status="",
                       to_status="", actor=user.email, details=what, source=s.choices["WorkflowService"])
        except Exception as e:  # noqa: BLE001 - the change is the point; the row is written where it can be
            logger.warning("the structure change was not written to the Control Audit: %s", e)
        return True

    def may_add(user: User, folder: str) -> bool:
        """May this person put a document in this folder? By default AD has to give them a write right there,
        like anywhere else. With DMS_ADD_WITH_DMS_RIGHTS=1 it is enough that AD lets them SEE the place: the
        file is written by the DMS account and never by the person, which is the point of the DMS standing
        between them and the file server (an approver has no rights there at all, and that is the policy).
        What may not be touched is decided by the DMS either way - a workflow folder, a blueprint folder, the
        company structure - and changing or removing something always asks for a write right."""
        if s.add_with_dms_rights:
            return may_read(user, folder) or may_write(user, folder)
        return may_write(user, folder)

    def listing_access(user: User):
        """What the folder listing asks: may they see it, and may they add something to it."""
        return lambda path, kind="read": may_add(user, path) if kind == "write" else user.can(path)

    def submitted_file(d: dict) -> str | None:
        """Where the file of a submitted document is now (its Submitted folder, else its working path)."""
        path = d.get("workingUncPath") or ""
        if not path:
            return None
        folder = os.path.dirname(path)
        in_sub = os.path.join(folder if os.path.basename(folder) != "Submitted" else os.path.dirname(folder), "Submitted", os.path.basename(path))
        return in_sub if files.is_file(in_sub) else path

    def file_sha(path: str | None) -> str:
        import hashlib
        try:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            return h.hexdigest().upper()
        except (OSError, TypeError):
            return "?"

    @app.post("/api/approvals/{item_id}")
    def decide(item_id: int, req: DecisionRequest, user: User = Depends(current_user)):
        """Approve or reject on the page (DMS_APPROVALS=page). A super user may decide any stage."""
        c = s.choices
        if s.approvals != "page":
            raise HTTPException(409, "Approvals are done in Teams (DC-P1)")
        d = sp().document(item_id)
        if d.get("lifecycleStatus") != c["Submitted"]:
            raise HTTPException(409, "The document is not waiting for approval")
        st = approval_state(d, events_by_doc().get(d.get("documentId") or "", []), {})
        if not st["rule"]:
            raise HTTPException(409, "No active Approver Matrix rule for this document type")
        su = user.email not in st["pending"]
        if su and not is_admin(user):
            raise HTTPException(403, "You are not an approver of this stage")
        if not req.approve and not req.comment.strip():
            raise HTTPException(400, "Please write why the document is rejected")
        # A document somebody changed while it was being approved is not approved as it stands: what the
        # approvers wrote is theirs to propose, and the owner's to accept. It goes back with their remarks.
        # The copy in SharePoint is read now, at the decision itself: until this ran only drawing the approvals
        # page noticed a change, so an approver who edited and then approved from a page already open was not
        # caught - exactly the case this rule exists for.
        doc_now = d.get("documentId") or ""
        kept, file_now = review_ensure(d) or {}, submitted_file(d)
        # now=True: the approval itself always reads the copy, however recently a listing asked about it.
        # Throttling this would let somebody edit the document in SharePoint and approve it from a page
        # that was already open - the one case the rule exists for.
        pulled = bool(file_now and kept.get("name")
                      and review_pull(doc_now, kept["name"], file_now, by=user.email, doc_id=doc_now, now=True))
        events_now = events_by_doc().get(doc_now, [])
        submitted_at = next((e["utc"] for e in events_now if e["event"] == c["SubmittedEvent"]), "")
        changed = any((e.get("details") or "").startswith(CHANGED_IN_REVIEW) and (e.get("utc") or "") > submitted_at
                      for e in events_now)
        if req.approve and (changed or pulled):
            raise HTTPException(409, "The document was changed during the approval: it cannot be approved as it "
                                     "stands. Return it with remarks, and its owner submits the new version.")
        tag = f"Stage {st['stage']}" + (" (super user)" if su else "")
        sha = f" [file SHA-256 {file_sha(submitted_file(d))}]"    # the exact content this decision was made on
        doc_id = d.get("documentId") or f"ID {item_id}"
        left = [] if su else [p for p in st["pending"] if p != user.email]
        remarks = st.get("returned") or []
        back_to_owner = None                                    # the remarks of the whole review, when it ends returned
        if not req.approve and st["stage"] == 1 and not su and left:
            # stage 1: the review goes on - the others still add their remarks; the owner gets them all at the end
            sp().audit(document_id=doc_id, event=c["StatusChanged"], from_status=c["Submitted"], to_status=c["Submitted"],
                       actor=user.email, details=f"{RETURNED}{req.comment.strip()}{sha}")
        elif not req.approve:
            remarks = remarks + [{"by": user.email, "comment": req.comment.strip()}]
            back_to_owner = remarks
        else:
            if st["stage"] == 2:
                final = True
            else:                                               # stage 1 ends when nobody is left; then the final approver
                final = not left and not st.get("final")
            if not left and remarks and st["stage"] == 1 and not su:
                final = False                                   # someone returned it: back to the owner, not on
                back_to_owner = remarks
            if final:
                sp().update(item_id, {"LifecycleStatus": c["Approved_ReadOnly"], "LastApprovedUtc": datetime.now(timezone.utc).isoformat()})
            sp().audit(document_id=doc_id, event=c["ApprovedEvent"], from_status=c["Submitted"],
                       to_status=c["Approved_ReadOnly"] if final else c["Submitted"], actor=user.email,
                       details=tag + (f": {req.comment.strip()}" if req.comment.strip() else "") + sha)
        if back_to_owner is not None:                           # the owner reviews all the remarks and submits again
            summary = "; ".join(f"{r['by'].split('@')[0]}: {r['comment']}" for r in back_to_owner)
            one = len(back_to_owner) == 1 and back_to_owner[0]["by"] == user.email
            sp().update(item_id, {"LifecycleStatus": c["Working"]})
            sp().audit(document_id=doc_id, event=c["RejectedEvent"], from_status=c["Submitted"], to_status=c["Working"],
                       actor=user.email, details=(f"{tag}: {back_to_owner[0]['comment']}" if one
                                                  else f"{tag}: returned to the owner with remarks - {summary}") + sha)
            file_back(d, c["Working"])
        ended = back_to_owner is not None or sp().document(item_id).get("lifecycleStatus") == c["Approved_ReadOnly"]
        if ended:
            review_fetch(d)                                     # what the approvers left in SharePoint comes back
        if sp().document(item_id).get("lifecycleStatus") == c["Approved_ReadOnly"]:
            try:        # the file goes to Current_ReadOnly now, not at the next pass of the file service
                from . import file_service
                file_service.run_once(sp(), s, only=doc_id)
            except Exception as e:  # noqa: BLE001 - the approval stands either way; the next pass tries again
                logger.warning("%s was approved but not moved to Current_ReadOnly: %s", doc_id, e)
                sp_error(f"Releasing {doc_id}", e)
        log(user, "approve" if req.approve else "reject", f"{doc_id} {tag}")
        original = next((x["from"] for x in st.get("delegated") or [] if x["to"] == user.email), None)
        decision_row(d, user.email, st["stage"] or 1, "Approved" if req.approve else "Rejected", req.comment.strip(),
                     delegated_from=original, final=st["stage"] == 2)
        after = sp().document(item_id)
        if back_to_owner is not None:
            notify("rejected", after, [after.get("ownerEmail") or ""],
                   "; ".join(f"{r['by'].split('@')[0]}: {r['comment']}" for r in back_to_owner),
                   about=user.email)
        elif not req.approve:
            pass                                                # remarks kept; the owner is told when the review ends
        elif after.get("lifecycleStatus") == c["Approved_ReadOnly"]:
            notify("approved", after, [after.get("ownerEmail") or ""], about=user.email)
        elif st["stage"] == 1 and approval_state(after, events_by_doc().get(after.get("documentId") or "", []), {})["stage"] == 2:
            notify_stage(after)                                 # stage 1 complete: the final approver
        d = with_key(sp().document(item_id))
        if d["statusKey"] == "Submitted":
            d.update(approval_state(d, events_by_doc().get(d.get("documentId") or "", []), {}))
        return d

    @app.post("/api/approvals/{item_id}/delegate")
    def delegate(item_id: int, req: DelegateRequest, user: User = Depends(current_user)):
        """Pass a waiting approval to someone else for this cycle (the approver, or a super user for any waiting approver)."""
        c = s.choices
        if s.approvals != "page":
            raise HTTPException(409, "Approvals are done in Teams (DC-P1)")
        d = sp().document(item_id)
        if d.get("lifecycleStatus") != c["Submitted"]:
            raise HTTPException(409, "The document is not waiting for approval")
        st = approval_state(d, events_by_doc().get(d.get("documentId") or "", []), {})
        frm = (req.on_behalf or user.email).strip().lower()
        if frm != user.email and not is_admin(user):
            raise HTTPException(403, "You can only delegate your own approval")
        if frm not in st["pending"]:
            raise HTTPException(409, f"{frm} is not waiting to approve this document")
        to = clean_approvers([req.to])[0] if req.to else ""
        if not to or to == frm:
            raise HTTPException(400, "Choose another person")
        if to in st["pending"]:
            raise HTTPException(409, f"{to} is already an approver of this stage")
        if to == (d.get("ownerEmail") or "").lower():
            raise HTTPException(403, "The approval cannot be delegated to the person who wrote the document")
        refuse_blind_approvers(d, [to])                        # delegating is not a way past the AD groups
        doc_id = d.get("documentId") or f"ID {item_id}"
        until = valid_to(datetime.now().date())
        details = f"{DELEGATED}{frm} -> {to}" + f" (until {until:%d/%m/%Y})" \
            + (f": {req.comment.strip()}" if req.comment.strip() else "") \
            + (f" (by {user.email})" if user.email != frm else "")
        sp().audit(document_id=doc_id, event=c["PermissionChanged"], from_status=c["Submitted"], to_status=c["Submitted"],
                   actor=user.email, details=details)
        log(user, "delegate", f"{doc_id}: {frm} -> {to}")
        decision_row(d, frm, st["stage"] or 1, "Delegated", f"-> {to}" + (f": {req.comment.strip()}" if req.comment.strip() else ""),
                     final=st["stage"] == 2)
        try:                                                    # the Delegations list keeps the log too
            today = datetime.now().date()
            sp().log_delegation(title=f"{doc_id}: {frm} -> {to}", delegator=frm, delegate=to, approved_by=user.email,
                                reason=f"{doc_id} {d.get('title') or ''}" + (f": {req.comment.strip()}" if req.comment.strip() else ""),
                                valid_from=today.isoformat(), valid_to=valid_to(today).isoformat())
        except Exception as e:  # noqa: BLE001 - the delegation itself is done (Control Audit)
            logger.warning("delegation not logged in the Delegations list: %s", e)
            sp_error("Delegations row", e)
        notify("waiting", d, [to])
        d = with_key(sp().document(item_id))
        d.update(approval_state(d, events_by_doc().get(d.get("documentId") or "", []), {}))
        return d

    @app.get("/api/my-workflows")
    def my_workflows(everyone: bool = Query(False, description="Super users: everyone's workflows"),
                     user: User = Depends(current_user)):
        """Every document the user owns or registered/submitted, with its workflow status, the last
        decision and the full history from Control Audit."""
        c = s.choices
        rules: dict = {}
        by_doc: dict[str, list[dict]] = {}
        for e in sp().audit_events():
            by_doc.setdefault(e["documentId"] or "", []).append(e)
        items = []
        for d in sp().documents():
            if d.get("lifecycleStatus") == c["Archived"]:               # deleted in Working (kept for the audit)
                continue
            events = by_doc.get(d.get("documentId") or "", [])          # newest first
            asked = any(e["actor"] == user.email and e["event"] in (c["Created"], c["SubmittedEvent"]) for e in events)
            if not (everyone and is_admin(user)) and (d.get("ownerEmail") or "").lower() != user.email and not asked:
                continue
            doc = with_key(d)
            decision = next((e for e in events if e["event"] in (c["ApprovedEvent"], c["RejectedEvent"])), None)
            submitted = next((e for e in events if e["event"] == c["SubmittedEvent"]), None)
            if doc["statusKey"] == "Working" and decision and decision["event"] == c["RejectedEvent"]:
                doc["statusKey"] = "Rejected"                           # returned to the owner after a rejection
            if s.approvals == "page" and doc["statusKey"] == "Submitted":
                doc.update(approval_state(d, events, rules))
            doc["remarks"] = remarks_of(d.get("documentId") or "")     # what the approvers attached
            if doc["statusKey"] == "Submitted" and s.submitted_editable:
                f = submitted_file(d)
                doc["file"] = f or ""
                doc["editUri"] = files.open_uri(f, edit=True) if f else None
                doc["viewUri"] = files.open_uri(f) if f else None
            elif doc["statusKey"] in ("Working", "Rejected") and d.get("workingUncPath"):   # the owner edits (remarks)
                doc["file"] = d["workingUncPath"]
                doc["editUri"] = files.open_uri(d["workingUncPath"], edit=True)
                doc["viewUri"] = files.open_uri(d["workingUncPath"])
            elif doc["statusKey"] == "Approved_ReadOnly" and d.get("currentUncPath"):
                doc["file"] = d["currentUncPath"]
                doc["viewUri"] = files.open_uri(d["currentUncPath"])
            if doc.get("file"):
                from .file_service import find_file
                # the approved file has another name (approval drops _DRAFT and carries the revision), so a
                # working path that is gone is answered by the record's own approved path before giving up
                found = find_file(s.repository_root, doc["file"]) or find_file(s.repository_root, d.get("currentUncPath"))
                # the record names a file that is in none of the workflow folders of its place: the row says so
                # instead of offering a way in that leads nowhere
                doc["fileMissing"] = not found
                doc["file"] = found or doc["file"]
            if review_on() and doc.get("file"):
                # the approved document opens read only in SharePoint, like everywhere else: no rights needed.
                # The links to the file itself go with it: on the bridge SharePoint is the only way in, and a
                # file:// link is one Office refuses from the file server anyway.
                doc.pop("editUri", None), doc.pop("viewUri", None)
                doc.update(open_fields(doc["file"], user, doc))
            doc.update(submittedUtc=submitted["utc"] if submitted else None, decision=decision,
                       lastEvent=events[0] if events else None, history=list(reversed(events)))
            items.append(doc)
        items.sort(key=lambda x: (x["lastEvent"] or {}).get("utc") or x.get("modified") or "", reverse=True)
        summary = {k: sum(1 for i in items if i["statusKey"] == k) for k in ("Working", "Submitted", "Approved_ReadOnly", "Rejected")}
        return {"summary": summary, "items": items}

    @app.get("/api/my-workflows/waiting")
    def waiting_for_me(user: User = Depends(current_user)):
        """How many of this person's own documents are waiting for them: returned with remarks, or in work
        after a return. The page shows it on My workflows, the way approvals are counted."""
        c, by_doc, returned, submitted, working = s.choices, events_by_doc(), 0, 0, 0
        for d in sp().documents():
            if (d.get("ownerEmail") or "").lower() != user.email:
                continue
            status = d.get("lifecycleStatus")
            if status == c["Submitted"]:                          # in the pipeline: with its approvers
                submitted += 1
                continue
            if status != c["Working"]:                            # approved or archived: finished
                continue
            events = by_doc.get(d.get("documentId") or "", [])
            last = next((e for e in events if e["event"] in (c["ApprovedEvent"], c["RejectedEvent"])), None)
            if last and last["event"] == c["RejectedEvent"]:      # came back from an approval, not yet re-submitted
                returned += 1
            else:
                working += 1                                      # in work, never submitted yet
        return {"returned": returned, "submitted": submitted, "working": working,
                "open": returned + submitted + working}

    @app.post("/api/file-service/run")
    def file_service_run(user: User = Depends(current_user)):
        """Run the file moves now: every approved document goes to Current_ReadOnly in its own folder (the
        previous revision to Obsolete_ReadOnly), read only, with its SHA-256 in the record. A super user can
        run it whenever they like, also when the DMS does not run it on a timer (DMS_FILE_SERVICE_SECONDS)."""
        only_admin(user, "run the file service")
        from . import file_service
        r = file_service.run_once(sp(), s)
        log(user, "file-service-run", str(r))
        return r

    @app.post("/api/playground/decide/{item_id}")
    def playground_decide(item_id: int, approve: bool = True, comment: str = "", user: User = Depends(current_user)):
        """Playground only (DMS_SHAREPOINT=memory): approve or reject as the approvers would in Teams."""
        if s.sharepoint != "memory":
            raise HTTPException(404)
        try:
            return with_key(sp().decide(item_id, approve, "approver@rh.co.il", comment))
        except (KeyError, ValueError) as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/api/ai/status")
    def ai_status(_: User = Depends(current_user)):
        """Is AI Insights set up here, and which knowledge bases and RAG tools the portal offers."""
        return {"enabled": app.state.ai.enabled, "model": s.ai_model, "knowledge": bool(s.ai_knowledge_ids), "url": s.ai_url.rstrip("/"),
                "rag": [{"tool": t, "page": app.state.rag.page(t)} for t in s.rag_tools] if app.state.rag.enabled else []}

    @app.post("/api/ai/find")
    def ai_find(req: FindRequest, user: User = Depends(current_user)):
        """Find files from a free-text request, only among what the user may see. With AI Insights
        configured, the AI makes the search plan and ranks the matches with a reason; without it,
        the request's keywords are used."""
        ai: OpenWebUI = app.state.ai
        lang = answer_lang(req.question, req.lang)
        cust_list = customers("", user)
        plan, used_ai = None, False
        if ai.enabled:
            try:
                plan = ai.plan_search(req.question, [c["name"] for c in cust_list], [(k, en) for k, en, _he, _t in blueprint.SAVE_GUIDE])
                used_ai = True
            except (AiError, requests.RequestException, ValueError):
                plan = None
        plan = plan or {}
        terms = [str(t) for t in (plan.get("terms") or []) if str(t).strip()][:8] or finder.keywords(req.question)
        q_low = req.question.lower()
        cust = next((c for c in cust_list if str(plan.get("customer") or "").lower() == c["name"].lower()), None) \
            or next((c for c in cust_list if c["name"].lower() in q_low), None)
        start, project = cust["path"] if cust else s.repository_root, None
        if cust and plan.get("project"):
            want = str(plan["project"]).lower()
            project = next((p for p in projects(cust["path"], user) if want in p["name"].lower()), None)
            if project:
                start = project["path"]
        kind = next((g for g in blueprint.SAVE_GUIDE if g[0] == plan.get("kind")), None)
        kind_folder = kind[3][4:] if kind else None
        if cust:
            terms = [t for t in terms if t.lower() != cust["name"].lower()] or terms
        idx = register_index()
        found: list[tuple[float, str, float]] = []
        # The superseded revisions are read for whoever owns the folder (Modify): they are the people who
        # ask what the instruction said before it was changed. For everyone else the AI does not see them.
        walk = (e for root in ([start] if start != s.repository_root else search_roots())
                for e in finder.walk_files(root, lambda p: user.can(p),
                                           see_obsolete=lambda f: files.may_see_obsolete(f, user.can)))
        for e in walk:
            rel = os.path.relpath(e.path, s.repository_root)
            sc = finder.score(rel, e.name, terms, kind_folder, plan.get("extensions") or [])
            if sc <= 0:
                continue
            mtime = e.stat().st_mtime
            sc += finder.age_bonus(mtime) * (3 if plan.get("latest") else 1)
            d = find_registered(e.path, idx)
            if d and with_key(d)["statusKey"] == "Approved_ReadOnly":
                sc += 0.5
            found.append((sc, e.path, mtime))
        found.sort(reverse=True)
        cands = []
        for sc, path, mtime in found[:60]:
            if not user.can(path):
                continue
            d = find_registered(path, idx)
            cands.append({"name": os.path.basename(path), "path": path, "relative": os.path.relpath(path, s.repository_root),
                          "modified": datetime.fromtimestamp(mtime, timezone.utc).isoformat(), "score": round(sc, 2),
                          **open_fields(path, user, d), "document": with_key(d) if d else None,
                          "documentId": d.get("documentId") if d else None, "status": d.get("lifecycleStatus") if d else None,
                          "folder": os.path.dirname(path), "reason": ""})
            if len(cands) >= 30:
                break
        suggestions = cands[:10]
        if used_ai and cands:
            try:
                picks = ai.rank(req.question, cands, lang)
                if picks:
                    suggestions = [{**cands[p["i"]], "reason": p["reason"]} for p in picks]
            except (AiError, requests.RequestException, ValueError):
                pass
        log(user, "ai-find", f"{req.question[:1000]!r} -> {len(suggestions)} suggestions" + (": " + ", ".join(x["name"] for x in suggestions[:10]) if suggestions else ""))
        for x in suggestions:
            x.pop("documentId", None)
            x.pop("status", None)
        return {"usedAi": used_ai, "plan": {"terms": terms, "customer": cust["name"] if cust else None,
                                            "project": project["name"] if project else None, "kind": kind[0] if kind else None},
                "suggestions": suggestions}

    @app.post("/api/ai/ask")
    def ai_ask(req: AskRequest, user: User = Depends(current_user)):
        """AI Insights: ask about one file (after the AD read check) or the company knowledge bases."""
        ai: OpenWebUI = app.state.ai
        if not ai.enabled:
            raise HTTPException(503, "AI Insights is not configured (DMS_AI_URL)")
        path, context = None, ""
        if req.path:
            path = files.resolve(s.repository_root, req.path)
            if not files.is_file(path):
                raise HTTPException(404, "File not found")
            if not user.can(path):
                raise HTTPException(403, "You do not have access to this file")
            d = find_registered(path, register_index())
            context = f"Document: {os.path.basename(path)}" + (
                f". DMS record {d.get('documentId')}, type {d.get('documentType')}, status {d.get('lifecycleStatus')},"
                f" revision {d.get('currentRevision') or '-'}, owner {d.get('ownerName') or d.get('ownerEmail')}" if d else ". Not registered in the DMS")
        try:
            result = ai.ask(req.question, lang=answer_lang(req.question, req.lang), file_path=path, context=context)
        except AiError as e:
            raise HTTPException(502, str(e)) from None
        except requests.RequestException as e:
            raise HTTPException(502, f"The AI service did not answer: {type(e).__name__}") from None
        log(user, "ai-ask", f"{path or 'knowledge'}: {req.question[:1000]!r} (model {result.get('model')}) -> {result['answer'][:2000]!r}")
        return result

    @app.post("/api/ai/rag")
    def ai_rag(req: RagRequest, user: User = Depends(current_user)):
        """AI Insights: a question to an RH RAG tool on the AI portal (e.g. QMS)."""
        rag: RagTools = app.state.rag
        if not rag.enabled:
            raise HTTPException(503, "The RAG tools are not configured (DMS_RAG_URL, DMS_RAG_TOOLS)")
        try:
            result = rag.ask(req.tool, req.question, user=user.email, new=req.new)
        except RagError as e:
            raise HTTPException(502, str(e)) from None
        except requests.RequestException as e:
            raise HTTPException(502, f"The RAG tool did not answer: {type(e).__name__}") from None
        log(user, "ai-rag", f"{req.tool}: {req.question[:1000]!r} -> {result['answer'][:2000]!r}"
            + (". Sources: " + ", ".join(x["name"] + (f" | {x['section']}" if x["section"] else "") for x in result["sources"][:10]) if result["sources"] else ""))
        return result

    @app.post("/api/ai/chat-log", status_code=204)
    def ai_chat_log(req: AskRequest, user: User = Depends(current_user)):
        """A question the page opened in the RH AI chat (when the page is not connected to its API)."""
        log(user, "ai-chat", f"{req.path or 'knowledge'}: {req.question[:1000]!r} (opened in {s.ai_url})")

    @app.get("/api/documents")
    def documents(mine: bool = False, status: str | None = Query(None, description="Working | Submitted | Approved_ReadOnly"),
                  user: User = Depends(current_user)):
        """The Document Register, as this person may see it: the documents whose files AD lets them read."""
        docs = [with_key(d) for d in sp().documents()]
        if mine:
            docs = [d for d in docs if (d.get("ownerEmail") or "").lower() == user.email]
        else:
            docs = [d for d in docs if visible(d, user)]
        if status:
            docs = [d for d in docs if d["statusKey"] == status]
        return sorted(docs, key=lambda d: d.get("modified") or "", reverse=True)

    @app.get("/api/documents/{item_id}")
    def document(item_id: int, user: User = Depends(current_user)):
        """One document of the register, by its item id."""
        d = sp().document(item_id)
        if (d.get("ownerEmail") or "").lower() != user.email and not visible(d, user):
            raise HTTPException(403, "You do not have access to this document")
        return with_key(d)

    @app.post("/api/documents", status_code=201)
    def register(req: RegisterRequest, user: User = Depends(current_user)):
        """Register a file as a controlled document (and submit it for approval with submit=true): the
        Document Register row, the Control Audit line, and the file renamed to the document's own name."""
        clean_approvers(req.approvers)                          # a wrong address stops it before anything is created
        path = files.resolve(s.repository_root, req.path)
        if not files.is_file(path):
            raise HTTPException(404, "File not found")
        if not user.can(path):
            raise HTTPException(403, "You do not have access to this file")
        if os.path.basename(os.path.dirname(path)) in WORKFLOW_FOLDERS[1:]:
            raise HTTPException(409, "The file is already in a workflow folder")
        if holds_share_log(path):
            raise HTTPException(403, "The customer's share log is kept by the DMS and is not a controlled document")
        no_files_in_skeleton(path)
        from . import noworkflow
        if noworkflow.is_marked(s.repository_root, path):
            raise HTTPException(409, "This file was saved without workflow (Save file (no workflow))")
        if in_shared_folder(path):
            raise HTTPException(403, "Files in the customer's Shared folder are not workflowed (they are copies already sent)")
        existing = find_registered(path, register_index())
        if existing:
            raise HTTPException(409, {"message": "The file is already registered", "document": with_key(existing)})
        title = req.title or os.path.splitext(os.path.basename(path))[0]
        bp = classify(os.path.dirname(path))
        document_type, document_area = req.documentType or bp["documentType"], req.documentArea or bp["documentArea"]
        if not document_type or not document_area:
            raise HTTPException(400, "Choose the document type and area (this folder does not set them)")
        doc = sp().create_document(title=title, path=path, document_type=document_type,
                                   document_area=document_area, owner_email=user.email,
                                   control_mode=req.controlMode or bp["controlMode"], document_id=req.documentId)
        # The revision the person confirmed in the dialog, or what the file's own name says, or 01. A
        # document that arrives as "Spec v21.docx" starts at 21, not at 1, and its next revision is 22.
        if req.revision is not None and str(req.revision).strip():
            if not re.fullmatch(r"\d{1,3}", str(req.revision).strip()):
                raise HTTPException(400, f"{req.revision!r} is not a revision number (1 to 3 digits)")
            rev = int(str(req.revision).strip())
        else:
            rev = files.parse_revision(os.path.basename(path))[1]
        sp().update(doc["id"], {"DraftRevision": f"{rev if rev is not None else 1:02d}"})
        sp().audit(document_id=doc["documentId"], event=s.choices["Created"], from_status="",
                   to_status=s.choices["Working"], actor=user.email,
                   details=f"Registered from the DMS page: {os.path.relpath(path, s.repository_root)}")
        if req.submit:
            return submit(doc["id"], SubmitRequest(approvers=req.approvers), user)
        return with_key(doc)

    def last_chosen(doc_id: str) -> list[str]:
        """The approvers chosen at the document's last submission (empty: it went by the Approver Matrix)."""
        last = next((e for e in events_by_doc().get(doc_id or "", []) if e["event"] == s.choices["SubmittedEvent"]), None)
        return chosen_approvers(last)

    @app.get("/api/documents/{item_id}/approvers")
    def doc_approvers(item_id: int, _: User = Depends(current_user)):
        """For a new submission: the approvers chosen last time, and the document type (for the Matrix)."""
        d = sp().document(item_id)
        return {"chosen": last_chosen(d.get("documentId") or ""), "documentType": d.get("documentType") or ""}

    def refuse_blind_approvers(doc: dict, approvers: list[str]) -> None:
        """An approver must be allowed to see the document in the first place. The DMS has rights on the file
        server where nobody else does, so without this check a submission would hand an HR procedure to someone
        AD keeps away from it - the approval itself would become the way in. The answer comes from their AD
        groups alone (the same as Explorer's "Effective Access"); where it cannot be had, nothing is blocked."""
        from .security import may_see
        folder = os.path.dirname(files.resolve(s.repository_root, doc.get("workingUncPath") or "")
                                 or "") if doc.get("workingUncPath") else ""
        if not folder:
            return
        blind = [a for a in approvers if may_see(a, folder) is False]
        if blind:
            raise HTTPException(403, "These people are not allowed to see this document on the file server, "
                                     f"so it cannot be sent to them for approval: {', '.join(blind)}")

    @app.post("/api/documents/{item_id}/submit")
    def submit(item_id: int, req: SubmitRequest | None = None, user: User = Depends(current_user)):
        """Send a registered document for approval: it moves to Submitted, the approvers are told, and the
        file goes to the Submitted folder."""
        doc = sp().document(item_id)
        if req is None or req.approvers is None:                # not said: the same approvers as last time
            approvers = last_chosen(doc.get("documentId") or "")
        else:
            approvers = clean_approvers(req.approvers)
        if (doc.get("ownerEmail") or "").lower() != user.email and not is_admin(user):
            raise HTTPException(403, "Only the document owner (or a DMS super user) can submit it")
        if doc.get("lifecycleStatus") != s.choices["Working"]:
            raise HTTPException(409, f"Only a document in {s.choices['Working']} can be submitted")
        file_back(doc, s.choices["Working"])                    # still in Submitted from an earlier cycle
        if not doc.get("workingUncPath") or not files.is_file(files.resolve(s.repository_root, doc["workingUncPath"])):
            raise HTTPException(409, "The working file was not found on the file server")
        owner = (doc.get("ownerEmail") or "").lower()
        if owner and owner in approvers:
            raise HTTPException(403, "A document is not approved by the person who wrote it: "
                                     f"{owner} cannot be one of its approvers")
        refuse_blind_approvers(doc, approvers)                 # AD decides who may see it, not the workflow
        sp().update(item_id, {"LifecycleStatus": s.choices["Submitted"]})
        sp().audit(document_id=doc["documentId"], event=s.choices["SubmittedEvent"], from_status=s.choices["Working"],
                   to_status=s.choices["Submitted"], actor=user.email,
                   details="Submitted from the DMS page" + (f". {CHOSEN}{'; '.join(approvers)}" if approvers else ""))
        after = sp().document(item_id)
        if s.approvals == "page":
            st = approval_state(after, events_by_doc().get(after.get("documentId") or "", []), {})
            review_start(after, st["pending"])                  # the approvers open and edit it in SharePoint
            notify_stage(after)
        return with_key(after)

    @app.post("/api/documents/{item_id}/revise")
    def revise(item_id: int, file: UploadFile | None = File(None), submit: bool = Form(False),
               approvers: str = Form(""), user: User = Depends(current_user)):
        """Start the next revision of an approved document, on the same record: from a copy of the
        approved version, or from a file uploaded from the user's PC. The draft is saved next to the
        document as <name>_RevNN_DRAFT.<ext>; on approval the file service makes it the current version
        and moves the previous one to Obsolete_ReadOnly."""
        from .file_service import to_root
        c = s.choices
        d = sp().document(item_id)
        if d.get("lifecycleStatus") != c["Approved_ReadOnly"]:
            raise HTTPException(409, "Only an approved document can get a new revision")
        current = approved_file(d)
        if not current:
            raise HTTPException(409, f"The approved file was not found on the file server ({d.get('currentUncPath') or 'no path in the record'})")
        if not user.can(current):
            raise HTTPException(403, "You do not have access to this document")
        cur_dir = os.path.dirname(current)
        place = os.path.dirname(cur_dir) if os.path.basename(cur_dir) in WORKFLOW_FOLDERS else cur_dir
        if not may_add(user, place):
            raise HTTPException(403, "You do not have permission to save files in this folder")
        base, rev, ext = files.parse_revision(os.path.basename(current))
        # The file name wins: the approved file is called _V00, so the next revision is 01 - not 02 because
        # an older record, written when zero was read as "no revision", says 01.
        cur_rev = rev if rev is not None else (int(d["currentRevision"])
                                              if str(d.get("currentRevision") or "").isdigit() else 1)
        new_rev = cur_rev + 1
        if file is not None and file.filename:
            ext = os.path.splitext(file.filename)[1] or ext
        name = files.revision_name(base, new_rev, ext)
        target = os.path.join(place, name)
        if os.path.exists(target):
            raise HTTPException(409, f"{name} already exists in the folder")
        try:
            if file is not None and file.filename:
                target = files.save_upload(s.repository_root, place, name, file.file, s.max_upload_mb * 1024 * 1024)
                how = f"uploaded {os.path.basename(file.filename)}"
            else:
                files.copy_writable(current, target)
                how = f"a copy of revision {cur_rev:02d}"
        except (ValueError, PermissionError) as e:
            raise HTTPException(400, str(e)) from None
        sp().update(item_id, {"WorkingUncPath": target, "DraftRevision": f"{new_rev:02d}", "LifecycleStatus": c["Working"]})
        sp().audit(document_id=d.get("documentId") or f"ID {item_id}", event=c["StatusChanged"], from_status=c["Approved_ReadOnly"],
                   to_status=c["Working"], actor=user.email,
                   details=f"New revision {new_rev:02d} from {how}: {os.path.relpath(target, s.repository_root)}")
        if with_key(d)["noWorkflow"]:                            # saved without workflow: from now on it goes through workflow
            from . import noworkflow
            sp().update(item_id, {"ControlMode": classify(os.path.dirname(target))["controlMode"]
                                  or blueprint.choice("Workflow Required", sp().choices("ControlMode"))})
            noworkflow.moved(s.repository_root, to_root(s.repository_root, d.get("currentUncPath")) or "", None)
        log(user, "revise", f"{d.get('documentId')} -> {target}")
        if submit:
            # sent straight away: with the approvers chosen in the dialog, or the ones the Matrix names
            chosen = SubmitRequest(approvers=[x for x in approvers.split(";") if x.strip()]) if approvers else None
            return {**submit_doc(item_id, chosen, user), "draft": target, "officeUri": files.office_uri(target, edit=True)}
        return {**with_key(sp().document(item_id)), "draft": target, "officeUri": files.office_uri(target, edit=True)}

    def approved_file(d: dict) -> str | None:
        """The approved file of a record: CurrentUncPath, else where the file service puts it (Current_ReadOnly next to
        the working file) - then the record is corrected (it was not updated when the file moved)."""
        import re as _re
        from .file_service import _sha256, to_root
        from .file_service import relocate
        current = to_root(s.repository_root, d.get("currentUncPath"))
        if current and files.is_file(current):
            return current
        moved = relocate(s.repository_root, d.get("currentUncPath"), d.get("currentSHA256"))
        if moved:                                               # recorded under an older layout of the repository
            sp().update(d["id"], {"CurrentUncPath": moved})
            logger.info("%s: CurrentUncPath corrected to %s", d.get("documentId"), moved)
            return moved
        working = to_root(s.repository_root, d.get("workingUncPath"))
        if not working or d.get("lifecycleStatus") != s.choices["Approved_ReadOnly"]:
            return None
        parent = os.path.dirname(working)
        folder = os.path.dirname(parent) if os.path.basename(parent) in WORKFLOW_FOLDERS else parent
        landed = os.path.join(folder, "Current_ReadOnly", _re.sub(r"_DRAFT(?=\.[^.]+$|$)", "", os.path.basename(working), flags=_re.I))
        if not files.is_file(landed):
            return None
        sp().update(d["id"], {"CurrentUncPath": landed, "CurrentSHA256": _sha256(landed), "WorkingUncPath": ""})
        logger.info("%s: CurrentUncPath corrected to %s", d.get("documentId"), landed)
        return landed

    def shareable(item_id: int, user: User) -> tuple[dict, str, str]:
        """An approved document the user may share: (record, approved file, revision), else HTTP error."""
        from .file_service import to_root
        d = sp().document(item_id)
        st = d.get("lifecycleStatus")
        revising = st in (s.choices["Working"], s.choices["Submitted"]) and d.get("currentUncPath")   # next revision in work:
        if st != s.choices["Approved_ReadOnly"] and not revising:                                    # the approved one still counts
            raise HTTPException(409, f"{d.get('documentId') or item_id}: only an approved document can be shared with a customer")
        if (d.get("ownerEmail") or "").lower() != user.email and not is_admin(user):
            raise HTTPException(403, f"{d.get('documentId')}: only the document owner (or a DMS super user) can share it")
        current = approved_file(d)
        if not current:
            raise HTTPException(409, f"{d.get('documentId')}: the approved file was not found on the file server "
                                     f"({d.get('currentUncPath') or d.get('workingUncPath') or 'no path in the record'})")
        if os.path.basename(os.path.dirname(current)) != "Current_ReadOnly":
            raise HTTPException(409, f"{d.get('documentId')}: only a file in Current_ReadOnly can be shared")
        if not user.can(current):
            raise HTTPException(403, f"{d.get('documentId')}: you do not have access to this document")
        found = files.parse_revision(os.path.basename(current))[1]       # the name wins, as everywhere else
        said = found if found is not None else d.get("currentRevision")
        if not str(said or "").strip():
            said = 1
        rev = str(said).zfill(2)
        return d, current, rev

    def is_skeleton(name: str) -> bool:
        """The customer folder new customers are cut from. It is a shape, not a customer: it is not offered
        for a document, for a share or in the customer list, and nothing is filed in it."""
        from . import skeleton as _skeleton
        return bool(name) and (name.lower() == (s.customer_skeleton or "").lower()
                               or bool(_skeleton.LOOKS_LIKE.match(name)))

    def employees_root() -> str:
        """Where the employee files live: 01_General\\HR\\Employees by default (DMS_EMPLOYEES_FOLDER)."""
        return os.path.join(s.repository_root, *s.employees_folder.replace("/", "\\").split("\\"))

    def is_employee_skeleton(name: str) -> bool:
        from . import skeleton as _skeleton
        return bool(name) and (name.lower() == (s.employee_skeleton or "").lower()
                               or bool(_skeleton.EMPLOYEE_LOOKS_LIKE.match(name)))

    def under_root(folder: str) -> str:
        return os.path.join(s.repository_root, *folder.replace("/", "\\").split("\\"))

    def hr_obsolete_root() -> str:
        """Where the files of people who have left are kept: read only, never deleted."""
        return under_root(s.employees_obsolete)

    def candidates_root() -> str:
        """Where the candidate folders live: 01_General\\HR\\Candidates by default."""
        return under_root(s.candidates_folder)

    def candidates_obsolete_root() -> str:
        """Rejected or cancelled candidates, moved here whole. The only folders the DMS ever deletes by
        itself, and only when HR has set a retention period (DMS_CANDIDATE_RETENTION_MONTHS)."""
        return under_root(s.candidates_obsolete)

    def is_candidate_skeleton(name: str) -> bool:
        from . import skeleton as _skeleton
        return bool(name) and (name.lower() == (s.candidate_skeleton or "").lower()
                               or bool(_skeleton.CANDIDATE_LOOKS_LIKE.match(name)))

    def candidate_shape() -> tuple[str, list[tuple[str, ...]]]:
        """The folders every candidate folder must have: the skeleton's, or the blueprint's without one."""
        from . import skeleton as _skeleton
        shape = _skeleton.find(s.repository_root, s.candidates_folder, s.candidate_skeleton,
                               _skeleton.CANDIDATE_LOOKS_LIKE)
        if shape:
            return shape, _skeleton.folders_of(shape)
        return "", [tuple(rel) for rel in blueprint.leaves(blueprint.CANDIDATE)]

    def audit_hr(who: dict, ref: str, details: str) -> None:
        """One Control Audit row for a folder the DMS made or moved for HRPortal. A folder that was made is
        not worth failing on an audit that SharePoint refused, so this never raises."""
        try:
            sp().audit(document_id=ref, event=s.choices["PermissionChanged"], from_status="", to_status="",
                       actor=who.get("as") or who.get("name") or "DMS", details=details)
        except Exception as e:  # noqa: BLE001
            logger.info("%s was not written to the Control Audit: %s", ref, e)

    def unprotect(folder: str) -> None:
        """Take the read-only flag off everything in a folder that is coming back into use (a rehire)."""
        from .file_service import _set_read_only
        for here, _dirs, names in os.walk(folder):
            for n in names:
                try:
                    _set_read_only(os.path.join(here, n), False)
                except OSError:
                    pass

    def move_to_archive(here: str, gone: str, who: dict, ref: str, details: str) -> str:
        """A whole folder into an archive tree, read only. The folder keeps its name there, so the same
        person or candidate is found again, and nothing in it is touched but the read-only flag."""
        from . import skeleton as _skeleton
        from .file_service import _protect, _set_read_only
        # A folder cut from a skeleton a moment ago still has robocopy writing its permissions: move it
        # from under that and the folder comes back behind you, empty.
        _skeleton.wait_for(here)
        os.makedirs(os.path.dirname(gone), exist_ok=True)
        if os.path.isdir(gone):           # moved once before and made again since: keep both, by the clock
            gone = f"{gone}_{datetime.now():%Y%m%d%H%M%S}"
        os.replace(here, gone)
        for folder, _dirs, names in os.walk(gone):
            for n in names:
                try:
                    _set_read_only(os.path.join(folder, n), True)
                except OSError:
                    pass
        _protect(gone)
        audit_hr(who, ref, f"{details}: {gone}")
        return gone

    def move_tree_contents(here: str, target: str) -> int:
        """Everything filed under one folder into another, keeping the subfolder it was in (so a document
        that was in 01_CV arrives in 02_Employment\\01_CV, with its workflow folders). Returns how many
        files moved."""
        from .file_service import _set_read_only
        moved = 0
        for folder, _dirs, names in os.walk(here):
            rel = os.path.relpath(folder, here)
            for n in names:
                src = os.path.join(folder, n)
                dst_folder = target if rel == "." else os.path.join(target, rel)
                os.makedirs(dst_folder, exist_ok=True)
                dst = os.path.join(dst_folder, n)
                if os.path.exists(dst):
                    base, ext = os.path.splitext(dst)
                    dst = f"{base}_{datetime.now():%Y%m%d%H%M%S}{ext}"
                read_only = False
                try:
                    read_only = not os.access(src, os.W_OK)
                    if read_only:
                        _set_read_only(src, False)
                except OSError:
                    pass
                os.replace(src, dst)
                if read_only:
                    try:
                        _set_read_only(dst, True)
                    except OSError:
                        pass
                moved += 1
        from .file_service import forget_found
        forget_found()
        return moved

    def register_follows(was: str, now: str) -> None:
        """The documents moved with the person: their records are corrected, so the register points at
        where the file is and not at the folder it was filed in as a candidate."""
        old = os.path.normcase(was) + os.sep
        for d in sp().documents():
            fields = {}
            for field, key in (("WorkingUncPath", "workingUncPath"), ("CurrentUncPath", "currentUncPath")):
                path = d.get(key) or ""
                if path and os.path.normcase(path).startswith(old):
                    fields[field] = os.path.join(now, os.path.relpath(path, was))
            if fields:
                try:
                    sp().update(d["id"], fields)
                    logger.info("%s now points at %s", d.get("documentId"), list(fields.values())[0])
                except Exception as e:  # noqa: BLE001 - the files moved; a record that did not is logged
                    logger.warning("%s was not corrected after the move: %s", d.get("documentId"), e)

    def in_skeleton(path: str) -> str:
        """The name of the skeleton, when this path is inside it - the customers' one, or the employees'.
        Its folders are the shape of the next customer (or the next employee file); a document kept there
        would be copied into every one made after it."""
        parts = rel_parts(path)
        if len(parts) >= 2 and parts[0].lower() == s.customers_folder.lower() and is_skeleton(parts[1]):
            return parts[1]
        for folder, looks_like in ((s.employees_folder, is_employee_skeleton),
                                   (s.candidates_folder, is_candidate_skeleton)):
            here = [p.lower() for p in folder.replace("/", "\\").split("\\")]
            if (len(parts) >= len(here) + 1 and [p.lower() for p in parts[:len(here)]] == here
                    and looks_like(parts[len(here)])):
                return parts[len(here)]
        # And any other shape, wherever somebody keeps one: a folder whose name ends in skeleton, and
        # everything under it. A document left in a shape is copied into every folder cut from it after.
        from . import skeleton as _shape
        return next((p for p in parts if _shape.looks_like_skeleton(p)), "")

    def no_files_in_skeleton(path: str, user: User | None = None) -> None:
        name = in_skeleton(path)
        if name and user is not None and keeps_the_shape(
                user, f"File filed inside the shape {name}: {chr(92).join(rel_parts(path))}"):
            return
        if name:
            from . import skeleton as _shape
            what = ("employee file" if is_employee_skeleton(name)
                    else "candidate folder" if is_candidate_skeleton(name)
                    else (_shape.ANY_LOOKS_LIKE.match(name) and not is_skeleton(name)
                          and (re.sub(r"[ _-]?skel(?:e|a)?(?:t|th)on$", "", name, flags=re.I)
                               .replace("_", " ").strip().lower() or "folder"))
                    or "customer")
            raise HTTPException(403, f"{name} is the shape every new {what} is cut from, not a {what}: "
                                     f"its folders are kept, its documents are not. File this in a {what}.")

    def customer_names(user: User) -> list[str]:
        try:
            return [f["name"] for f in files.list_folder(s.repository_root, customers_root(), user.can)["folders"]
                    if not is_skeleton(f["name"])]
        except (FileNotFoundError, PermissionError):
            return []

    # The customer folder anybody who is not a customer of their own is shared in (DMS_OTHER_CUSTOMER).
    # It is a folder of the customers list like any other, so a share is always in a place to look again.
    OTHER = s.other_customer

    def is_hr(path: str) -> bool:
        """A file of HR (01_General\\HR and its subfolders): shared with a potential employee, not a customer."""
        parts = [p.lower() for p in rel_parts(path)]
        return len(parts) > 1 and parts[1] == "hr" and parts[0] != s.customers_folder.lower()

    def recipient_name(name: str) -> str:
        """A customer or person name typed in the Share dialog: the folder name on the Exchange site."""
        n = re.sub(r"\s+", " ", (name or "").strip())
        if not n or len(n) > 100 or re.search(r'[\\/:*?"<>|#%]', n) or n.startswith(".") or n.endswith("."):
            raise HTTPException(400, "Write a name without \\ / : * ? \" < > | # % (up to 100 characters)")
        return n

    @app.get("/api/exchange/files")
    def exchange_files(name: str, user: User = Depends(current_user)):
        """What is on the Large File Exchange site now for this customer / person (read only, for the Share dialog)."""
        if s.sharepoint != "memory" and not s.ex_site_url:
            return []
        return sp().outbound_files(recipient_name(name))

    def customer_of_path(path: str) -> str | None:
        from .file_service import _under_root, to_root
        full = to_root(s.repository_root, path)
        c = context_of(rel_parts(full))["customer"] if full and _under_root(s.repository_root, full) else None
        return c["name"] if c else None

    @app.get("/api/documents/{item_id}/share-info")
    def share_info(item_id: int, user: User = Depends(current_user)):
        """For the Share dialog: the customer from the file's folder (02_Customers\\<name>, preselected), the
        customer folders to choose from (any of them), and the other approved documents the user may add."""
        d, current, rev = shareable(item_id, user)
        from .file_service import to_root
        here = os.path.normcase(os.path.dirname(current))         # the source folder: the files next to this one
        mine = [x for x in sp().documents() if x.get("lifecycleStatus") == s.choices["Approved_ReadOnly"] and x["id"] != item_id
                and ((x.get("ownerEmail") or "").lower() == user.email or is_admin(user))
                and os.path.normcase(os.path.dirname(to_root(s.repository_root, x.get("currentUncPath")) or "")) == here]
        others = [{"id": x["id"], "documentId": x.get("documentId"), "title": x.get("title"), "revision": x.get("currentRevision"),
                   "customer": customer_of_path(x.get("currentUncPath") or "")} for x in mine]
        here_customers = customer_names(user)
        return {"customer": customer_of_path(current), "customers": here_customers, "revision": rev, "hr": is_hr(current),
                "other": next((n for n in here_customers if n.lower() == OTHER.lower()), ""),
                "folder": s.ex_folder, "shortcut": s.ex_shortcut, "days": s.ex_days, "others": others}

    @app.post("/api/documents/{item_id}/share")
    def share(item_id: int, req: ShareRequest, user: User = Depends(current_user)):
        """Share approved revisions with a customer: the files are copied straight into the customer folder on the
        Large File Exchange site (<library>/Outbound/<Customer>/, the name of the folder under 02_Customers) and
        SharePoint invites the person to that folder (view only, B2B guest). More documents can go in the same
        share; every later share adds to the same folder. A OneDrive shortcut DMS_<Customer> is added for the
        user. Only approved documents, by the owner or a DMS super user; one Control Audit row per document."""
        c = s.choices
        if s.sharepoint != "memory" and not s.ex_site_url:
            raise HTTPException(409, "Sharing with customers is not configured (DMS_EX_SITE_URL)")
        docs = [shareable(i, user) for i in dict.fromkeys([item_id, *req.documentIds])]
        names = {n.lower(): n for n in customer_names(user)}
        hr = is_hr(docs[0][1])
        if (req.customer or "").strip():                       # chosen in the dialog: a customer folder, or for
            typed = recipient_name(req.customer)               # an HR file the potential employee's own name
            if typed.lower() in names:
                customer = names[typed.lower()]
            elif hr:
                customer = typed
            else:
                # A share goes to a customer the company has, so that everything sent sits in that customer's
                # own folder and in that customer's own log. Somebody who is not a customer of their own is
                # sent in OTHER: that folder takes anybody, and is still one place to look afterwards.
                raise HTTPException(400, f"{typed} is not a customer. Choose one of the folders under "
                                         f"{s.customers_folder}" + (f", or {names[OTHER.lower()]}, which takes "
                                         f"anybody who is not a customer of their own." if OTHER.lower() in names
                                         else "."))
        else:
            customer = None if hr else customer_of_path(docs[0][1])
        if not customer:
            raise HTTPException(400, "Write the potential employee's name" if hr else "Choose the customer (a folder under " + s.customers_folder + ")")
        kind = "potential employee" if hr else "customer"
        names = [os.path.basename(p) for _, p, _ in docs]
        if len({n.lower() for n in names}) != len(names):
            raise HTTPException(409, "Two of the files have the same name; share them separately")
        email = req.email.strip().lower()
        titles = ", ".join(f"{d.get('title')} (Rev {rev})" for d, _, rev in docs)
        message = req.message.strip() or (f"RH shares with you: {titles}. The link is personal and opens the "
                                          f"{customer} folder for viewing.")
        r = sp().share_with_guest(local_paths=[p for _, p, _ in docs], folder=f"{s.ex_folder}/{customer}", email=email,
                                  request_ids={os.path.basename(p): f"{d.get('documentId') or d['id']} Rev {rev}"
                                               for d, p, rev in docs},
                                  subject=f"RH - {customer}: {titles}"[:250], message=message,
                                  shortcut_for=user.email, shortcut_name=f"DMS_{customer}" if s.ex_shortcut else None)
        for (d, _, rev), url in zip(docs, r["urls"]):
            doc_id = d.get("documentId") or f"ID {d['id']}"
            sp().audit(document_id=doc_id, event=c["PermissionChanged"], from_status=c["Approved_ReadOnly"],
                       to_status=c["Approved_ReadOnly"], actor=user.email,
                       details=f"Shared revision {rev} with {email} ({kind} {customer}, view only, Large File Exchange): {url}")
            log(user, "share", f"{doc_id} Rev{rev} -> {email} ({customer})")
        from . import shared_log
        until = (datetime.now(timezone.utc) + timedelta(days=s.ex_days)).strftime("%Y-%m-%d") if s.ex_days > 0 else ""
        log_error = None
        try:
            known = not hr and os.path.isdir(os.path.join(s.repository_root, s.customers_folder, customer))
            shared_log.append(s, customer, [{"Action": "Shared", "Shared by": user.email,
                                             "Shared with": email if known else f"{customer}: {email}",
                                             "Document ID": d.get("documentId"), "Title": d.get("title"), "Revision": rev,
                                             "File": os.path.basename(p), "Exchange link": url, "Available until": until}
                                            for (d, p, rev), url in zip(docs, r["urls"])], hr=hr)
        except OSError as e:
            log_error = str(e)
            logger.warning("Share log of %s: %s", customer, e)
        if r.get("shortcutError"):
            logger.warning("OneDrive shortcut DMS_%s: %s", customer, r["shortcutError"])
        return {"url": r["folderUrl"], "urls": r["urls"], "email": email, "customer": customer, "revision": docs[0][2],
                "documents": [{"documentId": d.get("documentId"), "revision": rev} for d, _, rev in docs],
                "shortcut": r.get("shortcut"), "shortcutError": r.get("shortcutError"), "days": s.ex_days,
                "emailed": r.get("emailed", True),
                "log": os.path.relpath(shared_log.path_for(s, customer, hr), s.repository_root) if s.shared_log and not log_error else None,
                "logError": log_error}

    # ------------------------------------------------------------------ DMS First loading (super users)
    @app.post("/api/first-load", status_code=202)
    def first_load_start(req: FirstLoadRequest, user: User = Depends(current_user)):
        """Load documents approved in the old repository: into Current_ReadOnly, registered as Approved,
        File Linker links moved. Runs in the background; follow it with GET /api/first-load/{id}."""
        from . import first_load
        only_admin(user, "run the First loading")
        target = files.resolve(s.repository_root, req.target)
        if not os.path.isdir(target):
            raise HTTPException(404, "The target folder was not found")
        if files.in_workflow_folder(s.repository_root, target):
            raise HTTPException(403, "The target cannot be a workflow folder")
        no_files_in_skeleton(target)                 # a first loading into the shape would fill every customer
        if not req.dryRun and not user.can(target, "write"):
            raise HTTPException(403, "You do not have permission to write in the target folder")
        source = os.path.normpath(req.source.strip())
        if not os.path.isdir(source) and not os.listdir(target):
            raise HTTPException(404, "The source folder was not found and the target folder is empty")
        if os.path.normcase(source) == os.path.normcase(target):
            raise HTTPException(400, "The source and the target must be different folders")
        job = first_load.start(sp(), s, app.state.linker, user.email, source=source, target=target,
                               document_type=req.documentType or None, document_area=req.documentArea or None,
                               control_mode=req.controlMode or None, classify=classify,
                               dry_run=req.dryRun, copy_missing=req.copyMissing, update_links=req.updateLinks,
                               mode=req.mode, approver=(req.approver or s.first_load_approver).strip().lower())
        log(user, "first-load", f"{'dry run ' if req.dryRun else ''}{req.mode} {source} -> {target}")
        return {k: job[k] for k in ("id", "state", "dryRun")}

    @app.get("/api/first-load/{job_id}")
    def first_load_status(job_id: str, user: User = Depends(current_user)):
        """How the first load is getting on: what it has done, what it could not, and whether it has finished."""
        from . import first_load
        job = first_load.JOBS.get(job_id)
        if not job or (job["actor"] != user.email and not is_admin(user)):
            raise HTTPException(404, "Unknown run")
        return job

    @app.post("/api/documents/{item_id}/withdraw")
    def withdraw(item_id: int, user: User = Depends(current_user)):
        """Take a submitted document back to Working (owner or super user). The approval cycle ends,
        the file service returns the file to its place, and it can be submitted again."""
        c = s.choices
        doc = sp().document(item_id)
        if (doc.get("ownerEmail") or "").lower() != user.email and not is_admin(user):
            raise HTTPException(403, "Only the document owner (or a DMS super user) can withdraw it")
        if doc.get("lifecycleStatus") != c["Submitted"]:
            raise HTTPException(409, "Only a submitted document can be withdrawn")
        waiting = approval_state(doc, events_by_doc().get(doc.get("documentId") or "", []), {})["pending"] if s.approvals == "page" else []
        review_fetch(doc)                                       # the copy in SharePoint goes away with the approval
        sp().update(item_id, {"LifecycleStatus": c["Working"]})
        notify("withdrawn", doc, waiting)
        sp().audit(document_id=doc.get("documentId") or f"ID {item_id}", event=c["Cancelled"], from_status=c["Submitted"],
                   to_status=c["Working"], actor=user.email, details="Withdrawn from the DMS page")
        file_back(doc, c["Working"])
        log(user, "withdraw", doc.get("documentId") or str(item_id))
        return with_key(sp().document(item_id))

    @app.post("/api/documents/{item_id}/delete")
    def delete_document(item_id: int, user: User = Depends(current_user)):
        """Delete a document in Working (owner or super user). The file goes to the recycle folder and the
        record stays for the audit trail: Archived, or for a new revision draft, back to its approved revision."""
        from .file_service import to_root
        c = s.choices
        d = sp().document(item_id)
        if (d.get("ownerEmail") or "").lower() != user.email and not is_admin(user):
            raise HTTPException(403, "Only the document owner (or a DMS super user) can delete it")
        if d.get("lifecycleStatus") != c["Working"]:
            raise HTTPException(409, "Only a document in Working can be deleted (withdraw it first)")
        file_back(d, c["Working"])                              # a copy left in Submitted comes back first
        working = to_root(s.repository_root, d.get("workingUncPath"))
        recycled = None
        if working and files.is_file(working):
            if not user.can(working, "write"):
                raise HTTPException(403, "You do not have permission to delete this file")
            try:
                recycled = files.delete_item(s.repository_root, working, 0, user.email)
            except PermissionError as e:
                raise HTTPException(409, str(e)) from None
        doc_id = d.get("documentId") or f"ID {item_id}"
        where = f"; file -> {os.path.relpath(recycled, s.repository_root)}" if recycled else "; the file was not found"
        if d.get("currentUncPath"):                             # a new revision draft: the approved one stays
            sp().update(item_id, {"LifecycleStatus": c["Approved_ReadOnly"], "WorkingUncPath": "", "DraftRevision": ""})
            to, details = c["Approved_ReadOnly"], f"Draft revision {d.get('draftRevision') or ''} deleted{where}. The approved revision stays current"
        else:
            sp().update(item_id, {"LifecycleStatus": c["Archived"], "WorkingUncPath": ""})
            to, details = c["Archived"], f"Working document deleted{where}"
        sp().audit(document_id=doc_id, event=c["Cancelled"], from_status=c["Working"], to_status=to, actor=user.email, details=details)
        log(user, "delete-document", f"{doc_id}: {details}")
        return with_key(sp().document(item_id))

    @app.post("/api/documents/{item_id}/rename")
    def rename_document(item_id: int, req: DocRenameRequest, user: User = Depends(current_user)):
        """Rename the file of a document in Working (owner or super user). The register follows: working path,
        title (when it was the file name) and draft revision (from a _RevNN in the new name)."""
        from .file_service import to_root
        c = s.choices
        d = sp().document(item_id)
        if (d.get("ownerEmail") or "").lower() != user.email and not is_admin(user):
            raise HTTPException(403, "Only the document owner (or a DMS super user) can rename it")
        if d.get("lifecycleStatus") != c["Working"]:
            raise HTTPException(409, "Only a document in Working can be renamed (withdraw it first)")
        file_back(d, c["Working"])                              # a copy left in Submitted comes back first
        working = to_root(s.repository_root, d.get("workingUncPath"))
        if not working or not files.is_file(working):
            raise HTTPException(409, "The working file was not found on the file server")
        if not (user.can(working, "write") and user.can(os.path.dirname(working), "write")):
            raise HTTPException(403, "You do not have permission to rename this file")
        old_base, ext = os.path.splitext(os.path.basename(working))
        name = req.newName.strip()
        if not os.path.splitext(name)[1]:
            name += ext                                         # keep the file type
        try:
            path = files.rename_item(s.repository_root, working, name, 0)
        except FileExistsError:
            raise HTTPException(409, "A file with this name already exists in the folder") from None
        except (PermissionError, ValueError) as e:
            raise HTTPException(409, str(e)) from None
        values = {"WorkingUncPath": path}
        if (d.get("title") or "") == old_base:
            values["Title"] = os.path.splitext(os.path.basename(path))[0]
        rev = files.parse_revision(os.path.basename(path))[1]
        if rev is not None:                                   # 00 is a revision: a rename to _V00 says so
            values["DraftRevision"] = f"{rev:02d}"
        sp().update(item_id, values)
        doc_id = d.get("documentId") or f"ID {item_id}"
        details = f"Renamed: {os.path.basename(working)} -> {os.path.basename(path)}"
        sp().audit(document_id=doc_id, event=c["StatusChanged"], from_status=c["Working"], to_status=c["Working"],
                   actor=user.email, details=details)
        log(user, "rename-document", f"{doc_id}: {details}")
        return with_key(sp().document(item_id))

    submit_doc = submit                                         # used where a parameter is called "submit"

    # The DMS link for Office (paths too long for Word): a small WebDAV resource, as Office uses with SharePoint.
    # Word opens it with the original file name and Save writes back to the same file on the server.
    DAV_METHODS = ["GET", "HEAD", "OPTIONS", "PROPFIND", "LOCK", "UNLOCK", "PUT"]

    def dav_writable(full: str, user: User) -> bool:
        return (not files.is_read_only(full) and user.can(full, "write")
                and os.path.basename(os.path.dirname(full)) not in WORKFLOW_FOLDERS[2:])

    DAV_LOCKS: dict[str, dict] = {}                             # file -> {token, owner, until}: Office checks its lock

    def dav_lock(full: str) -> dict | None:
        lk = DAV_LOCKS.get(full)
        if lk and lk["until"] < datetime.now().timestamp():
            DAV_LOCKS.pop(full, None)
            return None
        return lk

    def active_lock(lk: dict, href: str) -> str:
        from xml.sax.saxutils import escape
        left = max(1, int(lk["until"] - datetime.now().timestamp()))
        return ("<d:activelock><d:locktype><d:write/></d:locktype><d:lockscope><d:exclusive/></d:lockscope>"
                f"<d:depth>0</d:depth>{lk['owner']}<d:timeout>Second-{left}</d:timeout>"
                f"<d:locktoken><d:href>{lk['token']}</d:href></d:locktoken>"
                f"<d:lockroot><d:href>{escape(href)}</d:href></d:lockroot></d:activelock>")

    def dav_href(request: Request) -> str:
        """The address as Office sent it, percent-encoded (spaces, Hebrew): with a raw name Word cannot match the
        answer to the file it locked and opens it read only."""
        from urllib.parse import quote, unquote
        return quote(unquote(request.url.path), safe="/")

    def dav_props(full: str, href: str, user: User) -> str:
        from email.utils import formatdate
        from xml.sax.saxutils import escape
        st = os.stat(full)
        etag = f'"{int(st.st_mtime)}-{st.st_size}"'
        return (f"<d:response><d:href>{escape(href)}</d:href><d:propstat><d:prop>"
                f"<d:displayname>{escape(os.path.basename(full))}</d:displayname><d:resourcetype/>"
                f"<d:getcontentlength>{st.st_size}</d:getcontentlength>"
                f"<d:getcontenttype>{mimetypes.guess_type(full)[0] or 'application/octet-stream'}</d:getcontenttype>"
                f"<d:getlastmodified>{formatdate(st.st_mtime, usegmt=True)}</d:getlastmodified>"
                f"<d:creationdate>{datetime.fromtimestamp(st.st_ctime, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}</d:creationdate>"
                f"<d:getetag>{etag}</d:getetag>"
                "<d:supportedlock><d:lockentry><d:lockscope><d:exclusive/></d:lockscope><d:locktype><d:write/></d:locktype>"
                "</d:lockentry></d:supportedlock>"
                + (f"<d:lockdiscovery>{active_lock(dav_lock(full), href)}</d:lockdiscovery>" if dav_lock(full) else "<d:lockdiscovery/>") +
                f"<d:isreadonly>{'f' if dav_writable(full, user) else 't'}</d:isreadonly>"
                f"</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>")

    @app.api_route("/api/o/{token}/", methods=["OPTIONS", "PROPFIND"])
    def open_link_folder(token: str, request: Request, _: User = Depends(current_user)):
        """Office asks about the "folder" of the DMS link too."""
        from fastapi.responses import Response
        dav = {"DAV": "1,2", "MS-Author-Via": "DAV", "Allow": ", ".join(DAV_METHODS)}
        if request.method == "OPTIONS":
            return Response(status_code=200, headers=dav)
        body = ('<?xml version="1.0" encoding="utf-8"?><d:multistatus xmlns:d="DAV:"><d:response>'
                f"<d:href>{dav_href(request)}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>"
                "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>")
        return Response(body, status_code=207, media_type="application/xml; charset=utf-8", headers=dav)

    @app.api_route("/api/o/{token}/{name}", methods=DAV_METHODS)
    async def open_link(token: str, name: str, request: Request, user: User = Depends(current_user)):
        """Open for a path too long for Office (Hebrew names): Word / Excel / PowerPoint open and save the file here."""
        from fastapi.responses import Response
        full = files.open_path(token)
        if not full or not files.is_file(full):
            raise HTTPException(404, "The link expired: open the file again from the DMS page")
        if name != os.path.basename(full):                     # only this file (not Office's temporary ~$ files)
            raise HTTPException(404 if request.method in ("GET", "HEAD", "PROPFIND") else 403, "Not this file")
        if not user.can(full):
            raise HTTPException(403, "You do not have access to this file")
        m = request.method
        dav = {"DAV": "1,2", "MS-Author-Via": "DAV", "Allow": ", ".join(DAV_METHODS)}
        if m == "OPTIONS":
            return Response(status_code=200, headers=dav)
        if m == "PROPFIND":
            body = ('<?xml version="1.0" encoding="utf-8"?><d:multistatus xmlns:d="DAV:">'
                    + dav_props(full, dav_href(request), user) + "</d:multistatus>")
            return Response(body, status_code=207, media_type='text/xml; charset="utf-8"', headers=dav)
        if m == "LOCK":
            if not dav_writable(full, user):
                raise HTTPException(423, "Read only")
            import re as _re
            import uuid as _uuid
            body_in = (await request.body()).decode("utf-8", "replace")
            lk = dav_lock(full)
            if lk and body_in.strip():                          # a new lock while another is active
                raise HTTPException(423, "The file is open for editing by someone else")
            secs = 3600
            t = _re.search(r"Second-(\d+)", request.headers.get("timeout", ""))
            if t:
                secs = min(int(t.group(1)), 86400)
            if not lk:
                o = _re.search(r"<(?:\w+:)?owner\b[^>]*>.*?</(?:\w+:)?owner>", body_in, _re.S)
                owner = (_re.sub(r"<(/?)\w+:", r"<\1d:", o.group(0)) if o else f"<d:owner>{user.email}</d:owner>")
                lk = {"token": f"opaquelocktoken:{_uuid.uuid4()}", "owner": owner}
            lk["until"] = datetime.now().timestamp() + secs     # new lock, or a refresh (no body)
            DAV_LOCKS[full] = lk
            body = ('<?xml version="1.0" encoding="utf-8"?><d:prop xmlns:d="DAV:"><d:lockdiscovery>'
                    + active_lock(lk, dav_href(request)) + "</d:lockdiscovery></d:prop>")
            return Response(body, status_code=200, media_type='text/xml; charset="utf-8"',
                            headers={**dav, "Lock-Token": f"<{lk['token']}>", "Timeout": f"Second-{secs}"})
        if m == "UNLOCK":
            DAV_LOCKS.pop(full, None)
            return Response(status_code=204, headers=dav)
        if m == "PUT":
            if not dav_writable(full, user):
                raise HTTPException(403, "This file is read only in the DMS")
            data = await request.body()
            tmp = full + ".dms-save"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, full)
            log(user, "upload", full + " (saved from Office)")
            return Response(status_code=204, headers=dav)
        if m == "HEAD":
            return Response(status_code=200, headers={**dav, "Content-Length": str(os.path.getsize(full))})
        return FileResponse(full, filename=os.path.basename(full), headers=dav,
                            content_disposition_type="inline")

    ZIP_MAX_ENTRIES = 5000                   # a listing a person reads, not an archive of a million files

    def _zip_at(path: str, user: User) -> str:
        """The .zip file at this path, for somebody AD lets read it."""
        full = files.resolve(s.repository_root, path)
        if not files.is_file(full):
            raise HTTPException(404, "File not found")
        if not full.lower().endswith((".zip", ".kpi")):
            raise HTTPException(415, "This is not a zip file")
        if not may_read(user, full):
            raise HTTPException(403, "You do not have access to this file")
        return full

    @app.get("/api/files/zip")
    def zip_list(path: str, user: User = Depends(current_user)):
        """What is inside a zip, without unpacking it anywhere.

        A zip arrives like any other file and nobody should have to copy it to their PC to see what is in
        it. This reads its table of contents only: the names, the sizes and the dates. Whoever AD lets read
        the zip may read this - it is the same file, seen from inside; nothing is written and nothing is
        left on the file server."""
        import zipfile
        full = _zip_at(path, user)
        try:
            with zipfile.ZipFile(full) as z:
                items = [i for i in z.infolist()][:ZIP_MAX_ENTRIES]
                out = [{"name": i.filename, "isFolder": i.is_dir(), "size": i.file_size,
                        "modified": f"{i.date_time[0]:04d}-{i.date_time[1]:02d}-{i.date_time[2]:02d}"
                                    f"T{i.date_time[3]:02d}:{i.date_time[4]:02d}:{i.date_time[5]:02d}",
                        "encrypted": bool(i.flag_bits & 0x1)} for i in items]
                more = len(z.infolist()) - len(items)
        except (zipfile.BadZipFile, OSError) as e:
            raise HTTPException(400, f"The zip could not be read: {e}") from None
        log(user, "zip", f"{full}: {len(out)} entries")
        return {"path": full, "name": os.path.basename(full), "entries": out, "count": len(out),
                "more": max(0, more), "files": sum(0 if x["isFolder"] else 1 for x in out)}

    @app.get("/api/files/zip-entry")
    def zip_entry(path: str, entry: str, inline: bool = False, user: User = Depends(current_user)):
        """One file out of a zip, read straight from it: to look at (inline) or to save.

        Nothing is unpacked onto the file server - the bytes are read out of the archive and handed over,
        so a drawing or a PDF inside a zip can be looked at without taking the whole archive home."""
        import mimetypes
        import zipfile
        from urllib.parse import quote
        full = _zip_at(path, user)
        try:
            with zipfile.ZipFile(full) as z:
                try:
                    info = z.getinfo(entry)
                except KeyError:
                    raise HTTPException(404, "There is no such file in the zip") from None
                if info.is_dir():
                    raise HTTPException(400, "That is a folder inside the zip, not a file")
                if info.file_size > s.max_upload_mb * 1024 * 1024:
                    raise HTTPException(413, f"That file is larger than {s.max_upload_mb} MB: download the zip")
                body = z.read(info)
        except RuntimeError as e:                     # an encrypted entry says so here
            raise HTTPException(400, f"The file in the zip could not be read: {e}") from None
        except (zipfile.BadZipFile, OSError) as e:
            raise HTTPException(400, f"The zip could not be read: {e}") from None
        name = os.path.basename(entry.replace("\\", "/").rstrip("/")) or "file"
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        log(user, "zip", f"{full} -> {entry}")
        return Response(body, media_type=kind, headers={
            "Content-Disposition": ("inline" if inline else
                                    f"attachment; filename*=UTF-8''{quote(name)}"),
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    TEXT_EXT = (".txt", ".csv", ".md", ".log", ".json", ".xml", ".ini", ".cfg", ".yml", ".yaml")
    TEXT_MAX = 2_000_000                     # a text file a person reads, not a data dump

    def _text_file(path: str, user: User) -> str:
        full = files.resolve(s.repository_root, path)
        if not files.is_file(full):
            raise HTTPException(404, "File not found")
        if not full.lower().endswith(TEXT_EXT):
            raise HTTPException(415, "This is not a text file")
        if not may_read(user, full):
            raise HTTPException(403, "You do not have access to this file")
        return full

    @app.get("/api/files/text")
    def read_text(path: str, user: User = Depends(current_user)):
        """A text file, to read and edit on the page itself: nothing has to be installed on the PC."""
        full = _text_file(path, user)
        if os.path.getsize(full) > TEXT_MAX:
            raise HTTPException(413, "The file is too large to edit here: download it")
        raw = open(full, "rb").read()
        text = raw.decode("utf-8-sig" if raw[:3] == b"\xef\xbb\xbf" else "utf-8", errors="replace")
        can_write = (may_write(user, full) and not files.is_read_only(full)
                     and not (holds_share_log(full) or in_shared_folder(full) or in_hr_archive(full)))
        return {"path": full, "name": os.path.basename(full), "text": text, "canWrite": can_write}

    @app.post("/api/files/text")
    def write_text(req: TextRequest, user: User = Depends(current_user)):
        """Save a text file edited on the page itself."""
        full = _text_file(req.path, user)
        if not may_write(user, full):
            raise HTTPException(403, "You do not have permission to change this file")
        if files.is_read_only(full):
            raise HTTPException(403, "This file is released by the DMS (read only)")
        if holds_share_log(full) or in_shared_folder(full):
            raise HTTPException(403, "The Shared folder is kept by the DMS (read only)")
        if in_hr_archive(full):
            raise HTTPException(403, ARCHIVE)
        if len(req.text.encode("utf-8")) > TEXT_MAX:
            raise HTTPException(413, "The text is too large")
        bom = open(full, "rb").read(3) == b"\xef\xbb\xbf"       # keep the file as Windows wrote it
        with open(full, "w", encoding="utf-8-sig" if bom else "utf-8", newline="") as f:
            f.write(req.text)
        log(user, "edit-text", full)
        return {"path": full, "saved": True}

    REMARKS_DIR = os.path.join("04_Workflow_System", "Remarks")

    def remarks_folder(doc_id: str) -> str:
        return os.path.join(s.repository_root, REMARKS_DIR, (doc_id or "unknown").replace("/", "-"))

    def in_approval(user: User, d: dict) -> bool:
        """The owner, a super user, or someone who is (or was) asked to approve this document."""
        if (d.get("ownerEmail") or "").lower() == user.email or is_admin(user):
            return True
        events = events_by_doc().get(d.get("documentId") or "", [])
        if user.email in approval_state(d, events, {})["pending"]:
            return True
        return any((e.get("actor") or "").lower() == user.email for e in events)

    def remarks_of(doc_id: str) -> list[dict]:
        folder = remarks_folder(doc_id)
        out = []
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            f = os.path.join(folder, name)
            if files.is_file(f):
                st = os.stat(f)
                out.append({"name": name, "size": st.st_size,
                            "utc": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat()})
        return out

    @app.get("/api/documents/{item_id}/remarks")
    def list_remarks(item_id: int, user: User = Depends(current_user)):
        """The files approvers attached to this document (their remarks), newest name first."""
        d = sp().document(item_id)
        if not in_approval(user, d):
            raise HTTPException(403, "You have no part in this document")
        return remarks_of(d.get("documentId") or "")

    @app.post("/api/documents/{item_id}/remarks", status_code=201)
    def add_remarks(item_id: int, file: UploadFile = File(...), user: User = Depends(current_user)):
        """An approver edits the document on their own PC and attaches it here as their remarks. The submitted
        file is never touched: the attachment is kept beside the document, named after the approver, so several
        approvers can send remarks without overwriting each other and the approved revision stays as it was."""
        d = sp().document(item_id)
        if d.get("lifecycleStatus") != s.choices["Submitted"]:
            raise HTTPException(409, "Remarks can be attached while the document is waiting for approval")
        if not in_approval(user, d):
            raise HTTPException(403, "You are not an approver of this document")
        name = os.path.basename((file.filename or "").replace("\\", "/"))
        if not name or any(c in name for c in '<>:"|?*'):
            raise HTTPException(400, "Bad file name")
        who = user.email.split("@")[0]
        folder = remarks_folder(d.get("documentId") or "")
        os.makedirs(folder, exist_ok=True)
        target = os.path.join(folder, f"{who} - {name}")
        size = 0
        with open(target, "wb") as out:
            while chunk := file.file.read(1 << 20):
                size += len(chunk)
                if size > s.max_upload_mb * 1024 * 1024:
                    out.close()
                    os.remove(target)
                    raise HTTPException(413, f"The file is larger than {s.max_upload_mb} MB")
                out.write(chunk)
        log(user, "remarks", f"{target} ({size} bytes)")
        sp().audit(document_id=d.get("documentId") or "", event=s.choices["StatusChanged"],
                   from_status=s.choices["Submitted"], to_status=s.choices["Submitted"], actor=user.email,
                   details=f"Remarks attached by {user.email}: {name} ({size} bytes)")
        return {"name": os.path.basename(target), "size": size}

    @app.get("/api/documents/{item_id}/remarks/{name}")
    def get_remarks(item_id: int, name: str, user: User = Depends(current_user)):
        """One file an approver attached as their remarks, as it was uploaded."""
        d = sp().document(item_id)
        if not in_approval(user, d):
            raise HTTPException(403, "You have no part in this document")
        full = os.path.join(remarks_folder(d.get("documentId") or ""), os.path.basename(name))
        if not files.is_file(full):
            raise HTTPException(404, "Not found")
        return FileResponse(full, filename=os.path.basename(full))

    @app.get("/api/files/download")
    def download(path: str, inline: bool = False, user: User = Depends(current_user)):
        """The file itself, for someone AD lets read it. The DMS reads it with its own account: an approver
        needs no rights on the file server.

        inline=true hands it over to be played or shown in the browser rather than saved: a video or a
        recording plays in the tab, with its own type on it, and the browser asks for the piece it needs
        instead of the whole file."""
        import mimetypes
        full = files.resolve(s.repository_root, path)
        if not files.is_file(full):
            raise HTTPException(404, "File not found")
        if not may_read(user, full):
            raise HTTPException(403, "You do not have access to this file")
        log(user, "download", full)
        if not inline:
            return FileResponse(full, filename=os.path.basename(full))
        kind = mimetypes.guess_type(full)[0] or "application/octet-stream"
        return FileResponse(full, media_type=kind, headers={"Content-Disposition": "inline"})

    if review_on() and s.file_service_seconds > 0:
        # A copy nobody is working in does not wait for the next person to take a document out: the DMS looks
        # by itself, so a reading copy is gone from SharePoint a few minutes after it was opened.
        import threading

        def sweeper() -> None:
            while True:
                time.sleep(max(60, min(s.file_service_seconds, s.view_minutes * 60 // 2 or 60)))
                try:
                    checkout_sweep()
                except Exception as e:  # noqa: BLE001 - it tries again at the next pass
                    logger.info("The copies in SharePoint were not swept: %s", e)

        threading.Thread(target=sweeper, name="dms-checkout-sweep", daemon=True).start()

    return app


app = create_app()


# Put in front of a page the DMS serves into a sandbox (see the dashboard endpoint). It sends the DMS's own
# folder and file addresses to the key endpoints of /api/kpi, which answer without a sign-in and only for the
# folder that page lives in. Everything else the page does is untouched.
BRIDGE = b"""<script>
(function () {
  var key = '__KEY__';
  var here = new URLSearchParams(location.search);
  var me = here.get('path') || '';
  window.DMS = { key: key, api: '/api/kpi', file: me,
                 folder: me.replace(/[\\\\/][^\\\\/]*$/, ''),    // the folder this page lives in (a Windows path: \\ or /)
                 logo: '/dms/logo.png', icon: '/dms/icon.png' };
  var FOLDER = /^(?:https?:\\/\\/[^\\/]+)?\\/api\\/(?:browse|list|files|folder|folders|levels)\\/?(?:\\?(.*))?$/i;
  var FILE = /^(?:https?:\\/\\/[^\\/]+)?\\/api\\/(?:files\\/(?:download|text|raw)|file|download|open|content|read|preview)\\/?(?:\\?(.*))?$/i;
  var sent = window.fetch.bind(window);
  function where(q) {
    var p = new URLSearchParams(q || '');
    return p.get('path') || p.get('folder') || p.get('file') || '';
  }
  window.fetch = function (url, options) {
    try {
      var text = typeof url === 'string' ? url : (url && url.url) || '';
      var folder = text.match(FOLDER), file = !folder && text.match(FILE);
      if (folder || file) {
        var path = where((folder || file)[1]);
        var to = '/api/kpi/' + (folder ? 'files' : 'file') + '?t=' + encodeURIComponent(key)
               + (path ? '&path=' + encodeURIComponent(path) : '');
        // The page has an origin of its own in here, so the call is a cross-origin one. A browser throws
        // away an answer that says "anyone may read this" when the call also sent a sign-in, and the page
        // sees nothing but "failed to fetch" - so the sign-in is left off: the key is what opens the door.
        // No headers of the page's own either: one header the browser does not know by heart turns the
        // call into a question asked first, and a question is one more thing to go wrong. The key says
        // everything these two endpoints need.
        return sent(to, { method: 'GET', credentials: 'omit', mode: 'cors', redirect: 'follow' });
      }
    } catch (e) { /* a page that fetches something unusual is left to do it */ }
    return sent(url, options);
  };
  // Some pages ask the older way. The same addresses, the same key.
  var open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    try {
      var folder = (url || '').match(FOLDER), file = !folder && (url || '').match(FILE);
      if (folder || file) {
        var path = where((folder || file)[1]);
        url = '/api/kpi/' + (folder ? 'files' : 'file') + '?t=' + encodeURIComponent(key)
            + (path ? '&path=' + encodeURIComponent(path) : '');
        arguments[1] = url;
      }
    } catch (e) { /* left as it was */ }
    return open.apply(this, arguments);
  };
})();
</script>
"""


# The page behind /dms/page-test. It is served the way every HTML of the repository is served - sandbox, key,
# bridge - and then asks the DMS the three things such a page asks, so a failure says which step failed
# instead of "failed to fetch".
PAGE_TEST = b"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>DMS page test</title><link rel="icon" href="/dms/icon.png">
<style>body{margin:0;font:15px/1.6 "Segoe UI",system-ui,sans-serif;color:#1f2a37;background:#eef2f7}
header{display:flex;align-items:center;gap:12px;padding:12px 20px;background:#fff;border-bottom:1px solid #e5e7eb}
header img{height:26px}main{max-width:860px;margin:18px auto;padding:0 16px}
.card{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:18px;margin-bottom:14px}
h2{margin:0 0 6px;font-size:15px}.ok{color:#047857}.bad{color:#b91c1c}
pre{white-space:pre-wrap;word-break:break-word;background:#f3f6fa;padding:10px;border-radius:8px;font-size:13px;margin:8px 0 0}</style>
</head><body>
<header><img src="/dms/logo.png" alt="rh" onerror="this.remove()"><b>DMS page test</b></header>
<main id="out"><p class="muted">Asking the DMS...</p></main>
<script>
const out = document.getElementById('out');
const card = (title, ok, text) => {
  const d = document.createElement('div');
  d.className = 'card';
  d.innerHTML = '<h2>' + title + ' <span class="' + (ok ? 'ok">works' : 'bad">failed') + '</span></h2><pre></pre>';
  d.querySelector('pre').textContent = text;
  out.appendChild(d);
};
(async () => {
  out.innerHTML = '';
  const key = (window.DMS && window.DMS.key) || new URLSearchParams(location.search).get('t') || '';
  card('1. The page was given a key', !!key, key ? 'window.DMS.key is there (' + key.slice(0, 6) + '...)'
       : 'No key. The DMS did not put the bridge in front of this page, or the address lost its ?t=.');
  if (!key) return;
  try {
    const r = await fetch('/api/kpi/files?t=' + encodeURIComponent(key), { credentials: 'omit', mode: 'cors' });
    const text = await r.text();
    card('2. The key endpoint answers', r.ok, r.ok
      ? (JSON.parse(text).folders || []).map(f => f.name).slice(0, 12).join(', ') || '(no folders)'
      : 'HTTP ' + r.status + '\\n' + text.slice(0, 300)
        + (r.status === 401 ? '\\n\\n401 is IIS asking for a sign-in: run scripts/Set-DmsKpiKeyAccess.ps1' : ''));
  } catch (e) {
    card('2. The key endpoint answers', false, (e.message || e) +
      '\\n\\n"Failed to fetch" here means the call never reached the DMS: IIS asked for a sign-in this page ' +
      'cannot give (scripts/Set-DmsKpiKeyAccess.ps1), or the policy of this page forbade the call.');
  }
  try {
    const r = await fetch('/api/browse?path=' + encodeURIComponent((window.DMS && window.DMS.folder) || ''));
    const text = await r.text();
    card('3. A page written for the DMS (bridge)', r.ok, r.ok
      ? 'A call to /api/browse was answered - the bridge sent it to /api/kpi/files.'
      : 'HTTP ' + r.status + '\\n' + text.slice(0, 300));
  } catch (e) {
    card('3. A page written for the DMS (bridge)', false, (e.message || e) +
      '\\n\\nThe bridge is what makes /api/browse work from inside a served page. If step 2 worked and this ' +
      'did not, the bridge is missing - the DMS serving this page is older than the bridge.');
  }
})();
</script></body></html>
"""
