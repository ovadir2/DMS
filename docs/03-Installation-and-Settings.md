# 03 - Installation and settings

Everything needed to put the DMS on a server, and every setting it reads. The DMS was installed this way;
The same steps install it again elsewhere; nothing here is particular to one server.

---

## 1. What the DMS is made of

| Piece | Where it runs | What it does |
| --- | --- | --- |
| The repository | The file server (`E:\Shares`, shared as `\\RHFS02\...`) | The documents themselves. Nothing else holds content |
| The web service | IIS on the file server, `webapi/` (FastAPI behind HttpPlatformHandler) | The page and the API: what people see, and every rule |
| SharePoint | Microsoft 365, two sites | The register, Control Audit, approval decisions, the copies people read and edit, and the exchange with customers |
| The AI portal | n8n, outside the DMS | Answers questions from the Markdown the DMS writes beside each released document |

The web service is the only thing with rights on the file server. Everyone else works through it.

## 2. Before you start

- A Windows server that can see the repository, with **IIS**, **HttpPlatformHandler** and **Python 3.11+**.
- An account for the DMS to run as: a domain account or a gMSA (here: `RH\gmsa-dms-pilot$`, which keeps the name it was created with).
  It needs **Modify** on the repository; nobody else needs write access on `Current_ReadOnly`.
- **PowerShell 7.4+** and `Install-Module PnP.PowerShell` on the machine that provisions SharePoint.
- An **Entra app registration** for the DMS, with a certificate, and `Sites.Selected` granted on each site -
  for **SharePoint** and for **Graph** separately. They are two grants and the second is the one forgotten.
- A certificate for the site, and a DNS name (`dms.rh.tech`).

## 3. SharePoint

```powershell
cd scripts
./Provision-DMS.ps1 -TenantName rhisrael -ClientId <app id> -OwnerUpn it.admin@rh.co.il -Language he
./Grant-DmsSitePermission.ps1 -Site <site url> -AppId <app id>      # SharePoint and Graph
python new_dms_cert.py                                              # the certificate, then upload it to the app
```

Two libraries the DMS uses and cannot create itself (an app-only account may not create a list - SharePoint
answers `403 UnauthorizedAccessException`), so make them by hand on the control site:

- **`Approvals`** - the copy a person edits while a document is being approved.
- **`Views`** - was the copy people read; since the DMS fetches the PDF and deletes the copy at once, it stays
  empty. Keep it, with **no standing permissions on it at all**: a standing permission beats the "view" in a
  sharing link, which is how a reading copy once became editable.

## 4. The file server

```powershell
./New-DmsFileServerTree.ps1 -Root E:\Shares -CreateAdGroups -ApplyAcl     # the tree and its AD groups
./Set-DmsAccess.ps1 -Root E:\Shares                                        # department access from dms-access.csv
./Protect-DmsReadOnly.ps1                                                  # released folders: read only for everyone but the DMS
```

`Protect-DmsReadOnly.ps1` finds the root in `webapi\.env` and the account from the site's application pool.
It keeps the AD groups a folder already had and leaves them Read and Execute; only the DMS keeps Modify. Run
it once after installing, and again if folders were created while the service was down.

## 5. The web service

```powershell
git clone https://github.com/ovadir2/dms C:\DMS\app
cd C:\DMS\app\webapi
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install xlrd           # so a legacy .xls can be read for the AI
copy .env.example .env                                   # then fill it in (section 7)
```

`webapi\web.config` is this installation's own - its paths, its site - so it is **not** in the repository: copy `webapi\web.config.example` to `webapi\web.config` and fill in the paths. A pull then never fights with it.

IIS: a site whose physical path is `C:\DMS\app\webapi`, with **Windows Authentication** on and anonymous off,
its application pool running as the DMS account, and `web.config` pointing HttpPlatformHandler at
`.venv\Scripts\python.exe -m uvicorn dms_api.main:app`.

Start and check it:

```powershell
.\scripts\Restart-Dms.ps1          # recycles the pool and waits for /api/options to answer
```

`iisreset` is **not** the way - it leaves the site stopped.

## 6. After installing

```powershell
.\scripts\Compare-DmsTree.ps1 -Path "01_General"     # the DMS and the disk agree
.\scripts\New-DmsMarkdown.ps1                        # what has no Markdown yet
.\scripts\New-DmsMarkdown.ps1 -Write                 # write it
```

The same pass removes any `.md` left in an `Obsolete_ReadOnly` or `Submitted` folder: the Markdown is what
the AI reads, and it answers from the revision in force, which lives in `Current_ReadOnly` only.

