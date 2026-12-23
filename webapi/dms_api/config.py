"""Settings, read from environment variables (or a .env file next to the service)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv() -> None:
    env = Path(__file__).resolve().parent.parent / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            value = re.sub(r"\s+#.*$", "", value).strip()       # a comment after the value (" # ...")
            os.environ.setdefault(key.strip(), value.strip("'\""))


def _api_keys(value: str) -> dict:
    from .apikeys import parse
    return parse(value)


def _short_paths(value: str) -> dict:
    """DMS_SHORT_PATHS=02_Customers=\\\\fs\\Customers;01_General=\\\\fs\\General -> {folder: short path}."""
    out = {}
    for part in value.split(";"):
        if "=" in part:
            folder, short = part.split("=", 1)
            if folder.strip() and short.strip():
                out[folder.strip().strip("\\/")] = short.strip().rstrip("\\/")
    return out


# Choice values as stored in the lists. The DocumentControl site is provisioned in Hebrew.
CHOICES = {
    "he": {"Working": "בעבודה", "Submitted": "הוגש לאישור", "Approved_ReadOnly": "מאושר - קריאה בלבד",
           "Created": "נוצר", "SubmittedEvent": "הוגש", "Manual": "ידני",
           "ApprovedEvent": "אושר", "RejectedEvent": "נדחה", "FileDone": "פעולת קובץ הושלמה",
           "FileFailed": "פעולת קובץ נכשלה", "WorkflowService": "שירות תהליכים", "Cancelled": "בוטל",
           "StatusChanged": "שינוי סטטוס", "PermissionChanged": "שינוי הרשאות", "Archived": "בארכיון"},
    "en": {"Working": "Working", "Submitted": "Submitted", "Approved_ReadOnly": "Approved_ReadOnly",
           "Created": "Created", "SubmittedEvent": "Submitted", "Manual": "Manual",
           "ApprovedEvent": "Approved", "RejectedEvent": "Rejected", "FileDone": "FileActionCompleted",
           "FileFailed": "FileActionFailed", "WorkflowService": "WorkflowService", "Cancelled": "Cancelled",
           "StatusChanged": "StatusChanged", "PermissionChanged": "PermissionChanged", "Archived": "Archived"},
}

# Folders the Workflow Service manages next to each controlled file.
WORKFLOW_FOLDERS = ("Working", "Submitted", "Current_ReadOnly", "Obsolete_ReadOnly")


@dataclass
class Settings:
    repository_root: str = ""
    site_url: str = ""                      # https://rhisrael.sharepoint.com/sites/DocumentControl-TEST
    tenant_id: str = ""
    client_id: str = ""                     # app-only access to SharePoint (certificate)
    cert_path: str = ""                     # PEM with the private key
    cert_thumbprint: str = ""
    choice_language: str = "he"
    auth_mode: str = "windows"              # windows | entra | header | dev (see auth.py)
    api_audience: str = ""                  # entra: the app (client) id of the DMS app registration
    spa_client_id: str = ""                 # entra: app id the built-in page signs in with
    user_header: str = "X-MS-CLIENT-PRINCIPAL-NAME"   # header: set by the trusted reverse proxy
    dev_user: str = ""                      # dev: fixed user email, never in production
    acting_as: bool = True                  # DMS_ACTING_AS=0: nobody may be acted as, whatever the list says
    dev_users: list[str] = field(default_factory=list)  # dev: other users to act as (page: "Acting as"), testing only
    dev_ad_check: bool = False              # dev: check AD / NTFS for each user (not the DMS_ADMINS), domain PC only
    remote_signin: str = ""                 # dev: ntlm = other PCs sign in with their own Windows account (ntlm.py); off
    allowed_origins: list[str] = field(default_factory=list)
    document_id_prefix: str = "DMS"
    register_cache_seconds: int = 30
    warm_cache: bool = True                 # read the register ahead, so a page never waits for SharePoint
    customers_folder: str = "02_Customers"  # under the root: one folder per customer
    ocr: bool = True                        # read a scan with Tesseract when nothing else can (DMS_OCR=0 off)
    ocr_languages: str = "heb+eng"          # the Tesseract language data installed on the server
    ocr_max_pages: int = 20                 # of one PDF: a 300 page scan is not worth the wait
    other_customer: str = "Other_Share"     # the customer folder anybody who is not a customer is shared in
    client_root: str = ""                            # the root as other PCs open it (\\server\Shares, not e$)
    short_paths: dict = field(default_factory=dict)
    client_short_paths: dict = field(default_factory=dict)   # DMS_CLIENT_SHORT_PATHS: a share of its own for a folder
    access_script: bool = False             # a new customer gets the department groups (scripts/Set-DmsAccess.ps1)
    max_upload_mb: int = 500
    search_limit: int = 200
    approvals: str = "flow"                 # flow (DC-P1 in Teams) | page (approve on the DMS page; turn DC-P1 off)
    review_site_url: str = ""               # DMS_REVIEW_SITE_URL: the site approvers open the document on (default: the DC site)
    review_library: str = "Approvals"       # the library there; empty turns the SharePoint review off
    review_pull_seconds: int = 45           # how often Approvals asks SharePoint whether a copy was edited
    view_library: str = "Views"             # where a copy only to be read goes: no standing rights for anybody
    checkout_hours: int = 8                 # DMS_CHECKOUT_HOURS: a file left out for editing comes back by itself
    view_minutes: int = 30                  # DMS_VIEW_MINUTES: a copy only being read goes away this soon
    ex_site_url: str = ""                   # Large File Exchange site, for sharing approved files with customers
    ex_library: str = "TemporaryUploads"
    ex_folder: str = "Outbound"
    shared_log: str = "Shared/DMS-Shared-Log.csv"  # per customer folder: every share appended (empty: off)
    first_load_approver: str = "dms_approval@rh.co.il"  # First loading "DMS approval": recorded as the approver
    # On: whoever may SEE a folder may put a document in it, because the DMS writes the file with its own
    # account - the person's own rights on the file server are not what carries it. Off (the default):
    # AD must give them a write right there, as everywhere else. Changing or removing something always
    # asks for a write right, whatever this says.
    add_with_dms_rights: bool = False
    # While the DMS is being set up, the structure itself still changes: a department folder is renamed, a
    # shape gains a folder, something made by hand has to go. Those are refused to everybody, blueprint and
    # skeleton alike, because they are the company's shape and not one person's folder. On (DMS_ADMIN_EDITS_STRUCTURE=1),
    # a DMS super user may change them from the page - and every such change is written to Control Audit, so
    # the structure's own history is answerable afterwards. It says nothing about AD: the super user still
    # needs the rights on the folder.
    # The named accounts that may do it - nobody by default, one or two while the DMS is being set up:
    # DMS_STRUCTURE_ADMINS=roneno@rh.co.il
    structure_admins: list[str] = field(default_factory=list)
    # How long the key a sandboxed page is given stays good (it reads one folder, in the name of the
    # person who opened the page, and their AD rights are checked again on every call).
    page_key_hours: int = 8
    # Where the WidgetBuilder lives. Empty: Add New KPI is offered greyed, with the reason.
    kpi_builder_url: str = ""      # WidgetBuilder: where it lives (DMS_WIDGET_BUILDER_URL)
    # The customer folder a new customer is cut from: its folders and, on the file server, the AD
    # permissions on them. Empty or missing: the blueprint folders are made and nothing is copied.
    customer_skeleton: str = "Customer_Skeleton"
    # One folder per employee, cut from a skeleton of its own - the same idea, under HR (HRPortal asks the
    # DMS to make them; the DMS owns its folders).
    employees_folder: str = "01_General/HR/Employees"
    employee_skeleton: str = "Employee_Skeleton"
    employees_obsolete: str = "01_General/HR/Employees_Obsolete_ReadOnly"
    candidates_folder: str = "01_General/HR/Candidates"
    candidate_skeleton: str = "Candidate_Skeleton"
    candidates_obsolete: str = "01_General/HR/Candidates_Obsolete_ReadOnly"
    candidate_retention_months: int = 0     # 0 (the default): an obsolete candidate folder is never deleted
    # Applications that call the DMS without a person behind them: name:key:scopes, separated by |.
    # Empty: no application can call it, and the machine API answers nothing.
    api_keys: dict = field(default_factory=dict)
    # A page the DMS serves runs in a sandbox: an origin of its own, so it cannot act as the person
    # reading it. 0 serves it as part of the DMS instead - its own calls then work with that person's
    # sign-in, and a page that arrives from a shared folder can do whatever they could. Only for a site
    # that will not let the key endpoints answer without a sign-in (scripts\Set-DmsKpiKeyAccess.ps1).
    page_sandbox: bool = True
    submitted_editable: bool = True        # during approval the owner and the approvers may edit (remarks) the submitted file
    ex_days: int = 3                        # shared files are removed from the Exchange site N days after their last share (0: never)
    ex_shortcut: bool = True                # add a OneDrive shortcut DMS_<Customer> to the customer folder
    ex_shortcut_folder: str = "DMS Shortcuts"  # the OneDrive folder that holds the shortcuts (created if missing)
    fl_check_url: str = ""                  # File Linker WebAPI#1 (is a path registered?), {path} in the URL
    fl_update_url: str = ""                 # File Linker WebAPI#2 (replace a registered path)
    fl_update_method: str = "POST"
    fl_update_body: str = ""                # JSON template with {old} and {new}
    fl_registered_field: str = ""
    fl_auth: str = "windows"                # windows | bearer | none
    fl_token: str = ""
    notify: bool = True                     # page approvals: write DMS Notifications (email + Teams by DC-P2)
    page_url: str = ""                      # the DMS page address used in notification links
    admins: list[str] = field(default_factory=list)   # DMS super users: submit any document, see all workflows
    sp_auth: str = "certificate"            # certificate (server) | interactive (pilot on a PC, your own sign-in)
    file_service_seconds: int = 0           # >0: run the Workflow Service file moves inside the web service
    sharepoint: str = "online"              # online | memory (try the page on a PC without SharePoint)
    ai_url: str = ""                        # AI Insights: Open WebUI, e.g. https://chat.ai.rh-global.com
    ai_token: str = ""                      # service account token / API key of Open WebUI
    ai_model: str = "org-chat"              # the model the RH AI chat page uses
    ai_path: str = "/stream"                # the chat endpoint under DMS_AI_URL
    ai_upload_path: str = "/upload"         # file upload (📎) under DMS_AI_URL; empty: send the file's text
    ai_max_tokens: int = 4096
    ai_max_chars: int = 60000               # document text sent with a question about a file
    ai_knowledge_ids: list[str] = field(default_factory=list)   # knowledge bases for general questions
    ai_max_file_mb: int = 25
    delegation_days: int = 3                # a delegation is valid this many working days after today
    weekend: list[int] = field(default_factory=lambda: [4, 5])   # Friday, Saturday (Python weekday numbers)
    rag_url: str = ""                       # AI Insights RAG tools (n8n), e.g. https://aiportal.ai.rh-global.com/webhook
    rag_tools: list[str] = field(default_factory=list)          # tools offered on the page, e.g. qms
    rag_token: str = ""                     # optional bearer token of the webhook
    protected_depth: int = 2                # 02_Customers\Customer_A and above cannot be renamed or deleted

    @property
    def api_scope(self) -> str:
        if not self.api_audience:
            return ""
        base = self.api_audience if "://" in self.api_audience else f"api://{self.api_audience}"
        return f"{base}/access_as_user"

    @property
    def choices(self) -> dict[str, str]:
        return CHOICES[self.choice_language]

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv()
        e = os.environ.get
        return cls(
            repository_root=e("DMS_REPOSITORY_ROOT", ""),
            site_url=e("DMS_SITE_URL", "").rstrip("/"),
            tenant_id=e("DMS_TENANT_ID", ""),
            client_id=e("DMS_CLIENT_ID", ""),
            cert_path=e("DMS_CERT_PATH", ""),
            cert_thumbprint=e("DMS_CERT_THUMBPRINT", ""),
            choice_language=e("DMS_CHOICE_LANGUAGE", "he"),
            auth_mode=e("DMS_AUTH_MODE", "windows"),
            api_audience=e("DMS_API_AUDIENCE", ""),
            spa_client_id=e("DMS_SPA_CLIENT_ID", ""),
            user_header=e("DMS_USER_HEADER", "X-MS-CLIENT-PRINCIPAL-NAME"),
            dev_user=e("DMS_DEV_USER", ""),
            acting_as=e("DMS_ACTING_AS", "1") not in ("0", "false", "no", "off"),
            dev_users=[a.strip().lower() for a in e("DMS_DEV_USERS", "").split(",") if a.strip()],
            dev_ad_check=e("DMS_DEV_AD_CHECK", "").strip().lower() in ("1", "true", "yes", "on"),
            remote_signin=e("DMS_REMOTE_SIGNIN", "ntlm" if os.name == "nt" else "off").strip().lower(),
            allowed_origins=[o.strip() for o in e("DMS_ALLOWED_ORIGINS", "").split(",") if o.strip()],
            document_id_prefix=e("DMS_DOCUMENT_ID_PREFIX", "DMS"),
            register_cache_seconds=int(e("DMS_REGISTER_CACHE_SECONDS", "30")),
            warm_cache=e("DMS_WARM_CACHE", "1").strip().lower() not in ("0", "false", "no", "off"),
            customers_folder=e("DMS_CUSTOMERS_FOLDER", "02_Customers"),
            ocr=e("DMS_OCR", "1").strip().lower() not in ("0", "false", "no", "off"),
            ocr_languages=e("DMS_OCR_LANGUAGES", "heb+eng").strip() or "heb+eng",
            ocr_max_pages=int(e("DMS_OCR_MAX_PAGES", "20") or 20),
            other_customer=e("DMS_OTHER_CUSTOMER", "Other_Share"),
            client_root=e("DMS_CLIENT_ROOT", ""),
            client_short_paths=_short_paths(e("DMS_CLIENT_SHORT_PATHS", "")),
            short_paths=_short_paths(e("DMS_SHORT_PATHS", "")),
            access_script=e("DMS_ACCESS_SCRIPT", "").strip().lower() in ("1", "true", "yes", "on"),
            max_upload_mb=int(e("DMS_MAX_UPLOAD_MB", "500")),
            search_limit=int(e("DMS_SEARCH_LIMIT", "200")),
            protected_depth=int(e("DMS_PROTECTED_DEPTH", "2")),
            sharepoint=e("DMS_SHAREPOINT", "online"),
            sp_auth=e("DMS_SP_AUTH", "certificate"),
            approvals=e("DMS_APPROVALS", "flow"),
            review_site_url=e("DMS_REVIEW_SITE_URL", "").rstrip("/"),
            review_library=e("DMS_REVIEW_LIBRARY", "Approvals").strip("/"),
            review_pull_seconds=int(e("DMS_REVIEW_PULL_SECONDS", "45") or 45),
            view_library=e("DMS_VIEW_LIBRARY", "Views").strip("/"),
            checkout_hours=int(e("DMS_CHECKOUT_HOURS", "8") or 8),
            view_minutes=int(e("DMS_VIEW_MINUTES", "30") or 30),
            ex_site_url=e("DMS_EX_SITE_URL", "").rstrip("/"),
            ex_library=e("DMS_EX_LIBRARY", "TemporaryUploads"),
            ex_folder=e("DMS_EX_FOLDER", "Outbound"),
            ex_days=int(e("DMS_EX_DAYS", "3")),
            first_load_approver=e("DMS_FIRST_LOAD_APPROVER", "dms_approval@rh.co.il").strip().lower(),
            add_with_dms_rights=e("DMS_ADD_WITH_DMS_RIGHTS", "").strip().lower() in ("1", "true", "yes", "on"),
            structure_admins=[x.strip().lower() for x in e("DMS_STRUCTURE_ADMINS", "").split(",") if x.strip()],
            page_key_hours=int(e("DMS_PAGE_KEY_HOURS", "8") or 8),
            # It was called the KPI Builder; an .env that still says so is read all the same
            kpi_builder_url=(e("DMS_WIDGET_BUILDER_URL", "") or e("DMS_KPI_BUILDER_URL", "")).strip(),
            customer_skeleton=e("DMS_CUSTOMER_SKELETON", "Customer_Skeleton").strip(),
            employees_folder=e("DMS_EMPLOYEES_FOLDER", "01_General/HR/Employees").strip().strip("/\\"),
            employee_skeleton=e("DMS_EMPLOYEE_SKELETON", "Employee_Skeleton").strip(),
            employees_obsolete=e("DMS_EMPLOYEES_OBSOLETE_FOLDER",
                                 "01_General/HR/Employees_Obsolete_ReadOnly").strip().strip("/\\"),
            candidates_folder=e("DMS_CANDIDATES_FOLDER", "01_General/HR/Candidates").strip().strip("/\\"),
            candidate_skeleton=e("DMS_CANDIDATE_SKELETON", "Candidate_Skeleton").strip(),
            candidates_obsolete=e("DMS_CANDIDATES_OBSOLETE_FOLDER",
                                  "01_General/HR/Candidates_Obsolete_ReadOnly").strip().strip("/\\"),
            candidate_retention_months=int(e("DMS_CANDIDATE_RETENTION_MONTHS", "0") or 0),
            api_keys=_api_keys(e("DMS_API_KEYS", "")),
            page_sandbox=e("DMS_PAGE_SANDBOX", "1").strip().lower() not in ("0", "false", "no", "off"),
            submitted_editable=e("DMS_SUBMITTED_EDITABLE", "true").lower() not in ("0", "false", "no", "off"),
            shared_log=e("DMS_SHARED_LOG", "Shared/DMS-Shared-Log.csv").strip("/\\ "),
            ex_shortcut=e("DMS_EX_SHORTCUT", "true").lower() not in ("0", "false", "no", "off"),
            ex_shortcut_folder=e("DMS_EX_SHORTCUT_FOLDER", "DMS Shortcuts").strip("/\\ "),
            fl_check_url=e("DMS_FL_CHECK_URL", ""),
            fl_update_url=e("DMS_FL_UPDATE_URL", ""),
            fl_update_method=e("DMS_FL_UPDATE_METHOD", "POST"),
            fl_update_body=e("DMS_FL_UPDATE_BODY", ""),
            fl_registered_field=e("DMS_FL_REGISTERED_FIELD", ""),
            fl_auth=e("DMS_FL_AUTH", "windows"),
            fl_token=e("DMS_FL_TOKEN", ""),
            notify=e("DMS_NOTIFY", "1") not in ("0", "false", "no"),
            page_url=e("DMS_PAGE_URL", ""),
            admins=[a.strip().lower() for a in e("DMS_ADMINS", "").split(",") if a.strip()],
            file_service_seconds=int(e("DMS_FILE_SERVICE_SECONDS", "0")),
            ai_url=e("DMS_AI_URL", "https://chat.ai.rh-global.com"),
            ai_token=e("DMS_AI_TOKEN", ""),
            ai_model=e("DMS_AI_MODEL", "org-chat"),
            ai_path=e("DMS_AI_PATH", "/stream"),
            ai_upload_path=e("DMS_AI_UPLOAD_PATH", "/upload"),
            ai_max_tokens=int(e("DMS_AI_MAX_TOKENS", "4096")),
            ai_max_chars=int(e("DMS_AI_MAX_CHARS", "60000")),
            ai_knowledge_ids=[k.strip() for k in e("DMS_AI_KNOWLEDGE_IDS", "").split(",") if k.strip()],
            ai_max_file_mb=int(e("DMS_AI_MAX_FILE_MB", "25")),
            delegation_days=int(e("DMS_DELEGATION_DAYS", "3")),
            weekend=[["mon", "tue", "wed", "thu", "fri", "sat", "sun"].index(d.strip().lower()[:3])
                     for d in e("DMS_WEEKEND", "fri,sat").split(",") if d.strip()],
            rag_url=e("DMS_RAG_URL", "https://aiportal.ai.rh-global.com/webhook"),
            rag_tools=[k.strip() for k in e("DMS_RAG_TOOLS", "qms").split(",") if k.strip()],
            rag_token=e("DMS_RAG_TOKEN", ""),
        )