A format nothing can read on the server - a legacy `.doc`, a `.ppt` - goes through SharePoint: the pass asks
it for a PDF of the document, reads the pages (pypdf) and removes the copy at once. It needs `.env` filled in
(section 7) and `DMS_REVIEW_LIBRARY` set; without them such a file is reported as "nothing to read".

Then **First loading** (super users, ⋮ menu) registers what is already on the server, and
`docs/11-Project-Context.md` says why each of these is as it is.

Later, whenever somebody has been working on the file server directly:

```powershell
.\scripts\Sync-DmsFileServer.ps1            # what it would do
.\scripts\Sync-DmsFileServer.ps1 -Write     # put the two back in step
```

## 6a. "I may see the folder but New document and Upload are not there"

The DMS shows those commands where AD lets that person write. Open, signed in as them:

```
https://dms.rh.tech/api/diagnostics/access?path=02_Customers\Customer_A
```

It says what Windows answered for them on that folder, bit by bit, what the DMS asked for, and whether the
place is one the DMS keeps read only anyway (a workflow folder, a blueprint folder). Adding a file needs
*write data* and *append data*; `DMS_STRICT_ACCESS_CHECK=1` goes back to asking for the whole Write right
(extended attributes and attributes included), which an ACL set by hand often does not grant.

If the rights on the file server are not going to be given at all, `DMS_ADD_WITH_DMS_RIGHTS=1` lets whoever
may **see** a folder put a document in it: the DMS writes the file with its own account, as it already does
for an approver who has no rights there. Changing or removing something still asks AD for a write right, and
the workflow and blueprint folders stay out of reach either way.

## 7. Settings (`webapi\.env`)

**The first occurrence of a key wins.** A leftover line above is the usual reason a setting "does not take".

### The essentials

| Key | Default | What it does |
| --- | --- | --- |
| `DMS_REPOSITORY_ROOT` | - | The repository root, e.g. `E:\Shares` |
| `DMS_SITE_URL` | - | The control site in SharePoint |
| `DMS_TENANT_ID`, `DMS_CLIENT_ID` | - | The Entra app the DMS signs in as |
| `DMS_CERT_PATH`, `DMS_CERT_THUMBPRINT` | - | Its certificate (the DMS warns 45 days before it expires) |
| `DMS_ADMINS` | - | The DMS super users, by email |
| `DMS_FILE_SERVICE_SECONDS` | `0` | How often the upkeep pass runs. **0 means never**: set it to `60` |

### Who the user is

| Key | Default | What it does |
| --- | --- | --- |
| `DMS_AUTH_MODE` | `windows` | `windows` (IIS signs people in), `entra` (from outside), `dev` (a named user - never in production) |
| `DMS_DEV_USER` | - | Testing only: who you are (never in production - it fixes who everybody is) |
| `DMS_DEV_USERS` | - | Who a super user may act as (the ⋮ menu, "Acting as"): a list of accounts, and nobody outside it. Empty means nobody. It works under Windows sign-in too - it is a command of the DMS, not a testing switch |
| `DMS_ACTING_AS` | `1` | `0` takes "Acting as" away from everyone, whatever `DMS_DEV_USERS` says |
| `DMS_DEV_AD_CHECK` | - | Check AD rights as that user, for testing permissions |
| `DMS_REMOTE_SIGNIN` | `ntlm` | How another PC on the network signs in |
| `DMS_API_AUDIENCE`, `DMS_SPA_CLIENT_ID`, `DMS_USER_HEADER`, `DMS_ALLOWED_ORIGINS` | - | For `entra` mode |

### The repository

| Key | Default | What it does |
| --- | --- | --- |
| `DMS_EMPLOYEES_FOLDER` | `01_General/HR/Employees` | One folder per employee, by Synel employee id. HRPortal asks the DMS to make them; the DMS owns them |
| `DMS_EMPLOYEES_OBSOLETE_FOLDER` | `01_General/HR/Employees_Obsolete_ReadOnly` | Where the file of somebody who left is kept: moved there whole, read only, never deleted. A rehire brings the same folder back |
| `DMS_CANDIDATES_FOLDER` | `01_General/HR/Candidates` | One folder per candidate (`CAND-0001`), for the CV, the interview notes and the hiring approval. A candidate has no Synel number, so no employee file yet |
| `DMS_CANDIDATE_SKELETON` | `Candidate_Skeleton` | The folder a candidate folder is cut from (`01_CV`, `02_Interviews`, `03_Approval`), with the AD permissions on them and never its documents |
| `DMS_CANDIDATES_OBSOLETE_FOLDER` | `01_General/HR/Candidates_Obsolete_ReadOnly` | Rejected or cancelled candidates, moved there whole and read only |
| `DMS_CANDIDATE_RETENTION_MONTHS` | `0` | How long an archived candidate folder is kept. `0` (the default): never deleted. HR decides the number; each deletion is a Control Audit row |
| `DMS_EMPLOYEE_SKELETON` | `Employee_Skeleton` | The folder an employee file is cut from: its subfolders and the AD permissions on them (the restricted ones stay restricted), never its documents |
| `DMS_OCR` | `1` | Read a scan with Tesseract when nothing else can: the last resort, after the DMS's own readers, markitdown and SharePoint's PDF all came back empty. It needs Tesseract installed beside the DMS (`pytesseract`, `Pillow`, `PyMuPDF`, and the language data); without them it quietly does nothing and the document gets a card. `0` turns it off |
| `DMS_OCR_LANGUAGES` | `heb+eng` | The Tesseract language data installed on the server |
| `DMS_OCR_MAX_PAGES` | `20` | Of one PDF: a three hundred page scan is not worth the wait |
| `DMS_OTHER_CUSTOMER` | `Other_Share` | The folder of the customers list that takes anybody who is not a customer of their own: one-off recipients, suppliers, a person. A share goes to a folder of that list and nowhere else |
| `DMS_CUSTOMERS_FOLDER` | `02_Customers` | The customers root |
| `DMS_PROTECTED_DEPTH` | `2` | How deep the company structure is protected from rename and delete |
| `DMS_SHORT_PATHS`, `DMS_CLIENT_ROOT`, `DMS_CLIENT_SHORT_PATHS` | - | The drive letters and UNC paths people see, so a path opens on their PC |
| `DMS_MAX_UPLOAD_MB` | `500` | The largest file that may be uploaded |
| `DMS_SEARCH_LIMIT` | `200` | How many results a search returns |
| `DMS_DOCUMENT_ID_PREFIX` | `DMS` | The document ID prefix |
| `DMS_REGISTER_CACHE_SECONDS` | `30` | How long the register is held in memory |
| `DMS_ACCESS_SCRIPT` | - | `1`: run `Set-DmsAccess.ps1` for a new customer folder |

### Approvals, reading and editing

| Key | Default | What it does |
| --- | --- | --- |
| `DMS_APPROVALS` | `flow` | `page`: approvals happen in the DMS, and nothing outside it is needed. `flow`: Power Automate / Teams, for a site that has them |
| `DMS_REVIEW_SITE_URL`, `DMS_REVIEW_LIBRARY` | `Approvals` | Where the editing copy lives |
| `DMS_WARM_CACHE` | `1` | Read the register, the audit and the Approver Matrix a moment before they go stale, in the background, so whoever opens a page does not pay the SharePoint round trip. `0` turns it off |
| `DMS_REVIEW_PULL_SECONDS` | `45` | How often Approvals asks SharePoint whether a copy was edited there. It asked for every document on every load, which is a round trip per row; the approval itself always pulls, so nothing an approver wrote is lost to this |
| `DMS_FIND_CACHE_SECONDS` | `60` | How long the search of last resort is remembered. A record whose file is gone makes the DMS walk the whole repository; Approvals and My workflows ask for every row. `0` turns it off |
| `DMS_VIEW_LIBRARY` | `Views` | Where a reading copy is made before the DMS fetches it and deletes it. The DMS makes this library read only: it stops inheriting the site's permissions and everyone who could write there is left with Read, so a reader cannot type into the copy made for them. It is set at the first reading copy after a restart, so a library created by hand is corrected on its own |
| `DMS_WIDGET_BUILDER_URL` | - | WidgetBuilder's address: `https://widgetbuilder.rh.tech`. It was called the KPI Builder, and `DMS_KPI_BUILDER_URL` is still read where an installation kept that line. Empty: the page offers no **＋ New KPI** or **Edit KPI** (there is nowhere to open), and the Builder can still publish through `/api/v1/kpi/publish` |
| `DMS_CHECKOUT_HOURS` | `8` | A document left open for editing comes back by itself after this |
| `DMS_VIEW_MINUTES` | `30` | How long an old-style reading copy may linger |
| `DMS_SUBMITTED_EDITABLE` | `true` | Approvers may edit the submitted copy |
| `DMS_DELEGATION_DAYS`, `DMS_WEEKEND` | `3`, `fri,sat` | How long a delegation lasts, and which days are not working days |
| `DMS_FIRST_LOAD_APPROVER` | `dms_approval@rh.co.il` | Who First loading records as the approver |
| `DMS_NOTIFY` | `1` | Send notifications |
| `DMS_PAGE_URL` | - | The address used in notifications and links |

### Exchange with customers

| Key | Default | What it does |
| --- | --- | --- |
| `DMS_EX_SITE_URL`, `DMS_EX_LIBRARY`, `DMS_EX_FOLDER` | `TemporaryUploads`, `Outbound` | The exchange site and where shared files go |
| `DMS_EX_DAYS` | `3` | How long a shared file stays |
| `DMS_EX_SHORTCUT`, `DMS_EX_SHORTCUT_FOLDER` | `true`, `DMS Shortcuts` | A shortcut for whoever shares |
| `DMS_SHARED_LOG` | `Shared/DMS-Shared-Log.csv` | The share log kept beside the customer's folder |

### The AI

| Key | Default | What it does |
| --- | --- | --- |
| `DMS_AI_URL`, `DMS_AI_TOKEN`, `DMS_AI_MODEL` | the RH chat | Ask the RH AI from the page |
| `DMS_AI_PATH`, `DMS_AI_UPLOAD_PATH`, `DMS_AI_MAX_TOKENS`, `DMS_AI_MAX_CHARS`, `DMS_AI_MAX_FILE_MB`, `DMS_AI_KNOWLEDGE_IDS` | | How it is called |
| `DMS_RAG_URL`, `DMS_RAG_TOOLS`, `DMS_RAG_TOKEN` | the AI portal, `qms` | The QMS knowledge the page can ask |

### File Linker (First loading)

| Key | Default | What it does |
| --- | --- | --- |
| `DMS_FL_CHECK_URL`, `DMS_FL_UPDATE_URL`, `DMS_FL_UPDATE_METHOD`, `DMS_FL_UPDATE_BODY`, `DMS_FL_REGISTERED_FIELD`, `DMS_FL_AUTH`, `DMS_FL_TOKEN` | - | Moving an old link to the document's new home |
| `DMS_CUSTOMER_SKELETON` | `Customer_Skeleton` | The customer folder a new customer is cut from - its folders and the AD rights on them. `Customer_Skelton` answers to it too |
| `DMS_API_KEYS` | - | Applications that may call `/api/v1/...`: `name:key:scopes` (`customers`, `documents`, `files`), several separated by `\|`. Empty: none can |

### Testing only

| Key | What it does |
| --- | --- |
| `DMS_SHAREPOINT=memory` | The playground register: no SharePoint at all |
| `DMS_SP_AUTH=interactive` | Sign in to SharePoint with a browser instead of a certificate |
| `DMS_OFFICE_NATIVE_PATH=1` | Give Office the path instead of a `file://` link, where a PC refuses the URL form |
| `DMS_OFFICE_FILE_URL` | Kept for the same reason, the other way round |

## 8. The scripts

| Script | What it is for |
| --- | --- |
| `Provision-DMS.ps1` | Creates both SharePoint sites with everything in them |
| `Grant-DmsSitePermission.ps1` | `Sites.Selected` for the app, SharePoint and Graph |
| `Connect-DmsGroups.ps1` | The Entra groups and their SharePoint membership |
| `New-DmsFileServerTree.ps1` | The repository tree, its AD groups and NTFS permissions |
| `Set-DmsAccess.ps1`, `Get-DmsAccess.ps1` | Department access on the folders, from `dms-access.csv` |
| `Protect-DmsReadOnly.ps1` | Released folders: read only for everyone but the DMS |
| `New-DmsMarkdown.ps1` | The Markdown beside every released document, in one pass (`-Rewrite` writes it again for the ones that have one) |
| `Repair-DmsDashboards.ps1` | Dashboard pages (`dashboard_*.html`) released into `Current_ReadOnly` before the DMS knew they are tools: moved back into their folder, writable |
| `Repair-DmsRegister.ps1` | After files or folders were removed on the file server itself: a record whose file moved is pointed at it, a record whose file is gone is archived and says so in Control Audit, Markdown beside nothing and stale check-outs go, missing blueprint folders are listed |
| `Sync-DmsFileServer.ps1` | **After files were added or deleted by hand on the file server**: one pass over everything - records against files, files nobody registered, read-only flags, dashboards, Markdown, missing blueprint folders |
| `Sync-DmsCustomerAccess.ps1` | The skeleton's permissions, folder by folder, onto customers that already exist: a group named after the skeleton becomes that customer's own (`RH-DMS-Customer_Skeleton-RW` ← `RH-DMS-Elbit-RW`), and a folder whose group AD does not have is left alone and named in the report. Shows what it would do; `-Apply` writes |
| `New-DmsEmployee.ps1` | An employee file (or a list of them, `-FromCsv`) cut from `Employee_Skeleton`: the folders and the permissions, no documents. Shows what it would do; `-Apply` writes |
| `New-DmsCustomer.ps1` | A new customer cut from `Customer_Skeleton`: its folders and the NTFS permissions on them. `-MakeSkeletonFrom Customer_A` does the one-time rename |
| `New-DmsApiKey.ps1` | A key for an application that calls the DMS (`/api/v1/...`), with a name and what it may read (`docs/09-Machine-API.md`) |
| `New-DmsNotifyFlowPackage.ps1` | The Power Automate flow that sends the notifications (DC-P2): the DMS writes a row to the DMS Notifications list at every step and the flow sends it as mail and to Teams. The approvals themselves stay on the DMS page |
| `New-DmsApiDocs.ps1` | Writes `docs/10-Swagger.md` from the API itself - run it after adding or changing an endpoint |
| `Open-DmsSwagger.ps1` | Checks that the DMS answers its OpenAPI document and opens Swagger UI (`-Redoc`, `-NoOpen`) |
| `Clear-DmsTestDocuments.ps1` | Takes test documents out of the DMS by title (`-Title AI-TEST`, more than one allowed): withdrawn out of a real approver's Approvals, released file removed, record removed, and the register rows the page cannot remove cleared afterwards. Shows what it would do; `-Apply` writes. The Approver Matrix and real documents are not touched |
| `Test-DmsSmoke.ps1` | The whole walk against the installation that is really running, as the person it is told to run as, saying which requirement each step proves. It works with real files from `scripts\samples` - a Word procedure, a workbook under the same name, a PDF drawing and a text note - so Word, Excel, PDF, text, View and the Markdown are all exercised; `-Clean` removes it. it works with the DMS's test accounts only (`dms-lab`, `roneno`), so a run never sends a real person an approval they did not ask for - `-AnyPerson` lifts that for a run they agreed to; `-DocumentType 'נוהל','הוראת עבודה'` registers the workflow documents as those types in turn (the register's own types, checked before the walk starts; `-DocumentArea` the same); `-Delegate <someone@rh.co.il> -AnyPerson` adds the step that passes an approval on (it needs a third person); `-ShareWith <address> -ShareCustomer <folder>` adds the share outside the company, which really goes out. Every run writes the whole walk, line by line, to `%TEMP%\DMS-Smoke <date>.txt` (`-Report` puts it elsewhere) |
| `Reset-DmsPilotData.ps1` | Clears what was played with before go-live - the SharePoint lists and libraries, and the file server back to the blueprint. Says what it would do; `-Write` does it |
| `Rename-DmsToProduction.ps1` | The rename in one command: the `.env` lines, the IIS names, the restart and the readiness check. Says what it would do; `-Write` does it |
| `Move-DmsFolder.ps1` | Renames the installation folder (the DMS runs from `C:\DMS-Pilot`, which kept its name) and repoints IIS, `web.config` and what else names it |
| `Update-DmsBlueprint.ps1` | Learns the departments and folders this company really has, so they count as the structure (grey, kept, with their KPIs folder) |
| `Set-DmsKpiKeyAccess.ps1` | Lets `/api/kpi` answer a page the DMS serves into a sandbox (it has no sign-in to send; the key in its address is what authorizes it) |
| `Compare-DmsTree.ps1` | What the DMS shows against what is on the disk |
| `Restart-Dms.ps1` | Reload the service (`-ComputerName` from another machine) |
| `New-DmsOwnerMail.ps1` | A short letter to each department's owners |
| `Set-DmsDrives.ps1`, `Set-DmsShortPaths.ps1` | What a user's PC needs to open a path in one click |
| `new_dms_cert.py` | A certificate for the Entra app |

## 9. When something is wrong

| What you see | Where to look |
| --- | --- |
| The page does not change after a pull | The page is served with `no-store`; Ctrl+F5, and check `git log --oneline -1` on the server |
| A document opens read-write that should not | `Protect-DmsReadOnly.ps1`, then `icacls` on the folder: your groups should have `(RX)` and only the DMS `(M)` |
| No Markdown beside a document | The log says why; `.xls`, `.doc`, `.ppt` and scanned PDFs cannot be read |
| A document stays "out for editing" | The upkeep pass is off (`DMS_FILE_SERVICE_SECONDS=0`) or Office never released its lock |
| SharePoint refuses something | ⋮ menu → **SharePoint check**: every list, the last errors, and a test notification |
| The service log | `webapi\logs\*.log` (HttpPlatformHandler names each file) |
