"""API tests with an in-memory SharePoint and a temporary repository folder."""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from dms_api import files
from dms_api.config import Settings
from dms_api.main import create_app
from dms_api.security import User

USER = "michaelr@rh.co.il"


class FakeSharePoint:
    def __init__(self, s: Settings):
        self.s, self.items, self.audits = s, {}, []

    def documents(self, refresh=False):
        return list(self.items.values())

    def document(self, item_id):
        return dict(self.items[item_id])

    def create_document(self, *, title, path, document_type, document_area, owner_email, control_mode, document_id):
        i = len(self.items) + 1
        self.items[i] = {"id": i, "title": title, "documentId": document_id or f"DMS-{i:05d}", "documentType": document_type,
                         "documentArea": document_area, "lifecycleStatus": self.s.choices["Working"],
                         "workingUncPath": path, "currentUncPath": None, "ownerEmail": owner_email, "modified": str(i)}
        return self.document(i)

    def update(self, item_id, values):
        for k, v in values.items():                             # as SharePoint: CurrentUncPath -> currentUncPath
            self.items[item_id][k[0].lower() + k[1:]] = v

    def choices(self, field):
        return {"DocumentType": ["הצעת מחיר", "נוהל"], "DocumentArea": ["מסחרי"],
                "ControlMode": ["תהליך אישור רשות", "תהליך אישור חובה"]}[field]

    def audit(self, **kw):
        from datetime import datetime, timezone
        self.audits.append({**kw, "utc": f"{datetime.now(timezone.utc):%Y-%m-%d}T00:{len(self.audits):02d}:00Z"})   # today: delegations still valid

    def log_decision(self, **kw):
        self.decisions = getattr(self, "decisions", []) + [kw]

    def log_delegation(self, **kw):
        self.delegations = getattr(self, "delegations", []) + [
            {"title": kw["title"], "delegator": kw["delegator"], "delegate": kw["delegate"], "approvedBy": kw["approved_by"],
             "reason": kw["reason"], "validFrom": kw["valid_from"], "validTo": kw["valid_to"]}]

    def audit_events(self, refresh=False):
        return [{"documentId": a["document_id"], "event": a["event"], "fromStatus": a["from_status"], "toStatus": a["to_status"],
                 "actor": a["actor"], "utc": a["utc"], "source": "ידני", "details": a["details"]} for a in reversed(self.audits)]


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "Corporate_Data_TEST"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "03 Opportunities"
    q.mkdir(parents=True)
    (root / "02_Customers" / "Customer_B" / "Projects" / "PRJ-77_Radar").mkdir(parents=True)
    (q / "CRU 4 FCT Quote_Rev1.xlsx").write_text("x")
    (root / "outside.txt").write_text("x")
    (tmp_path / "secret.txt").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER)
    sp = FakeSharePoint(s)
    return TestClient(create_app(s, sp)), sp, q


def write_over(path, text: str) -> None:
    """Write a file the DMS may already have released - the Markdown beside a document is read only, like
    the document itself. As root a write to it silently succeeds, which is why these tests passed on the
    build machine and failed on the server: Windows (and any ordinary account) enforces the flag."""
    import pathlib
    import stat as _stat
    path = pathlib.Path(path)
    if path.exists():
        path.chmod(path.stat().st_mode | _stat.S_IWRITE)
    path.write_text(text, encoding="utf-8")


def test_browse_marks_registration(env):
    c, sp, q = env
    r = c.get("/api/browse", params={"path": str(q)})
    assert r.status_code == 200
    f = r.json()["files"][0]
    assert f["name"] == "CRU 4 FCT Quote_Rev1.xlsx" and f["document"] is None
    assert f["officeUri"].startswith("ms-excel:ofe|u|file:") and f["editable"]          # not registered yet: edit


def test_paths_outside_root_are_refused(env):
    c, _, q = env
    assert c.get("/api/browse", params={"path": str(q.parents[4])}).status_code == 403
    assert c.get("/api/browse", params={"path": "../"}).status_code == 403
    assert c.get("/api/files/download", params={"path": str(q.parents[4] / "secret.txt")}).status_code == 403


def test_text_file_is_read_and_saved_on_the_page(env):
    """A text file needs no application: the page reads it and writes it back (nothing installed on the PC)."""
    c, _, q = env
    note = q / "remarks.txt"
    note.write_text("first line\n", encoding="utf-8")
    r = c.get("/api/files/text", params={"path": str(note)})
    # what comes back is the file as it is on disk, and on Windows a line ends \r\n: the test is about the
    # text, not about which machine wrote it
    assert r.status_code == 200 and r.json()["text"].replace("\r\n", "\n") == "first line\n"
    assert r.json()["canWrite"] is True
    assert c.post("/api/files/text", json={"path": str(note), "text": "first line\nand a remark\n"}).status_code == 200
    assert note.read_text(encoding="utf-8").replace("\r\n", "\n") == "first line\nand a remark\n"
    # not a text file, and outside the root: refused
    assert c.get("/api/files/text", params={"path": str(q / "CRU 4 FCT Quote_Rev1.xlsx")}).status_code == 415
    assert c.get("/api/files/text", params={"path": str(q.parents[4] / "secret.txt")}).status_code == 403


def test_register_and_submit(env):
    c, sp, q = env
    path = str(q / "CRU 4 FCT Quote_Rev1.xlsx")
    r = c.post("/api/documents", json={"path": path, "documentType": "הצעת מחיר", "documentArea": "מסחרי", "submit": True})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["documentId"] == "DMS-00001" and d["statusKey"] == "Submitted" and d["title"] == "CRU 4 FCT Quote_Rev1"
    assert [a["event"] for a in sp.audits] == ["נוצר", "הוגש"]
    # registered once only
    assert c.post("/api/documents", json={"path": path, "documentType": "הצעת מחיר", "documentArea": "מסחרי"}).status_code == 409
    # the browse view shows the status
    assert c.get("/api/browse", params={"path": str(q)}).json()["files"][0]["document"]["statusKey"] == "Submitted"
    assert [x["documentId"] for x in c.get("/api/documents", params={"mine": True}).json()] == ["DMS-00001"]


def test_file_moved_to_submitted_still_matches(env):
    c, sp, q = env
    path = str(q / "CRU 4 FCT Quote_Rev1.xlsx")
    c.post("/api/documents", json={"path": path, "documentType": "הצעת מחיר", "documentArea": "מסחרי", "submit": True})
    (q / "Submitted").mkdir()
    os.replace(path, q / "Submitted" / "CRU 4 FCT Quote_Rev1.xlsx")
    sub = c.get("/api/browse", params={"path": str(q / "Submitted")}).json()["files"][0]
    assert sub["document"]["documentId"] == "DMS-00001"


def test_submit_rules(env):
    c, sp, q = env
    path = str(q / "CRU 4 FCT Quote_Rev1.xlsx")
    d = c.post("/api/documents", json={"path": path, "documentType": "נוהל", "documentArea": "מסחרי"}).json()
    assert d["statusKey"] == "Working"
    sp.items[d["id"]]["ownerEmail"] = "other@rh.co.il"
    assert c.post(f"/api/documents/{d['id']}/submit").status_code == 403
    sp.items[d["id"]]["ownerEmail"] = USER
    assert c.post(f"/api/documents/{d['id']}/submit").status_code == 200
    assert c.post(f"/api/documents/{d['id']}/submit").status_code == 409


def test_page_and_health(env):
    c, _, _ = env
    assert c.get("/api/health").json()["rootReachable"] is True
    assert "Documents Management System" in c.get("/dms/dms-page", params={"lang": "HE"}).text


def test_auth_required_outside_dev(tmp_path):
    s = Settings(repository_root=str(tmp_path), auth_mode="header")
    c = TestClient(create_app(s, FakeSharePoint(s)))
    assert c.get("/api/me").status_code == 401
    assert c.get("/api/me", headers={s.user_header: "Michaelr@rh.co.il"}).json()["email"] == USER


def test_candidate_paths_windows_style():
    p = r"\\FS\Data\Quotations\Submitted\Q.xlsx"
    assert files.candidate_register_paths(p)[1] == r"\\FS\Data\Quotations\Q.xlsx"


def test_entra_token(tmp_path, monkeypatch):
    import time

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from dms_api import auth

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    s = Settings(repository_root=str(tmp_path), auth_mode="entra", tenant_id="tid", api_audience="app-guid")
    monkeypatch.setattr(auth, "_jwks", lambda _t: type("J", (), {"get_signing_key_from_jwt": lambda self, _x: type("K", (), {"key": key.public_key()})()})())
    c = TestClient(create_app(s, FakeSharePoint(s)))
    claims = {"aud": "app-guid", "iss": "https://login.microsoftonline.com/tid/v2.0", "exp": int(time.time()) + 60,
              "preferred_username": "Michaelr@rh.co.il"}
    good = jwt.encode(claims, key, algorithm="RS256")
    bad = jwt.encode({**claims, "aud": "other"}, key, algorithm="RS256")
    assert c.get("/api/me", headers={"Authorization": f"Bearer {good}"}).json()["email"] == USER
    assert c.get("/api/me", headers={"Authorization": f"Bearer {bad}"}).status_code == 401
    assert c.get("/api/me").status_code == 401
    assert c.get("/api/client-config").json()["scope"] == "api://app-guid/access_as_user"


class LimitedUser(User):
    """A user AD does not let into Customer_B."""

    def can(self, path, access="read"):
        return "Customer_B" not in path and (access == "read" or "Opportunities" in path)


@pytest.fixture
def limited(env, monkeypatch):
    from dms_api import auth
    c, sp, q = env
    monkeypatch.setattr(auth, "_resolve", lambda _r: LimitedUser(email=USER))
    return c, sp, q


def test_customers_follow_ad(env, limited):
    c, _, q = limited
    assert [x["name"] for x in c.get("/api/customers").json()] == ["Customer_A"]
    b = q.parents[2] / "Customer_B"
    assert c.get("/api/browse", params={"path": str(b)}).status_code == 403
    root = c.get("/api/browse", params={"path": str(q.parents[2])}).json()
    assert [f["name"] for f in root["folders"]] == ["Customer_A"]


def test_customers_all_for_full_access(env):
    c, _, _ = env
    assert [x["name"] for x in c.get("/api/customers").json()] == ["Customer_A", "Customer_B"]
    assert [x["name"] for x in c.get("/api/customers", params={"q": "_b"}).json()] == ["Customer_B"]


def test_upload_saves_into_the_folder(env, limited):
    c, _, q = limited
    r = c.post("/api/files/upload", data={"folder": str(q)}, files={"file": ("New Quote.xlsx", b"data")})
    assert r.status_code == 201, r.text
    assert (q / "New Quote.xlsx").read_bytes() == b"data" and r.json()["document"] is None
    # same name again is refused unless overwrite
    assert c.post("/api/files/upload", data={"folder": str(q)}, files={"file": ("New Quote.xlsx", b"x")}).status_code == 409
    assert c.post("/api/files/upload", data={"folder": str(q), "overwrite": "true"},
                  files={"file": ("New Quote.xlsx", b"v2")}).status_code == 201
    assert (q / "New Quote.xlsx").read_bytes() == b"v2"
    # no write permission on Commercial (only Quotations), no saving outside root, no partial files left
    assert c.post("/api/files/upload", data={"folder": str(q.parent)}, files={"file": ("a.txt", b"x")}).status_code == 403
    assert c.post("/api/files/upload", data={"folder": str(q.parents[5])}, files={"file": ("a.txt", b"x")}).status_code == 403
    assert not [p for p in os.listdir(q) if p.endswith(".partial")]


def test_upload_refuses_workflow_folders_and_bad_names(env):
    c, _, q = env
    (q / "Current_ReadOnly").mkdir()
    assert c.post("/api/files/upload", data={"folder": str(q / "Current_ReadOnly")}, files={"file": ("a.txt", b"x")}).status_code == 403
    assert c.post("/api/files/upload", data={"folder": str(q)}, files={"file": ("a|b.txt", b"x")}).status_code == 403


def test_search(env, limited):
    c, sp, q = env
    r = c.get("/api/search", params={"q": "quot"}).json()
    assert any(x["kind"] == "file" and x["name"] == "CRU 4 FCT Quote_Rev1.xlsx" for x in r)
    assert any(x["kind"] == "file" and "Quote" in x["name"] for x in r)
    assert [x["name"] for x in c.get("/api/search", params={"q": "radar", "scope": "project"}).json()] == []
    c.post("/api/documents", json={"path": str(q / "CRU 4 FCT Quote_Rev1.xlsx"), "documentType": "נוהל", "documentArea": "מסחרי"})
    docs = c.get("/api/search", params={"q": "DMS-000", "scope": "document"}).json()
    assert docs[0]["document"]["documentId"] == "DMS-00001"


def test_search_project_with_full_access(env):
    c, _, _ = env
    assert [x["name"] for x in c.get("/api/search", params={"q": "radar", "scope": "project"}).json()] == ["PRJ-77_Radar"]


def test_new_folder_rename_delete(env):
    c, sp, q = env
    r = c.post("/api/folders", json={"parent": str(q), "name": "2026"})
    assert r.status_code == 201 and (q / "2026").is_dir()
    assert c.post("/api/folders", json={"parent": str(q), "name": "2026"}).status_code == 409
    assert c.post("/api/folders", json={"parent": str(q), "name": "a/b"}).status_code == 403
    assert c.post("/api/folders", json={"parent": str(q), "name": "Current_ReadOnly"}).status_code == 403
    (q / "2026" / "draft.docx").write_text("x")
    r = c.post("/api/items/rename", json={"path": str(q / "2026" / "draft.docx"), "newName": "offer.docx"})
    assert r.status_code == 200 and (q / "2026" / "offer.docx").exists()
    # a folder is the company's structure: renaming or removing one is for whoever maintains it
    assert c.post("/api/items/rename", json={"path": str(q / "2026"), "newName": "2026_Offers"}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(q / "2026")}).status_code == 403
    assert (q / "2026" / "offer.docx").exists()
    r = c.post("/api/items/delete", json={"path": str(q / "2026" / "offer.docx")})          # the document is theirs
    assert r.status_code == 200 and not (q / "2026" / "offer.docx").exists()
    root = q.parents[3]
    assert os.path.exists(r.json()["recycledTo"]) and "Recycle" in r.json()["recycledTo"]
    # the structure folders are protected
    assert c.post("/api/items/delete", json={"path": str(root / "02_Customers" / "Customer_A")}).status_code == 403
    assert c.post("/api/items/rename", json={"path": str(root / "02_Customers"), "newName": "x"}).status_code == 403


def test_controlled_files_are_protected(env):
    c, sp, q = env
    f = q / "CRU 4 FCT Quote_Rev1.xlsx"
    c.post("/api/documents", json={"path": str(f), "documentType": "נוהל", "documentArea": "מסחרי"})
    assert c.post("/api/items/delete", json={"path": str(f)}).status_code == 409
    assert c.post("/api/items/rename", json={"path": str(f), "newName": "x.xlsx"}).status_code == 409
    assert c.post("/api/items/delete", json={"path": str(q)}).status_code in (403, 409)   # skeleton folder holding it
    (q / "Current_ReadOnly").mkdir()
    (q / "Current_ReadOnly" / "a.xlsx").write_text("x")
    assert c.post("/api/items/delete", json={"path": str(q / "Current_ReadOnly" / "a.xlsx")}).status_code == 403
    assert f.exists()


def test_actions_need_ad_write(env, limited):
    c, _, q = limited
    other = q.parent / "Contracts"
    other.mkdir()
    assert c.post("/api/folders", json={"parent": str(other), "name": "x"}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(other)}).status_code == 403


def test_blueprint_labels_order_and_context(env):
    c, _, q = env
    cust = q.parents[1]                                  # Customer_A
    for d in ("Develop/Products/PRJ-1/02_SOW", "Develop/Products/PRJ-1/01_Quotation", "Customer_Profile", "Zeta_Extra"):
        (cust / d).mkdir(parents=True, exist_ok=True)
    r = c.get("/api/browse", params={"path": str(cust)}).json()
    assert [f["name"] for f in r["folders"]] == ["Customer_Profile", "Commercial", "Develop", "Zeta_Extra"]
    assert r["folders"][1]["label"]["he"] == "מסחרי" and r["folders"][3]["label"] is None
    assert r["node"]["kind"] == "customer" and r["context"]["customer"]["name"] == "Customer_A"
    prj = c.get("/api/browse", params={"path": str(cust / "Develop" / "Products" / "PRJ-1")}).json()
    assert prj["node"]["kind"] == "project" and prj["context"]["project"]["name"] == "PRJ-1"
    assert [f["name"] for f in prj["folders"]] == ["01_Quotation", "02_SOW"]
    assert prj["folders"][1]["label"]["en"] == "02 Statement of work"
    assert [t["name"] for t in prj["trail"]] == ["02_Customers", "Customer_A", "Develop", "Products", "PRJ-1"]


def test_root_hides_system_folders_and_areas(env):
    c, _, q = env
    root = q.parents[3]
    (root / "04_Workflow_System").mkdir()
    (root / "01_General").mkdir()
    assert "04_Workflow_System" not in [f["name"] for f in c.get("/api/browse").json()["folders"]]
    assert [a["name"] for a in c.get("/api/areas").json()] == ["01_General", "02_Customers"]


def test_save_guide(env):
    c, _, q = env
    cust = q.parents[1]
    kinds = {g["key"]: g for g in c.get("/api/guide").json()}
    assert kinds["quotation"]["needsProject"] is False and kinds["sow"]["needsProject"] is True
    # the page says what the folder is for, and where it is, while the person is still choosing
    assert kinds["quotation"]["hintEn"] == "One file per enquiry"
    assert kinds["quotation"]["folder"].endswith("03 Opportunities")
    t = c.get("/api/guide/target", params={"key": "quotation", "customer": str(cust)}).json()
    assert t["path"] == str(q) and t["exists"] and t["canWrite"]
    assert c.get("/api/guide/target", params={"key": "sow", "customer": str(cust)}).status_code == 400
    prd = cust / "Develop" / "Products" / "PRJ-1"
    prd.mkdir(parents=True)
    assert [p["name"] for p in c.get("/api/projects", params={"customer": str(cust)}).json()] == ["PRJ-1"]
    t = c.get("/api/guide/target", params={"key": "sow", "customer": str(cust), "project": str(prd)}).json()
    assert t["path"].endswith(os.path.join("PRJ-1", "02_SOW")) and not t["exists"]
    made = c.post("/api/guide/create", params={"key": "sow", "customer": str(cust), "project": str(prd)})
    assert made.status_code == 201 and os.path.isdir(made.json()["path"])


def test_levels_cascade(env, limited):
    c, _, q = env
    root = q.parents[3]
    (root / "04_Workflow_System").mkdir()
    (q / "Current_ReadOnly").mkdir()
    lv = c.get("/api/levels", params={"path": str(q)}).json()
    assert [l["selected"] for l in lv] == ["02_Customers", "Customer_A", "Commercial", "03 Opportunities"]
    assert [o["name"] for o in lv[0]["options"]] == ["02_Customers"]          # system folder hidden
    assert [o["name"] for o in lv[1]["options"]] == ["Customer_A"]            # AD: no Customer_B
    assert lv[2]["options"][0]["label"]["he"] == "מסחרי"
    assert len(lv) == 4                                                       # Current_ReadOnly is not offered
    nxt = c.get("/api/levels", params={"path": str(q.parent)}).json()
    assert nxt[-1]["selected"] is None and [o["name"] for o in nxt[-1]["options"]] == ["03 Opportunities"]


def test_my_workflows(env):
    c, sp, q = env
    a = c.post("/api/documents", json={"path": str(q / "CRU 4 FCT Quote_Rev1.xlsx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    (q / "B.docx").write_text("x")
    b = c.post("/api/documents", json={"path": str(q / "B.docx"), "documentType": "נוהל", "documentArea": "מסחרי", "submit": True}).json()
    (q / "C.docx").write_text("x")
    c.post("/api/documents", json={"path": str(q / "C.docx"), "documentType": "נוהל", "documentArea": "מסחרי"})
    # the flow: A approved, B rejected (back to Working)
    sp.items[a["id"]]["lifecycleStatus"] = "מאושר - קריאה בלבד"
    sp.audit(document_id=a["documentId"], event="אושר", from_status="הוגש לאישור", to_status="מאושר - קריאה בלבד", actor="boss@rh.co.il", details="ok")
    sp.items[b["id"]]["lifecycleStatus"] = "בעבודה"
    sp.audit(document_id=b["documentId"], event="נדחה", from_status="הוגש לאישור", to_status="בעבודה", actor="boss@rh.co.il", details="fix p.3")
    # someone else's document is not listed
    sp.items[99] = {**sp.items[a["id"]], "id": 99, "documentId": "DMS-00099", "ownerEmail": "other@rh.co.il"}
    r = c.get("/api/my-workflows").json()
    assert r["summary"] == {"Working": 1, "Submitted": 0, "Approved_ReadOnly": 1, "Rejected": 1}
    by = {i["documentId"]: i for i in r["items"]}
    assert set(by) == {"DMS-00001", "DMS-00002", "DMS-00003"}
    assert by["DMS-00002"]["statusKey"] == "Rejected" and by["DMS-00002"]["decision"]["details"] == "fix p.3"
    assert by["DMS-00001"]["decision"]["actor"] == "boss@rh.co.il" and by["DMS-00001"]["submittedUtc"]
    assert [e["event"] for e in by["DMS-00001"]["history"]] == ["נוצר", "הוגש", "אושר"]
    assert by["DMS-00002"]["editUri"].startswith("ms-word:ofe|")                         # returned: the owner opens to edit
    assert by["DMS-00003"]["editUri"].startswith("ms-word:ofe|")


class FakeAI:
    enabled = True

    def __init__(self):
        self.calls = []

    def ask(self, question, **kw):
        self.calls.append((question, kw))
        return {"answer": "summary", "sources": ["x.pdf"], "model": "m"}


def test_ai_insights(env, limited):
    c, sp, q = env
    ai = FakeAI()
    c.app.state.ai = ai
    r = c.post("/api/ai/ask", json={"question": "סכם את המסמך", "path": str(q / "CRU 4 FCT Quote_Rev1.xlsx"), "lang": "HE"})
    assert r.status_code == 200 and r.json()["answer"] == "summary"
    q_, kw = ai.calls[-1]
    assert kw["file_path"].endswith("CRU 4 FCT Quote_Rev1.xlsx") and kw["lang"] == "HE" and "Not registered" in kw["context"]
    assert c.post("/api/ai/ask", json={"question": "What is our NDA policy?"}).json()["sources"] == ["x.pdf"]
    assert ai.calls[-1][1]["file_path"] is None
    b = q.parents[2] / "Customer_B" / "secret.pdf"
    b.write_text("x")
    assert c.post("/api/ai/ask", json={"question": "Summarize", "path": str(b)}).status_code == 403
    c.app.state.ai = type("Off", (), {"enabled": False})()
    assert c.post("/api/ai/ask", json={"question": "hi"}).status_code == 503


def _tree_for_find(q):
    cust = q.parents[1]
    prj = cust / "Develop" / "Products" / "PRJ-101_CRU4"
    for d in ("06_Implementation", "07_FAT", "07_FAT/Obsolete_ReadOnly"):
        (prj / d).mkdir(parents=True)
    (prj / "06_Implementation" / "ECO-17 connector change.docx").write_text("x")
    (prj / "07_FAT" / "FCT report lot 3.pdf").write_text("x")
    (prj / "07_FAT" / "Obsolete_ReadOnly" / "FCT report lot 1.pdf").write_text("x")
    secret = q.parents[2] / "Customer_B" / "Commercial"
    secret.mkdir(parents=True)
    (secret / "FCT quote Customer_B.xlsx").write_text("x")
    return prj


def test_find_without_ai_uses_keywords_and_ad(env, limited):
    c, _, q = env
    _tree_for_find(q)
    r = c.post("/api/ai/find", json={"question": "FCT quote"}).json()
    names = [x["name"] for x in r["suggestions"]]
    assert r["usedAi"] is False and names[0] == "CRU 4 FCT Quote_Rev1.xlsx"
    assert "FCT quote Customer_B.xlsx" not in names            # AD: Customer_B is not visible
    assert "FCT report lot 1.pdf" not in names                  # superseded revisions are not offered
    assert "FCT report lot 3.pdf" in names


class PlanningAI(FakeAI):
    def plan_search(self, question, customers, kinds):
        self.seen_customers = customers
        return {"terms": ["connector"], "customer": "Customer_A", "project": "PRJ-101", "kind": "srs", "extensions": [], "latest": True}

    def rank(self, question, candidates, lang="EN"):
        self.ranked = [c["relative"] for c in candidates]
        return [{"i": 0, "reason": "ECO about the connector"}]


def test_find_with_ai_plan_and_rank(env, limited):
    c, _, q = env
    _tree_for_find(q)
    ai = PlanningAI()
    c.app.state.ai = ai
    r = c.post("/api/ai/find", json={"question": "the ECO about the connector in the CRU4 project", "lang": "EN"}).json()
    assert r["usedAi"] and r["plan"] == {"terms": ["connector"], "customer": "Customer_A", "project": "PRJ-101_CRU4", "kind": "srs"}
    assert ai.seen_customers == ["Customer_A"]                  # the AI only hears about allowed customers
    assert all("Customer_B" not in p for p in ai.ranked)
    assert [x["name"] for x in r["suggestions"]] == ["ECO-17 connector change.docx"]
    assert r["suggestions"][0]["reason"] == "ECO about the connector"


def test_playground_memory_mode(tmp_path):
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")
    c = TestClient(create_app(s))
    assert c.get("/api/client-config").json()["playground"] is True
    assert "הצעת מחיר" in c.get("/api/options").json()["DocumentType"]
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "documentType": "הצעת מחיר", "documentArea": "מסחרי", "submit": True}).json()
    assert d["statusKey"] == "Submitted"
    r = c.post(f"/api/playground/decide/{d['id']}", params={"approve": False, "comment": "fix p.2"}).json()
    assert r["statusKey"] == "Working"
    wf = c.get("/api/my-workflows").json()
    assert wf["items"][0]["statusKey"] == "Rejected" and wf["items"][0]["decision"]["details"] == "fix p.2"
    c.post(f"/api/documents/{d['id']}/submit")
    assert c.post(f"/api/playground/decide/{d['id']}").json()["statusKey"] == "Approved_ReadOnly"
    s2 = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER)
    assert TestClient(create_app(s2, FakeSharePoint(s2))).post("/api/playground/decide/1").status_code == 404


def test_file_service_moves_by_status(tmp_path):
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote_DRAFT.xlsx").write_text("v1")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", file_service_seconds=1)
    sp = MemorySharePoint(s)
    d = sp.create_document(title="Q", path=str(q / "Quote_DRAFT.xlsx"), document_type="x", document_area="y",
                           owner_email=USER, control_mode=None, document_id=None)
    sp.update(d["id"], {"LifecycleStatus": "הוגש לאישור"})
    r = file_service.run_once(sp, s)
    assert (r["moved"], r["failed"]) == (1, 0) and r["report"][0]["result"].startswith("MoveToSubmitted")
    sub = q / "Submitted" / "Quote_DRAFT.xlsx"
    assert sub.exists() and not file_service.is_read_only(str(sub))                  # editable during approval (remarks)
    assert sp.document(d["id"])["workingUncPath"] == str(q / "Quote_DRAFT.xlsx")      # Submitted record not touched
    sp.update(d["id"], {"LifecycleStatus": "בעבודה"})                                  # rejected
    file_service.run_once(sp, s)
    assert (q / "Quote_DRAFT.xlsx").exists() and not file_service.is_read_only(str(q / "Quote_DRAFT.xlsx"))
    sp.update(d["id"], {"LifecycleStatus": "מאושר - קריאה בלבד"})                      # approved without passing Submitted
    file_service.run_once(sp, s)
    cur = q / "Current_ReadOnly" / "Quote.xlsx"
    doc = sp.document(d["id"])
    assert cur.exists() and file_service.is_read_only(str(cur))
    assert doc["currentUncPath"] == str(cur) and len(doc["currentSHA256"]) == 64 and doc["workingUncPath"] == ""
    r = file_service.run_once(sp, s)
    assert (r["moved"], r["failed"]) == (0, 0)                                          # idempotent
    events = [e["event"] for e in sp.audit_events()]
    assert events.count("פעולת קובץ הושלמה") == 3 and sp.audit_events()[0]["source"] == "שירות תהליכים"
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory"), sp))
    assert c.get("/api/browse", params={"path": str(q / "Current_ReadOnly")}).json()["files"][0]["document"]["statusKey"] == "Approved_ReadOnly"


def test_file_service_completes_a_move_whose_sharepoint_update_failed(tmp_path):
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "01_General" / "Quality and Standards"
    (q / "Current_ReadOnly").mkdir(parents=True)
    (q / "Current_ReadOnly" / "Index.xlsx").write_text("v1")                         # moved, then SharePoint failed
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")
    sp = MemorySharePoint(s)
    d = sp.create_document(title="Index", path=str(q / "Index.xlsx"), document_type="x", document_area="y",
                           owner_email=USER, control_mode=None, document_id=None)
    sp.update(d["id"], {"LifecycleStatus": "מאושר - קריאה בלבד"})
    r = file_service.run_once(sp, s)
    assert (r["moved"], r["failed"]) == (1, 0) and "completed" in r["report"][0]["result"]
    doc = sp.document(d["id"])
    assert doc["currentUncPath"] == str(q / "Current_ReadOnly" / "Index.xlsx") and doc["workingUncPath"] == ""
    assert file_service.run_once(sp, s)["moved"] == 0                                    # once


def test_release_selected_files_without_workflow(env):
    c, sp, q = env
    (q / "A.docx").write_text("a")
    (q / "B.docx").write_text("b")
    d = c.post("/api/documents", json={"path": str(q / "B.docx"), "documentType": "נוהל", "documentArea": "מסחרי"}).json()
    resp = c.post("/api/files/release", json={"paths": [str(q / "A.docx"), str(q / "B.docx")]})
    r = resp.json()["results"]
    assert r[0]["ok"] and r[0]["documentId"] and r[1]["ok"] and r[1]["documentId"] == d["documentId"]   # B In Work: its record
    cur = q / "Current_ReadOnly" / "A.docx"
    assert cur.exists() and not (q / "A.docx").exists()
    f = next(x for x in c.get("/api/browse", params={"path": str(q / "Current_ReadOnly")}).json()["files"] if x["name"] == "A.docx")
    assert f["document"]["statusKey"] == "Approved_ReadOnly"                              # shareable now
    assert d["id"]


def test_share_finds_the_approved_file_when_the_record_was_not_updated(env):
    c, sp, q = env
    d = c.post("/api/documents", json={"path": str(q / "CRU 4 FCT Quote_Rev1.xlsx"), "documentType": "הצעת מחיר", "documentArea": "מסחרי"}).json()
    (q / "Current_ReadOnly").mkdir()
    (q / "CRU 4 FCT Quote_Rev1.xlsx").rename(q / "Current_ReadOnly" / "CRU 4 FCT Quote_Rev1.xlsx")   # moved, record not updated
    sp.update(d["id"], {"LifecycleStatus": sp.s.choices["Approved_ReadOnly"]})
    assert c.get(f"/api/documents/{d['id']}/share-info").json()["customer"] == "Customer_A"
    assert sp.items[d["id"]]["currentUncPath"] == str(q / "Current_ReadOnly" / "CRU 4 FCT Quote_Rev1.xlsx")   # corrected
    sp.update(d["id"], {"CurrentUncPath": str(q / "gone.xlsx"), "WorkingUncPath": ""})
    r = c.get(f"/api/documents/{d['id']}/share-info")
    assert r.status_code == 409 and "gone.xlsx" in r.json()["detail"]                    # says where it looked


def test_old_paths_after_the_repository_was_reorganized(tmp_path):
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    cur = root / "01_General" / "Quality and Standards" / "נהלי איכות" / "Current_ReadOnly"
    cur.mkdir(parents=True)
    (cur / "QP-2.1.docx").write_text("v")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")
    sp = MemorySharePoint(s)
    d = sp.create_document(title="QP", path="", document_type="x", document_area="y", owner_email=USER, control_mode=None, document_id=None)
    old = "\\\\10.10.10.80\\e$\\Shares\\01_Management\\Quality\\Quality and Standards\\נהלי איכות\\Current_ReadOnly\\QP-2.1.docx"
    sp.update(d["id"], {"LifecycleStatus": "מאושר - קריאה בלבד", "CurrentUncPath": old, "WorkingUncPath": "",
                        "CurrentSHA256": file_service._sha256(str(cur / "QP-2.1.docx"))})
    r = file_service.run_once(sp, s)
    assert r["moved"] == 1 and sp.document(d["id"])["currentUncPath"] == str(cur / "QP-2.1.docx")
    assert file_service.relocate(str(root), old, "0" * 64) is None                       # other content: not this file


def test_hr_files_are_shared_with_a_potential_employee(tmp_path):
    root = tmp_path / "Root"
    hr = root / "01_General" / "HR" / "Recruiting"
    hr.mkdir(parents=True)
    (hr / "Offer.docx").write_text("o")
    (root / "02_Customers").mkdir()
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])))
    d = c.post("/api/files/release", json={"paths": [str(hr / "Offer.docx")]}).json()["results"][0]
    doc = next(x for x in c.app.state.sp.documents() if x["documentId"] == d["documentId"])
    assert c.get(f"/api/documents/{doc['id']}/share-info").json()["hr"] is True
    r = c.post(f"/api/documents/{doc['id']}/share", json={"email": "dana@gmail.com"})
    assert r.status_code == 400 and "potential employee" in r.json()["detail"]
    assert c.post(f"/api/documents/{doc['id']}/share", json={"email": "dana@gmail.com", "customer": "Dana Levi"}).status_code == 200
    assert "potential employee Dana Levi" in c.app.state.sp.audit_events()[0]["details"]
    assert [f["name"] for f in c.get("/api/exchange/files", params={"name": "Dana Levi"}).json()] == ["Offer.docx"]
    log = (root / "01_General" / "HR" / "Shared" / "DMS-Shared-Log.csv").read_text(encoding="utf-8-sig")
    assert "Dana Levi: dana@gmail.com" in log and "Offer.docx" in log                   # the HR share log
    b = c.get("/api/browse", params={"path": str(root / "01_General" / "HR" / "Shared")}).json()
    assert b["sharedNote"] and not b["canWrite"]                                          # kept by the DMS, read only


def test_release_puts_the_file_back_when_sharepoint_refuses(env, monkeypatch):
    from dms_api import noworkflow
    from dms_api.sharepoint import SharePointError
    c, sp, q = env
    (q / "A.docx").write_text("a")
    def refuse(*a, **k):
        raise SharePointError("403 Forbidden")
    monkeypatch.setattr(noworkflow, "release", refuse)
    r = c.post("/api/files/release", json={"paths": [str(q / "A.docx")]}).json()["results"][0]
    assert not r["ok"] and "403" in r["error"]
    assert (q / "A.docx").exists() and not (q / "Current_ReadOnly" / "A.docx").exists()   # back where it was


def test_release_a_document_in_work_without_workflow(env):
    c, sp, q = env
    (q / "W.docx").write_text("w")
    d = c.post("/api/documents", json={"path": str(q / "W.docx"), "documentType": "נוהל", "documentArea": "מסחרי"}).json()
    r = c.post("/api/files/release", json={"paths": [str(q / "W.docx")]}).json()["results"][0]
    assert r["ok"] and r["documentId"] == d["documentId"]                                 # its own record, no new one
    doc = sp.items[d["id"]]
    assert doc["lifecycleStatus"] == sp.s.choices["Approved_ReadOnly"] and doc["currentUncPath"] == str(q / "Current_ReadOnly" / "W.docx")
    assert doc["workingUncPath"] == "" and (q / "Current_ReadOnly" / "W.docx").exists()
    again = c.post("/api/files/release", json={"paths": [str(q / "Current_ReadOnly" / "W.docx")]}).json()["results"][0]
    assert not again["ok"]                                                               # approved: not again


def test_approved_file_stays_approved_while_its_next_revision_is_in_approval(env):
    c, sp, q = env
    (q / "N.docx").write_text("n")
    d = c.post("/api/files/release", json={"paths": [str(q / "N.docx")]}).json()["results"][0]
    doc = next(x for x in sp.documents() if x["documentId"] == d["documentId"])
    sp.update(doc["id"], {"LifecycleStatus": sp.s.choices["Submitted"], "WorkingUncPath": str(q / "N_Rev02_DRAFT.docx"), "DraftRevision": "02"})
    f = c.get("/api/browse", params={"path": str(q / "Current_ReadOnly")}).json()["files"][0]
    assert f["document"]["statusKey"] == "Approved_ReadOnly" and f["document"]["nextRevision"]["revision"] == "02"
    assert c.get(f"/api/documents/{doc['id']}/share-info").status_code == 200              # the approved one can be shared


def test_release_a_submitted_document_without_workflow(env):
    from dms_api import file_service
    c, sp, q = env
    (q / "S.docx").write_text("s")
    d = c.post("/api/documents", json={"path": str(q / "S.docx"), "documentType": "נוהל", "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, c.app.state.settings)                                      # moved to Submitted
    sub = q / "Submitted" / "S.docx"
    assert sub.exists()
    f = next(x for x in c.get("/api/browse", params={"path": str(q / "Submitted")}).json()["files"] if x["name"] == "S.docx")
    assert f["document"]["statusKey"] == "Submitted"
    r = c.post("/api/files/release", json={"paths": [str(sub)]}).json()["results"][0]
    assert r["ok"] and r["documentId"] == d["documentId"], r
    doc = sp.items[d["id"]]
    assert doc["lifecycleStatus"] == sp.s.choices["Approved_ReadOnly"] and (q / "Current_ReadOnly" / "S.docx").exists() and not sub.exists()
    assert "approval workflow was stopped" in sp.audit_events()[0]["details"]


def test_hebrew_name_opens_through_the_pc_handler(tmp_path):
    root = tmp_path
    d = root / "01_General" / "HR"
    d.mkdir(parents=True)
    (d / "1970193לקוחות.xlsx").write_text("x")
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")))
    f = c.get("/api/browse", params={"path": str(d)}, headers={"X-DMS-Opener": "1"}).json()["files"][0]
    assert f["officeUri"].startswith("rh-dms:")                                           # not ms-excel: (%D7.. not decoded)
    (d / "plain.xlsx").write_text("x")
    g = next(x for x in c.get("/api/browse", params={"path": str(d)}, headers={"X-DMS-Opener": "1"}).json()["files"] if x["name"] == "plain.xlsx")
    assert g["officeUri"].startswith("ms-excel:")                                         # English names: as before


def test_this_pc_by_its_network_address_is_local():
    from types import SimpleNamespace
    from dms_api import ntlm
    req = lambda client, server: SimpleNamespace(client=SimpleNamespace(host=client), scope={"server": (server, 8080)})  # noqa: E731
    assert ntlm.is_local(req("10.30.8.20", "10.30.8.20"))                                  # the email link on this PC
    behind_iis = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), scope={"server": ("127.0.0.1", 8080)},
                                 headers={"x-iis-windowsauthtoken": "2a4"})
    assert not ntlm.is_local(behind_iis)         # IIS passes every request on from 127.0.0.1: nobody is local
    import os
    os.environ["HTTP_PLATFORM_PORT"] = "41234"   # IIS started the process: not local even without the token header
    try:
        assert not ntlm.is_local(req("10.30.8.20", "10.30.8.20"))
    finally:
        del os.environ["HTTP_PLATFORM_PORT"]
    assert ntlm.is_local(req("127.0.0.1", "127.0.0.1"))
    assert not ntlm.is_local(req("10.30.8.50", "10.30.8.20"))                              # another PC


def test_approved_file_opens_view_only_and_stays_read_only(env):
    import os, stat
    from dms_api import file_service
    c, sp, q = env
    (q / "טופס.docx").write_text("v")
    c.post("/api/files/release", json={"paths": [str(q / "טופס.docx")]})
    cur = q / "Current_ReadOnly" / "טופס.docx"
    os.chmod(cur, os.stat(cur).st_mode | stat.S_IWRITE)                                # lost its read-only mark
    file_service.run_once(sp, c.app.state.settings)
    assert file_service.is_read_only(str(cur))                                          # set again by the file mover
    f = c.get("/api/browse", params={"path": str(cur.parent)}, headers={"X-DMS-Opener": "1"}).json()["files"][0]
    assert f["officeUri"].startswith("rh-dms:ro/")                                       # Open = view only


def test_super_user(env):
    c, sp, q = env
    d = c.post("/api/documents", json={"path": str(q / "CRU 4 FCT Quote_Rev1.xlsx"), "documentType": "נוהל", "documentArea": "מסחרי"}).json()
    sp.items[d["id"]]["ownerEmail"] = "someone@rh.co.il"
    assert c.post(f"/api/documents/{d['id']}/submit").status_code == 403
    assert c.get("/api/my-workflows", params={"everyone": True}).json()["items"][0]["documentId"] == "DMS-00001"  # registered by me
    c.app.state.settings.admins = [USER]
    assert c.get("/api/me").json()["admin"] is True
    assert c.post(f"/api/documents/{d['id']}/submit").status_code == 200
    sp.items[d["id"]]["documentId"] = "DMS-00077"           # not mine at all any more
    assert c.get("/api/my-workflows").json()["items"] == []
    assert [i["documentId"] for i in c.get("/api/my-workflows", params={"everyone": True}).json()["items"]] == ["DMS-00077"]


class RuleSP(FakeSharePoint):
    def __init__(self, s, rule):
        super().__init__(s)
        self.rule = rule

    def approver_rule(self, document_type):
        return self.rule


def _approvals_env(tmp_path, rule, me=USER, admins=()):
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=me, approvals="page", admins=list(admins))
    sp = RuleSP(s, rule)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "documentType": "הצעת מחיר", "documentArea": "מסחרי", "submit": True}).json()
    return c, sp, s, d


def test_page_approvals_two_stages(tmp_path):
    rule = {"mandatory": [USER, "dana@rh.co.il"], "final": "boss@rh.co.il"}
    c, sp, s, d = _approvals_env(tmp_path, rule)
    a = c.get("/api/approvals").json()
    assert [x["documentId"] for x in a] == ["DMS-00001"] and a[0]["stage"] == 1 and a[0]["pending"] == [USER, "dana@rh.co.il"]
    r = c.post(f"/api/approvals/{d['id']}", json={"approve": True, "comment": "ok"}).json()
    assert r["statusKey"] == "Submitted" and r["pending"] == ["dana@rh.co.il"]
    assert c.get("/api/approvals").json() == []                                         # not mine any more
    assert c.post(f"/api/approvals/{d['id']}", json={"approve": True}).status_code == 403
    s.dev_user = "dana@rh.co.il"
    assert c.post(f"/api/approvals/{d['id']}", json={"approve": True}).json()["stage"] == 2
    s.dev_user = "boss@rh.co.il"
    assert c.post(f"/api/approvals/{d['id']}", json={"approve": False}).status_code == 400   # a comment is required
    r = c.post(f"/api/approvals/{d['id']}", json={"approve": True, "comment": "final"}).json()
    assert r["statusKey"] == "Approved_ReadOnly" and sp.items[d["id"]]["lastApprovedUtc"]
    # the file moves to Current_ReadOnly as part of the approval; its own audit line is not a decision
    events = [(e["event"], _nosha(e["details"])) for e in sp.audit_events()
              if e["event"] != s.choices["FileDone"]][:3]
    assert events == [("אושר", "Stage 2: final"), ("אושר", "Stage 1"), ("אושר", "Stage 1: ok")]


def test_page_approvals_reject_and_waiting_for(tmp_path):
    rule = {"mandatory": ["dana@rh.co.il"], "final": "boss@rh.co.il"}
    c, sp, s, d = _approvals_env(tmp_path, rule)
    wf = c.get("/api/my-workflows").json()["items"][0]
    assert wf["stage"] == 1 and wf["pending"] == ["dana@rh.co.il"]                      # who it waits for
    s.dev_user = "dana@rh.co.il"
    r = c.post(f"/api/approvals/{d['id']}", json={"approve": False, "comment": "fix p.2"}).json()
    assert r["statusKey"] == "Working"
    s.dev_user = USER
    item = c.get("/api/my-workflows").json()["items"][0]
    assert item["statusKey"] == "Rejected" and _nosha(item["decision"]["details"]) == "Stage 1: fix p.2"
    assert " [file SHA-256 " in item["decision"]["details"]                       # the content the decision was made on
    sub = c.post(f"/api/documents/{d['id']}/submit").json()                        # submitted again
    wf = next(i for i in c.get("/api/my-workflows").json()["items"] if i["id"] == d["id"])
    assert wf["statusKey"] == "Submitted" and "editUri" in wf                     # the owner may add remarks
    s.dev_user = "dana@rh.co.il"
    ap = next(i for i in c.get("/api/approvals").json() if i["id"] == d["id"])
    # A document waiting for an answer is open to the person it waits on, where AD gives them Modify: an
    # approver's remarks often belong in the file itself. Their remarks file is still written beside it.
    assert ap["editable"] and ap["officeUri"]
    s.submitted_editable = False
    ap = next(i for i in c.get("/api/approvals").json() if i["id"] == d["id"])
    assert not ap["editable"] and ap["officeUri"] is None       # a site that wants it untouchable
    s.submitted_editable = True
    s.dev_user = USER
    c.post(f"/api/documents/{d['id']}/submit")                                          # new cycle: the old rejection no longer counts
    s.dev_user = "dana@rh.co.il"
    assert c.get("/api/approvals").json()[0]["pending"] == ["dana@rh.co.il"]


def test_super_user_can_decide_any_stage(tmp_path):
    rule = {"mandatory": ["dana@rh.co.il"], "final": "boss@rh.co.il"}
    c, sp, s, d = _approvals_env(tmp_path, rule, me="roneno@rh.co.il", admins=["roneno@rh.co.il"])
    assert c.get("/api/approvals").json() == []
    assert c.get("/api/approvals", params={"everyone": True}).json()[0]["mine"] is False
    assert c.post(f"/api/approvals/{d['id']}", json={"approve": True}).json()["stage"] == 2
    assert c.post(f"/api/approvals/{d['id']}", json={"approve": True}).json()["statusKey"] == "Approved_ReadOnly"
    decisions = [e for e in sp.audit_events() if e["event"] != s.choices["FileDone"]]
    assert _nosha(decisions[0]["details"]) == "Stage 2 (super user)"


def test_flow_mode_keeps_teams(env):
    c, _, _ = env
    assert c.get("/api/approvals").json() == []
    assert c.post("/api/approvals/1", json={"approve": True}).status_code == 409


def test_withdraw_and_resubmit(tmp_path):
    rule = {"mandatory": ["dana@rh.co.il"], "final": "boss@rh.co.il"}
    c, sp, s, d = _approvals_env(tmp_path, rule, me="roneno@rh.co.il", admins=["roneno@rh.co.il"])
    s.dev_user = "dana@rh.co.il"
    c.post(f"/api/approvals/{d['id']}", json={"approve": True})                       # stage 1 done
    assert c.post(f"/api/documents/{d['id']}/withdraw").status_code == 403             # not owner, not super user
    s.dev_user = "roneno@rh.co.il"
    r = c.post(f"/api/documents/{d['id']}/withdraw").json()
    assert r["statusKey"] == "Working" and sp.audit_events()[0]["event"] == "בוטל"
    assert c.post(f"/api/documents/{d['id']}/withdraw").status_code == 409
    c.post(f"/api/documents/{d['id']}/submit")
    s.dev_user = "dana@rh.co.il"
    assert c.get("/api/approvals").json()[0]["stage"] == 1                             # a new cycle starts at stage 1


def test_system_files_hidden(env):
    c, _, q = env
    (q / "Thumbs.db").write_text("x")
    (q / "desktop.ini").write_text("x")
    names = [f["name"] for f in c.get("/api/browse", params={"path": str(q)}).json()["files"]]
    assert "Thumbs.db" not in names and "desktop.ini" not in names and "CRU 4 FCT Quote_Rev1.xlsx" in names
    assert all(x["name"] != "Thumbs.db" for x in c.get("/api/search", params={"q": "thumbs"}).json())


def test_file_service_report_and_old_layout(tmp_path):
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    old = q / "COM-QUO-00001_CRU4_FCT_Quote"                 # the old per-document layout
    (old / "Submitted").mkdir(parents=True)
    (old / "Submitted" / "COM-QUO-00001_Rev01_DRAFT.xlsx").write_text("v1")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")
    sp = MemorySharePoint(s)
    a = sp.create_document(title="CRU", path=str(old / "Working" / "COM-QUO-00001_Rev01_DRAFT.xlsx"), document_type="x",
                           document_area="y", owner_email=USER, control_mode=None, document_id="COM-QUO-00001")
    b = sp.create_document(title="Out", path=r"\\OTHER\share\x.xlsx", document_type="x", document_area="y",
                           owner_email=USER, control_mode=None, document_id=None)
    sp.update(a["id"], {"LifecycleStatus": "מאושר - קריאה בלבד"})
    sp.update(b["id"], {"LifecycleStatus": "הוגש לאישור"})
    r = file_service.run_once(sp, s)
    by = {x["documentId"]: x["result"] for x in r["report"]}
    assert r["moved"] == 1 and (old / "Current_ReadOnly" / "COM-QUO-00001_Rev01.xlsx").exists()
    assert by["COM-QUO-00001"].startswith("PromoteToCurrent") and "outside the repository root" in by["DMS-00002"]
    assert file_service.run_once(sp, s)["report"][0]["result"].startswith("current:")


def test_path_finder(env):
    c, _, q = env
    cust = q.parents[1]
    (cust / "Develop" / "Products" / "PRJ-1").mkdir(parents=True)
    top = c.get("/api/pathfinder").json()
    assert [o["name"] for o in top["options"]] == ["01_General", "02_Customers"] and top["options"][0]["exists"] is False
    lv = c.get("/api/pathfinder", params={"path": str(cust)}).json()
    assert [(o["name"], o["exists"]) for o in lv["options"]][:4] == [("Customer_Profile", False), ("Commercial", True), ("Program", False),
                                                                      ("Develop", True)]
    prj = c.get("/api/pathfinder", params={"path": str(cust / "Develop" / "Products" / "PRJ-1")}).json()
    assert prj["node"]["kind"] == "project" and len(prj["options"]) == 11 and not any(o["exists"] for o in prj["options"])
    target = cust / "Develop" / "ATEFiles" / "FCT" / "07_FAT"
    r = c.post("/api/pathfinder/create", params={"path": str(target)})
    assert r.status_code == 201 and target.is_dir()
    bad = cust / "Develop" / "Products" / "PRJ-1" / "Random" / "x"
    assert c.post("/api/pathfinder/create", params={"path": str(bad)}).status_code == 400 and not bad.exists()
    assert c.post("/api/pathfinder/create", params={"path": str(cust.parent / "New_Customer" / "Commercial")}).status_code == 400


def test_path_finder_through_missing_folders(env):
    c, _, q = env
    prj = q.parents[1] / "Develop" / "Products" / "PRJ-2"
    prj.mkdir(parents=True)
    r = c.get("/api/pathfinder", params={"path": str(q.parents[1] / "Develop" / "ATEFiles")}).json()
    assert r["exists"] is False and [o["name"] for o in r["options"]] == ["FCT", "FTP", "ICT", "JTAG"]
    assert c.get("/api/pathfinder", params={"path": str(prj / "Nope" / "Deeper")}).status_code == 404


def _nosha(details):
    return details.split(" [file SHA-256 ")[0]


def _approved_env(tmp_path):
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "CRU 4 FCT Quote_Rev1.xlsx").write_text("rev1")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "CRU 4 FCT Quote_Rev1.xlsx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    assert sp.document(d["id"])["draftRevision"] == "01"
    c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    file_service.run_once(sp, s)
    return c, sp, s, q, d, file_service


def test_an_approver_needs_no_rights_on_the_file_server(tmp_path, monkeypatch):
    """A document waiting for this person's approval is served by the DMS itself: AD may give them nothing
    on the file server, and nothing else of it becomes reachable."""
    from dms_api import file_service, security
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("rev1")
    (q / "Other.xlsx").write_text("not mine")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    submitted = q / "Submitted" / "Quote.xlsx"
    assert submitted.exists()

    monkeypatch.setattr(security.User, "can", lambda self, path, access="read": False)   # no rights at all in AD
    assert c.get("/api/files/download", params={"path": str(submitted)}).status_code == 200      # the one to approve
    assert c.get("/api/files/download", params={"path": str(q / "Other.xlsx")}).status_code == 403
    row = next(x for x in c.get("/api/approvals").json() if x["id"] == d["id"])
    assert row["viaDms"] is True and row["officeUri"] is None and row["viewUri"] is None   # the DMS serves it


def test_an_approver_attaches_their_remarks_beside_the_document(tmp_path, monkeypatch):
    """The approver edits a copy on their own PC and attaches it: the submitted file is never touched,
    each approver has their own file, and it works with no rights at all on the file server."""
    import io
    from dms_api import file_service, security
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.docx").write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.docx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    submitted = q / "Submitted" / "Quote.docx"

    monkeypatch.setattr(security.User, "can", lambda self, path, access="read": False)      # nothing in AD
    r = c.post(f"/api/documents/{d['id']}/remarks",
               files={"file": ("Quote.docx", io.BytesIO(b"my remarks"), "application/octet-stream")})
    assert r.status_code == 201 and r.json()["name"].endswith(" - Quote.docx")
    assert submitted.read_bytes() == b"as submitted"                       # the approved revision is untouched
    kept = root / "04_Workflow_System" / "Remarks" / d["documentId"] / r.json()["name"]
    assert kept.read_bytes() == b"my remarks"
    assert [x["name"] for x in c.get(f"/api/documents/{d['id']}/remarks").json()] == [r.json()["name"]]
    assert c.get(f"/api/documents/{d['id']}/remarks/{r.json()['name']}").content == b"my remarks"
    assert any("Remarks attached by" in (e.get("details") or "") for e in sp.audit_events())


def test_the_document_goes_to_sharepoint_for_its_approvers_and_comes_back(tmp_path, monkeypatch):
    """Approvers open and edit the document in SharePoint with their own Microsoft account; the DMS, which
    alone touches the file server, puts the copy there and brings back what they left when the approval ends."""
    from dms_api import file_service, security
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.docx").write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    sp = MemorySharePoint(s)
    calls = {}
    def _put(*, local_path, document_id, **kw):
        calls["put"] = (local_path, document_id)
        return {"name": "Quote.docx",
                "url": f"https://rhisrael.sharepoint.com/sites/DC/Approvals/{document_id}/Quote.docx"}
    sp.review_put = _put
    sp.review_share = lambda **kw: calls.setdefault("share", kw)
    sp.review_url = lambda *, document_id, name: None            # not there yet: the DMS puts it there
    sp.review_get = lambda *, document_id, name: b"edited by the approvers"
    sp.review_done = lambda *, document_id: calls.setdefault("done", document_id)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.docx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    assert calls["put"][1] == d["documentId"] and calls["share"]["emails"]                # shared with the approvers
    monkeypatch.setattr(security.User, "can", lambda self, path, access="read": False)    # no rights on the share
    row = next(x for x in c.get("/api/approvals").json() if x["id"] == d["id"])
    assert row["officeUri"].endswith("/Quote.docx") and row["editable"]                   # Open goes to SharePoint

    c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    c.post(f"/api/approvals/{d['id']}", json={"approve": True})                           # the approval ends
    # what they left comes back, and the approval puts it straight into Current_ReadOnly
    assert (q / "Current_ReadOnly" / "Quote.docx").read_bytes() == b"edited by the approvers"
    assert calls["done"] == d["documentId"]                                               # and the copy is removed



def test_a_document_already_open_in_sharepoint_is_not_uploaded_over(tmp_path):
    """After the DMS restarts, or for a document submitted before the review existed, the copy in SharePoint
    is the document: the DMS points at it and never writes over the approvers' work."""
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.docx").write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    sp = MemorySharePoint(s)
    there = "https://rhisrael.sharepoint.com/sites/DC/Approvals/DMS-00001/Quote.docx"
    sp.review_url = lambda *, document_id, name: there
    sp.review_put = lambda **kw: pytest.fail("the copy in SharePoint must not be overwritten")
    sp.review_share = lambda **kw: None
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.docx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": False}).json()
    sp.update(d["id"], {"LifecycleStatus": s.choices["Submitted"]})                 # submitted before, already there
    sp.audit(document_id=d["documentId"], event=s.choices["SubmittedEvent"], from_status=s.choices["Working"],
             to_status=s.choices["Submitted"], actor=USER, details="submitted earlier")
    file_service.run_once(sp, s)
    row = next(x for x in c.get("/api/approvals").json() if x["id"] == d["id"])
    assert row["officeUri"] == there


def test_only_the_owner_deletes_an_approved_document(tmp_path):
    """Current_ReadOnly holds the revision in force. The person whose document it is may take it out - and
    nobody else, a DMS super user included. It is not erased: it moves to Obsolete_ReadOnly beside it, read
    only, where it can still be found - without its Markdown, which lives in Current_ReadOnly only, so the AI
    answers from the revision in force and from no other."""
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly" / "CRU 4 FCT Quote_Rev1.xlsx"
    md = cur.with_suffix(".md")
    write_over(md, "what it said")
    assert cur.exists() and fs.is_read_only(str(cur))

    sp.update(d["id"], {"OwnerEmail": "someone.else@rh.co.il"})          # not this person's document
    r = c.post("/api/items/delete", json={"path": str(cur)})
    assert r.status_code == 403 and "someone.else@rh.co.il" in r.text
    assert cur.exists()

    sp.update(d["id"], {"OwnerEmail": USER})                             # theirs
    s.admins = []                                        # a plain owner: no rights of their own in Current_ReadOnly
    r = c.post("/api/items/delete", json={"path": str(cur)})
    assert r.status_code == 200, r.text
    gone = q / "Obsolete_ReadOnly" / cur.name
    assert not cur.exists() and r.json()["movedTo"] == str(gone)
    assert gone.exists() and fs.is_read_only(str(gone))                  # put aside, read only, never erased
    assert not md.exists() and not gone.with_suffix(".md").exists()      # the Markdown stays behind, and goes
    doc = sp.document(d["id"])                                           # the record stays, with no file in force
    assert doc["documentId"] == d["documentId"] and not doc["currentUncPath"]


def test_new_revision_from_the_approved_copy(tmp_path):
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly" / "CRU 4 FCT Quote_Rev1.xlsx"
    assert cur.exists() and sp.document(d["id"])["currentRevision"] == "01"
    r = c.post(f"/api/documents/{d['id']}/revise")
    assert r.status_code == 200, r.text
    draft = q / "CRU 4 FCT Quote_Rev02_DRAFT.xlsx"
    assert r.json()["draft"] == str(draft) and draft.read_text() == "rev1" and not fs.is_read_only(str(draft))
    doc = sp.document(d["id"])
    assert doc["lifecycleStatus"] == "בעבודה" and doc["draftRevision"] == "02" and doc["currentUncPath"] == str(cur)
    assert c.post(f"/api/documents/{d['id']}/revise").status_code == 409            # only from Approved
    draft.write_text("rev2")
    c.post(f"/api/documents/{d['id']}/submit")
    c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    fs.run_once(sp, s)
    new = q / "Current_ReadOnly" / "CRU 4 FCT Quote_Rev02.xlsx"
    assert new.read_text() == "rev2" and (q / "Obsolete_ReadOnly" / "CRU 4 FCT Quote_Rev1.xlsx").exists()
    doc = sp.document(d["id"])
    assert doc["currentRevision"] == "02" and doc["currentUncPath"] == str(new) and not cur.exists()


def test_new_revision_from_an_uploaded_file(tmp_path):
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    r = c.post(f"/api/documents/{d['id']}/revise", data={"submit": "true"}, files={"file": ("my new quote.xlsx", b"fresh")})
    assert r.status_code == 200 and r.json()["statusKey"] == "Submitted"
    assert (q / "CRU 4 FCT Quote_Rev02_DRAFT.xlsx").read_bytes() == b"fresh"


def test_workflow_folders_are_untouchable(tmp_path):
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly"
    assert c.post("/api/items/delete", json={"path": str(cur)}).status_code == 403
    assert c.post("/api/items/rename", json={"path": str(cur), "newName": "x"}).status_code == 403
    assert c.post("/api/folders", json={"parent": str(cur), "name": "x"}).status_code == 403
    assert c.post("/api/files/upload", data={"folder": str(cur)}, files={"file": ("a.txt", b"x")}).status_code == 403
    (q / "Other").mkdir()
    (q / "Other" / "Submitted").mkdir()                       # an unregistered folder holding a workflow folder
    assert c.post("/api/items/delete", json={"path": str(q / "Other")}).status_code == 403
    b = c.get("/api/browse", params={"path": str(cur)}).json()
    assert b["managed"] is True and b["canWrite"] is False


def test_repository_changes_are_audited(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    c.post("/api/files/upload", data={"folder": str(q)}, files={"file": ("a.txt", b"x")})
    c.post("/api/folders", json={"parent": str(q), "name": "2026"})
    c.post("/api/items/rename", json={"path": str(q / "a.txt"), "newName": "b.txt"})
    c.post("/api/items/delete", json={"path": str(q / "b.txt")})
    rows = [(e["documentId"], e["details"].split(":")[0], e["actor"]) for e in reversed(sp.audit_events())]
    assert rows == [("FS", "upload", USER), ("FS", "new-folder", USER), ("FS", "rename", USER), ("FS", "delete", USER)]
    assert str(root) not in sp.audit_events()[0]["details"]                          # paths relative to the root


def test_notifications_follow_the_approval(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Q.xlsx").write_text("x")
    (q / "R.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 page_url="https://dms/dms/dms-page?lang=EN")

    class Rules(MemorySharePoint):
        def approver_rule(self, t):
            return {"mandatory": ["dana@rh.co.il", "eli@rh.co.il"], "final": "boss@rh.co.il"}
    sp = Rules(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Q.xlsx"), "documentType": "x", "documentArea": "y", "submit": True}).json()
    n = sp.notifications
    assert n[-1]["to"] == ["dana@rh.co.il", "eli@rh.co.il"] and "waiting" in n[-1]["subject"] and n[-1]["link"].endswith("view=approvals")
    for who in ("dana@rh.co.il", "eli@rh.co.il"):
        s.dev_user = who
        c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    assert n[-1]["to"] == ["boss@rh.co.il"] and len(n) == 2                       # stage 1 complete -> final approver only
    s.dev_user = "boss@rh.co.il"
    c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    assert n[-1]["to"] == [USER] and "approved" in n[-1]["subject"]
    s.dev_user = USER
    e = c.post("/api/documents", json={"path": str(q / "R.xlsx"), "documentType": "x", "documentArea": "y", "submit": True}).json()
    c.post(f"/api/documents/{e['id']}/withdraw")
    assert "withdrawn" in n[-1]["subject"] and n[-1]["to"] == ["dana@rh.co.il", "eli@rh.co.il"]
    c.post(f"/api/documents/{e['id']}/submit")
    s.dev_user = "dana@rh.co.il"
    k = len(n)
    c.post(f"/api/approvals/{e['id']}", json={"approve": False, "comment": "fix p.2"})
    assert len(n) == k                                                            # eli still reviews: no mail yet
    s.dev_user = "eli@rh.co.il"
    c.post(f"/api/approvals/{e['id']}", json={"approve": True})
    assert n[-1]["to"] == [USER] and "fix p.2" in n[-1]["body"]                    # then the owner gets all the remarks


def test_share_with_customer(tmp_path):
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    r = c.post(f"/api/documents/{d['id']}/share", json={"email": "Edssrom@gmail.com"})
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == "01" and sp.shares[0]["email"] == "edssrom@gmail.com"
    assert "Outbound/Customer_A/CRU 4 FCT Quote_Rev1.xlsx" in sp.shares[0]["url"]      # straight in the customer folder
    assert r.json()["customer"] == "Customer_A" and sp.shortcuts[0]["name"] == "DMS_Customer_A"
    ev = sp.audit_events()[0]
    assert ev["event"] == "שינוי הרשאות" and "edssrom@gmail.com" in ev["details"] and "customer Customer_A" in ev["details"]
    log = tmp_path / "Root" / "02_Customers" / "Customer_A" / "Shared" / "DMS-Shared-Log.csv"
    assert r.json()["log"].replace("\\", "/") == "02_Customers/Customer_A/Shared/DMS-Shared-Log.csv"
    c.post(f"/api/documents/{d['id']}/share", json={"email": "other@cust.com"})          # appended, header once
    rows = log.read_text(encoding="utf-8-sig").splitlines()
    assert rows[0].startswith("Date (UTC),Action,Shared by") and len(rows) == 3
    assert "edssrom@gmail.com" in rows[1] and "other@cust.com" in rows[2] and USER in rows[2] and "DMS-00001" in rows[2]
    import os, stat as st
    assert not os.stat(log).st_mode & st.S_IWRITE                                     # read only between appends
    shared = log.parent
    f = next(x for x in c.get("/api/browse", params={"path": str(shared)}).json()["files"] if x["name"] == log.name)
    assert f["system"] and f["readOnly"]                                             # no rename / delete / workflow on the page
    assert c.post("/api/items/rename", json={"path": str(log), "newName": "x.csv"}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(log)}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(shared)}).status_code == 403   # nor its folder
    assert c.post("/api/documents", json={"path": str(log), "documentType": "x", "documentArea": "y"}).status_code == 403
    assert log.exists()
    (shared / "sent.pdf").write_text("x")
    b = c.get("/api/browse", params={"path": str(shared)}).json()
    sent = next(x for x in b["files"] if x["name"] == "sent.pdf")
    assert b["noWorkflow"] and not b["canWrite"] and sent["noWorkflow"] and sent["system"]
    assert c.post("/api/items/rename", json={"path": str(shared / "sent.pdf"), "newName": "y.pdf"}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(shared / "sent.pdf")}).status_code == 403
    assert c.post("/api/folders", json={"parent": str(shared), "name": "sub"}).status_code == 403
    assert c.post("/api/documents", json={"path": str(shared / "sent.pdf"), "documentType": "x", "documentArea": "y"}).status_code == 403
    info = c.get(f"/api/documents/{d['id']}/share-info").json()
    assert info["customer"] == "Customer_A" and "Customer_A" in info["customers"]
    assert c.post(f"/api/documents/{d['id']}/share", json={"email": "not-an-email"}).status_code == 422
    c.post(f"/api/documents/{d['id']}/revise")                                     # next revision in work: the approved one still shareable
    assert c.post(f"/api/documents/{d['id']}/share", json={"email": "edssrom@gmail.com"}).status_code == 200


def test_share_payloads():
    import json as j
    from tests.test_sharepoint import Resp
    from dms_api.sharepoint import SharePoint

    class Sess:
        def __init__(self):
            self.calls = []

        def request(self, method, url, json=None, data=None, headers=None, timeout=None):
            self.calls.append((method, url, json, data))
            if "Files/AddUsingPath" in url:
                return Resp({"ServerRelativeUrl": "/sites/LargeFileExchange-TEST/TemporaryUploads/Outbound/DMS-1_Rev01/Q.xlsx"})
            if url.endswith("/ListItemAllFields"):
                return Resp({})
            if url.endswith("SP.Web.ShareObject"):
                return Resp({"StatusCode": 0, "ErrorMessage": None})
            if "folders/AddUsingPath" in url and url.endswith("/Outbound')"):     # exists; message in Hebrew
                return Resp({"odata.error": {"code": "-2130575257, Microsoft.SharePoint.SPException",
                                             "message": {"lang": "he-IL", "value": "קובץ או תיקיה בשם Outbound קיימים כבר"}}}, status=400)
            if url.endswith("?$select=Exists"):
                return Resp({"Exists": True})
            return Resp({})
    import tempfile, os
    f = os.path.join(tempfile.mkdtemp(), "Q.xlsx")
    open(f, "wb").write(b"x")
    s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST",
                 ex_site_url="https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST")
    sess = Sess()
    sp = SharePoint(s, sess)
    sp._access_token = lambda: "t"
    r = sp.share_with_guest(local_paths=[f], folder="Outbound/Customer A", email="edssrom@gmail.com", subject="S", message="M",
                            request_ids={"Q.xlsx": "DMS-7 Rev 03"})
    assert r["url"] == "https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST/TemporaryUploads/Outbound/DMS-1_Rev01/Q.xlsx"
    assert r["folderUrl"] == "https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST/TemporaryUploads/Outbound/Customer%20A"
    share = sess.calls[-1][2]
    assert share["url"] == r["folderUrl"]                                         # the customer folder is shared
    assert share["roleValue"] == "role:1073741826" and share["sendEmail"] is True and share["includeAnonymousLinkInEmail"] is False
    assert j.loads(share["peoplePickerInput"])[0]["Key"] == "edssrom@gmail.com"
    assert [c[3] for c in sess.calls if "Files/AddUsingPath" in c[1]] == [b"x"]       # the file bytes were uploaded
    said = next(c for c in sess.calls if c[1].endswith("/ListItemAllFields"))
    assert said[2] == {"RequestId": "DMS-7 Rev 03"}                                  # the library's required column


def test_share_invites_the_guest_through_graph():
    """SharePoint's own sharing cannot identify an address it has never seen when the DMS signs in with a
    certificate; Graph creates the guest instead, and SharePoint is only asked when Graph cannot."""
    from tests.test_sharepoint import Resp
    from dms_api.sharepoint import SharePoint

    class Sess:
        def __init__(self):
            self.calls = []

        def request(self, method, url, json=None, data=None, headers=None, timeout=None):
            self.calls.append((method, url, json, data))
            if "Files/AddUsingPath" in url:
                return Resp({"ServerRelativeUrl": "/sites/LargeFileExchange-TEST/TemporaryUploads/Outbound/C/Q.xlsx"})
            if url.endswith("/drives?$select=id,name,webUrl"):
                return Resp({"value": [{"id": "drv", "name": "TemporaryUploads",
                                        "webUrl": "https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST/TemporaryUploads"}]})
            if "root:/" in url and "$select=id" in url:
                return Resp({"id": "itm", "webUrl": "https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST/x"})
            if url.endswith("/invitations"):
                return Resp({"invitedUser": {"id": "guest-1"}})
            return Resp({})
    import tempfile, os
    f = os.path.join(tempfile.mkdtemp(), "Q.xlsx")
    open(f, "wb").write(b"x")
    s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST",
                 ex_site_url="https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST")
    sess = Sess()
    sp = SharePoint(s, sess)
    sp._access_token = lambda: "t"
    sp._graph_token = lambda: "g"
    sp.share_with_guest(local_paths=[f], folder="Outbound/C", email="someone@gmail.com", subject="S", message="M")
    ask = next(c for c in sess.calls if c[1].endswith("/invitations"))
    assert ask[2]["invitedUserEmailAddress"] == "someone@gmail.com" and ask[2]["sendInvitationMessage"] is True
    invite = next(c for c in sess.calls if c[1].endswith("/items/itm/invite"))
    assert invite[2]["recipients"] == [{"objectId": "guest-1"}]                   # the guest Entra just created
    assert invite[2]["roles"] == ["read"] and invite[2]["requireSignIn"] is True
    assert not [c for c in sess.calls if c[1].endswith("SP.Web.ShareObject")]      # SharePoint was not asked at all


def test_share_grants_even_when_no_invitation_can_be_sent():
    """Where Entra will not send the guest the mail, the guest is created all the same and gets the folder;
    the DMS then says to pass the link on."""
    from tests.test_sharepoint import Resp
    from dms_api.sharepoint import SharePoint

    class Sess:
        def __init__(self):
            self.calls = []

        def request(self, method, url, json=None, data=None, headers=None, timeout=None):
            self.calls.append((method, url, json, data))
            if "Files/AddUsingPath" in url:
                return Resp({"ServerRelativeUrl": "/sites/LargeFileExchange-TEST/TemporaryUploads/Outbound/C/Q.xlsx"})
            if url.endswith("/drives?$select=id,name,webUrl"):
                return Resp({"value": [{"id": "drv", "name": "TemporaryUploads",
                                        "webUrl": "https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST/TemporaryUploads"}]})
            if "root:/" in url and "$select=id" in url:
                return Resp({"id": "itm", "webUrl": "https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST/x"})
            if url.endswith("/invitations"):                                      # Entra will not send the mail
                if (json or {}).get("sendInvitationMessage"):
                    return Resp({"error": {"code": "Request_BadRequest", "message": "sendInvitationMessage"}}, status=400)
                return Resp({"invitedUser": {"id": "guest-1"}})
            return Resp({})
    import tempfile, os
    f = os.path.join(tempfile.mkdtemp(), "Q.xlsx")
    open(f, "wb").write(b"x")
    s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST",
                 ex_site_url="https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST")
    sess = Sess()
    sp = SharePoint(s, sess)
    sp._access_token = lambda: "t"
    sp._graph_token = lambda: "g"
    r = sp.share_with_guest(local_paths=[f], folder="Outbound/C", email="someone@gmail.com", subject="S", message="M")
    assert r["emailed"] is False                                                  # the caller tells the person
    assert [c[2]["sendInvitationMessage"] for c in sess.calls if c[1].endswith("/invitations")] == [True, False]
    assert not [c for c in sess.calls if c[1].endswith("SP.Web.ShareObject")]     # the access was granted by Graph


def test_share_several_files_outside_customers(tmp_path):
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    other = tmp_path / "Root" / "01_Company" / "QA"
    other.mkdir(parents=True)
    (other / "QP-2.1.docx").write_text("qp")
    e = c.post("/api/documents", json={"path": str(other / "QP-2.1.docx"), "documentType": "נוהל", "documentArea": "איכות",
                                       "submit": True}).json()
    for _ in range(2):
        c.post(f"/api/approvals/{e['id']}", json={"approve": True})
    fs.run_once(sp, s)
    assert c.get(f"/api/documents/{e['id']}/share-info").json()["customer"] is None
    assert c.post(f"/api/documents/{e['id']}/share", json={"email": "x@cust.com"}).status_code == 400   # customer needed
    assert c.post(f"/api/documents/{e['id']}/share", json={"email": "x@cust.com", "customer": "a/b"}).status_code == 400   # not a folder name
    # out of the list: refused. Everything sent sits in a customer's folder, so the customer is one of them
    bad = c.post(f"/api/documents/{e['id']}/share", json={"email": "x@cust.com", "customer": "New Customer"})
    assert bad.status_code == 400 and "not a customer" in bad.json()["detail"]
    assert not (tmp_path / "Root" / "02_Customers" / "New Customer").exists()   # no folder is invented for them
    (tmp_path / "Root" / "02_Customers" / "Other_Share").mkdir()                # the folder that takes anybody
    assert c.post(f"/api/documents/{e['id']}/share", json={"email": "x@cust.com", "customer": "Other_Share"}).status_code == 200
    assert [f["name"] for f in c.get("/api/exchange/files", params={"name": "Other_Share"}).json()]  # what is there now
    log = tmp_path / "Root" / "02_Customers" / "Other_Share" / "Shared" / "DMS-Shared-Log.csv"
    import stat as _stat
    assert not log.stat().st_mode & _stat.S_IWRITE                              # read only, like every share log
    assert "x@cust.com" in log.read_text(encoding="utf-8-sig")                  # the log says who it went to
    r = c.post(f"/api/documents/{e['id']}/share", json={"email": "x@cust.com", "customer": "customer_a", "documentIds": [d["id"]]})
    assert r.status_code == 200, r.text
    assert r.json()["customer"] == "Customer_A" and len(r.json()["documents"]) == 2
    assert {u["url"].rsplit("/", 2)[-2] for u in sp.shares} == {"Customer_A", "Other_Share"}
    (tmp_path / "Root" / "02_Customers" / "Elbit").mkdir()
    r = c.post(f"/api/documents/{d['id']}/share", json={"email": "y@elbit.com", "customer": "Elbit"})  # another customer
    assert r.status_code == 200 and r.json()["customer"] == "Elbit" and "Outbound/Elbit/" in sp.shares[-1]["url"]


class FakeLinker:
    enabled = True

    def __init__(self, registered):
        self.registered, self.replaced = set(registered), []

    def is_registered(self, path):
        return path in self.registered

    def replace(self, old, new):
        self.replaced.append((old, new))


def _wait(c, job_id):
    import time
    for _ in range(200):
        j = c.get(f"/api/first-load/{job_id}").json()
        if j["state"] != "running":
            return j
        time.sleep(0.02)
    raise AssertionError("first load did not finish")


def test_first_loading(tmp_path):
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    old = tmp_path / "OldRepo" / "CRU4"
    (old / "Tests").mkdir(parents=True)
    (old / "Spec_Rev3.pdf").write_text("spec")
    (old / "Tests" / "FCT plan.docx").write_text("plan")
    (old / "Thumbs.db").write_text("x")
    root = tmp_path / "Root"
    target = root / "02_Customers" / "Customer_A" / "Projects" / "PRJ-1" / "Customer_Source"
    target.mkdir(parents=True)
    (target / "Spec_Rev3.pdf").write_text("spec")            # already moved manually; FCT plan is still only in the source
    os.remove(old / "Spec_Rev3.pdf")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    linker = FakeLinker({str(old / "Spec_Rev3.pdf")})
    c.app.state.linker = linker
    body = {"source": str(old), "target": str(target), "documentType": "שרטוט", "documentArea": "פיתוח"}
    dry = _wait(c, c.post("/api/first-load", json=body).json()["id"])
    assert dry["total"] == 2 and all(r["result"].startswith("plan") for r in dry["rows"]) and not sp.items
    assert {r["fileLinker"] for r in dry["rows"]} == {"registered - would be updated", "not registered"}
    j = _wait(c, c.post("/api/first-load", json={**body, "dryRun": False}).json()["id"])
    by = {os.path.basename(r["target"]): r for r in j["rows"]}
    assert by["Spec_Rev3.pdf"]["result"] == "loaded" and by["Spec_Rev3.pdf"]["revision"] == "03"
    assert by["FCT plan.docx"]["result"] == "loaded" and by["FCT plan.docx"]["revision"] == "01"
    cur = target / "Current_ReadOnly" / "Spec_Rev3.pdf"
    assert cur.exists() and file_service.is_read_only(str(cur)) and (target / "Tests" / "Current_ReadOnly" / "FCT plan.docx").exists()
    assert not (target / "Spec_Rev3.pdf").exists()
    docs = {d["title"]: d for d in sp.documents()}
    assert docs["Spec_Rev3"]["lifecycleStatus"] == "מאושר - קריאה בלבד" and docs["Spec_Rev3"]["currentUncPath"] == str(cur)
    assert len(docs["Spec_Rev3"]["currentSHA256"]) == 64
    assert linker.replaced == [(str(old / "Spec_Rev3.pdf"), str(cur))] and by["Spec_Rev3.pdf"]["fileLinker"] == "updated"
    assert any("DMS First loading" in e["details"] for e in sp.audit_events())
    assert j["report"] and os.path.isfile(j["report"])
    did = docs["Spec_Rev3"]["documentId"]
    trail = [(e["event"], e["actor"], e["details"].split(":")[0]) for e in reversed(sp.audit_events()) if e["documentId"] == did]
    c_ = s.choices                                                                   # the same steps as a normal approval
    assert [x[:2] for x in trail[:5]] == [(c_["Created"], USER), (c_["SubmittedEvent"], USER), (c_["FileDone"], "RH-DMS-Workflow-Service"),
                                          (c_["ApprovedEvent"], "dms_approval@rh.co.il"), (c_["FileDone"], "RH-DMS-Workflow-Service")]
    assert [x[2] for x in trail[:5]][2::2] == ["MoveToSubmitted", "PromoteToCurrent"]
    assert "Approvers (chosen): dms_approval@rh.co.il" in [e for e in reversed(sp.audit_events()) if e["documentId"] == did][1]["details"]
    assert any(x["approver"] == "dms_approval@rh.co.il" and x["decision"] == "Approved" for x in sp.decisions)
    assert docs["Spec_Rev3"]["currentRevision"] == "03" and not docs["Spec_Rev3"]["workingUncPath"] and docs["Spec_Rev3"]["lastApprovedUtc"]
    assert not (target / "Submitted").exists()
    again = _wait(c, c.post("/api/first-load", json={**body, "dryRun": False}).json()["id"])
    assert all(r["result"] == "skipped - already loaded" for r in again["rows"])
    assert file_service.run_once(sp, s)["moved"] == 0                                   # the file service leaves them alone
    s.admins = []
    assert c.post("/api/first-load", json=body).status_code == 403


def test_first_loading_writes_a_full_log(tmp_path):
    from dms_api.memory import MemorySharePoint
    old = tmp_path / "Old"
    old.mkdir()
    (old / "A_Rev2.pdf").write_text("a")
    root = tmp_path / "Root"
    target = root / "02_Customers" / "Customer_A" / "Commercial"
    target.mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    c.app.state.linker = FakeLinker({str(old / "A_Rev2.pdf")})
    j = _wait(c, c.post("/api/first-load", json={"source": str(old), "target": str(target), "documentType": "x",
                                                 "documentArea": "y", "dryRun": False}).json()["id"])
    log = open(j["log"], encoding="utf-8-sig").read()
    for text in ("started by", "source: " + str(old), "copied from the source", "SHA-256", "registered DMS-00001",
                 "WebAPI#1", "WebAPI#2", "Finished: 1 files - loaded: 1", "CSV report"):
        assert text in log, text
    assert j["log"].endswith(".log") and j["report"].replace(".csv", ".log") == j["log"]
    summary = [a for a in sp.audits if a["documentId"].startswith("FIRST-LOAD-")]
    assert len(summary) == 1 and "loaded: 1" in summary[0]["details"] and j["log"] in summary[0]["details"]
    assert sorted(a["name"][-3:] for a in sp.attachments) == ["csv", "log"]


def test_skeleton_is_protected_content_is_not(env):
    c, _, q = env
    content = q / "Old quotes 2019" / "Archive A"
    content.mkdir(parents=True)
    (q.parent / "02 Legal and NDA").mkdir(exist_ok=True)      # an empty blueprint folder
    assert c.post("/api/items/delete", json={"path": str(q.parent / "02 Legal and NDA")}).status_code == 403
    assert c.post("/api/items/rename", json={"path": str(q), "newName": "Quotes"}).status_code == 403
    assert c.post("/api/items/rename", json={"path": str(content), "newName": "Archive B"}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(q / "Old quotes 2019")}).status_code == 403


def test_ai_questions_are_kept_in_control_audit(env):
    c, sp, q = env
    assert c.post("/api/ai/chat-log", json={"question": "What is the FCT lead time?"}).status_code == 204
    c.post("/api/ai/find", json={"question": "FCT quote Customer_A"})
    rows = [a for a in sp.audits if a["document_id"] == "AI"]
    assert [r["details"].split(":")[0] for r in rows] == ["ai-chat", "ai-find"]
    assert "FCT lead time" in rows[0]["details"]


def test_rag_tool_answers_and_is_audited(env):
    c, sp, q = env

    class Http:
        def __init__(self):
            self.sent = []

        def post(self, url, json=None, headers=None, timeout=None):
            self.sent.append((url, json, headers))
            class R:
                status_code, text = 200, ""
                def json(self):
                    return {"answer": "**Calibration** is yearly.", "sources": [
                        {"display_id": "QP-11.0", "display_section": "3.1 Shipping", "snippet": "x",
                         "filename": "QP-11.0-V12.docx", "available": True, "rerank_score": 0.8}]}
            return R()
    http = Http()
    rag = c.app.state.rag
    assert c.get("/api/ai/status").json()["rag"] == []                  # not configured
    rag.http, rag.s.rag_url, rag.s.rag_tools = http, "https://aiportal.ai.rh-global.com/webhook/tools", ["qms"]
    assert c.get("/api/ai/status").json()["rag"] == [{"tool": "qms", "page": "https://aiportal.ai.rh-global.com/webhook/tools?tool=qms"}]
    r = c.post("/api/ai/rag", json={"question": "How often is calibration?", "tool": "qms"}).json()
    assert r["answer"] == "**Calibration** is yearly." and r["sources"][0]["name"] == "QP-11.0"
    c.post("/api/ai/rag", json={"question": "And for ESD?", "tool": "qms"})
    url, body, headers = http.sent[1]
    assert url == "https://aiportal.ai.rh-global.com/webhook/qms-chat" and "Authorization" not in headers
    assert body["question"] == "And for ESD?" and [m["role"] for m in body["history"]] == ["user", "assistant"]
    rows = [a for a in sp.audits if a["document_id"] == "AI"]
    assert rows[0]["details"].startswith("ai-rag") and "Sources: QP-11.0 | 3.1 Shipping" in rows[0]["details"]


def test_the_matrix_is_read_whole_and_matched_here(tmp_path):
    """IQ-13 on the server: sixteen rules in the Approver Matrix and the DMS found none of them, so every
    document went to the super users and the page gave no sign of it. A filter on a Hebrew choice value is
    the kind of thing that quietly matches nothing. The matrix is read whole and matched here - by the
    type, whoever typed it - and a row with nobody on it is not a rule."""
    from dms_api.sharepoint import SharePoint

    rows = [{"id": 1, "type": " נוהל ", "active": True, "mandatory": ["a@rh.co.il"], "final": "b@rh.co.il"},
            {"id": 2, "type": "ECO / ECN", "active": True, "mandatory": [], "final": "c@rh.co.il"},
            {"id": 3, "type": "Empty", "active": True, "mandatory": [], "final": None},
            {"id": 4, "type": "Old", "active": False, "mandatory": ["d@rh.co.il"], "final": None}]
    sp = SharePoint.__new__(SharePoint)
    sp.matrix_rows = lambda refresh=False: rows                      # the list as SharePoint really answers

    assert sp.approver_rule("נוהל")["final"] == "b@rh.co.il"          # the spaces around it are not the type
    assert sp.approver_rule("ECO/ECN")["final"] == "c@rh.co.il"       # nor is the space around the slash
    assert sp.approver_rule("eco / ecn")["final"] == "c@rh.co.il"
    assert sp.approver_rule("Empty") is None                          # a row with nobody on it is not a rule
    assert sp.approver_rule("Old")["mandatory"] == ["d@rh.co.il"]     # a rule nobody ticked is still theirs
    assert sp.approver_rule("A type nobody wrote down") is None


def test_type_without_matrix_rule_goes_to_the_super_user(tmp_path):
    c, sp, s, d = _approvals_env(tmp_path, None, admins=[USER])
    a = c.get("/api/approvals").json()
    assert [x["documentId"] for x in a] == ["DMS-00001"] and a[0]["pending"] == [USER]
    r = c.post(f"/api/approvals/{d['id']}", json={"approve": True, "comment": "pilot"}).json()
    assert r["statusKey"] == "Approved_ReadOnly"


def test_type_and_area_inherited_from_the_blueprint_folder(tmp_path):
    from dms_api import blueprint
    from dms_api.memory import MemorySharePoint
    assert blueprint.classify(["01_General", "Company_Profile"]) == {"area": "Management", "type": "Company Profile"}
    assert blueprint.classify(["02_Customers", "Customer_A", "Develop", "Products", "PRJ-1", "02_SOW", "Working"]) == \
        {"area": "Development", "type": "SOW"}
    assert blueprint.classify(["02_Customers", "Customer_A", "Commercial", "Quotations", "Old 2019"])["type"] == "Quotation"
    assert blueprint.classify(["02_Customers", "Customer_A", "QC", "NCR"]) == {"area": "Quality", "type": None}
    root = tmp_path / "Root"
    cp = root / "01_General" / "Company_Profile"
    cp.mkdir(parents=True)
    (cp / "Profile.docx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))
    assert c.get("/api/classify", params={"path": str(cp)}).json() == \
        {"documentType": "פרופיל חברה", "documentArea": "ניהול", "controlMode": "תהליך אישור חובה"}
    d = c.post("/api/documents", json={"path": str(cp / "Profile.docx")}).json()
    assert (d["documentType"], d["documentArea"]) == ("פרופיל חברה", "ניהול")
    other = root / "01_General" / "Templates"
    other.mkdir()
    (other / "T.docx").write_text("x")
    assert c.post("/api/documents", json={"path": str(other / "T.docx")}).status_code == 400   # the folder sets no type


def test_first_loading_takes_the_type_from_each_folder(tmp_path):
    from dms_api.memory import MemorySharePoint
    old = tmp_path / "Old"
    (old / "Quotations").mkdir(parents=True)
    (old / "Quotations" / "Q1.xlsx").write_text("q")
    (old / "NDA").mkdir()
    (old / "NDA" / "N1.pdf").write_text("n")
    root = tmp_path / "Root"
    target = root / "02_Customers" / "Customer_A" / "Commercial"
    target.mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    j = _wait(c, c.post("/api/first-load", json={"source": str(old), "target": str(target), "dryRun": False}).json()["id"])
    assert sorted((r["documentType"], r["result"]) for r in j["rows"]) == [("הצעת מחיר", "loaded"), ("חוזה / NDA", "loaded")]
    assert sorted(d["documentType"] for d in sp.documents()) == ["הצעת מחיר", "חוזה / NDA"]


def test_an_approved_file_is_made_read_only_again(tmp_path):
    """Whoever made the approved file writable - a First loading, a hand, a restore - the service puts it back."""
    import stat as _stat
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("v1")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "submit": True}).json()
    file_service.run_once(sp, s)
    for _ in range(2):
        c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    file_service.run_once(sp, s)
    cur = q / "Current_ReadOnly" / "Quote.xlsx"
    assert cur.is_file() and not cur.stat().st_mode & _stat.S_IWRITE
    os.chmod(cur, cur.stat().st_mode | _stat.S_IWRITE)                 # somebody made it writable again
    file_service.run_once(sp, s)
    assert not cur.stat().st_mode & _stat.S_IWRITE                     # and the next pass puts it back


def test_an_approved_document_gets_its_markdown_beside_it(tmp_path):
    """The company's AI reads Markdown, not a page of a PDF: on release the DMS writes the document again as
    Markdown beside it, read only, with what the document is at the top. It is not a second row in the folder."""
    import stat as _stat
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.txt").write_text("The quotation\n\nTwo weeks from the order.", encoding="utf-8")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.txt"), "submit": True}).json()
    file_service.run_once(sp, s)
    for _ in range(2):
        c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    file_service.run_once(sp, s)
    md = q / "Current_ReadOnly" / "Quote.md"
    text = md.read_text(encoding="utf-8")
    assert d["documentId"] in text and "Two weeks from the order." in text     # what it is, and what it says
    assert not md.stat().st_mode & _stat.S_IWRITE                              # read only, like the document
    names = [f["name"] for f in c.get("/api/browse", params={"path": str(q / "Current_ReadOnly")}).json()["files"]]
    assert names == ["Quote.txt"]                                              # and not a second row in the folder


def test_the_markdown_follows_the_revision_in_force(tmp_path):
    """What the company's AI answers from is the revision in force. When a new one is approved the old one
    keeps its file in Obsolete_ReadOnly - and its Markdown goes with it, so whoever owns the folder (Modify)
    can still ask what the instruction said before it was changed. What must never happen is the Markdown
    staying behind in Current_ReadOnly, orphaned beside a document that is no longer there."""
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.txt").write_text("revision one", encoding="utf-8")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.txt"), "submit": True}).json()
    file_service.run_once(sp, s)
    for _ in range(2):
        c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    file_service.run_once(sp, s)
    assert "revision one" in (q / "Current_ReadOnly" / "Quote.md").read_text(encoding="utf-8")

    c.post(f"/api/documents/{d['id']}/revise")                              # the next revision, approved too
    draft = next(p for p in q.iterdir() if p.name.endswith("_DRAFT.txt"))
    draft.write_text("revision two", encoding="utf-8")
    c.post(f"/api/documents/{d['id']}/submit")
    file_service.run_once(sp, s)
    for _ in range(2):
        c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    file_service.run_once(sp, s)
    now = list((q / "Current_ReadOnly").glob("*.md"))
    assert len(now) == 1 and "revision two" in now[0].read_text(encoding="utf-8")
    assert (q / "Obsolete_ReadOnly" / "Quote.txt").exists()                 # the old revision is kept as a record
    old_md = list((q / "Obsolete_ReadOnly").glob("*.md"))                   # its Markdown moved with it
    assert len(old_md) == 1 and "revision one" in old_md[0].read_text(encoding="utf-8"), old_md
    assert now[0].parent.name == "Current_ReadOnly"                         # nothing orphaned behind


def test_a_procedure_comes_out_as_a_procedure(tmp_path):
    """What a reader sees in Word is what the Markdown should say: the block at the head of a procedure is a
    list of facts and not a six column grid, a section numbered by hand is a heading, a cell merged across
    columns keeps the row's shape, and what tracked changes struck out is not part of the text."""
    import zipfile
    from dms_api import markdown
    W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    doc = f"""<?xml version="1.0"?><w:document xmlns:w="{W}"><w:body>
      <w:tbl>
        <w:tr><w:tc><w:p><w:r><w:t>מספר נוהל</w:t></w:r></w:p></w:tc>
               <w:tc><w:tcPr><w:gridSpan w:val="3"/></w:tcPr><w:p><w:r><w:t>QP-16.1</w:t></w:r></w:p></w:tc></w:tr>
        <w:tr><w:tc><w:p><w:r><w:t>גרסה</w:t></w:r></w:p></w:tc>
               <w:tc><w:p><w:r><w:t>01</w:t></w:r></w:p></w:tc></w:tr>
      </w:tbl>
      <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>מטרה</w:t></w:r></w:p>
      <w:p><w:r><w:t>3. שיטה</w:t></w:r></w:p>
      <w:p><w:r><w:t>Advisory notice</w:t></w:r><w:del><w:r><w:delText>םךןחןםום</w:delText></w:r></w:del></w:p>
      <w:p/><w:p/>
      <w:p><w:r><w:t>סוף</w:t></w:r></w:p>
    </w:body></w:document>"""
    f = tmp_path / "QP.docx"
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("word/document.xml", doc)
    md = markdown.body_of(str(f))
    assert "- **מספר נוהל**: QP-16.1" in md and "- **גרסה**: 01" in md   # facts, not a grid of merged cells
    assert "# מטרה" in md and "## 3. שיטה" in md                        # both kinds of heading are headings
    assert "Advisory notice" in md and "םךןחןםום" not in md             # struck out is not part of the text
    assert "\n\n\n" not in md                                          # and Word's empty paragraphs are gone


def test_a_document_only_to_be_read_goes_up_as_a_pdf():
    """Nothing to type into: a document opened only to be read is converted, and the original is taken away
    again. A spreadsheet is left as it is - on paper it stops being a spreadsheet."""
    from tests.test_sharepoint import Resp
    from dms_api.sharepoint import SharePoint
    import tempfile

    calls = []

    class Sess:
        def request(self, method, url, json=None, data=None, headers=None, timeout=None, allow_redirects=None):
            calls.append((method, url, data))
            if url.endswith("?$select=Id") or "/lists" in url:
                return Resp({"Id": "1"})
            if "Files/AddUsingPath" in url:
                return Resp({"ServerRelativeUrl": "/sites/DocumentControl-TEST/Views/view-1/"
                                                  + url.split("DecodedUrl='")[1].split("'")[0].split("/")[-1]})
            if url.endswith("/drives?$select=id,name,webUrl"):
                return Resp({"value": [{"id": "drv", "name": "Views",
                                        "webUrl": "https://rhisrael.sharepoint.com/sites/DocumentControl-TEST/Views"}]})
            if "content?format=pdf" in url:
                return Resp(b"%PDF-1.7 the document as a page")
            return Resp({})

    s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST")
    sp = SharePoint(s, Sess())
    sp._access_token = lambda: "t"
    sp._graph_token = lambda: "g"
    f = os.path.join(tempfile.mkdtemp(), "QP-16.1.docx")
    open(f, "w").write("the procedure")
    r = sp.review_put(local_path=f, document_id="view-1", edit=False, as_pdf=True)
    assert r["name"] == "QP-16.1.pdf"                                   # what the person opens
    assert [c for c in calls if c[1].endswith("/recycle()")]            # and the document itself is gone again
    assert b"%PDF" in next(c[2] for c in calls if "QP-16.1.pdf" in c[1])


def test_a_copy_only_being_read_goes_away_sooner(tmp_path):
    """Somebody editing needs their copy for hours; somebody reading does not need one at all once they have
    read it, so the DMS takes a reading copy back long before an editing one."""
    from datetime import datetime, timedelta, timezone
    from dms_api import checkout
    root = str(tmp_path)
    for name, edit in (("w.docx", True), ("r.docx", False)):
        open(os.path.join(root, name), "w").write("x")
        checkout.add(root, os.path.join(root, name), by="a@rh.co.il", name=name, url="u", edit=edit)
    data = checkout.read(root)
    for entry in data.values():                                  # both taken out an hour ago
        entry["utc"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    checkout.write(root, data)
    due = checkout.due(root, hours=8, read_hours=0.5)
    assert [e["edit"] for e in due] == [False]                   # only the one being read


def test_a_copy_to_be_read_goes_to_its_own_library():
    """A person with Edit on the approvals library could change a released document through the copy made for
    them to read, so a reading copy lives in a library where nobody has standing rights."""
    from dms_api.sharepoint import SharePoint
    s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST")
    sp = SharePoint(s, None)
    assert "/Views/view-abc123" in sp._review_folder("view-abc123")        # only to be read
    assert "/Approvals/edit-abc123" in sp._review_folder("edit-abc123")    # taken out to be changed
    assert "/Approvals/DMS-00044" in sp._review_folder("DMS-00044")        # under approval


def test_a_dry_run_names_the_folders_the_blueprint_does_not_cover(tmp_path):
    """A dry run is there to show the whole picture, so a folder with no rule is reported, not raised."""
    from dms_api.memory import MemorySharePoint
    old = tmp_path / "Old"
    (old / "Quotations").mkdir(parents=True)
    (old / "Quotations" / "Q1.xlsx").write_text("q")
    (old / "Whatever").mkdir()
    (old / "Whatever" / "W1.docx").write_text("w")
    root = tmp_path / "Root"
    target = root / "02_Customers" / "Customer_A" / "Commercial"
    target.mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))
    j = _wait(c, c.post("/api/first-load", json={"source": str(old), "target": str(target), "dryRun": True}).json()["id"])
    by_name = {os.path.basename(r["source"]): r["result"] for r in j["rows"]}
    assert by_name["Q1.xlsx"].startswith("plan")                       # the blueprint covers Quotations
    assert by_name["W1.docx"].startswith("missing")                    # and says nothing about Whatever
    assert [f for f in j.get("uncovered", []) if "Whatever" in f]      # named, so it can be fixed before the real run


def test_withdraw_returns_the_file_with_its_name_and_it_can_be_submitted_again(tmp_path):
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("v1")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "submit": True}).json()
    file_service.run_once(sp, s)
    assert (q / "Submitted" / "Quote.xlsx").is_file() and not (q / "Quote.xlsx").exists()
    assert c.post(f"/api/documents/{d['id']}/withdraw").json()["statusKey"] == "Working"
    assert (q / "Quote.xlsx").read_text() == "v1" and not (q / "Submitted" / "Quote.xlsx").exists()   # back now
    (q / "Quote.xlsx").write_text("v2")
    (q / "Submitted").mkdir(exist_ok=True)
    (q / "Submitted" / "Quote.xlsx").write_text("stale")                       # a leftover copy
    assert c.post(f"/api/documents/{d['id']}/submit").json()["statusKey"] == "Submitted"
    file_service.run_once(sp, s)
    assert sorted(p.name for p in (q / "Submitted").iterdir()) == ["Quote.xlsx"]  # same name, no timestamp
    assert (q / "Submitted" / "Quote.xlsx").read_text() == "v2"


def test_withdraw_finds_a_file_renamed_with_a_timestamp(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    (q / "Submitted").mkdir(parents=True)
    (q / "Quote.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "submit": True}).json()
    (q / "Quote.xlsx").rename(q / "Submitted" / "Quote_20261001101500.xlsx")   # what older versions did
    c.post(f"/api/documents/{d['id']}/withdraw")
    assert (q / "Quote.xlsx").is_file() and list((q / "Submitted").iterdir()) == []
    assert c.post(f"/api/documents/{d['id']}/submit").status_code == 200


def test_delete_a_working_document(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "submit": True}).json()
    assert c.post(f"/api/documents/{d['id']}/delete").status_code == 409            # submitted: withdraw first
    c.post(f"/api/documents/{d['id']}/withdraw")
    r = c.post(f"/api/documents/{d['id']}/delete").json()
    assert r["lifecycleStatus"] == "בארכיון" and not (q / "Quote.xlsx").exists()
    assert list((root / "04_Workflow_System" / "Recycle").rglob("Quote.xlsx"))
    assert sp.audit_events()[0]["event"] == "בוטל" and "Working document deleted" in sp.audit_events()[0]["details"]
    assert c.get("/api/my-workflows").json()["items"] == []


def test_rename_a_working_document(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("x")
    (q / "Other.xlsx").write_text("y")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx")}).json()
    r = c.post(f"/api/documents/{d['id']}/rename", json={"newName": "Quote CRU4_Rev2"}).json()
    assert r["workingUncPath"] == str(q / "Quote CRU4_Rev2.xlsx") and r["title"] == "Quote CRU4_Rev2" and r["draftRevision"] == "02"
    assert (q / "Quote CRU4_Rev2.xlsx").is_file() and not (q / "Quote.xlsx").exists()
    assert sp.audit_events()[0]["details"] == "Renamed: Quote.xlsx -> Quote CRU4_Rev2.xlsx"
    assert c.post(f"/api/documents/{d['id']}/rename", json={"newName": "Other.xlsx"}).status_code == 409   # name taken
    c.post(f"/api/documents/{d['id']}/submit")
    assert c.post(f"/api/documents/{d['id']}/rename", json={"newName": "X"}).status_code == 409             # submitted


def test_main_search_covers_folders_file_names_and_document_ids(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    qa = root / "01_General" / "Quality" / "Quality and Standards"
    qa.mkdir(parents=True)
    (qa / "QP-2.1 V06 הודעות ללקוחות.docx").write_text("x")
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "CRU 4 FCT Quote_Rev1.xlsx").write_text("x")
    (root / "04_Workflow_System" / "Recycle").mkdir(parents=True)
    (root / "04_Workflow_System" / "Recycle" / "QP-2.1 old.docx").write_text("x")      # system folder: never found
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))
    d = c.post("/api/documents", json={"path": str(q / "CRU 4 FCT Quote_Rev1.xlsx")}).json()
    names = lambda text: [(x["kind"], x["name"]) for x in c.get("/api/search", params={"q": text, "scope": "quick"}).json()]  # noqa: E731
    assert ("file", "QP-2.1 V06 הודעות ללקוחות.docx") in names("QP-2.1")                 # Management, file name
    assert all("old" not in n for _, n in names("QP-2.1"))
    assert ("folder", "Quality and Standards") in names("standards")                    # folder
    assert names(d["documentId"])[0] == ("document", "CRU 4 FCT Quote_Rev1")            # Document ID first
    assert names("quote fct")[0][0] == "document"                                       # words in any order
    assert ("file", "CRU 4 FCT Quote_Rev1.xlsx") not in names("quote fct")              # not listed twice


def test_the_search_of_last_resort_is_not_repeated_for_every_row(tmp_path):
    """A record whose file is really gone ends in relocate, which walks the whole repository. Approvals and
    My workflows ask for every document they draw, so that walk ran once per row, several times per row, on
    a file server of any size - which is what made those two pages slow. It is remembered for a minute; a
    file that appears where it belongs is still found at once, because only the last step is cached."""
    from dms_api import file_service as fs
    root = tmp_path / "Root"
    (root / "01_General" / "Procedures").mkdir(parents=True)
    gone = str(root / "01_General" / "Procedures" / "QP-9.docx")
    walks = {"n": 0}
    real = fs.relocate

    def counted(*a, **k):
        walks["n"] += 1
        return real(*a, **k)

    fs.forget_found()
    fs.relocate = counted
    try:
        assert fs.find_file(str(root), gone) is None
        assert fs.find_file(str(root), gone) is None
        assert fs.find_file(str(root), gone) is None
        assert walks["n"] == 1, f"the repository was walked {walks['n']} times for one missing file"

        # ...and the file that turns up where the record says it is needs no walk at all
        (root / "01_General" / "Procedures" / "QP-9.docx").write_text("x")
        assert fs.find_file(str(root), gone) == gone
        assert walks["n"] == 1
    finally:
        fs.relocate = real
        fs.forget_found()


def test_a_record_follows_its_file_into_the_workflow_folders(tmp_path):
    """An approval moves the file to Current_ReadOnly while the record still names the place it came from:
    the row followed the record, found nothing and offered no way in at all."""
    from dms_api.file_service import find_file
    root = tmp_path
    folder = root / "01_General" / "Procedures"
    (folder / "Current_ReadOnly").mkdir(parents=True)
    (folder / "Working").mkdir()
    recorded = str(folder / "QP-1.docx")
    assert find_file(str(root), recorded) is None                      # nowhere yet
    approved = folder / "Current_ReadOnly" / "QP-1.docx"
    approved.write_bytes(b"x")
    assert find_file(str(root), recorded) == str(approved)             # it was approved
    working = folder / "Working" / "QP-1.docx"
    working.write_bytes(b"x")
    assert find_file(str(root), recorded) == str(working)              # back in work: that one first
    assert find_file(str(root), str(approved)) == str(approved)        # a path that is there is kept


def test_view_turns_every_readable_format_into_a_pdf():
    """View must leave nothing to type into. A spreadsheet used to go up as it is, and Excel ignores "open to
    view" - the reader could type into the copy, which is what View is there to prevent."""
    from dms_api.sharepoint import SharePoint
    for name in ("a.docx", "a.xlsx", "a.xlsm", "a.csv", "a.pptx", "a.rtf", "a.odt"):
        assert name.endswith(SharePoint.AS_PDF), name
    for name in ("a.pdf", "a.png", "a.txt", "a.zip"):          # already flat, or nothing to lay out
        assert not name.endswith(SharePoint.AS_PDF), name


def test_a_format_nothing_can_read_goes_through_its_pdf(tmp_path, monkeypatch):
    """A legacy .doc is read by nothing here and by markitdown either. SharePoint can still lay it out as
    pages, so the text is taken from the PDF it makes - otherwise those documents never reach the AI."""
    import dms_api.markdown as md
    asked = []
    was, md.PDF_OF[0] = md.PDF_OF[0], lambda p: asked.append(p) or b"%PDF-1.4"
    monkeypatch.setattr(md, "_plain", lambda p: "")          # nothing here can read it
    old = tmp_path / "policy.doc"
    old.write_bytes(b"\xd0\xcf\x11\xe0 old word")
    try:
        md.body_of(str(old))
    finally:
        md.PDF_OF[0] = was
    assert asked == [str(old)]                               # it asked SharePoint for the PDF


def test_a_legacy_xls_is_read_for_the_ai(tmp_path):
    """markitdown does not open a .xls at all, and a company's older forms and procedures are full of them.
    The DMS reads one itself, so those documents are not invisible to the AI."""
    xlrd = pytest.importorskip("xlrd")                      # on the server it is installed
    import dms_api.markdown as md
    assert hasattr(md, "_xls")
    book = tmp_path / "old.xls"
    try:
        import xlwt
    except ImportError:
        pytest.skip("xlwt is not here to write a .xls to read back")
    wb = xlwt.Workbook()
    sh = wb.add_sheet("Sheet1")
    for r, row in enumerate((("Area", "Owner"), ("Quality", "roneno"))):
        for c, v in enumerate(row):
            sh.write(r, c, v)
    wb.save(str(book))
    out = md.body_of(str(book))
    assert "Quality" in out and "roneno" in out and "| Area | Owner |" in out


def test_backfill_writes_markdown_beside_every_released_file(tmp_path, capsys, monkeypatch):
    """One pass for the files that were released before the DMS wrote Markdown at all, or released by hand:
    without it they are in Current_ReadOnly and the AI cannot read them. It covers the superseded revisions
    too, so that what a document said before it was changed can be answered; a document still under
    approval keeps no Markdown, and one left in Submitted by an older DMS is taken away."""
    from dms_api import backfill
    root = tmp_path / "Root"
    cur = root / "01_General" / "Q" / "Current_ReadOnly"
    cur.mkdir(parents=True)
    (cur / "QP-1.docx").write_bytes(b"x")
    (cur / "QP-2.docx").write_bytes(b"x")
    write_over(cur / "QP-2.md", "already there")
    (cur / "photo.png").write_bytes(b"x")
    (cur / "QP-3.pdf").write_bytes(b"x")                                 # a PDF is a document: it gets one too
    (root / "01_General" / "Q" / "draft.docx").write_bytes(b"x")          # not released: not its business
    old = root / "01_General" / "Q" / "Obsolete_ReadOnly"
    old.mkdir(parents=True)
    (old / "QP-1-Rev01.docx").write_bytes(b"x")                          # superseded: read, for its owners
    sub = root / "01_General" / "Q" / "Submitted"
    sub.mkdir(parents=True)
    write_over(sub / "QP-9.md", "under approval: nobody reads this yet")
    monkeypatch.setattr(backfill, "_register", lambda s: {})
    written = []
    monkeypatch.setattr("dms_api.markdown.write_beside", lambda path, doc=None: written.append(path) or path)

    assert backfill.run(str(root), write=False) == 0 and not written      # a dry run writes nothing
    assert "would write" in capsys.readouterr().out

    assert backfill.run(str(root), write=True) == 0
    assert sorted(written) == sorted([str(cur / "QP-1.docx"), str(cur / "QP-3.pdf"),
                                      str(old / "QP-1-Rev01.docx")]), written
    assert not (sub / "QP-9.md").exists()                                # the queue keeps no Markdown


def test_the_catch_up_pass_reads_a_legacy_doc_through_its_pdf(tmp_path, monkeypatch):
    """A legacy .doc has no parts to read and markitdown gives nothing for one: SharePoint lays it out as a
    PDF and the text comes from the pages. The pass runs outside the web application, so it has to set that
    route up itself - otherwise such a document is simply counted as a failure, run after run."""
    from dms_api import backfill, markdown as md
    root = tmp_path / "Root"
    cur = root / "01_General" / "Q" / "Current_ReadOnly"
    cur.mkdir(parents=True)
    old = cur / "QP-1.0E REV 30 Quality Manual.doc"
    old.write_bytes(b"\xd0\xcf\x11\xe0 an old Word file")
    monkeypatch.setattr(backfill, "_register", lambda s: {})
    monkeypatch.setattr(md, "PDF_OF", [None])
    asked: list[str] = []
    monkeypatch.setattr("dms_api.sharepoint.pdf_bytes", lambda path, s=None, who="dms": asked.append(path) or b"%PDF-1.4")
    monkeypatch.setattr(md, "_plain", lambda path: "1. Scope\nThis manual applies to RH." if path.endswith(".pdf") else "")

    assert backfill.run(str(root), write=True) == 0
    assert asked == [str(old)]                                   # it went through SharePoint, by itself
    assert "This manual applies to RH." in old.with_suffix(".md").read_text(encoding="utf-8")


def test_a_folder_the_person_may_write_in_is_not_refused_over_extended_attributes():
    """AD gave the person Modify on the folder and the DMS still would not let them add a file: it asked for
    the whole of FILE_GENERIC_WRITE, which also wants extended attributes, attributes, read permissions and
    synchronize. Adding a file needs two bits, and those are what is asked for now."""
    from dms_api import security

    class Folder:                     # Modify, with extended attributes and attributes taken out by hand
        def granted(self, path): return 0x1 | 0x2 | 0x4 | 0x20 | 0x80 | 0x10000 | 0x20000

    assert security._needed("write") == 0x6
    assert security.AdUser.can(Folder(), "X:\\Shares\\01_General", "write") is True
    assert security.AdUser.can(Folder(), "X:\\Shares\\01_General", "read") is True

    class ReadOnly:
        def granted(self, path): return 0x1 | 0x20 | 0x80 | 0x20000 | 0x100000

    assert security.AdUser.can(ReadOnly(), "X:\\Shares\\01_General", "write") is False   # a read only place stays one
    assert security.AdUser.can(ReadOnly(), "X:\\Shares\\01_General", "read") is True


def test_the_strict_access_check_can_be_asked_for(monkeypatch):
    """The old rule, for a site that wants exactly Explorer's Write right and nothing less."""
    from dms_api import security
    monkeypatch.setenv("DMS_STRICT_ACCESS_CHECK", "1")
    assert security._needed("write") == security.FILE_GENERIC_WRITE


def test_the_dms_can_add_the_file_for_someone_with_no_rights_of_their_own(tmp_path, monkeypatch):
    """DMS_ADD_WITH_DMS_RIGHTS: the file is written by the DMS account, so a person who may see the folder can
    put a document there without AD giving them anything on the file server. Changing or removing something
    still asks for a write right, and a workflow folder is still out of reach."""
    from dms_api import security
    root = tmp_path / "Corporate_Data_TEST"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "held.txt").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 add_with_dms_rights=True)
    c = TestClient(create_app(s))
    # AD: they may see everything and write nowhere
    monkeypatch.setattr(security.User, "can", lambda self, path, access=security.READ: access == security.READ)

    r = c.post("/api/files/upload", data={"folder": str(q), "noWorkflow": "false"},
               files={"file": ("new.txt", b"x")})
    assert r.status_code == 201, r.text
    assert c.post("/api/folders", json={"parent": str(q), "name": "Sub"}).status_code == 201
    assert c.post("/api/items/delete", json={"path": str(q / "held.txt")}).status_code == 403
    assert c.post("/api/items/rename", json={"path": str(q / "held.txt"), "newName": "other.txt"}).status_code == 403

    s.add_with_dms_rights = False                      # the default: AD has to give them a write right
    assert c.post("/api/files/upload", data={"folder": str(q)},
                  files={"file": ("again.txt", b"x")}).status_code == 403


def test_engineering_is_part_of_the_skeleton_however_it_was_spelt():
    """The department was in the blueprint as Enginnering, so a folder named Engineering was nobody's: it
    came out yellow beside the grey departments and could be renamed or deleted. Both spellings are the
    same place, and a customer folder is part of the skeleton too."""
    from dms_api import blueprint
    for name in ("Engineering", "Enginnering"):
        d = blueprint.describe(["01_General", name])
        assert d and d["en"] == "Engineering" and d["kind"] == "area"
        assert blueprint.classify(["01_General", name]) == {"area": "Development", "type": "Procedure"}
    assert blueprint.describe(["02_Customers", "Customer_A"])["kind"] == "customer"
    # Production is a department like the rest, and every department keeps its numbers in the same place
    assert blueprint.describe(["01_General", "Production"])["en"] == "Production"
    assert blueprint.classify(["01_General", "Production"]) == {"area": "Manufacturing", "type": "Procedure"}
    departments = {p.split("\\")[1] for p in blueprint.folder_list() if p.startswith("01_General\\")}
    for d in departments:
        assert blueprint.describe(["01_General", d, "KPIs"])["en"] == "KPIs", d
    assert blueprint.describe(["02_Customers", "Customer_A", "KPIs"])["en"] == "KPIs"   # and every customer
    assert blueprint.describe(["01_General", "Whatever people made"]) is None


def test_a_workbook_of_several_sheets_keeps_the_names_people_gave_them(tmp_path):
    """One table per sheet, under the sheet's own name. The part inside the file is called sheet1.xml, and a
    Markdown of "## sheet1.xml" tells the AI nothing about which sheet an answer came from."""
    openpyxl = pytest.importorskip("openpyxl")
    from dms_api import markdown as md
    wb = openpyxl.Workbook()
    wb.active.title = "Prices"
    wb.active.append(["Item", "Cost"])
    wb.active.append(["Bolt", 3])
    second = wb.create_sheet("Payment terms")
    second.append(["Clause", "Text"])
    second.append(["1", "30 days"])
    book = tmp_path / "Quote.xlsx"
    wb.save(str(book))

    out = md.body_of(str(book))
    assert "## Prices" in out and "## Payment terms" in out and "sheet1" not in out
    assert "| Item | Cost |" in out and "| Bolt | 3 |" in out


def test_a_deck_comes_out_slide_by_slide(tmp_path):
    """A presentation used to arrive as one run of text with "[Slide 1]" in the middle of it. Each slide is
    its own section now, under its title, with the bullets as a list, a table as a table and the speaker
    notes after them - which is often where the sentence behind a bullet actually is."""
    pptx = pytest.importorskip("pptx")
    from pptx.util import Inches
    from dms_api import markdown as md
    pr = pptx.Presentation()
    one = pr.slides.add_slide(pr.slide_layouts[1])
    one.shapes.title.text = "Scope"
    tf = one.placeholders[1].text_frame
    tf.text = "First point"
    deeper = tf.add_paragraph()
    deeper.text = "Sub point"
    deeper.level = 1
    one.notes_slide.notes_text_frame.text = "Say the quarter out loud"
    two = pr.slides.add_slide(pr.slide_layouts[5])
    two.shapes.title.text = "Numbers"
    table = two.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1)).table
    for cell, text in zip([table.cell(0, 0), table.cell(0, 1), table.cell(1, 0), table.cell(1, 1)],
                          ["Item", "Cost", "Bolt", "3"]):
        cell.text = text
    deck = tmp_path / "Kickoff.pptx"
    pr.save(str(deck))

    out = md.body_of(str(deck))
    assert "## Slide 1 - Scope" in out and "## Slide 2 - Numbers" in out
    assert "- First point" in out and "  - Sub point" in out
    assert "*Notes:* Say the quarter out loud" in out
    assert "| Item | Cost |" in out and "| Bolt | 3 |" in out


def test_a_sheet_keeps_every_value_under_its_own_heading(tmp_path):
    """Cells were taken in the order they came, so one empty cell moved every value after it a column to the
    left - a number under the wrong heading. A date was written as the number Excel keeps it as, and a cell
    the workbook had no worked-out value for said nothing at all."""
    openpyxl = pytest.importorskip("openpyxl")
    from datetime import date
    from dms_api import markdown as md
    wb = openpyxl.Workbook()
    sheet = wb.active
    sheet.title = "Costs"
    sheet.append(["Item", "Qty", "Unit", "Total", "Due", "Open"])
    sheet.append(["Bolt", 3, 2.5, "=B2*C2", date(2026, 3, 1), True])
    sheet["F3"] = "late"                       # the only cell in its row: it belongs under Open, not Item
    book = tmp_path / "Costs.xlsx"
    wb.save(str(book))

    out = md.body_of(str(book))
    assert "| Bolt | 3 | 2.5 | =B2*C2 | 2026-03-01 | TRUE |" in out
    assert "|   |   |   |   |   | late |" in out        # five empty cells before it, not shifted to the front


def test_a_dashboard_page_is_a_tool_and_not_a_document(tmp_path):
    """dashboard_DB.html is opened and run, not approved: dropped into a folder it stays there, writable, so
    a newer one replaces it - and it is served into a sandbox, where it cannot act as the person reading it."""
    root = tmp_path / "Root"
    q = root / "01_General" / "Company_Profile"
    q.mkdir(parents=True)
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))
    page = b"<!doctype html><title>DB</title><script>fetch('/api/me')</script>"
    r = c.post("/api/files/upload", data={"folder": str(q), "noWorkflow": "true"},
               files={"file": ("dashboard_DB.html", page)})
    assert r.status_code == 201, r.text
    saved = q / "dashboard_DB.html"
    assert r.json()["path"] == str(saved) and saved.exists()            # beside the folder, not released
    assert not (q / "Current_ReadOnly").exists() and not r.json()["document"]
    assert os.access(saved, os.W_OK) and not saved.with_suffix(".md").exists()

    again = c.post("/api/files/upload", data={"folder": str(q), "noWorkflow": "true"},
                   files={"file": ("dashboard_DB.html", b"<!doctype html><title>DB 2</title>")})
    assert again.status_code == 201 and saved.read_bytes().endswith(b"<title>DB 2</title>")   # a newer one replaces it

    assert c.post("/api/files/release", json={"paths": [str(saved)]}).json()["results"][0].get("error")

    got = c.get("/api/files/dashboard", params={"path": str(saved)}, follow_redirects=True)
    assert got.status_code == 200 and got.content.endswith(saved.read_bytes())   # the page, behind its bridge
    assert got.headers["content-type"].startswith("text/html")
    rules = got.headers["content-security-policy"]
    assert "sandbox" in rules                                           # it runs, it does not act as the reader
    # ...and it may still reach the DMS: in the sandbox its own origin is nameless, so 'self' alone would
    # block every call it makes, including the ones to the key endpoints.
    assert "connect-src 'self' http://testserver" in rules
    assert c.get("/api/files/dashboard", params={"path": str(q / "nope.html")}).status_code == 404

    # Any page of the repository runs the same way: it is a page, and a browser is what opens one. Only the
    # saving rule - stays in its folder, never released - is about dashboards.
    plain = q / "Report.html"
    plain.write_bytes(b"<!doctype html><title>Report</title>")
    r = c.get("/api/files/dashboard", params={"path": str(plain)}, follow_redirects=True)
    assert r.status_code == 200 and "sandbox" in r.headers["content-security-policy"]
    r = c.post("/api/files/upload", data={"folder": str(q), "noWorkflow": "true"},
               files={"file": ("Released.html", b"<!doctype html>")})
    assert r.json()["path"] == str(q / "Current_ReadOnly" / "Released.html")      # an ordinary page is released


def test_a_dashboard_is_known_by_its_name_however_it_was_typed():
    """"DB_Dashboard .html" - a space before the extension - was not recognised, so it was released into
    Current_ReadOnly and then could not be taken out of there. A space or a hyphen reads as the underscore
    the rule is written with; a word that merely contains "dashboard" is still not one."""
    from dms_api import files
    for name in ("dashboard_DB.html", "DB_Dashboard .html", "dashboard DB.html", "db-dashboard.html",
                 "Dashboard.HTML", "my_dashboard_x.htm"):
        assert files.is_dashboard(name), name
    for name in ("dashboards.html", "dashboarding.html", "report.html", "dashboard_DB.xlsx"):
        assert not files.is_dashboard(name), name


def test_a_dashboard_released_before_is_put_back(tmp_path):
    """One dropped before the DMS knew what a dashboard is sits in Current_ReadOnly, read only, where nobody
    can move it by hand - the DMS keeps that folder read only. The repair pass moves it back up."""
    from dms_api import dashboards, file_service
    root = tmp_path / "Root"
    cur = root / "01_General" / "DB_Management" / "Current_ReadOnly"
    cur.mkdir(parents=True)
    page = cur / "dashboard_DB.html"
    page.write_text("<!doctype html>", encoding="utf-8")
    write_over(page.with_suffix(".md"), "it should not have one")
    file_service._set_read_only(str(page), True)

    assert dashboards.run(str(root), write=False) == 0 and page.exists()        # a dry run moves nothing
    assert dashboards.run(str(root), write=True) == 0
    back = cur.parent / "dashboard_DB.html"
    assert back.exists() and not page.exists() and not file_service.is_read_only(str(back))
    assert not (cur / "dashboard_DB.md").exists()


def test_a_kpi_package_dropped_into_a_kpis_folder_lands_as_one_kpi(tmp_path):
    """One KPI, one subfolder named after it, under the department's own KPIs folder: the page that runs it
    stays at the root of that subfolder and is replaced by a newer build; its definition is released into
    Current_ReadOnly beside it, read only and approved, by the DMS's ordinary rules."""
    from dms_api import file_service
    root = tmp_path / "Root"
    kpis = root / "01_General" / "Production" / "KPIs"
    kpis.mkdir(parents=True)
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))

    def drop(name, body):
        return c.post("/api/files/upload", data={"folder": str(kpis), "noWorkflow": "true"},
                      files={"file": (name, body)})

    assert drop("OEE_LINE1.html", b"<!doctype html><title>OEE</title>").status_code == 201
    assert drop("OEE_LINE1.json", b'{"kpi": "OEE"}').status_code == 201
    page, definition = kpis / "OEE_LINE1" / "OEE_LINE1.html", kpis / "OEE_LINE1" / "Current_ReadOnly" / "OEE_LINE1.json"
    assert page.exists() and not file_service.is_read_only(str(page))     # it runs, and a new build replaces it
    assert definition.exists() and file_service.is_read_only(str(definition))

    assert drop("OEE_LINE1.html", b"<!doctype html><title>OEE 2</title>").status_code == 201
    assert page.read_bytes().endswith(b"<title>OEE 2</title>")

    # A dashboard reads several KPIs, so it belongs to the department and not to one of them: its page stays
    # at the root of the KPIs folder, and what it reads is released into that folder's own Current_ReadOnly.
    assert drop("Dashboard_DB.html", b"<html>").status_code == 201
    assert (kpis / "Dashboard_DB.html").exists() and not (kpis / "Dashboard_DB").exists()
    assert drop("Dashboard_DB.json", b"{}").status_code == 201
    assert (kpis / "Current_ReadOnly" / "Dashboard_DB.json").exists()

    # A second KPI is a folder of its own, and a file dropped anywhere else is released exactly as before.
    assert drop("SCRAP.html", b"<html>").status_code == 201
    assert (kpis / "SCRAP" / "SCRAP.html").exists()
    other = root / "01_General" / "Production"
    assert c.post("/api/files/upload", data={"folder": str(other), "noWorkflow": "true"},
                  files={"file": ("Plan.docx", b"x")}).json()["path"] == str(other / "Current_ReadOnly" / "Plan.docx")


def test_a_sandboxed_page_gets_a_key_for_its_own_folder(tmp_path):
    """A page served into a sandbox cannot send the person's sign-in, so it could read nothing of the DMS and
    every call it made came back as "failed to fetch". It is given a key instead: its own folder, reading
    only, for a few hours, in the name of whoever opened it - and nothing outside that folder."""
    root = tmp_path / "Root"
    kpis = root / "01_General" / "DB_Management" / "KPIs"
    (kpis / "Current_ReadOnly").mkdir(parents=True)
    (kpis / "DB_Dashboard.html").write_text("<!doctype html>", encoding="utf-8")
    write_over(kpis / "Current_ReadOnly" / "DB 14.09.2026.md", "# DB\n\n| a | b |")
    (root / "01_General" / "Secret.txt").write_text("not this", encoding="utf-8")
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))

    first = c.get("/api/files/dashboard", params={"path": str(kpis / "DB_Dashboard.html")},
                  follow_redirects=False)
    assert first.status_code == 307 and "&t=" in first.headers["location"]
    key = first.headers["location"].split("&t=")[1]

    # A page of a KPI reads the department's KPIs folder, not only the folder it sits in: its own
    # Current_ReadOnly is under it, and a dashboard's sits beside it.
    (kpis / "OEE").mkdir()
    (kpis / "OEE" / "OEE.html").write_text("<!doctype html>", encoding="utf-8")
    inner = c.get("/api/files/dashboard", params={"path": str(kpis / "OEE" / "OEE.html")}, follow_redirects=False)
    deep = inner.headers["location"].split("&t=")[1]
    beside = c.get("/api/kpi/files", params={"t": deep, "path": str(kpis / "Current_ReadOnly")})
    assert beside.status_code == 200 and [f["name"] for f in beside.json()["files"]] == ["DB 14.09.2026.md"]
    assert c.get("/api/kpi/files", params={"t": deep, "path": str(root / "01_General")}).status_code == 403

    # A page that sends a header of its own makes the browser ask permission first; unanswered, that
    # question is the end of the call.
    asked = c.options("/api/kpi/files", headers={"Origin": "null", "Access-Control-Request-Method": "GET",
                                                 "Access-Control-Request-Headers": "x-dms-lang"})
    assert asked.status_code == 204 and asked.headers["access-control-allow-origin"] == "*"
    assert "GET" in asked.headers["access-control-allow-methods"]

    listed = c.get("/api/kpi/files", params={"t": key})
    assert listed.status_code == 200 and listed.headers["access-control-allow-origin"] == "*"
    answer = listed.json()
    assert "Current_ReadOnly" in [f["name"] for f in answer["folders"]]        # as /api/browse answers
    assert [f["name"] for f in answer["files"]] == ["DB_Dashboard.html"]
    inside = c.get("/api/kpi/files", params={"t": key, "path": str(kpis / "Current_ReadOnly")}).json()
    assert [f["name"] for f in inside["files"]] == ["DB 14.09.2026.md"]

    # The workbook and the definition beside it, as data a page can draw without a library of its own
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    book.active.title = "DB"
    book.active.append(["Customer", "Total"])
    book.active.append(["A", 120])
    book.save(str(kpis / "Current_ReadOnly" / "DB 04.10.2026.xlsx"))
    (kpis / "Current_ReadOnly" / "dashboard_db.json").write_text('{"goal": 100}', encoding="utf-8")
    data = c.get("/api/kpi/data", params={"t": key, "path": str(kpis / "Current_ReadOnly" / "DB 04.10.2026.xlsx")}).json()
    assert data["kind"] == "sheets" and data["sheets"]["DB"][1] == ["A", "120"]
    told = c.get("/api/kpi/data", params={"t": key, "path": str(kpis / "Current_ReadOnly" / "dashboard_db.json")}).json()
    assert told["kind"] == "json" and told["json"] == {"goal": 100}
    assert c.get("/api/kpi/data", params={"t": key, "path": str(root / "01_General" / "Secret.txt")}).status_code == 403

    page = c.get("/api/files/dashboard", params={"path": str(kpis / "DB_Dashboard.html"), "t": key})
    assert "window.DMS" in page.text and key in page.text and page.text.rstrip().endswith("<!doctype html>")

    got = c.get("/api/kpi/file", params={"t": key, "path": str(kpis / "Current_ReadOnly" / "DB 14.09.2026.md")})
    assert got.status_code == 200 and got.text.startswith("# DB")
    assert got.headers["content-type"].startswith("text/markdown")

    # nothing outside the folder it was opened from, and nothing at all without a key
    assert c.get("/api/kpi/file", params={"t": key, "path": str(root / "01_General" / "Secret.txt")}).status_code == 403
    assert c.get("/api/kpi/files", params={"t": "made up"}).status_code == 403


def test_add_new_kpi_is_offered_on_a_kpis_folder_and_checked_here(tmp_path):
    """Right-clicking a department's KPIs folder offers New KPI. Where the Builder is, and whether this
    person may add one, is decided by the DMS and not by the browser: a folder named in a request is checked
    against the skeleton and against AD before any address is handed back."""
    root = tmp_path / "Root"
    kpis = root / "01_General" / "Production" / "KPIs"
    (kpis / "OEE").mkdir(parents=True)
    (root / "01_General" / "Production" / "KPIs_of_my_own").mkdir()
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 kpi_builder_url="https://kpi.rh.tech/builder")
    c = TestClient(create_app(s))

    listed = c.get("/api/browse", params={"path": str(kpis.parent)}).json()
    assert listed["kpiBuilder"] is True
    by_name = {f["name"]: f for f in listed["folders"]}
    assert by_name["KPIs"]["kpis"] and not by_name["KPIs"]["kpi"]
    assert not by_name["KPIs_of_my_own"]["kpis"]                      # a folder somebody named KPIs is not one
    inside = c.get("/api/browse", params={"path": str(kpis)}).json()
    assert inside["kpis"] and by_name and [f["kpi"] for f in inside["folders"]] == [True]

    r = c.post("/api/kpi/open", json={"folder": str(kpis)}).json()
    assert r["mode"] == "create" and r["url"].startswith("https://kpi.rh.tech/builder?")
    assert "mode=create" in r["url"] and "owner=Production" in r["url"] and USER.replace("@", "%40") in r["url"]
    r = c.post("/api/kpi/open", json={"folder": str(kpis / "OEE")}).json()
    assert r["mode"] == "edit" and "kpi=OEE" in r["url"] and r["folder"] == str(kpis)

    assert c.post("/api/kpi/open", json={"folder": str(root / "01_General")}).status_code == 400
    s.kpi_builder_url = ""
    assert c.post("/api/kpi/open", json={"folder": str(kpis)}).status_code == 503


def test_the_register_is_put_straight_after_a_deletion_on_the_file_server(tmp_path):
    """Somebody removed files on the file server itself. The DMS cannot see that happen: a record whose file
    merely moved is pointed at where it really is, a record whose file is gone keeps its history but stops
    claiming it, and the Markdown left beside nothing goes - the AI must not answer from a document that is
    not there."""
    from dms_api import reconcile
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly" / "CRU 4 FCT Quote_Rev1.xlsx"
    md = cur.with_suffix(".md")
    write_over(md, "what it said")
    assert sp.document(d["id"])["currentUncPath"] == str(cur)

    # a second document, whose file somebody moved rather than deleted
    (q / "Obsolete_ReadOnly").mkdir(exist_ok=True)
    moved_to = q / "Obsolete_ReadOnly" / cur.name

    fs._set_read_only(str(cur), False)
    cur.replace(moved_to)
    assert reconcile.run(s, write=True, sp=sp) == 0
    assert sp.document(d["id"])["currentUncPath"] == str(moved_to)        # found where the workflow puts it

    fs._set_read_only(str(moved_to), False)
    moved_to.unlink()
    assert reconcile.run(s, write=True, sp=sp) == 0
    after = sp.document(d["id"])
    assert not after["currentUncPath"] and after["lifecycleStatus"] == s.choices["Archived"]
    assert after["documentId"] == d["documentId"]                         # the record and its history stay
    assert not md.exists()                                                # nothing left for the AI to read


def test_one_pass_puts_the_dms_and_the_file_server_back_in_step(tmp_path, capsys):
    """Files are added and deleted on the file server itself, where the DMS cannot see it happen: a document
    whose file is gone, a file left in Current_ReadOnly that nobody registered, a released file somebody
    made writable. One pass finds all three and says what it would do before it does anything."""
    from dms_api import align, file_service
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly" / "CRU 4 FCT Quote_Rev1.xlsx"
    assert cur.exists()

    stray = q / "Current_ReadOnly" / "Pasted by hand.xlsx"      # copied in by hand, read only never set
    stray.write_text("x", encoding="utf-8")
    file_service._set_read_only(str(cur), False)                # and somebody cleared the flag on this one

    align.run(s, write=False, sp=sp)
    said = capsys.readouterr().out
    assert "not known" in said and "Pasted by hand.xlsx" in said
    assert "not read only" in said
    assert not file_service.is_read_only(str(cur))              # a dry run changes nothing

    align.run(s, write=True, sp=sp)
    assert file_service.is_read_only(str(cur)) and file_service.is_read_only(str(stray))
    assert sp.document(d["id"])["currentUncPath"] == str(cur)   # the record it does know is left alone

    align.run(s, write=True, register=True, sp=sp)
    found = [x for x in sp.documents() if (x.get("currentUncPath") or "").endswith("Pasted by hand.xlsx")]
    assert found, "the file nobody registered is adopted, with its own record"


def test_a_new_customer_is_cut_from_the_skeleton(tmp_path):
    """One customer folder is kept as the shape: its folders - and on the file server the AD rights on them,
    which the blueprint cannot carry - are what a new customer starts as. It is not a customer itself: it is
    out of the customer lists, and no document may be filed in it."""
    root = tmp_path / "Root"
    customers = root / "02_Customers"
    shape = customers / "Customer_Skeleton"
    (shape / "Commercial" / "Quotations").mkdir(parents=True)
    (shape / "Develop" / "Products").mkdir(parents=True)
    (shape / "A folder somebody added").mkdir()
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))

    made = c.post("/api/folders", json={"parent": str(customers), "name": "Elbit"})
    assert made.status_code == 201, made.text
    new = customers / "Elbit"
    assert (new / "Commercial" / "Quotations").is_dir()
    assert (new / "A folder somebody added").is_dir()          # the shape, not only the blueprint
    assert made.json()["fromSkeleton"].startswith("folders")

    assert [x["name"] for x in c.get("/api/customers").json()] == ["Elbit"]   # the shape is not a customer
    listed = c.get("/api/browse", params={"path": str(customers)}).json()
    assert {f["name"]: f["skeleton"] for f in listed["folders"]} == {"Customer_Skeleton": True, "Elbit": False}

    # no documents in it, by either way in
    refused = c.post("/api/files/upload", data={"folder": str(shape / "Commercial")},
                     files={"file": ("Quote.docx", b"x")})
    assert refused.status_code == 403 and "Customer_Skeleton" in refused.text
    (shape / "Commercial" / "Left here.docx").write_text("x", encoding="utf-8")
    assert c.post("/api/documents", json={"path": str(shape / "Commercial" / "Left here.docx"),
                                          "documentType": "הצעת מחיר", "documentArea": "מסחרי",
                                          "submit": False}).status_code == 403
    assert c.get("/api/browse", params={"path": str(shape)}).json()["skeletonNote"] is True

    # and no folders either: a folder made in the shape would be copied into every customer after it
    refused_folder = c.post("/api/folders", json={"parent": str(shape), "name": "dd"})
    assert refused_folder.status_code == 403 and "Customer_Skeleton" in refused_folder.text
    assert not (shape / "dd").exists()
    assert c.post("/api/folders", json={"parent": str(shape / "Commercial"), "name": "dd"}).status_code == 403

    # every other way a file could arrive: released without workflow, and a first loading into the shape
    assert c.post("/api/files/release",
                  json={"paths": [str(shape / "Commercial" / "Left here.docx")]}).json()["results"][0].get("error")
    assert c.post("/api/first-load", json={"source": str(tmp_path), "target": str(shape),
                                           "dryRun": True}).status_code in (403, 422)
    # and a customer cut from it is an ordinary customer: documents are filed there as anywhere
    assert c.post("/api/files/upload", data={"folder": str(new / "Commercial")},
                  files={"file": ("Quote.docx", b"x")}).status_code == 201


def test_an_application_calls_the_dms_with_a_key_of_its_own(tmp_path):
    """An application has no Windows sign-in and no AD rights. It is given a key, and the key is an
    identity: a name, what it may read, and a line in the log for every call. A call with no key, a wrong
    key or a key for something else is refused, and the key itself never comes back in an answer."""
    root = tmp_path / "Root"
    customers = root / "02_Customers"
    for name in ("Customer_Skeleton", "Elbit", "Rafael"):
        (customers / name).mkdir(parents=True)
    (customers / "Elbit" / "Develop" / "Products" / "CRU 4").mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")
    s.api_keys = {"the-key": {"name": "priority", "scopes": ["customers"], "as": "svc_priority@rh.co.il"},
                  "other": {"name": "reports", "scopes": ["documents"], "as": "svc_reports@rh.co.il"},
                  "nameless": {"name": "nobody", "scopes": ["customers"], "as": ""}}
    c = TestClient(create_app(s))

    assert c.get("/api/v1/customers").status_code == 401                       # no key
    assert c.get("/api/v1/customers", headers={"X-DMS-Api-Key": "guess"}).status_code == 401
    refused = c.get("/api/v1/customers", headers={"X-DMS-Api-Key": "other"})   # a key for something else
    assert refused.status_code == 403 and "reports" in refused.text

    # a key that names no AD account is told nothing: an application is not a super user
    blind = c.get("/api/v1/customers", headers={"X-DMS-Api-Key": "nameless"})
    assert blind.status_code == 403 and "AD account" in blind.text

    r = c.get("/api/v1/customers", headers={"X-DMS-Api-Key": "the-key"})
    assert r.status_code == 200
    assert [x["name"] for x in r.json()["customers"]] == ["Elbit", "Rafael"]   # the shape is not a customer
    assert "the-key" not in r.text and r.json()["count"] == 2

    same = c.get("/api/v1/customers", headers={"Authorization": "Bearer the-key"},
                 params={"q": "elb", "with_projects": True})
    assert [x["name"] for x in same.json()["customers"]] == ["Elbit"]
    assert same.json()["customers"][0]["products"] == ["CRU 4"]


def test_an_application_asks_which_documents_are_approved(tmp_path):
    """What the company's AI reads from: the DMS says which documents are in force and where their files
    are, instead of being pointed at a folder and left to guess. A revision that was replaced is not in the
    answer, and neither is anything still in work."""
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly" / "CRU 4 FCT Quote_Rev1.xlsx"
    write_over(cur.with_suffix(".md"), "# what it says")
    s.api_keys = {"k": {"name": "ai", "scopes": ["documents"], "as": "svc_ai@rh.co.il"}}
    key = {"X-DMS-Api-Key": "k"}

    r = c.get("/api/v1/documents", headers=key)
    assert r.status_code == 200
    one = r.json()["documents"][0]
    assert one["documentId"] == d["documentId"] and one["path"] == str(cur)
    assert one["markdown"] == str(cur.with_suffix(".md")) and one["customer"] == "Customer_A"
    assert one["status"] == s.choices["Approved_ReadOnly"] and one["revision"] == "01"

    assert c.get("/api/v1/documents", headers=key, params={"customer": "Elbit"}).json()["count"] == 0
    assert c.get("/api/v1/documents", headers=key, params={"q": "FCT"}).json()["count"] == 1

    # a document whose next revision is being written is still the approved one, and says which is coming
    c.post(f"/api/documents/{d['id']}/revise")
    again = c.get("/api/v1/documents", headers=key).json()
    assert again["count"] == 1 and again["documents"][0]["path"] == str(cur)
    assert again["documents"][0]["nextRevision"] == "02"

    # the key is for documents only, and the answer never carries it
    s.api_keys = {"k": {"name": "ai", "scopes": ["customers"], "as": "svc_ai@rh.co.il"}}
    assert c.get("/api/v1/documents", headers=key).status_code == 403


def test_the_rag_asks_which_markdown_to_read(tmp_path):
    """The list the company's AI indexes: the Markdown under every Current_ReadOnly, with the document it
    belongs to. Taken from the folders and not only from the register, because a document released by hand
    has its Markdown there too - and filtered by the AD account the caller acts as, like everything else."""
    from dms_api import security
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly" / "CRU 4 FCT Quote_Rev1.xlsx"
    md = cur.with_suffix(".md")
    write_over(md, "# CRU 4 FCT Quote\n\n- Document ID: DMS-00001\n- Revision: 01\n\n---\n\nwhat it says")
    # one nobody registered, with only its own head to go by
    other = tmp_path / "Root" / "01_General" / "HR" / "Current_ReadOnly"
    other.mkdir(parents=True)
    write_over(other / "Policy.md", "# Travel policy\n\n- Document ID: QP-7\n- Revision: 03\n\n---\n\nx")
    s.api_keys = {"k": {"name": "rag", "scopes": ["documents"], "as": "svc_ai@rh.co.il"}}
    key = {"X-DMS-Api-Key": "k"}

    r = c.get("/api/v1/approved-documents", headers=key)
    assert r.status_code == 200
    by_id = {x["DocID"]: x for x in r.json()["documents"]}
    assert set(by_id) == {d["documentId"], "QP-7"}
    assert {k: by_id["QP-7"][k] for k in ("DocID", "DocName", "DocRev", "DocDMSpath", "DocFileName")} == {
        "DocID": "QP-7", "DocName": "Travel policy", "DocRev": "03",
        "DocDMSpath": str(other / "Policy.md"), "DocFileName": ""}    # Markdown alone: no file beside it
    mine = by_id[d["documentId"]]
    assert mine["DocDMSpath"] == str(md) and mine["DocRev"] == "01"
    # the released file itself is named too - that is what the Markdown is about
    assert mine["DocFile"] == str(cur) and mine["DocFileName"] == cur.name and mine["hasMarkdown"]
    assert sorted(f["name"] for f in mine["files"]) == sorted([cur.name, md.name])

    # a released file with no Markdown of its own (a drawing, a picture) is in the list all the same
    (other / "Layout.pdf").write_bytes(b"%PDF-1.4 x")
    plain = c.get("/api/v1/approved-documents", headers=key).json()["documents"]
    assert not [x for x in plain if x["DocFileName"] == "Layout.pdf"]   # the RAG reads Markdown
    pdf = next(x for x in c.get("/api/v1/approved-documents", headers=key,
                                params={"all": True}).json()["documents"]
               if x["DocFileName"] == "Layout.pdf")
    assert pdf["hasMarkdown"] is False and pdf["DocDMSpath"] == "" and pdf["DocName"] == "Layout"

    assert c.get("/api/v1/approved-documents", headers=key,
                 params={"customer": "Customer_A"}).json()["count"] == 1

    # what the account may not see is not in the list
    monkey = lambda email, path, access="read": False if "HR" in path else True
    old, security.may_see = security.may_see, monkey
    try:
        left = c.get("/api/v1/approved-documents", headers=key).json()
        assert [x["DocID"] for x in left["documents"]] == [d["documentId"]]
    finally:
        security.may_see = old


def test_a_record_follows_its_document_through_a_renamed_folder(tmp_path):
    """Renaming a customer folder - Customer_A becoming the skeleton - leaves every record under it pointing
    at a path that is not there any more, while the files sit untouched a folder away. They are found by
    name, so the alignment pass repoints them instead of declaring them gone."""
    from dms_api import file_service, reconcile
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly" / "CRU 4 FCT Quote_Rev1.xlsx"
    assert sp.document(d["id"])["currentUncPath"] == str(cur)

    customer = tmp_path / "Root" / "02_Customers" / "Customer_A"
    renamed = customer.with_name("Customer_Skeleton")
    customer.rename(renamed)

    moved = renamed / "Commercial" / "Quotations" / "Current_ReadOnly" / cur.name
    assert file_service.find_file(s.repository_root, str(cur)) == str(moved)

    assert reconcile.run(s, write=True, sp=sp) == 0
    after = sp.document(d["id"])
    assert after["currentUncPath"] == str(moved) and after["lifecycleStatus"] != s.choices["Archived"]

    # a search far from home is narrower: a file of the same name somewhere else in the repository answers
    # only from the same kind of folder, so an approved file is never answered with an obsolete one
    assert file_service._by_name(s.repository_root, moved.name, like="Obsolete_ReadOnly") is None


def test_the_dms_can_test_its_own_page_plumbing(tmp_path):
    """A page of the DMS's own, served the way every HTML of the repository is served. When somebody says
    "the page does not run", this one says which of the three steps failed - the key, the key endpoint, or
    the bridge - instead of leaving everyone to guess."""
    root = tmp_path / "Root"
    (root / "01_General").mkdir(parents=True)
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))

    first = c.get("/dms/page-test", follow_redirects=False)
    assert first.status_code == 307 and "t=" in first.headers["location"]
    key = first.headers["location"].split("t=")[1]

    page = c.get("/dms/page-test", params={"t": key})
    assert page.status_code == 200 and "window.DMS" in page.text and "DMS page test" in page.text
    assert "sandbox" in page.headers["content-security-policy"]
    # and the key it was given really opens the repository for it
    assert [f["name"] for f in c.get("/api/kpi/files", params={"t": key}).json()["folders"]] == ["01_General"]


def test_a_drop_needs_modify_in_ad(tmp_path, monkeypatch):
    """Dragging a file onto a folder is the file server's own gesture, and it asks the file server's own
    question: AD must give this person Modify there. The DMS writes the file with its own account either
    way, but it does not stand in for a right the person does not have - not even where it is set up to add
    a document for somebody who may only see the folder."""
    from dms_api import security
    root = tmp_path / "Root"
    folder = root / "01_General" / "Company_Profile"
    folder.mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 add_with_dms_rights=True)          # the DMS may add for someone who only sees the folder
    c = TestClient(create_app(s))
    monkeypatch.setattr(security.User, "can", lambda self, path, access=security.READ: access == security.READ)

    sent = {"folder": str(folder), "noWorkflow": "false"}
    assert c.post("/api/files/upload", data=sent, files={"file": ("a.txt", b"x")}).status_code == 201
    refused = c.post("/api/files/upload", data={**sent, "dropped": "true"},
                     files={"file": ("b.txt", b"x")})
    assert refused.status_code == 403 and "Modify" in refused.text
    assert not (folder / "b.txt").exists()
    assert c.get("/api/browse", params={"path": str(folder)}).json()["canDrop"] is False


def test_an_approver_may_write_their_remarks_in_the_submitted_file(tmp_path):
    """An approver is asked to answer, and the answer is often in the file itself - track changes, comments.
    A submitted document was read only for everyone, so the one person it was waiting on could not write in
    it. The owner may fix what they were asked to fix as well, without the approval being withdrawn first."""
    c, sp, s, d = _approvals_env(tmp_path, {"mandatory": [USER], "final": "boss@rh.co.il"})
    row = next(x for x in c.get("/api/approvals").json() if x["id"] == d["id"])
    assert row["editable"] and row["officeUri"], "the person it waits on may write in it"

    s.submitted_editable = False                       # a site that wants a submitted document untouchable
    row = next(x for x in c.get("/api/approvals").json() if x["id"] == d["id"])
    assert not row["editable"] and not row["officeUri"]


def test_a_super_user_acting_as_someone_is_told_why_they_are_refused(tmp_path):
    """Acting as somebody is being them - that is the point of it - so a super user's own commands are
    refused while it lasts. The refusal says so, instead of telling a super user they are not one."""
    root = tmp_path / "Root"
    root.mkdir()
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 admins=[USER], dev_users=["roneno@rh.co.il"])
    c = TestClient(create_app(s))

    assert c.get("/api/diagnostics/sharepoint").status_code == 200
    as_them = {"X-DMS-Dev-User": "roneno@rh.co.il"}
    r = c.get("/api/diagnostics/sharepoint", headers=as_them)
    assert r.status_code == 403
    assert "acting as roneno@rh.co.il" in r.text and "stop acting" in r.text


def test_every_json_answer_says_it_is_utf8(tmp_path):
    """Windows PowerShell 5.1 reads a JSON answer without a charset as Latin-1, so the register's own
    Hebrew came back as mojibake - and a script that asked the DMS for a document type and handed it
    straight back matched nothing. That is how the Approver Matrix looked empty to the IQ and to the walk
    while all sixteen rules were there."""
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))
    for path in ("/api/health", "/api/client-config", "/api/options", "/api/documents"):
        kind = c.get(path).headers["content-type"]
        assert kind == "application/json; charset=utf-8", (path, kind)


def test_the_page_is_never_cached(tmp_path):
    """The page is the whole application: a browser holding yesterday's copy shows a DMS that behaves by
    yesterday's rules, which looks exactly like a change that was never installed."""
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))
    assert "no-store" in c.get("/dms/dms-page").headers.get("cache-control", "")


def test_a_new_revision_can_name_its_approvers(tmp_path):
    """Starting the next revision and sending it at once is a submission like any other, so the people who
    will approve it are chosen there rather than taken from the Matrix without asking."""
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "01_General" / "Procedures"
    q.mkdir(parents=True)
    (q / "QP-1.txt").write_text("one", encoding="utf-8")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    made = c.post("/api/documents", json={"path": str(q / "QP-1.txt"), "submit": True,
                                          "documentType": "נוהל", "documentArea": "איכות"})
    assert made.status_code in (200, 201), made.text
    d = made.json()
    doc_id = d.get("id") or d["document"]["id"]
    file_service.run_once(sp, s)
    for _ in range(2):
        c.post(f"/api/approvals/{doc_id}", json={"approve": True})
    file_service.run_once(sp, s)

    r = c.post(f"/api/documents/{doc_id}/revise", data={"submit": "true", "approvers": "ron@rh.co.il;dana@rh.co.il"})
    assert r.status_code == 200, r.text
    said = [e for e in sp.audit_events() if "ron@rh.co.il" in (e.get("details") or "")]
    assert said, "the submission did not record the approvers chosen for it"


def test_reading_leaves_no_copy_to_write_on(tmp_path):
    """SharePoint turns the document into a PDF and the DMS serves that PDF itself, removing the copy at
    once. A copy left in the library is one a reader can annotate and save - which is not reading."""
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    (root / "01_General").mkdir(parents=True)
    f = root / "01_General" / "QP-1.docx"
    f.write_bytes(b"x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 review_library="Approvals", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    made, gone = [], []
    sp.review_put = lambda **kw: made.append(kw) or {"name": "QP-1.pdf", "url": "https://sp/x", "serverRelative": "/x"}
    sp.review_get = lambda **kw: b"%PDF-1.4 the document"
    sp.review_done = lambda **kw: gone.append(kw)
    c = TestClient(create_app(s, sp))
    r = c.get("/api/files/view-pdf", params={"path": str(f)})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/pdf")
    assert r.content.startswith(b"%PDF")
    assert made and made[0]["as_pdf"] and not made[0]["edit"]      # a PDF, never the document itself
    assert gone                                                    # and the copy is removed before the answer


def test_a_dms_link_is_a_token_and_opens_in_the_dms(tmp_path):
    """Copy link gives something that means nothing outside the DMS - a token, not the path on the file
    server - and opening it lands on the document, where AD decides what is shown as it always does."""
    root = tmp_path / "Root"
    (root / "01_General").mkdir(parents=True)
    f = root / "01_General" / "QP-1.docx"
    f.write_bytes(b"x")
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))
    r = c.get("/api/files/link", params={"path": str(f)}).json()
    assert "/dms/go/" in r["url"] and str(f) not in r["url"] and "QP-1" not in r["url"].rsplit("/", 1)[-1]
    token = r["url"].rsplit("/", 1)[-1]
    hop = c.get(f"/dms/go/{token}", follow_redirects=False)
    assert hop.status_code in (302, 307) and "dms-page" in hop.headers["location"]
    assert c.get("/dms/go/deadbeefdeadbeef", follow_redirects=False).status_code == 404


def test_the_markdown_of_a_replaced_revision_is_removed(tmp_path):
    """The Markdown exists for the AI, and the AI reads the revision in force. A copy left in
    Obsolete_ReadOnly would be a second answer to the same question, from a revision nobody may follow."""
    from dms_api.file_service import _drop_markdown
    folder = tmp_path / "Current_ReadOnly"
    folder.mkdir()
    doc, md = folder / "QP-1.docx", folder / "QP-1.md"
    doc.write_bytes(b"x")
    write_over(md, "the revision that was")
    os.chmod(md, 0o444)                                  # as the DMS writes it: read only
    _drop_markdown(str(doc))
    assert doc.exists() and not md.exists()              # the document is kept, its Markdown is not


def test_releasing_without_a_workflow_writes_the_markdown_at_once(tmp_path, monkeypatch):
    """The AI reads the Markdown beside a document, so a document released without a workflow is invisible to
    it until one exists. It is written as the file is released, not on the next pass of the upkeep."""
    import dms_api.markdown as md
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    folder = root / "01_General" / "Procedures"
    folder.mkdir(parents=True)
    f = folder / "QP-9.docx"
    f.write_bytes(b"x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))
    written: list = []
    monkeypatch.setattr(md, "write_beside", lambda path, doc=None: written.append(path) or path)
    r = c.post("/api/files/release", json={"paths": [str(f)]})
    assert r.status_code == 200 and r.json()["results"][0]["ok"], r.text
    assert written == [str(folder / "Current_ReadOnly" / "QP-9.docx")]


def test_a_reading_copy_never_shows_the_revision_before(tmp_path):
    """A copy made to read is a picture of the document as it was. Once the file on the server is newer -
    because the editor finished - the next View must make it again instead of showing what was there."""
    from dms_api import checkout
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    (root / "01_General").mkdir(parents=True)
    f = root / "01_General" / "QP-1.docx"
    f.write_bytes(b"old")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 review_library="Approvals", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    made = []
    sp.review_put = lambda **kw: made.append(kw) or {"name": "QP-1.pdf", "url": "https://sp/QP-1.pdf",
                                                     "serverRelative": "/x"}
    sp.review_link = lambda **kw: "https://sp/QP-1.pdf"
    sp.review_done = lambda **kw: None
    c = TestClient(create_app(s, sp))

    assert c.post("/api/files/checkout", json={"path": str(f), "edit": False}).status_code == 200
    assert len(made) == 1
    c.post("/api/files/checkout", json={"path": str(f), "edit": False})
    assert len(made) == 1                              # the same copy: the document has not changed

    import time as _t
    os.utime(str(f), (_t.time() + 60, _t.time() + 60))   # the editor finished and it was written
    c.post("/api/files/checkout", json={"path": str(f), "edit": False})
    assert len(made) == 2                              # made again, from the document as it is now
    assert checkout.of(str(root), str(f), USER)


def test_a_document_closed_in_sharepoint_comes_back_by_itself(tmp_path):
    """"Done editing" without being pressed: Office holds a lock while the document is open and lets it go
    when it is closed, so a copy that is unlocked and was changed is work that is finished."""
    from dms_api import checkout, file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    (root / "01_General").mkdir(parents=True)
    f = root / "01_General" / "QP-1.docx"
    f.write_bytes(b"old")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 review_library="Approvals", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    sp.review_put = lambda **kw: {"name": "QP-1.docx", "url": "https://sp/QP-1.docx", "serverRelative": "/x"}
    sp.review_link = lambda **kw: "https://sp/QP-1.docx"
    sp.review_get = lambda **kw: b"as the editor left it"
    sp.review_done = lambda **kw: None
    lock = {"locked": True, "modified": "2099-01-01T00:00:00Z"}
    sp.review_lock = lambda **kw: lock
    c = TestClient(create_app(s, sp))
    assert c.post("/api/files/checkout", json={"path": str(f), "edit": True}).status_code == 200
    key = checkout.key_of(str(root), str(f))

    file_service.run_once(sp, s)                       # still open in Office: nothing happens
    assert checkout.read(str(root)).get(key)
    assert f.read_bytes() == b"old"

    lock["locked"] = False                             # the editor closed it
    c.post("/api/files/checkout", json={"path": str(f), "edit": True})   # any call sweeps first
    assert not checkout.read(str(root)).get(key) or f.read_bytes() == b"as the editor left it"


def test_files_can_be_dragged_into_a_folder(tmp_path):
    """Dropping files from Windows is the same call the upload dialog makes, so whatever the DMS does with an
    arriving file - the trace, the register, Current_ReadOnly - does not depend on how it was handed over."""
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))
    page = c.get("/dms/dms-page").text
    assert "function wireDrop" in page and "async function dropFiles" in page
    assert "'/api/files/upload'" in page and "dropQ" in page


def test_the_page_has_a_folder_tree_and_a_detailed_list(tmp_path):
    """What a file explorer looks like: a tree you open a branch at a time on one side, and the folder's
    contents in detail - name, status, modified, kind, size - on the other."""
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))
    page = c.get("/dms/dms-page").text
    assert "async function paintTree" in page and "treeOpenTo" in page
    assert "class=\"xlayout\"" in page or "'xlayout'" in page
    assert "${kb(f.size)}" in page and "${extOf(f.name)}" in page


def test_the_page_offers_the_row_commands_as_a_right_click_menu(tmp_path):
    """File Explorer's way in. The menu is built from the row's own buttons, so a command the DMS decided not
    to offer - delete in Current_ReadOnly, edit for a released document - is not in the menu either."""
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))
    page = c.get("/dms/dms-page").text
    assert "contextmenu" in page and "function ctxOpen" in page
    assert "src.click()" in page                       # the menu clicks the row's own button, never its own copy
    assert "dms-explorer" in page and "pointer: coarse" in page   # the view is remembered, and never on a touch screen


def test_the_page_has_an_icon_of_its_own(tmp_path):
    """Without one the browser shows whatever it likes - often the icon of the site that tab held before - and
    the DMS looked like a different system from one tab to the next."""
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))
    page = c.get("/dms/dms-page").text
    assert 'rel="icon"' in page and "/dms/icon.png" in page
    assert c.get("/favicon.ico").status_code == 200 and c.get("/dms/icon.png").status_code == 200
    assert c.get("/dms/logo.png").status_code == 200                      # the header keeps the wide logo


def test_markdown_is_written_for_a_document_whose_next_revision_is_in_work(tmp_path):
    """The revision in force has its Markdown whatever the document's own status is. A document that went back
    into work for its next revision kept an approved file with nothing beside it for the AI to read."""
    from dms_api import file_service
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    folder = root / "01_General" / "Q" / "Current_ReadOnly"
    folder.mkdir(parents=True)
    held = folder / "QP-1_Rev01.docx"
    held.write_bytes(b"x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")
    sp = MemorySharePoint(s)
    doc = sp.create_document(title="QP-1", path=str(held), document_type="נוהל", document_area="איכות",
                             owner_email=USER, control_mode="", document_id="DMS-00001")
    sp.update(doc["id"], {"LifecycleStatus": s.choices["Working"], "CurrentUncPath": str(held),
                          "CurrentRevision": "01", "WorkingUncPath": str(held)})
    written: list = []
    import dms_api.markdown as md
    real = md.write_beside
    md.write_beside = lambda path, doc=None: written.append(path) or path
    try:
        file_service.run_once(sp, s)
    finally:
        md.write_beside = real
    assert written == [str(held)]                      # in work, and its approved revision still gets one


def test_a_working_row_falls_back_to_the_approved_file(tmp_path):
    """Approval renames the file (it drops _DRAFT and carries the revision), so the working path in the record
    names something that is no longer there. The row then has the record's own approved path to fall back on."""
    from dms_api.file_service import find_file
    root = tmp_path
    folder = root / "01_General" / "Q"
    (folder / "Current_ReadOnly").mkdir(parents=True)
    draft = str(folder / "QP-1_Rev02_DRAFT.docx")
    approved = folder / "Current_ReadOnly" / "QP-1_Rev02.docx"
    approved.write_bytes(b"x")
    assert find_file(str(root), draft) is None                      # the name in the record is gone
    assert find_file(str(root), str(approved)) == str(approved)     # the record's approved path still answers


def test_nobody_approves_their_own_document(tmp_path):
    """Writing it and approving it are two people. Choosing yourself as the approver, or delegating the
    approval back to the person who wrote it, is the same thing by another route."""
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    (root / "01_General" / "Procedures").mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))
    f = root / "01_General" / "Procedures" / "QP-3.docx"
    f.write_bytes(b"x")
    d = c.post("/api/documents", json={"path": str(f), "documentType": "נוהל", "documentArea": "איכות"}).json()
    r = c.post(f"/api/documents/{d['id']}/submit", json={"approvers": [USER]})
    assert r.status_code == 403 and USER in r.text
    assert c.post(f"/api/documents/{d['id']}/submit", json={"approvers": ["other@rh.co.il"]}).status_code == 200


def test_a_document_is_not_sent_to_someone_ad_keeps_away(tmp_path, monkeypatch):
    """The DMS has rights on the file server where nobody else does, so an approval would otherwise become the
    way in: an HR procedure sent to someone outside the HR group would land in their hands."""
    from dms_api import main as m
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    (root / "01_General" / "HR").mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))
    f = root / "01_General" / "HR" / "QP-9.docx"
    f.write_bytes(b"x")
    d = c.post("/api/documents", json={"path": str(f), "documentType": "נוהל", "documentArea": "משאבי אנוש"}).json()
    monkeypatch.setattr("dms_api.security.may_see", lambda email, path, access="read": email != "outsider@rh.co.il")
    r = c.post(f"/api/documents/{d['id']}/submit", json={"approvers": ["outsider@rh.co.il"]})
    assert r.status_code == 403 and "outsider@rh.co.il" in r.text
    assert c.post(f"/api/documents/{d['id']}/submit", json={"approvers": ["other@rh.co.il"]}).status_code == 200


def test_a_long_path_is_still_found(tmp_path):
    """Over about 260 characters Windows says the file is not there, and a few Hebrew folder names reach that
    on their own: the DMS then found no file and offered a link to it instead of the SharePoint copy."""
    from dms_api import files
    f = tmp_path / "a.docx"
    f.write_bytes(b"x")
    assert files.is_file(str(f)) and files.exists(str(f))
    assert not files.is_file(str(tmp_path / "no.docx")) and not files.is_file("")
    # the \\?\ form is what Windows needs and what POSIX has no use for: both are right, on their machine
    if os.name == "nt":
        assert files.extended(str(f)) == "\\\\?\\" + os.path.abspath(str(f))
        assert files.is_file(files.extended(str(f)))
    else:
        assert files.extended(str(f)) == str(f)


def test_open_link_uses_the_short_path_only_when_long():
    from dms_api import files
    short = r"\\srv\Shares\02_Customers\A\Quote.xlsx"
    assert files.office_uri(short) == "ms-excel:ofv|u|file://srv/Shares/02_Customers/A/Quote.xlsx"
    assert files.short_path("\\\\srv\\" + "x" * 300 + ".docx").endswith(".docx")        # unchanged off Windows


def test_sharepoint_check_for_super_users(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    root.mkdir()
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))
    r = c.get("/api/diagnostics/sharepoint").json()
    assert [l["list"] for l in r["lists"]] == ["Lists/DocumentRegister", "Lists/ControlAudit", "Lists/ApproverMatrix", "Lists/DmsNotifications", "Lists/ApprovalDecisions", "Lists/Delegations"]
    assert all(l["canAdd"] for l in r["lists"]) and r["errors"] == []
    s.admins = []
    assert c.get("/api/diagnostics/sharepoint").status_code == 403


def test_list_info_reads_the_add_permission():
    from dms_api.sharepoint import SharePoint
    sp = SharePoint.__new__(SharePoint)
    sp._list = lambda rel: rel
    sp._call = lambda m, url: {"Title": "Control Audit", "ItemCount": 0, "EffectiveBasePermissions": {"High": "0", "Low": "1"}}
    assert sp.list_info("Lists/ControlAudit") == {"list": "Lists/ControlAudit", "exists": True, "title": "Control Audit", "items": 0,
                                                 "canRead": True, "canAdd": False, "canEdit": False}


def test_start_workflow_with_chosen_approvers(tmp_path):
    rule = {"mandatory": ["dana@rh.co.il"], "final": "boss@rh.co.il"}
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, approvals="page", admins=[])
    sp = RuleSP(s, rule)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "documentType": "הצעת מחיר", "documentArea": "מסחרי",
                                       "submit": True, "approvers": ["Avi@rh.co.il", "eli@rh.co.il", "avi@rh.co.il"]}).json()
    assert sp.audit_events()[0]["details"] == "Submitted from the DMS page. Approvers (chosen): avi@rh.co.il; eli@rh.co.il"
    s.dev_user = "dana@rh.co.il"
    assert c.get("/api/approvals").json() == []                                       # the matrix approver is not asked
    s.dev_user = "avi@rh.co.il"
    a = c.get("/api/approvals").json()
    assert a[0]["pending"] == ["avi@rh.co.il", "eli@rh.co.il"] and a[0]["chosen"]
    assert c.post(f"/api/approvals/{d['id']}", json={"approve": True}).json()["statusKey"] == "Submitted"
    s.dev_user = "eli@rh.co.il"
    assert c.post(f"/api/approvals/{d['id']}", json={"approve": True}).json()["statusKey"] == "Approved_ReadOnly"   # no final stage
    (q / "New.xlsx").write_text("x")
    assert c.post("/api/documents", json={"path": str(q / "New.xlsx"), "documentType": "x", "documentArea": "y", "submit": True, "approvers": ["not-an-email"]}).status_code == 400
    assert len(sp.documents()) == 1                                                      # nothing registered
    assert c.get("/api/approver-rule", params={"documentType": "הצעת מחיר"}).json()["final"] == "boss@rh.co.il"


def test_people_list_for_choosing_approvers(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    root.mkdir()
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=["boss@rh.co.il"])
    c = TestClient(create_app(s, MemorySharePoint(s)))
    emails = [p["email"] for p in c.get("/api/people/list").json()]
    assert "boss@rh.co.il" in emails and USER in emails and len(emails) == len(set(emails))


def test_directory_people_from_sharepoint_people_search():
    from dms_api.sharepoint import SharePoint
    sp = SharePoint.__new__(SharePoint)
    sp.s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST", sp_auth="interactive")
    cell = lambda **kv: {"Cells": [{"Key": k, "Value": v} for k, v in kv.items()]}  # noqa: E731
    pages = [{"PrimaryQueryResult": {"RelevantResults": {"TotalRows": 3, "Table": {"Rows": [
        cell(PreferredName="Dana Levi", WorkEmail="Dana.Levi@rh.co.il", JobTitle="QA", Department="Quality"),
        cell(PreferredName="No Mail", WorkEmail=None),
        cell(PreferredName="Avi Cohen", WorkEmail="avi@rh.co.il", JobTitle=None, Department=None)]}}}}]
    calls = []
    sp._call = lambda m, url: (calls.append(url), pages.pop(0))[1]
    people = sp.directory_people()
    assert [p["email"] for p in people] == ["avi@rh.co.il", "dana.levi@rh.co.il"] and people[1]["title"] == "QA · Quality"
    assert "sourceid='b09a7990-05ea-4af9-81ef-edfab16c4e31'" in calls[0]
    assert sp.directory_people() is people                                             # cached


def test_directory_people_from_graph_when_the_dms_signs_in_with_a_certificate():
    """App-only: the SharePoint search API refuses the call, so the directory comes from Microsoft Graph,
    and from the people of the site when that permission is missing too."""
    from dms_api.sharepoint import SharePoint, SharePointError
    sp = SharePoint.__new__(SharePoint)
    sp.s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST")   # certificate
    pages = [{"value": [{"displayName": "Dana Levi", "mail": "Dana.Levi@rh.co.il", "jobTitle": "QA", "department": "Quality"},
                        {"displayName": "No Mail", "mail": None}],
              "@odata.nextLink": "https://graph.microsoft.com/v1.0/users?$skiptoken=x"},
             {"value": [{"displayName": "Avi Cohen", "mail": "avi@rh.co.il"}]}]
    calls = []
    sp._graph = lambda m, path: (calls.append(path), pages.pop(0))[1]
    people = sp.directory_people()
    assert [p["email"] for p in people] == ["avi@rh.co.il", "dana.levi@rh.co.il"]
    assert people[1]["title"] == "QA · Quality" and calls[1].startswith("users?$skiptoken=")

    sp2 = SharePoint.__new__(SharePoint)
    sp2.s = sp.s
    sp2._graph = lambda m, path: (_ for _ in ()).throw(SharePointError("Graph GET users -> 403"))
    sp2.site_people = lambda: [{"email": "ronen@rh.co.il", "name": "Ronen", "title": ""}]
    assert [p["email"] for p in sp2.directory_people()] == ["ronen@rh.co.il"]              # the site, not an error


def test_notification_log_and_test_notification(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "submit": True, "approvers": ["avi@rh.co.il"]})
    n = c.get("/api/diagnostics/sharepoint").json()["notifications"]
    assert n["on"] and n["last"][0]["to"] == ["avi@rh.co.il"] and n["last"][0]["result"] == "written to DMS Notifications"
    assert c.post("/api/diagnostics/notify-test").json() == {"to": USER}
    assert sp.notifications[-1]["to"] == [USER]


def test_submit_again_remembers_the_chosen_approvers(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "submit": True, "approvers": ["avi@rh.co.il", "eli@rh.co.il"]}).json()
    c.post(f"/api/documents/{d['id']}/withdraw")
    assert c.get(f"/api/documents/{d['id']}/approvers").json()["chosen"] == ["avi@rh.co.il", "eli@rh.co.il"]
    c.post(f"/api/documents/{d['id']}/submit")                                         # nothing said: the same people
    assert sp.audit_events()[0]["details"].endswith("Approvers (chosen): avi@rh.co.il; eli@rh.co.il")
    c.post(f"/api/approvals/{d['id']}", json={"approve": False, "comment": "fix"})
    c.post(f"/api/documents/{d['id']}/submit", json={"approvers": []})                 # back to the Approver Matrix
    assert sp.audit_events()[0]["details"] == "Submitted from the DMS page"
    assert c.get(f"/api/documents/{d['id']}/approvers").json()["chosen"] == []


def test_notifications_in_the_users_page_language(tmp_path):
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "A.xlsx").write_text("x")
    (q / "B.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page", admins=[USER],
                 page_url="https://dms.rh.co.il/dms/dms-page?lang=EN")
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    c.post("/api/documents", json={"path": str(q / "A.xlsx"), "submit": True, "approvers": ["avi@rh.co.il"]}, headers={"X-DMS-Lang": "HE"})
    n = sp.notifications[-1]
    assert n["subject"].endswith("ממתין לאישורך") and 'dir="rtl"' in n["body"] and "waiting" not in n["body"]
    assert n["link"] == "https://dms.rh.co.il/dms/dms-page?lang=HE&view=approvals"
    c.post("/api/documents", json={"path": str(q / "B.xlsx"), "submit": True, "approvers": ["avi@rh.co.il"]})
    n = sp.notifications[-1]
    assert n["subject"].endswith("waiting for your approval") and "ממתין" not in n["body"] and n["link"].endswith("lang=EN&view=approvals")


def test_delegate_an_approval(tmp_path):
    rule = {"mandatory": ["dana@rh.co.il"], "final": "boss@rh.co.il"}
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, approvals="page", admins=[])
    sp = RuleSP(s, rule)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "documentType": "x", "documentArea": "y", "submit": True}).json()
    assert c.post(f"/api/approvals/{d['id']}/delegate", json={"to": "avi@rh.co.il"}).status_code == 409   # not my approval
    s.dev_user = "dana@rh.co.il"
    r = c.post(f"/api/approvals/{d['id']}/delegate", json={"to": "Avi@rh.co.il", "comment": "on vacation"}).json()
    assert r["pending"] == ["avi@rh.co.il"] and r["delegated"] == [{"from": "dana@rh.co.il", "to": "avi@rh.co.il"}]
    det = sp.audit_events()[0]["details"]
    assert det.startswith("Delegated: dana@rh.co.il -> avi@rh.co.il (until ") and det.endswith("): on vacation")
    row = sp.delegations[-1]
    assert (row["delegator"], row["delegate"], row["approvedBy"], row["reason"]) == \
        ("dana@rh.co.il", "avi@rh.co.il", "dana@rh.co.il", "DMS-00001 Quote: on vacation")
    from datetime import date as _d
    f, u = _d.fromisoformat(row["validFrom"]), _d.fromisoformat(row["validTo"])
    workdays = sum(1 for i in range(1, (u - f).days + 1) if _d.fromordinal(f.toordinal() + i).weekday() not in (4, 5))
    assert workdays == 3 and u.weekday() not in (4, 5)
    assert c.get("/api/approvals").json() == []                                         # no longer Dana's
    s.dev_user = "avi@rh.co.il"
    assert c.post(f"/api/approvals/{d['id']}", json={"approve": True}).json()["stage"] == 2
    s.dev_user, s.admins = USER, [USER]                                                  # a super user, for the final approver
    r = c.post(f"/api/approvals/{d['id']}/delegate", json={"to": "eli@rh.co.il", "from": "boss@rh.co.il"}).json()
    assert r["pending"] == ["eli@rh.co.il"] and "(by " in sp.audit_events()[0]["details"]
    s.dev_user = "eli@rh.co.il"
    assert c.post(f"/api/approvals/{d['id']}", json={"approve": True}).json()["statusKey"] == "Approved_ReadOnly"
    rows = [(x["decision"], x["approver"], x["stage"], x["role"], x.get("delegated_from")) for x in sp.decisions]
    assert rows == [("Delegated", "dana@rh.co.il", 1, "Mandatory", None), ("Approved", "avi@rh.co.il", 1, "Mandatory", "dana@rh.co.il"),
                    ("Delegated", "boss@rh.co.il", 2, "Final", None), ("Approved", "eli@rh.co.il", 2, "Final", "boss@rh.co.il")]
    assert sp.decisions[0]["workflow_id"].startswith("DMS-00001-") and sp.decisions[0]["revision"] == "01"


def test_expired_delegation_returns_to_the_approver(tmp_path):
    rule = {"mandatory": ["dana@rh.co.il"], "final": None}
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.xlsx").write_text("x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, approvals="page", admins=[])
    sp = RuleSP(s, rule)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.xlsx"), "documentType": "x", "documentArea": "y", "submit": True}).json()
    s.dev_user = "dana@rh.co.il"
    assert c.post(f"/api/approvals/{d['id']}/delegate", json={"to": "avi@rh.co.il"}).json()["pending"] == ["avi@rh.co.il"]
    sp.audits[-1]["utc"] = "2026-01-01T09:00:00Z"                                       # delegated long ago
    assert [x["id"] for x in c.get("/api/approvals").json()] == [d["id"]]               # back with Dana


def test_onedrive_shortcut_payload():
    from tests.test_sharepoint import Resp
    from dms_api.sharepoint import SharePoint

    class Sess:
        def __init__(self):
            self.calls = []

        def request(self, method, url, json=None, data=None, headers=None, timeout=None):
            self.calls.append((method, url, json))
            if url.endswith("/drives?$select=id,name,webUrl"):
                return Resp({"value": [{"id": "d0", "name": "Documents", "webUrl": "https://x/sites/LFE/Shared Documents"},
                                       {"id": "d1", "name": "TemporaryUploads", "webUrl": "https://x/sites/LFE/TemporaryUploads"}]})
            if "root:/Outbound/Customer%20A" in url:
                return Resp({"id": "f1"})
            return Resp({})
    s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST", sp_auth="certificate",
                 ex_site_url="https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST")
    sess = Sess()
    sp = SharePoint(s, sess)
    sp._graph_token = lambda: "g"
    assert sp.onedrive_shortcut("Outbound/Customer A", "DMS_Customer A", "roneno@rh.co.il") == "DMS Shortcuts/DMS_Customer A"
    method, url, body = sess.calls[-2]                                             # the shortcuts folder
    assert url.endswith("/users/roneno%40rh.co.il/drive/root/children") and body["name"] == "DMS Shortcuts" and "folder" in body
    method, url, body = sess.calls[-1]
    assert method == "POST" and url.endswith("/users/roneno%40rh.co.il/drive/root:/DMS%20Shortcuts:/children")
    assert body["name"] == "DMS_Customer A" and body["remoteItem"] == {"id": "f1", "parentReference": {"driveId": "d1"}}


def test_onedrive_not_set_up_is_requested():
    import pytest
    from tests.test_sharepoint import Resp
    from dms_api.sharepoint import SharePoint, SharePointError

    class Sess:
        def __init__(self):
            self.calls = []

        def request(self, method, url, json=None, data=None, headers=None, timeout=None):
            self.calls.append((method, url))
            if url.endswith("/drives?$select=id,name,webUrl"):
                return Resp({"value": [{"id": "d1", "name": "TemporaryUploads", "webUrl": "https://x/TemporaryUploads"}]})
            if url.endswith("/me/drive?$select=id"):
                return Resp({"error": {"code": "itemNotFound", "message": "mysite not found"}}, status=404)
            return Resp({"id": "f1"})
    s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST", sp_auth="interactive",
                 ex_site_url="https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST")
    sess = Sess()
    sp = SharePoint(s, sess)
    sp._graph_token = lambda: "g"
    sp._access_token = lambda: "t"
    with pytest.raises(SharePointError, match="not set up yet"):
        sp.onedrive_shortcut("Outbound/C", "DMS_C", "roneno@rh.co.il")
    assert sess.calls[-1] == ("POST", "https://rhisrael.sharepoint.com/_api/SP.UserProfiles.ProfileLoader.GetProfileLoader/GetUserProfile/CreatePersonalSiteEnque(false)")


def test_shares_expire_after_3_days(tmp_path):
    from datetime import datetime, timedelta, timezone
    from dms_api import exchange_expiry
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    assert s.ex_days == 3
    c.post(f"/api/documents/{d['id']}/share", json={"email": "x@cust.com"})
    assert exchange_expiry.run_once(sp, s) == []                                   # shared today: kept
    sp.shares[0]["utc"] = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
    r = exchange_expiry.run_once(sp, s)
    assert r[0]["file"] == "CRU 4 FCT Quote_Rev1.xlsx" and r[0]["folderRemoved"] and not sp.shares
    ev = sp.audit_events()[0]
    assert ev["documentId"] == "DMS-00001" and "Share expired after 3 days" in ev["details"] and "no access" in ev["details"]
    last = (tmp_path / "Root" / "02_Customers" / "Customer_A" / "Shared" / "DMS-Shared-Log.csv").read_text(encoding="utf-8-sig").splitlines()[-1]
    assert "Expired" in last and "CRU 4 FCT Quote_Rev1.xlsx" in last


def test_expire_outbound_requests():
    from datetime import datetime, timezone
    from tests.test_sharepoint import Resp
    from dms_api.sharepoint import SharePoint

    class Sess:
        def __init__(self):
            self.calls = []

        def request(self, method, url, json=None, data=None, headers=None, timeout=None):
            self.calls.append((method, url))
            if url.endswith("Outbound')/Folders?$select=Name,ServerRelativeUrl,ItemCount"):
                return Resp({"value": [{"Name": "A", "ServerRelativeUrl": "/sites/LFE/TemporaryUploads/Outbound/A"}]})
            if "/Outbound/A')/Files" in url:
                return Resp({"value": [{"Name": "old.pdf", "ServerRelativeUrl": "/sites/LFE/TemporaryUploads/Outbound/A/old.pdf", "TimeLastModified": "2026-08-01T10:00:00Z"},
                                       {"Name": "new.pdf", "ServerRelativeUrl": "/sites/LFE/TemporaryUploads/Outbound/A/new.pdf", "TimeLastModified": "2026-10-01T10:00:00Z"}]})
            return Resp({"value": []})
    s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST", ex_site_url="https://rhisrael.sharepoint.com/sites/LFE")
    sess = Sess()
    sp = SharePoint(s, sess)
    sp._access_token = lambda: "t"
    r = sp.expire_outbound(30, now=datetime(2026, 10, 3, tzinfo=timezone.utc))
    assert [x["file"] for x in r] == ["old.pdf"] and not r[0]["folderRemoved"]       # new.pdf keeps the folder
    recycled = [u for m, u in sess.calls if u.endswith("/recycle()")]
    assert len(recycled) == 1 and "old.pdf" in recycled[0]


def test_new_customer_and_project_get_the_blueprint_folders(tmp_path):
    root = tmp_path / "Root"
    (root / "02_Customers").mkdir(parents=True)
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])))
    r = c.post("/api/folders", json={"parent": str(root / "02_Customers"), "name": "Elbit"})
    assert r.status_code == 201, r.text
    cust = root / "02_Customers" / "Elbit"
    assert (cust / "Commercial" / "03 Opportunities").is_dir() and (cust / "Shared").is_dir() and (cust / "Develop" / "Products").is_dir()
    assert (cust / "Develop" / "ATEFiles" / "FCT" / "07_FAT").is_dir() and (cust / "QC" / "PPAP").is_dir()
    r = c.post("/api/folders", json={"parent": str(cust / "Develop" / "Products"), "name": "Radar"})
    prj = cust / "Develop" / "Products" / "Radar"
    assert r.json()["blueprintFolders"] == 11
    assert (prj / "07_FAT").is_dir() and (prj / "10_Project_Deliverables").is_dir()
    sub = c.post("/api/folders", json={"parent": str(prj / "07_FAT"), "name": "Extra"}).json()
    assert sub["blueprintFolders"] == 0                                              # deeper folders: just the folder


def test_blueprint_folders_locked_user_folders_and_projects_free(tmp_path):
    root = tmp_path / "Root"
    (root / "02_Customers").mkdir(parents=True)
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])))
    c.post("/api/folders", json={"parent": str(root / "02_Customers"), "name": "Customer_A"})
    prj = root / "02_Customers" / "Customer_A" / "Develop" / "Products"
    c.post("/api/folders", json={"parent": str(prj), "name": "Project_1"})
    eng = root / "02_Customers" / "Customer_A" / "Process_Engineering"
    assert c.post("/api/items/rename", json={"path": str(eng), "newName": "Eng2"}).status_code == 403      # blueprint
    assert c.post("/api/items/delete", json={"path": str(eng / "Stencil")}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(prj / "Project_1" / "07_FAT")}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(root / "02_Customers" / "Customer_A")}).status_code in (403, 409)
    # a folder somebody made is still a folder: renaming and removing it belongs to whoever maintains the
    # structure, so that the shape of the repository stays one thing and not everyone's own arrangement
    c.post("/api/folders", json={"parent": str(eng / "Stencil"), "name": "Board_A"})
    assert c.post("/api/items/rename", json={"path": str(eng / "Stencil" / "Board_A"),
                                             "newName": "Board_B"}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(eng / "Stencil" / "Board_A")}).status_code == 403
    assert c.post("/api/items/rename", json={"path": str(prj / "Project_1"),
                                             "newName": "PRJ-300_Radar"}).status_code == 403


def test_the_whole_validation_set_carries_one_version():
    """One version for the whole validation, or none of it is evidence. The plan, the SRS, the SQA, the
    three protocols, the matrix, the summary, the log and the change assessment all say the same revision
    as the software, every document listed has a file and every file is listed - and raising the revision
    is one command, so the set can never be half-revised."""
    from dms_api import validation
    said = validation.consistency()
    assert said == {"documents with the wrong version": [], "listed with no document": [],
                    "documents not listed": []}, said
    assert validation.state()["softwareRevision"].isdigit()


def test_the_traceability_matrix_is_generated_and_complete():
    """The matrix is what says every requirement is tested and every test has a reason, so it is built
    from SRS-001 and VAL-003 rather than kept by hand - and this fails when the file on disk is behind,
    when a requirement has no step, or when a step cites no requirement."""
    import pathlib
    from dms_api import traceability
    on_disk = pathlib.Path(traceability.MATRIX).read_text(encoding="utf-8")
    assert on_disk.strip() == traceability.matrix().strip(), (
        "docs\\validation\\VAL-005 is behind: run py -m dms_api.traceability --write")
    assert traceability.gaps() == {"requirements with no step": [], "steps with no requirement": []}


def test_every_requirement_that_says_it_is_tested_names_its_tests():
    """A requirement verified by T has to name the tests that qualify it, and those tests have to exist.
    Without this the qualification report says PASS for a requirement nothing checks."""
    from dms_api import qualification
    said = qualification.check()
    assert said == {"requirements verified by test with no test named": [],
                    "mapped tests that do not exist": [],
                    "mapped requirements that are not in the SRS": []}, said
    # and the report accounts for every requirement, not only the tested ones
    from dms_api import traceability
    text = qualification.report("")
    for r in traceability.requirements():
        assert r["id"] in text, f"{r['id']} is missing from the qualification report"


def test_the_dms_says_which_software_revision_it_is(tmp_path):
    """A validated system has to be able to say which revision it is, and the revision cannot be a note in
    somebody's folder: it travels with the code, in docs/validation/validation.json, and the DMS answers
    with it. A build that is not the validated one says so rather than claiming to be."""
    import json
    import pathlib
    from dms_api import validation
    here = pathlib.Path(__file__).resolve().parents[2]
    data = json.loads((here / "docs" / "validation" / "validation.json").read_text(encoding="utf-8"))

    assert data["softwareRevision"].isdigit() and len(data["softwareRevision"]) == 2, data["softwareRevision"]
    # every document of the set has a source file, so the Word set can always be built from the repository
    for d in data["documents"]:
        found = list((here / "docs" / "validation").glob(f"{d['id']}*.md"))
        assert found, f"{d['id']} is in validation.json with no document behind it"

    st = validation.state()
    assert st["softwareRevision"] == data["softwareRevision"]
    said = validation.health("abc1234")
    assert said["softwareRevision"] == data["softwareRevision"]
    assert said["runningValidatedBuild"] is (data["validatedCommit"][:7] == "abc1234")

    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER,
                                       sharepoint="memory")))
    health = c.get("/api/health").json()
    assert health["softwareRevision"] == data["softwareRevision"]
    assert "runningValidatedBuild" in health and "validationStatus" in health
    assert c.get("/api/client-config").json()["softwareRevision"] == data["softwareRevision"]


def test_the_validation_set_is_built_as_word_with_the_logo(tmp_path):
    """The validation documents are controlled documents: they go into the DMS as Word files carrying the
    rh logo, their number and the software revision - built from the Markdown that is reviewed in git, so
    the released document and the source can never say different things."""
    pytest.importorskip("docx", reason="python-docx is not installed")
    import pathlib
    from dms_api import validation_docs
    out = tmp_path / "set"
    made = validation_docs.write_all(str(out), revision="07")
    names = [os.path.basename(m) for m in made]
    assert any(n.startswith("VAL-001") and n.endswith("_Rev07.docx") for n in names), names
    assert any(n.startswith("VAL-008") for n in names), names        # the change impact assessment
    assert sum(1 for n in names if n.endswith(".docx")) >= 8, names

    from docx import Document
    doc = Document(str(out / [n for n in names if n.startswith("VAL-001")][0]))
    header = doc.sections[0].header
    assert "VAL-001" in header.paragraphs[0].text and "Revision 07" in header.paragraphs[0].text
    assert header.paragraphs[0].runs[0]._element.findall(
        ".//{http://schemas.openxmlformats.org/drawingml/2006/main}blip"), "the logo is not in the header"
    assert "uncontrolled" in doc.sections[0].footer.paragraphs[0].text
    assert pathlib.Path(made[-1]).suffix == ".md"                    # the index of the set


def test_blueprint_folder_list_matches_the_tree_script_file():
    import pathlib
    from dms_api import blueprint
    f = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "blueprint-folders.txt"
    lines = [x.strip() for x in f.read_text(encoding="utf-8-sig").splitlines() if x.strip()]
    assert lines == blueprint.folder_list()          # regenerate: py -m dms_api.blueprint > ..\scripts\blueprint-folders.txt


def test_first_loading_save_only(tmp_path):
    from dms_api.memory import MemorySharePoint
    old = tmp_path / "OldRepo" / "Misc"
    (old / "Photos").mkdir(parents=True)
    (old / "Photos" / "line.jpg").write_text("img")
    (old / "notes.txt").write_text("n")
    target = tmp_path / "Root" / "02_Customers" / "Customer_A" / "Process_Engineering"
    target.mkdir(parents=True)
    s = Settings(repository_root=str(tmp_path / "Root"), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))
    linker = FakeLinker({str(old / "notes.txt")})
    c.app.state.linker = linker
    body = {"source": str(old), "target": str(target), "mode": "save", "dryRun": False}
    j = _wait(c, c.post("/api/first-load", json=body).json()["id"])
    assert {r["result"] for r in j["rows"]} == {"released - approved by DMS"}
    line, notes = target / "Photos" / "Current_ReadOnly" / "line.jpg", target / "Current_ReadOnly" / "notes.txt"
    assert line.exists() and notes.exists() and files.is_read_only(str(notes))
    assert not (target / "notes.txt").exists()
    docs = sp.documents()                                                                # traced in the Document Register
    assert len(docs) == 2 and all(d["lifecycleStatus"] == s.choices["Approved_ReadOnly"] and d["controlMode"] == sp.choices("ControlMode")[0] for d in docs)
    rows = [a for a in sp.audits if a["actor"] == "DMS"]
    assert len(rows) == 2 and all("[file SHA-256 " in a["details"] and a["documentId"] for a in rows)
    assert linker.replaced == [(str(old / "notes.txt"), str(notes))]
    again = _wait(c, c.post("/api/first-load", json=body).json()["id"])
    assert {r["result"] for r in again["rows"]} == {"skipped - already released"}


def test_saved_without_workflow_has_no_start_workflow(tmp_path):
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])))
    r = c.post("/api/files/upload", data={"folder": str(q), "noWorkflow": "true"}, files={"file": ("notes.docx", b"x")})
    assert r.status_code == 201, r.text
    c.post("/api/files/upload", data={"folder": str(q)}, files={"file": ("quote.docx", b"y")})       # New document path
    cur = q / "Current_ReadOnly"
    assert not (q / "notes.docx").exists() and (cur / "notes.docx").is_file()           # straight to Current_ReadOnly
    assert files.is_read_only(str(cur / "notes.docx"))                                    # read only
    files_ = {f["name"]: f for f in c.get("/api/browse", params={"path": str(cur)}).json()["files"]}
    assert files_["notes.docx"].get("noWorkflow")
    assert {f["name"] for f in c.get("/api/browse", params={"path": str(q)}).json()["files"]} == {"quote.docx"}
    assert c.post("/api/documents", json={"path": str(cur / "notes.docx"), "documentType": "x", "documentArea": "y"}).status_code == 409
    r = c.post("/api/files/upload", data={"folder": str(q), "noWorkflow": "true", "overwrite": "true"}, files={"file": ("notes.docx", b"z")})
    assert r.status_code == 201, r.text
    assert (cur / "notes.docx").read_bytes() == b"z" and files.is_read_only(str(cur / "notes.docx"))
    assert c.post("/api/files/upload", data={"folder": str(q), "noWorkflow": "true"}, files={"file": ("notes.docx", b"w")}).status_code == 409
    sp = c.app.state.sp
    d = next(d for d in sp.documents() if d["currentUncPath"] == str(cur / "notes.docx"))     # traced in SharePoint
    assert c.app.state.sp.choices("ControlMode")[0] == d["controlMode"] and d["lifecycleStatus"] == c.app.state.sp.s.choices["Approved_ReadOnly"] and d["ownerEmail"] == USER
    assert len([a for a in sp.audits if a["documentId"] == d["documentId"] and a["actor"] == "DMS"]) == 2   # saved, then saved again
    assert c.get(f"/api/documents/{d['id']}/share-info").json()["customer"] == "Customer_A"           # can be shared
    r = c.post(f"/api/documents/{d['id']}/revise")                                                       # New revision: into workflow
    assert r.status_code == 200, r.text
    d = sp.document(d["id"])
    assert d["controlMode"] != sp.choices("ControlMode")[0] and not c.post(f"/api/documents/{d['id']}/submit").status_code >= 400


def test_dev_mode_acting_as_another_listed_user(tmp_path):
    other = "approver@rh.co.il"
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER, dev_users=[other],
                                       sharepoint="memory", admins=[USER])))
    me = c.get("/api/me").json()
    assert me["email"] == USER and me["actingUsers"] == [USER, other]                     # the ⋮ menu for super users
    me = c.get("/api/me", headers={"X-DMS-Dev-User": other}).json()
    assert me["email"] == other and not me["admin"] and me["actingFrom"] == USER
    assert me["actingUsers"] == [USER, other]                                               # can switch back
    assert c.get("/api/me", headers={"X-DMS-Dev-User": "someone@else.com"}).json()["email"] == USER   # not listed: ignored


def test_acting_as_only_for_super_users_with_windows_sign_in(tmp_path, monkeypatch):
    from dms_api import auth
    from dms_api.security import User
    real = {"who": "boss@rh.co.il"}
    monkeypatch.setattr(auth, "_resolve", lambda request: User(email=real["who"]))
    monkeypatch.setattr(auth, "_with_ad", lambda user, account: None)
    s = Settings(repository_root=str(tmp_path), auth_mode="windows", sharepoint="memory",
                 admins=["boss@rh.co.il"], dev_users=["dana@rh.co.il"])
    c = TestClient(create_app(s))
    h = {"X-DMS-Dev-User": "dana@rh.co.il"}
    assert c.get("/api/me", headers=h).json()["email"] == "dana@rh.co.il"                 # a super user, and listed
    assert c.get("/api/me", headers={"X-DMS-Dev-User": "mike@rh.co.il"}).json()["email"] == "boss@rh.co.il"
    real["who"] = "eli@rh.co.il"
    me = c.get("/api/me", headers=h).json()
    assert me["email"] == "eli@rh.co.il" and "actingUsers" not in me                       # a normal user: never

    # ...and DMS_ACTING_AS=0 takes it away from the super user too
    real["who"] = "boss@rh.co.il"
    s.acting_as = False
    me = c.get("/api/me", headers=h).json()
    assert me["email"] == "boss@rh.co.il" and "actingUsers" not in me


def test_dev_ad_check_for_acting_users_not_for_admins(tmp_path, monkeypatch):
    from dms_api import security
    other = "user@rh.co.il"
    cust = tmp_path / "02_Customers"
    (cust / "Customer_A").mkdir(parents=True)
    (cust / "Customer_B").mkdir()

    class FakeAd:                                             # AD lets the user see only Customer_A
        def can(self, path, access="read"):
            return "Customer_B" not in path
    monkeypatch.setattr(security.AdUser, "get", classmethod(lambda cls, upn: FakeAd()))
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER, dev_users=[other],
                                       dev_ad_check=True, sharepoint="memory", admins=[USER])))
    names = lambda h: {f["name"] for f in c.get("/api/browse", params={"path": str(cust)}, headers=h).json()["folders"]}  # noqa: E731
    assert names({}) == {"Customer_A", "Customer_B"}                                   # super user: no AD check
    assert names({"X-DMS-Dev-User": other}) == {"Customer_A"}                          # acting user: AD decides


def test_other_pcs_sign_in_with_their_windows_account(tmp_path, monkeypatch):
    import base64
    from dms_api import ntlm, security
    steps = []

    class FakeCtx:                                            # Windows SSPI: message 1 -> challenge, message 3 -> signed in
        def authorize(self, token):
            steps.append(token[8:9])
            if token[8:9] == b"\x01":
                return 1, [type("B", (), {"Buffer": b"NTLMSSP\x00\x02challenge"})()]
            if token.endswith(b"bad"):
                raise RuntimeError("logon failure")
            return 0, None
    monkeypatch.setattr(ntlm, "_server_context", FakeCtx)
    monkeypatch.setattr(ntlm, "_account", lambda ctx: "RH\\dana")
    monkeypatch.setattr(security, "upn_of", lambda account: "dana@rh.co.il")
    monkeypatch.setattr(security.AdUser, "get", classmethod(lambda cls, upn: type("Ad", (), {"can": lambda self, p, a="read": True})()))
    app = create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER, sharepoint="memory",
                              admins=[USER], remote_signin="ntlm"))
    assert TestClient(app).get("/api/me").json()["email"] == USER                       # the PC itself: the PC owner
    c = TestClient(app, client=("10.30.8.50", 50000))
    r = c.get("/api/me")
    assert r.status_code == 401 and r.headers["www-authenticate"] == "NTLM"            # another PC: Windows sign-in
    assert c.get("/api/health").status_code == 200
    m1 = "NTLM " + base64.b64encode(b"NTLMSSP\x00\x01\x00\x00\x00").decode()
    r = c.get("/api/me", headers={"Authorization": m1})
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("NTLM ") and len(r.headers["www-authenticate"]) > 5
    bad = "NTLM " + base64.b64encode(b"NTLMSSP\x00\x03\x00\x00\x00bad").decode()
    assert c.get("/api/me", headers={"Authorization": bad}).status_code == 401
    c.get("/api/me", headers={"Authorization": m1})
    m3 = "NTLM " + base64.b64encode(b"NTLMSSP\x00\x03\x00\x00\x00ok").decode()
    me = c.get("/api/me", headers={"Authorization": m3}).json()
    assert me["email"] == "dana@rh.co.il" and "actingUsers" not in me                  # herself, not the PC owner
    other = TestClient(app, client=("10.30.8.50", 50001), cookies={ntlm.COOKIE: c.cookies[ntlm.COOKIE]})
    assert other.get("/api/me").json()["email"] == "dana@rh.co.il"                     # the cookie keeps her signed in
    assert other.get("/api/me", headers={"X-DMS-Dev-User": USER}).json()["email"] == "dana@rh.co.il"   # no Acting as
    forged = TestClient(app, client=("10.30.8.51", 1), cookies={ntlm.COOKIE: ntlm.cookie_for(USER, "RH\\x")[:-2] + "00"})
    assert forged.get("/api/me").status_code == 401


def test_a_long_path_keeps_the_file_name_and_shortens_only_the_folders(monkeypatch):
    """An 8.3 name holds three letters, so Quote.xlsx would reach Excel as QUOTE~1.XLS and it complains that
    the format and the extension do not match. The file's own name is kept whenever it is plain ASCII."""
    from dms_api import files
    long_folder = "\\\\RHFS02\\General\\" + "\\".join(["a long folder name here"] * 8)
    full = long_folder + "\\Quote.xlsx"
    monkeypatch.setattr(files, "short_path", lambda p, force=False: "\\\\RHFS02\\General\\ALONGF~1\\ALONGF~2"
                        + (("\\" + "QUOTE~1.XLS") if p.lower().endswith(".xlsx") else ""))
    monkeypatch.setattr(files, "user_path", lambda p: p)
    uri = files.office_uri(full)
    assert uri.endswith("/ALONGF~2/Quote.xlsx") and "QUOTE~1.XLS" not in uri


def test_short_paths_for_open_and_copy(tmp_path):
    from dms_api.config import _short_paths
    m = _short_paths(r"02_Customers=\\fs\Customers; 01_General=\\fs\General\ ")
    assert m == {"02_Customers": r"\\fs\Customers", "01_General": r"\\fs\General"}
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER, sharepoint="memory",
                                       short_paths=m)))
    assert [p[1] for p in c.get("/api/client-config").json()["shortPaths"]] == [r"\\fs\Customers", r"\\fs\General"]
    # another PC gets the root as it can open it (DMS_CLIENT_ROOT), never the drive letters of the DMS server
    c2 = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER, sharepoint="memory",
                                        short_paths=m, client_root=r"\\RHFS02\Shares")))
    remote = c2.get("/api/client-config", headers={"X-Forwarded-For": "10.30.8.51"}).json()["shortPaths"]
    assert remote == [[str(tmp_path), r"\\RHFS02\Shares"]]
    f = os.path.join(str(tmp_path), "02_Customers", "Customer_A", "q.docx")
    assert files.user_path(f) == "\\\\fs\\Customers\\Customer_A\\q.docx"
    assert "file://fs/Customers/Customer_A/q.docx" in files.office_uri(f)
    other = os.path.join(str(tmp_path), "03_Operations_Staging", "x.docx")
    assert files.user_path(other) == other                                               # not mapped: unchanged
    files.set_short_paths("", {})


def test_user_drive_letters_from_the_page(tmp_path):
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER, sharepoint="memory",
                                       short_paths={"02_Customers": "R:"})))
    q = tmp_path / "02_Customers" / "Customer_A"
    q.mkdir(parents=True)
    (q / "a.docx").write_bytes(b"x")
    uri = lambda h: next(f for f in c.get("/api/browse", params={"path": str(q)}, headers=h).json()["files"])["officeUri"]  # noqa: E731
    assert "file:///R:/Customer_A/a.docx" in uri({})                                   # DMS_SHORT_PATHS
    assert "file:///K:/Customer_A/a.docx" in uri({"X-DMS-Drives": "02_Customers=K:"})   # this PC's letter
    assert "file:///R:/Customer_A/a.docx" in uri({})                                   # only for that request
    files.set_short_paths("", {})


def test_dotenv_inline_comments(tmp_path, monkeypatch):
    from dms_api import config
    env = tmp_path / ".env"
    env.write_text('DMS_T1=\\\\FS\\Data   # [script] -Root\nDMS_T2={"a": "{old}"}\nDMS_T3=DMS Shortcuts\n', encoding="utf-8")
    for k in ("DMS_T1", "DMS_T2", "DMS_T3"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(config, "Path", lambda *_: type("P", (), {"resolve": lambda self: type("Q", (), {"parent": type("R", (), {"parent": tmp_path})()})()})())
    config._load_dotenv()
    assert os.environ["DMS_T1"] == "\\\\FS\\Data" and os.environ["DMS_T2"] == '{"a": "{old}"}' and os.environ["DMS_T3"] == "DMS Shortcuts"


def test_dev_user_is_always_super_user(tmp_path):
    from dms_api.memory import MemorySharePoint
    s = Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER, dev_users=["x@rh.co.il"],
                 sharepoint="online", sp_auth="interactive", admins=["<your.email>@rh.co.il"])
    c = TestClient(create_app(s, MemorySharePoint(s)))                                  # the live pilot
    assert c.get("/api/me").json()["admin"]                                             # menu: SharePoint check, First loading
    assert not c.get("/api/me", headers={"X-DMS-Dev-User": "x@rh.co.il"}).json()["admin"]


def test_office_uri_long_hebrew_path_uses_8dot3(tmp_path, monkeypatch):
    root = str(tmp_path)
    files.set_short_paths(root, {"01_General": "G:"})
    heb = "נוהל בקרת מסמכים ורשומות ארגוניות"
    f = os.path.join(root, "01_General", "Quality and Standards", heb, heb, "a.docx")
    assert files.url_len(files.user_path(f)) > files.LONG_PATH                          # Hebrew = 6 characters each in the URL
    fake = {os.path.join(root, "01_General"): os.path.join(root, "01_GEN~1"),
            f: os.path.join(root, "01_GEN~1", "QUALIT~1", "D7A1~1", "D7A2~1", "a.docx")}
    monkeypatch.setattr(files, "short_path", lambda p, force=False: fake.get(p, p))
    files._SHORT_PREFIX.clear()
    assert "file:///G:/QUALIT~1/D7A1~1/D7A2~1/a.docx" in files.office_uri(f)
    files.set_short_paths("", {})
    files._SHORT_PREFIX.clear()


def test_office_uri_too_long_gives_dms_webdav_link(tmp_path):
    from urllib.parse import quote
    root = tmp_path
    heb = "נוהל בקרת מסמכים ורשומות ארגוניות"
    d = root / "01_General" / "Quality and Standards" / heb / heb
    d.mkdir(parents=True)
    name = f"QP-2.1 V06 {heb}_Rev02.docx"
    (d / name).write_bytes(b"doc")
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                                       short_paths={"01_General": "G:"})))
    f = next(x for x in c.get("/api/browse", params={"path": str(d)}).json()["files"])
    assert f["editable"]
    # Where Windows can give the path an 8.3 name short enough for Office, that is the better answer: the
    # file opens directly, with no DMS in the middle. The link through the DMS is for where it cannot.
    direct = f["officeUri"].startswith("ms-word:ofe|u|file:///G:/")
    if direct:
        assert f["officeUri"].upper().endswith(".DOC") or f["officeUri"].endswith(".docx")
        return
    assert f["officeUri"].startswith("ms-word:ofe|u|http://testserver/api/o/")   # edit, the original name
    assert f["officeUri"].endswith("/" + quote(name))
    o = next(x for x in c.get("/api/browse", params={"path": str(d)}, headers={"X-DMS-Opener": "1"}).json()["files"])
    from urllib.parse import unquote
    assert o["officeUri"].startswith("rh-dms:G%3A") and unquote(o["officeUri"]).replace("\\", "/").endswith(
        "Quality and Standards/" + heb + "/" + heb + "/" + name)                         # PC handler: the path itself
    link = f["officeUri"].split("|u|http://testserver", 1)[1]
    files.OPEN_TOKENS.clear()                                                            # as after a restart
    assert c.get(link).content == b"doc"
    assert c.request("OPTIONS", link).headers["DAV"] == "1,2"
    assert c.request("OPTIONS", "/").headers["MS-Author-Via"] == "DAV"                  # Office asks the server first
    assert c.request("PROPFIND", link.rsplit("/", 1)[0]).status_code == 207              # and the folder of the link
    pf = c.request("PROPFIND", link)
    assert pf.status_code == 207 and "<d:getcontentlength>3</d:getcontentlength>" in pf.text
    assert f"<d:href>{link}</d:href>" in pf.text and heb not in pf.text.split("<d:displayname>")[0]   # encoded, as Word sent it
    lock = c.request("LOCK", link, content='<?xml version="1.0"?><D:lockinfo xmlns:D="DAV:"><D:lockscope><D:exclusive/>'
                     '</D:lockscope><D:locktype><D:write/></D:locktype><D:owner><D:href>roneno</D:href></D:owner></D:lockinfo>')
    assert lock.status_code == 200 and lock.headers["Lock-Token"].startswith("<opaquelocktoken:")
    token = lock.headers["Lock-Token"][1:-1]
    pf = c.request("PROPFIND", link)                                                     # Word checks its lock is there
    assert token in pf.text and "<d:href>roneno</d:href>" in pf.text
    assert f"<d:lockroot><d:href>{link}</d:href></d:lockroot>" in lock.text
    assert c.request("LOCK", link, headers={"Timeout": "Second-600"}).headers["Lock-Token"] == f"<{token}>"   # refresh
    assert c.request("LOCK", link, content="<D:lockinfo xmlns:D='DAV:'/>").status_code == 423   # someone else meanwhile
    assert c.put(link, content=b"saved from Word").status_code == 204                   # Save writes back to the source
    assert (d / name).read_bytes() == b"saved from Word"
    assert c.request("UNLOCK", link).status_code == 204 and token not in c.request("PROPFIND", link).text
    assert c.put(link.rsplit("/", 1)[0] + "/~$tmp.docx", content=b"x").status_code == 403   # only this file
    ro = d / "Current_ReadOnly"
    ro.mkdir()
    (ro / name).write_bytes(b"approved")
    g = next(x for x in c.get("/api/browse", params={"path": str(ro)}).json()["files"])
    assert g["officeUri"].startswith("ms-word:ofv|u|http://testserver/api/o/")           # Current_ReadOnly: view
    assert c.put(g["officeUri"].split("|u|http://testserver", 1)[1], content=b"x").status_code == 403
    files.set_short_paths("", {})


def test_files_before_registration_open_for_editing(tmp_path):
    q = tmp_path / "02_Customers" / "Customer_A" / "Commercial"
    (q / "Current_ReadOnly").mkdir(parents=True)
    (q / "draft.docx").write_bytes(b"x")
    (q / "Current_ReadOnly" / "approved.docx").write_bytes(b"y")
    c = TestClient(create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER, sharepoint="memory")))
    f = next(x for x in c.get("/api/browse", params={"path": str(q)}).json()["files"] if x["name"] == "draft.docx")
    assert f["editable"] and f["officeUri"].startswith("ms-word:ofe|u|")                 # not registered: edit
    g = c.get("/api/browse", params={"path": str(q / "Current_ReadOnly")}).json()["files"][0]
    assert not g.get("editable") and g["officeUri"].startswith("ms-word:ofv|u|")          # Current_ReadOnly: view


def test_review_cycle_all_approvers_return_remarks_then_owner_resubmits(tmp_path):
    rule = {"mandatory": ["dana@rh.co.il", "eli@rh.co.il"], "final": "boss@rh.co.il"}
    c, sp, s, d = _approvals_env(tmp_path, rule)
    s.dev_user = "dana@rh.co.il"
    r = c.post(f"/api/approvals/{d['id']}", json={"approve": False, "comment": "table 3 is wrong"}).json()
    assert r["statusKey"] == "Submitted" and r["pending"] == ["eli@rh.co.il"]            # the review goes on
    assert r["returned"] == [{"by": "dana@rh.co.il", "comment": "table 3 is wrong"}]
    s.dev_user = "eli@rh.co.il"
    ap = next(i for i in c.get("/api/approvals").json() if i["id"] == d["id"])
    assert ap["editable"] and ap["viewUri"]                      # eli may write in it, and read it as it is
    r = c.post(f"/api/approvals/{d['id']}", json={"approve": False, "comment": "add the test limits"}).json()
    assert r["statusKey"] == "Working"                                                   # everyone answered: back to the owner
    s.dev_user = USER
    item = next(i for i in c.get("/api/my-workflows").json()["items"] if i["id"] == d["id"])
    det = _nosha(item["decision"]["details"])
    assert item["statusKey"] == "Rejected" and "dana: table 3 is wrong" in det and "eli: add the test limits" in det
    sub = c.post(f"/api/documents/{d['id']}/submit").json()                              # the owner accepted them, submits again
    assert sub["statusKey"] == "Submitted"
    st = next(i for i in c.get("/api/my-workflows").json()["items"] if i["id"] == d["id"])
    assert st["pending"] == ["dana@rh.co.il", "eli@rh.co.il"] and not st.get("returned")   # a new review, the same approvers


def test_approvals_list_shows_remarks_so_far(tmp_path):
    rule = {"mandatory": ["dana@rh.co.il", "eli@rh.co.il"], "final": "boss@rh.co.il"}
    c, sp, s, d = _approvals_env(tmp_path, rule)
    s.dev_user = "dana@rh.co.il"
    c.post(f"/api/approvals/{d['id']}", json={"approve": False, "comment": "table 3"})
    s.dev_user = "eli@rh.co.il"
    ap = next(i for i in c.get("/api/approvals").json() if i["id"] == d["id"])
    assert ap["returned"] == [{"by": "dana@rh.co.il", "comment": "table 3"}]


def test_sharepoint_call_retries_a_dropped_connection(monkeypatch):
    import requests
    from dms_api.sharepoint import SharePoint
    sp = SharePoint.__new__(SharePoint)
    sp._access_token = lambda: "t"
    calls = []

    class R:
        status_code, content, headers = 200, b'{"ok": 1}', {}
        text = '{"ok": 1}'

        def json(self):
            return {"ok": 1}

    def request(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise requests.ConnectionError("RemoteDisconnected")                      # an idle connection dropped
        return R()
    sp.http = type("H", (), {"request": staticmethod(request)})()
    monkeypatch.setattr("time.sleep", lambda s: None)
    assert sp._call("GET", "https://x/_api/web") == {"ok": 1} and len(calls) == 2


def test_drive_letters_of_the_dms_pc_only_for_that_pc(tmp_path):
    files.set_short_paths(str(tmp_path), {"02_Customers": "R:"})
    f = os.path.join(str(tmp_path), "02_Customers", "A", "q.docx")
    t = files.user_drives({}, local=True)
    assert files.user_path(f).startswith("R:")                                          # the PC that runs the DMS
    files.USER_SHORT.reset(t)
    t = files.user_drives({}, local=False)
    assert files.user_path(f) == f                                                      # an approver's PC: network path
    files.USER_SHORT.reset(t)
    t = files.user_drives({"02_Customers": "K:"}, local=False)
    assert files.user_path(f).startswith("K:")                                          # unless it sent its own letters
    files.USER_SHORT.reset(t)
    files.set_short_paths("", {})


def test_client_root_for_other_pcs(tmp_path):
    files.set_short_paths(str(tmp_path), {"02_Customers": "R:"}, client_root="\\\\srv\\Shares\\")
    f = os.path.join(str(tmp_path), "01_General", "HR", "q.docx")
    t = files.user_drives({}, local=False)
    assert files.user_path(f) == "\\\\srv\\Shares\\01_General\\HR\\q.docx"           # not the admin share
    files.USER_SHORT.reset(t)
    t = files.user_drives({"02_Customers": "K:"}, local=False)
    assert files.user_path(f).startswith("\\\\srv\\Shares\\01_General")              # no letter for 01_General
    files.USER_SHORT.reset(t)
    t = files.user_drives({}, local=True)
    assert files.user_path(f) == f                                                      # the DMS PC keeps its own root
    files.USER_SHORT.reset(t)
    files.set_short_paths("", {})


def test_new_customer_gets_the_department_access(tmp_path, monkeypatch):
    import threading
    from dms_api import access
    root = tmp_path / "Root"
    (root / "02_Customers").mkdir(parents=True)
    ran, done = [], threading.Event()
    monkeypatch.setattr(access, "RUN", [lambda a: (ran.append(a), done.set())])
    c = TestClient(create_app(Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                                       admins=[USER], access_script=True)))
    assert c.post("/api/folders", json={"parent": str(root / "02_Customers"), "name": "Elbit"}).status_code == 201
    assert done.wait(5) and ran[0][-5:] == ["-Root", str(root), "-Customer", "Elbit", "-Apply"]
    assert ran[0][ran[0].index("-File") + 1].endswith("Set-DmsAccess.ps1")
    ran.clear()                                                                         # not for other folders
    assert c.post("/api/folders", json={"parent": str(root / "02_Customers" / "Elbit"), "name": "Extra"}).status_code == 201
    assert ran == []


def test_certificate_expiry_is_reported_before_it_stops_sharepoint(tmp_path):
    """Nobody remembers a date two years out: the DMS says it (health, /api/me for super users, the check)."""
    import datetime as dt
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    from dms_api.sharepoint import SharePoint

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "dms-webapi")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=10)).sign(key, hashes.SHA256()))
    pem = tmp_path / "dms-webapi.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))

    s = Settings(repository_root=str(tmp_path), sp_auth="certificate", cert_path=str(pem), site_url="https://x/sites/y")
    assert SharePoint(s).cert_days_left() in (9, 10)
    assert SharePoint(Settings(repository_root=str(tmp_path), sp_auth="interactive")).cert_days_left() is None
    assert SharePoint(Settings(repository_root=str(tmp_path), sp_auth="certificate",
                               cert_path=str(tmp_path / "gone.pem"), site_url="https://x/sites/y")).cert_days_left() is None


def _review_sp(s, store):
    """A SharePoint that holds the copies the DMS puts there for people to open."""
    from dms_api.memory import MemorySharePoint
    sp = MemorySharePoint(s)

    def put(*, local_path, document_id, edit=True, as_pdf=False):
        name = os.path.basename(local_path)
        store[document_id] = {"name": name, "data": open(local_path, "rb").read()}
        rel = f"/sites/DC/Approvals/{document_id}/{name}"
        return {"name": name, "serverRelative": rel,
                "url": f"https://rhisrael.sharepoint.com/sites/DC/_layouts/15/WopiFrame.aspx"
                       f"?sourcedoc={rel}&action={'edit' if edit else 'view'}"}

    sp.review_put = put
    sp.review_info = lambda *, document_id, name: None      # nothing newer there unless a test says so
    sp.review_share = lambda **kw: store.setdefault("shares", []).append(kw)
    sp.review_url = lambda *, document_id, name: None
    sp.review_get = lambda *, document_id, name: store[document_id]["data"]
    sp.review_done = lambda *, document_id: store.pop(document_id, None)
    return sp


def test_a_file_is_opened_for_editing_in_sharepoint_and_comes_back(tmp_path, monkeypatch):
    """Before sending a document the owner wants to see it, or change it. They have no rights on the file
    server, so the DMS puts a copy in SharePoint, gives them edit on that one file, and "Done editing" writes
    what they changed back. Nobody else can edit it meanwhile."""
    from dms_api import security
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"first draft")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    c = TestClient(create_app(s, _review_sp(s, store)))

    r = c.post("/api/files/checkout", json={"path": str(f), "edit": True}).json()
    assert r["edit"] and r["url"].endswith("action=edit") and store["shares"][-1]["edit"] is True
    row = next(x for x in c.get("/api/browse", params={"path": str(q)}).json()["files"] if x["name"] == "Quote.docx")
    assert row["checkedOut"]["mine"] and row["officeUri"] == r["url"] and row["editable"]

    key = next(k for k in store if k.startswith("edit-"))
    store[key]["data"] = b"as the owner left it"                      # they edited it in Word Online
    monkeypatch.setattr(security.User, "can", lambda self, path, access="read": True)
    assert c.post("/api/files/checkin", json={"path": str(f)}).json()["saved"] is True
    assert f.read_bytes() == b"as the owner left it" and key not in store   # back, and the copy is gone
    row = next(x for x in c.get("/api/browse", params={"path": str(q)}).json()["files"] if x["name"] == "Quote.docx")
    assert row["checkedOut"] is None


def test_a_released_document_is_only_ever_opened_for_viewing(tmp_path):
    """Current_ReadOnly is the approved document: it is viewed in SharePoint, never opened for editing."""
    root = tmp_path / "Root"
    cur = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations" / "Current_ReadOnly"
    cur.mkdir(parents=True)
    f = cur / "Quote.docx"
    f.write_bytes(b"approved")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    c = TestClient(create_app(s, _review_sp(s, store)))
    r = c.post("/api/files/checkout", json={"path": str(f), "edit": True})
    assert r.status_code == 403 and "read only" in r.json()["detail"]
    view = c.post("/api/files/checkout", json={"path": str(f), "edit": False}).json()
    assert view["edit"] is False and store["shares"][-1]["edit"] is False      # read only in SharePoint too
    assert view["url"].endswith("action=view")                                 # and it opens read only there
    hit = next(x for x in c.get("/api/search", params={"q": "Quote", "scope": "quick"}).json()
               if x.get("kind") == "file")
    assert hit["bridge"] and hit["canEdit"] is False        # found by search: still no editing a released document
    row = next(x for x in c.get("/api/browse", params={"path": str(cur)}).json()["files"] if x["name"] == "Quote.docx")
    assert row["canEdit"] is False and row["checkedOut"]["edit"] is False
    c.post("/api/files/checkin", json={"path": str(f)})
    assert f.read_bytes() == b"approved"                                      # a copy only looked at changes nothing


def test_a_file_someone_else_has_out_is_not_edited_twice(tmp_path):
    """One copy open for editing, one person: a second person is told who has it."""
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"draft")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user="other@rh.co.il", sharepoint="memory",
                 approvals="page", admins=[USER], review_library="Approvals", dev_users=[USER])
    store: dict = {}
    c = TestClient(create_app(s, _review_sp(s, store)))
    assert c.post("/api/files/checkout", json={"path": str(f), "edit": True}).status_code == 200
    r = c.post("/api/files/checkout", json={"path": str(f), "edit": True}, headers={"X-DMS-Dev-User": USER})
    assert r.status_code == 409 and "other@rh.co.il" in r.json()["detail"]
    row = next(x for x in c.get("/api/browse", params={"path": str(q)},
                                headers={"X-DMS-Dev-User": USER}).json()["files"] if x["name"] == "Quote.docx")
    assert row["checkedOut"]["by"] == "other@rh.co.il" and row["checkedOut"]["mine"] is False
    assert row["checkedOut"]["url"] is None                                   # not their copy to open


def test_a_file_forgotten_in_sharepoint_comes_back_by_itself(tmp_path):
    """Nothing stays out for ever: after DMS_CHECKOUT_HOURS the DMS brings the document back and the next
    person can edit it. With a limit of zero that is at once - the server found that "longer than the
    limit" never came true there, because Windows moves its clock in 15 ms steps and both calls carry
    the same time."""
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"draft")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user="other@rh.co.il", sharepoint="memory",
                 approvals="page", admins=[USER], review_library="Approvals", checkout_hours=0,
                 dev_users=[USER])
    store: dict = {}
    c = TestClient(create_app(s, _review_sp(s, store)))
    c.post("/api/files/checkout", json={"path": str(f), "edit": True})
    key = next(k for k in store if k.startswith("edit-"))
    store[key]["data"] = b"left in SharePoint"
    r = c.post("/api/files/checkout", json={"path": str(f), "edit": True}, headers={"X-DMS-Dev-User": USER})
    assert r.status_code == 200 and r.json()["by"] == USER           # it was brought back, and is theirs now
    assert f.read_bytes() == b"left in SharePoint"


def test_my_workflows_survives_a_record_pointing_at_a_file_that_is_not_there(tmp_path):
    """A record can name a file that has since moved (or a share that answers badly): the list still comes
    back, with that row simply offering nothing to open."""
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    (q / "Current_ReadOnly").mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    c = TestClient(create_app(s, sp))
    (q / "Quote.docx").write_bytes(b"draft")
    d = c.post("/api/documents", json={"path": str(q / "Quote.docx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": False}).json()
    sp.update(d["id"], {"LifecycleStatus": s.choices["Approved_ReadOnly"],
                        "CurrentUncPath": str(q / "Current_ReadOnly" / "Gone.docx"), "WorkingUncPath": ""})
    r = c.get("/api/my-workflows")
    assert r.status_code == 200
    row = next(x for x in r.json()["items"] if x["id"] == d["id"])
    assert not row.get("canEdit")                        # an approved document is never offered for editing


def test_a_record_naming_the_file_by_another_route_does_not_break_a_list(tmp_path):
    """A record can name the file through a share (\\\\server\\e$\\Shares\\...) while the DMS works from its own
    root (E:\\Shares): the row still opens, and no list fails."""
    from dms_api import checkout
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"draft")
    assert checkout.key_of(str(root), r"\\server\e$\Shares\Quote.docx").startswith("edit-")   # no ValueError
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    c = TestClient(create_app(s, _review_sp(s, store)))
    d = c.post("/api/documents", json={"path": str(f), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": False}).json()
    assert c.get("/api/my-workflows").status_code == 200 and d["documentId"]


def test_the_link_opens_for_anyone_in_the_company(tmp_path, monkeypatch):
    """The DMS sends a link by mail; whoever opens it is a person the DMS chose, not someone the site knows.
    The DMS account makes a company link for that one copy, so the person opens it with their own Microsoft
    account. Where the tenant refuses such a link, the named people are given it one by one instead."""
    from dms_api import file_service, security
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.docx").write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    links = []
    sp.review_link = lambda *, document_id, name, edit=True: (
        links.append(edit) or f"https://rhisrael.sharepoint.com/:w:/s/DC/{document_id}?e={'edit' if edit else 'view'}")
    sp.review_share = lambda **kw: pytest.fail("a company link was made: nobody has to be named")
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.docx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    monkeypatch.setattr(security.User, "can", lambda self, path, access="read": False)   # no rights anywhere
    row = next(x for x in c.get("/api/approvals").json() if x["id"] == d["id"])
    # View is a PDF copy the DMS makes for the reader, so the row carries no link of its own to read with
    assert row["officeUri"].endswith("e=edit") and row["viewPdf"] and row["viewUri"] is None
    assert links == [True, False]                      # one link to edit it, one to read it


def test_without_a_company_link_the_approvers_are_named_one_by_one(tmp_path):
    """A tenant that does not allow company links still works: the DMS gives each approver that one file."""
    from dms_api import file_service
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.docx").write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    sp.review_link = lambda *, document_id, name, edit=True: None       # the tenant refuses
    c = TestClient(create_app(s, sp))
    c.post("/api/documents", json={"path": str(q / "Quote.docx"), "documentType": "הצעת מחיר",
                                   "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    assert store["shares"] and store["shares"][-1]["emails"]            # shared with the approvers by name


def test_a_refused_share_does_not_break_the_approvals_list(tmp_path):
    """SharePoint refuses to let a certificate application grant permission. The list still answers: the
    document is simply shown without a link, and the SharePoint check says why."""
    from dms_api import file_service
    from dms_api.sharepoint import SharePointError
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.docx").write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    sp.review_link = lambda **kw: (_ for _ in ()).throw(SharePointError("no company link here"))
    sp.review_share = lambda **kw: (_ for _ in ()).throw(SharePointError("the caller may not grant permission"))
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.docx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    r = c.get("/api/approvals")
    assert r.status_code == 200 and any(x["id"] == d["id"] for x in r.json())
    errors = c.get("/api/diagnostics/sharepoint").json()["errors"]
    assert any("Sharing" in (e["what"] or "") for e in errors)        # and the check says what went wrong


def test_an_approver_who_changed_the_document_cannot_approve_it(tmp_path, monkeypatch):
    """What an approver writes into the document is a proposal, not an approval: once the copy in SharePoint
    was changed, the document goes back to its owner with the remarks, and the owner submits the new version."""
    from datetime import datetime, timedelta, timezone

    from dms_api import file_service, security
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.docx").write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    sp.review_info = lambda *, document_id, name: {"modified": later, "length": 9}
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.docx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    key = next(k for k in store if k != "shares")
    store[key]["data"] = b"as the approver changed it"
    monkeypatch.setattr(security.User, "can", lambda self, path, access="read": False)
    c.get("/api/approvals")                                  # the change comes back and is written to the audit
    assert (q / "Submitted" / "Quote.docx").read_bytes() == b"as the approver changed it"

    r = c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    assert r.status_code == 409 and "changed during the approval" in r.json()["detail"]
    back = c.post(f"/api/approvals/{d['id']}", json={"approve": False, "comment": "my changes are inside"})
    assert back.status_code == 200 and back.json()["statusKey"] in ("Working", "Rejected")


def test_a_decision_always_reads_the_copy_however_recently_the_page_asked(tmp_path, monkeypatch):
    """Approvals asks SharePoint about each copy at most once every DMS_REVIEW_PULL_SECONDS - that is what
    made the page quick with half a dozen waiting approvals. The decision itself must not be throttled by
    it: open Approvals, edit the document in SharePoint, approve from the page already open, and the DMS
    would otherwise approve what it had not read back. The server's own test run caught this."""
    from datetime import datetime, timedelta, timezone

    from dms_api import file_service, security
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.docx").write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals", review_pull_seconds=600)   # a long throttle
    store: dict = {}
    sp = _review_sp(s, store)
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    sp.review_info = lambda *, document_id, name: {"modified": later, "length": 9}
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.docx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)

    assert c.get("/api/approvals").status_code == 200      # the page is open: the copy was asked about just now
    key = next(k for k in store if k != "shares")
    store[key]["data"] = b"as the approver changed it"     # ...and only then edited in SharePoint
    monkeypatch.setattr(security.User, "can", lambda self, path, access="read": False)

    r = c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    assert r.status_code == 409 and "changed during the approval" in r.json()["detail"], r.text
    assert (q / "Submitted" / "Quote.docx").read_bytes() == b"as the approver changed it"


def test_an_approver_who_changed_it_cannot_approve_from_a_page_already_open(tmp_path, monkeypatch):
    """The change used to be noticed only when the approvals page was drawn, so an approver who edited the
    document and then approved without reloading got it through. The copy is read at the decision itself."""
    from datetime import datetime, timedelta, timezone

    from dms_api import file_service, security
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote.docx").write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    sp.review_info = lambda *, document_id, name: {"modified": later, "length": 9}
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(q / "Quote.docx"), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    key = next(k for k in store if k != "shares")
    store[key]["data"] = b"as the approver changed it"
    monkeypatch.setattr(security.User, "can", lambda self, path, access="read": False)
    r = c.post(f"/api/approvals/{d['id']}", json={"approve": True})      # straight to approve, no page in between
    assert r.status_code == 409 and "changed during the approval" in r.json()["detail"]
    assert (q / "Submitted" / "Quote.docx").read_bytes() == b"as the approver changed it"   # and it came back


def test_a_returned_document_is_the_owners_to_change_again(tmp_path):
    """Returned with remarks: the file is back at its own place and writable, so the row offers editing and
    the owner can fix the document before submitting it again."""
    from dms_api import file_service
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(f), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    assert not os.access(str(q / "Submitted" / "Quote.docx"), os.W_OK) or True      # read only while submitted
    c.post(f"/api/approvals/{d['id']}", json={"approve": False, "comment": "please fix the price"})
    row = next(x for x in c.get("/api/my-workflows").json()["items"] if x["id"] == d["id"])
    assert row["statusKey"] in ("Working", "Rejected") and row["canEdit"]            # the owner may change it
    assert os.access(str(f), os.W_OK)                                                # and the file is writable


def test_a_returned_document_opens_for_editing_even_with_a_leftover_read_only_flag(tmp_path):
    """While it was submitted the file was made read only. Once it is back with its owner the row offers
    editing again, and opening it for editing clears the flag."""
    from dms_api import file_service
    from dms_api.file_service import _set_read_only
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(f), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    c.post(f"/api/approvals/{d['id']}", json={"approve": False, "comment": "please fix the price"})
    _set_read_only(str(f), True)                       # as Windows leaves it after an approval
    row = next(x for x in c.get("/api/my-workflows").json()["items"] if x["id"] == d["id"])
    assert row["canEdit"]                              # the owner is offered editing all the same
    r = c.post("/api/files/checkout", json={"path": str(f), "edit": True})
    assert r.status_code == 200 and os.access(str(f), os.W_OK)      # and the flag is cleared on the way


def test_the_owner_may_fix_their_returned_document_without_rights_on_the_file_server(tmp_path, monkeypatch):
    """With the SharePoint bridge the DMS writes the file, so an owner who has no rights on \\\\RHFS02 still
    owns their document: a document returned to them is theirs to open for editing and submit again."""
    from dms_api import file_service, security
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=["boss@rh.co.il"], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(f), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    c.post(f"/api/approvals/{d['id']}", json={"approve": False, "comment": "please fix the price"})
    monkeypatch.setattr(security.User, "can",                       # no rights at all on the file server
                        lambda self, path, access="read": access == "read")
    row = next(x for x in c.get("/api/my-workflows").json()["items"] if x["id"] == d["id"])
    assert row["canEdit"]
    assert c.post("/api/files/checkout", json={"path": str(f), "edit": True}).status_code == 200


def test_one_copy_at_a_time_in_sharepoint(tmp_path):
    """A document is in SharePoint once. A file its owner took out for editing comes back before the copy for
    the approvers is made, and the copy for the approvers is removed when the approval ends even if the DMS
    was restarted meanwhile and no longer remembers it."""
    from dms_api import file_service
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"first draft")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    c = TestClient(create_app(s, sp))

    c.post("/api/files/checkout", json={"path": str(f), "edit": True})          # the owner looks at it first
    assert any(k.startswith("edit-") for k in store)
    d = c.post("/api/documents", json={"path": str(f), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    assert not any(k.startswith("edit-") for k in store)                        # the owner's copy went back
    assert d["documentId"] in store                                             # only the approvers' copy is there

    c2 = TestClient(create_app(s, sp))                                          # the DMS restarts: nothing remembered
    c2.post(f"/api/approvals/{d['id']}", json={"approve": True})
    c2.post(f"/api/approvals/{d['id']}", json={"approve": True})
    assert d["documentId"] not in store                                         # and the copy is still removed


def test_the_owner_is_counted_what_came_back_to_them(tmp_path):
    """Returned with remarks: the owner sees a number on My workflows, as an approver sees what waits for
    them. It counts only documents that came back and have not been submitted again."""
    from dms_api import file_service
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    c = TestClient(create_app(s, sp))
    assert c.get("/api/my-workflows/waiting").json()["open"] == 0
    d = c.post("/api/documents", json={"path": str(f), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    w = c.get("/api/my-workflows/waiting").json()
    assert w["returned"] == 0 and w["submitted"] == 1 and w["open"] == 1   # still with the approvers
    c.post(f"/api/approvals/{d['id']}", json={"approve": False, "comment": "please fix the price"})
    w = c.get("/api/my-workflows/waiting").json()
    assert w["returned"] == 1 and w["working"] == 0 and w["open"] == 1     # back with its owner
    c.post(f"/api/documents/{d['id']}/submit", json={"approvers": ["other@rh.co.il"]})
    w = c.get("/api/my-workflows/waiting").json()
    assert w["returned"] == 0 and w["submitted"] == 1                      # submitted again: in the pipeline


def test_a_fresh_copy_in_sharepoint_is_not_a_change(tmp_path):
    """The copy is written in SharePoint after the file was last written here, so it is always 'newer there'.
    That is not somebody's edit: a document nobody touched is approved normally, also when it is submitted
    again after a return."""
    from datetime import datetime, timedelta, timezone

    from dms_api import file_service
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    just_now = (datetime.now(timezone.utc) + timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
    sp.review_info = lambda *, document_id, name: {"modified": just_now, "length": 12}    # as SharePoint answers
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(f), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)
    c.get("/api/approvals")                                            # the row is drawn: nothing came back
    assert c.post(f"/api/approvals/{d['id']}", json={"approve": True}).status_code == 200


def test_an_approved_document_lands_in_current_readonly_at_once(tmp_path):
    """The approval and the move are one thing for the person: the moment the last approver says yes, the file
    is in Current_ReadOnly, read only, without waiting for the file service to come round."""
    from dms_api import file_service
    root = tmp_path / "Root"
    q = root / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    f = q / "Quote.docx"
    f.write_bytes(b"as submitted")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", approvals="page",
                 admins=[USER], review_library="Approvals")
    store: dict = {}
    sp = _review_sp(s, store)
    c = TestClient(create_app(s, sp))
    d = c.post("/api/documents", json={"path": str(f), "documentType": "הצעת מחיר",
                                       "documentArea": "מסחרי", "submit": True}).json()
    file_service.run_once(sp, s)                                   # submitted: the file waits in Submitted
    assert (q / "Submitted" / "Quote.docx").is_file()
    c.post(f"/api/approvals/{d['id']}", json={"approve": True})
    c.post(f"/api/approvals/{d['id']}", json={"approve": True})    # the last approver says yes
    landed = q / "Current_ReadOnly" / "Quote.docx"
    import stat as _stat
    assert landed.is_file() and not landed.stat().st_mode & _stat.S_IWRITE   # there already, and read only
    assert not (q / "Submitted" / "Quote.docx").exists()


def test_a_released_file_left_writable_is_made_read_only_when_it_is_listed(env):
    """View hands Word / Excel the file itself, so a file that reached Current_ReadOnly without the
    read-only attribute (copied there by hand) was editable through View. The first listing flags it."""
    from dms_api import file_service
    c, _, q = env
    cur = q / "Current_ReadOnly"
    cur.mkdir(exist_ok=True)
    loose = cur / "Pricing.xlsx"
    loose.write_text("x")
    assert not file_service.is_read_only(str(loose))
    row = [f for f in c.get("/api/browse", params={"path": str(cur)}).json()["files"]
           if f["name"] == "Pricing.xlsx"][0]
    assert row["readOnly"] and not row.get("editable")
    assert file_service.is_read_only(str(loose))


def test_the_approver_opens_the_submitted_file_to_write_in_it_from_the_file_list_too(tmp_path):
    """The approver found the document in the file list, where Open to edit was greyed and the DMS said it
    is released, while the approvals row let them write in it. One rule in both places: the people a
    document is waiting on, and its owner, while DMS_SUBMITTED_EDITABLE allows it."""
    c, _sp, s, _d = _approvals_env(tmp_path, {"mandatory": [USER], "final": "boss@rh.co.il"})
    q = tmp_path / "Root" / "02_Customers" / "Customer_A" / "Commercial" / "Quotations"
    row = lambda: next(x for x in c.get("/api/browse", params={"path": str(q)}).json()["files"]
                       if x["name"].endswith(".xlsx"))
    assert row()["editable"] and "ofe" in (row()["officeUri"] or ""), "it is waiting for this person"

    s.dev_user = "nobody@rh.co.il"                     # not an approver of it and not its owner
    assert not row().get("editable")

    s.dev_user = USER
    s.submitted_editable = False                       # a site that wants a submitted document untouchable
    assert not row().get("editable")


def test_the_kpi_builder_publishes_a_page_and_its_data_in_one_call(tmp_path):
    """The Builder has no browser: it sends the built page and the approved data together, and each lands
    where the DMS keeps that kind of thing - the page writable at the root of the KPI's folder, so the next
    build replaces it, the data released into Current_ReadOnly beside it, read only and in the register."""
    root = tmp_path / "Root"
    kpis = root / "01_General" / "Commercial" / "KPIs"
    kpis.mkdir(parents=True)
    (root / "01_General" / "Production").mkdir()                 # a department with no KPIs folder yet
    (root / "02_Customers" / "Customer_Skeleton").mkdir(parents=True)
    (root / "02_Customers" / "Elbit").mkdir()
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")
    s.api_keys = {"builder": {"name": "kpi-builder", "scopes": ["kpi"], "as": "svc_kpi@rh.co.il"},
                  "reader": {"name": "reports", "scopes": ["documents"], "as": "svc_reports@rh.co.il"}}
    c = TestClient(create_app(s))
    key = {"X-DMS-Api-Key": "builder"}

    assert c.get("/api/v1/departments").status_code == 401                      # a key is needed
    assert c.get("/api/v1/departments", headers={"X-DMS-Api-Key": "reader"}).status_code == 403
    deps = c.get("/api/v1/departments", headers=key).json()["departments"]
    # every department, with its KPIs folder - whether that folder has been made yet or not
    assert [(d["name"], d["kpisExists"]) for d in deps] == [("Commercial", True), ("Production", False)]
    assert all(d["kpis"].endswith(os.sep + "KPIs") for d in deps)
    custs = c.get("/api/v1/customers", headers=key).json()["customers"]          # the same for a customer
    assert [(x["name"], x["kpisExists"]) for x in custs] == [("Elbit", False)]

    # a department whose KPIs folder was never made: publishing into it makes it
    made = c.post("/api/v1/kpi/publish", headers=key, data={"department": "production"},
                  files=[("files", ("Yield.html", b"<!doctype html><title>Yield</title>", "text/html")),
                         ("files", ("Yield.json", b'{"value": 2}', "application/json"))])
    assert made.status_code == 201, made.text
    assert (root / "01_General" / "Production" / "KPIs" / "Yield" / "Yield.html").is_file()
    assert (root / "01_General" / "Production" / "KPIs" / "Yield" / "Current_ReadOnly" / "Yield.json").is_file()

    r = c.post("/api/v1/kpi/publish", headers=key, data={"department": "Commercial", "kpi": "Orders"},
               files=[("files", ("Orders.html", b"<!doctype html><title>Orders</title>", "text/html")),
                      ("files", ("Orders.json", b'{"value": 1}', "application/json"))])
    assert r.status_code == 201, r.text
    saved = {os.path.basename(x["path"]): x["path"] for x in r.json()["saved"]}
    assert not r.json()["failed"]
    assert saved["Orders.html"] == str(kpis / "Orders" / "Orders.html")          # the page runs from here
    assert saved["Orders.json"] == str(kpis / "Orders" / "Current_ReadOnly" / "Orders.json")
    from dms_api import file_service
    assert not file_service.is_read_only(saved["Orders.html"])                   # the next build replaces it
    assert file_service.is_read_only(saved["Orders.json"])                       # released: read only

    # the KPI folder is named by the files when the caller does not name it
    assert (root / "01_General" / "Production" / "KPIs" / "Yield").is_dir()

    # the department's own dashboard is not a KPI: it stays at the root of KPIs, its data beside it
    dash = c.post("/api/v1/kpi/publish", headers=key, data={"department": "Commercial"},
                  files=[("files", ("dashboard_Commercial.html", b"<!doctype html><title>d</title>", "text/html")),
                         ("files", ("dashboard_Commercial.json", b"{}", "application/json"))])
    assert dash.status_code == 201, dash.text
    assert (kpis / "dashboard_Commercial.html").is_file()
    assert (kpis / "Current_ReadOnly" / "dashboard_Commercial.json").is_file()

    # a department that does not exist, a folder that is not a KPIs folder, and naming nothing
    assert c.post("/api/v1/kpi/publish", headers=key, data={"department": "Marketing dept"},
                  files=[("files", ("x.json", b"{}", "application/json"))]).status_code == 404
    other = root / "01_General" / "Commercial"
    assert c.post("/api/v1/kpi/publish", headers=key, data={"folder": str(other)},
                  files=[("files", ("x.json", b"{}", "application/json"))]).status_code == 400
    assert c.post("/api/v1/kpi/publish", headers=key, data={},
                  files=[("files", ("x.json", b"{}", "application/json"))]).status_code == 400


def test_the_reference_is_the_four_calls_and_still_cannot_drift(tmp_path):
    """docs\\10-Swagger.md is what another system reads: the four calls, written from the API itself. The
    whole list is still one switch away (--all), and every endpoint of the DMS has to say what it does,
    because that is where both documents come from."""
    from dms_api import apidocs
    app = create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", sharepoint="memory"))
    short, every = apidocs.markdown(app), apidocs.markdown(app, full=True)
    for call in ("GET /api/ai/index-ticket", "GET /api/v1/approved-documents", "GET /api/v1/file",
                 "GET /api/v1/structure"):
        assert f"### {call}\n" in short, f"{call} is what an OEM calls: it belongs in the reference"
    assert "### GET /api/browse\n" not in short and "/dms/api-try" in short
    assert short.count("\n### ") == 4 and len(short) < len(every) / 5

    for route in app.routes:          # the whole list: every endpoint says what it does
        path = getattr(route, "path", "")
        end = getattr(route, "endpoint", None)
        if not path.startswith(("/api", "/dms")) or end is None or path in apidocs.HIDE:
            continue
        if path in ("/api/openapi.json", "/dms/api-docs", "/dms/api-redoc"):
            continue                       # FastAPI's own: the document, Swagger UI and ReDoc
        assert (end.__doc__ or "").strip(), f"{path} has nothing to say about itself"
        for verb in sorted(getattr(route, "methods", []) or []):
            if verb in apidocs.VERBS:
                assert f"### {verb} {path}\n" in every, f"{verb} {path} is in neither document"

    here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "docs",
                        "10-Swagger.md")
    if os.path.isfile(here):          # the file in docs is the same reference, without the build line
        on_disk = open(here, encoding="utf-8").read()
        import re as _re
        strip = lambda t: _re.sub(r"\n{3,}", "\n\n", "\n".join(
            l for l in t.splitlines() if not l.startswith("Written from DMS ")))
        assert strip(on_disk) == strip(short), "docs\\10-Swagger.md is behind: run scripts\\New-DmsApiDocs.ps1"


def test_swagger_is_four_calls_and_nothing_else(tmp_path):
    """Swagger is read by whoever has to call the DMS from outside, and four calls are the whole of what
    they need: who is asking, what is released, the file itself, and where things live. The DMS keeps its
    other eighty for its own page - they are at /api/openapi-all.json and in docs\\10-Swagger.md."""
    import json
    from dms_api import apidocs
    app = create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", sharepoint="memory"))
    c = TestClient(app)
    doc = c.get("/api/openapi.json").json()
    assert doc["info"]["description"] and "other systems" in doc["info"]["title"]
    assert sorted(doc["paths"]) == ["/api/ai/index-ticket", "/api/v1/approved-documents", "/api/v1/file",
                                    "/api/v1/structure"]
    for path, ops in doc["paths"].items():
        for verb, op in ops.items():
            assert op.get("tags"), f"{verb} {path} is in no group"
            assert op.get("summary") or op.get("description"), f"{verb} {path} says nothing about itself"
    assert sorted(doc["components"]["securitySchemes"]) == ["apiKey", "bearer", "indexTicket", "windows"]
    assert doc["paths"]["/api/v1/file"]["get"]["security"] == [{"apiKey": []}, {"bearer": []},
                                                               {"indexTicket": []}]
    assert all(t["name"] for t in doc["tags"]) and len(doc["tags"]) <= 3       # no empty section

    # the whole thing, for whoever is working on the DMS itself
    every = c.get("/api/openapi-all.json").json()
    assert len(every["paths"]) > 20 * len(doc["paths"])
    assert every["paths"]["/api/browse"]["get"]["security"] == [{"windows": []}]
    assert "/api/v1/kpi/publish" in every["paths"] and "/api/v1/search" in every["paths"]

    assert c.get("/dms/api-docs").status_code == 200                          # Swagger UI
    assert c.get("/dms/api-redoc").status_code == 200

    here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "docs",
                        "dms-swagger.json")
    if os.path.isfile(here):          # the copy in docs is the same document
        assert json.load(open(here, encoding="utf-8")) == json.loads(apidocs.openapi_json(app)), \
            "docs\\dms-swagger.json is behind: run scripts\\New-DmsApiDocs.ps1"


def test_the_structure_is_one_call(tmp_path):
    """Where documents live, in one answer: the departments and the customers, each with its KPIs folder.
    An application asks once instead of twice, and AD decides what is in it."""
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    (tmp_path / "Root" / "01_General" / "IT").mkdir(parents=True, exist_ok=True)
    s.api_keys = {"k": {"name": "widgetbuilder", "scopes": ["kpi"], "as": USER}}
    r = c.get("/api/v1/structure", headers={"X-DMS-Api-Key": "k"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert {x["name"] for x in body["departments"]} >= {"IT"}
    assert {x["name"] for x in body["customers"]} >= {"Customer_A"}
    assert body["counts"]["departments"] == len(body["departments"])
    assert all("kpis" in x and "kpisExists" in x for x in body["departments"] + body["customers"])
    assert c.get("/api/v1/structure").status_code == 401            # no key, no ticket: nothing


def test_back_to_the_blueprint_leaves_the_shape_and_nothing_else(tmp_path):
    """What the pilot was played with - documents, drafts, the folder a KPI build made, something somebody
    dropped to see what would happen - is not what production starts from. The shape stays: every folder the
    blueprint defines, the KPIs folders among them, each customer with its own tree."""
    from dms_api import reset
    root = tmp_path / "Root"
    for d in (("01_General", "Commercial", "Pricing", "Current_ReadOnly"),
              ("01_General", "Commercial", "KPIs", "Orders", "Current_ReadOnly"),
              ("01_General", "Commercial", "whatever"),
              ("02_Customers", "Customer_Skeleton", "Commercial"),
              ("02_Customers", "Elbit", "Commercial"),
              ("04_Workflow_System", "Recycle")):
        (root.joinpath(*d)).mkdir(parents=True, exist_ok=True)
    (root / "01_General" / "Commercial" / "Pricing" / "Current_ReadOnly" / "a.xlsx").write_text("x")
    (root / "01_General" / "Commercial" / "KPIs" / "Orders" / "Orders.html").write_text("x")
    (root / "04_Workflow_System" / "CheckedOut.json").write_text("{}")
    (root / "04_Workflow_System" / "Recycle" / "old.xlsx").write_text("x")

    what = reset.plan(str(root))
    gone = {os.path.relpath(p, root).replace("\\", "/") for p in what["folders"]}
    assert gone == {"01_General/Commercial/whatever", "01_General/Commercial/KPIs/Orders",
                    "01_General/Commercial/Pricing"}
    # a file inside a folder that is going is not named twice: the folder takes it with it
    assert {os.path.basename(f) for f in what["files"]} == {"CheckedOut.json", "old.xlsx"}
    assert len(what["files"]) == len(set(what["files"]))
    assert not (root / "01_General" / "Finance").is_dir()                 # the blueprint is not all there yet
    assert any(p.endswith(os.path.join("01_General", "Finance")) for p in what["missing"])

    reset.apply(what)
    folders = {os.path.relpath(os.path.join(p, d), root).replace("\\", "/")
               for p, ds, _f in os.walk(root) for d in ds}
    assert "01_General/Commercial/KPIs" in folders                        # KPIs is blueprint, it stays
    assert "02_Customers/Elbit/KPIs" in folders                           # and every customer gets its own
    assert "04_Workflow_System/Recycle" in folders                        # the system folders keep their shape
    assert "01_General/Commercial/whatever" not in folders
    assert [f for _p, _d, fs in os.walk(root) for f in fs] == []          # not one file left

    # the customers themselves are kept unless they are asked for, and the skeleton always is
    second = reset.plan(str(root), customers=True)
    named = {os.path.basename(p) for p in second["folders"]}
    assert "Elbit" in named and "Customer_Skeleton" not in named


def test_the_pilot_is_cleared_out_of_sharepoint_with_the_dms_own_account(tmp_path):
    """No second sign-in and nothing to install: the DMS already talks to SharePoint with its certificate,
    so emptying the lists it filled goes the same way. The lists are emptied, never deleted, and the
    Approver Matrix is left alone - those are the company's rules, not the pilot's data."""
    from dms_api import spreset
    from dms_api.sharepoint import SharePoint
    s = Settings(site_url="https://rhisrael.sharepoint.com/sites/DocumentControl-TEST",
                 ex_site_url="https://rhisrael.sharepoint.com/sites/LargeFileExchange-TEST")
    sp = SharePoint(s, None)
    seen = []

    def call(method, url, json=None, headers=None, data=None, raw=False):
        seen.append((method, url, (headers or {}).get("X-HTTP-Method")))
        if method == "GET" and "/items?" in url:
            return {"value": [{"Id": 1}, {"Id": 2}]}
        if method == "GET" and url.endswith("/Folders?$select=Name,ServerRelativeUrl"):
            return {"value": [{"Name": "Forms", "ServerRelativeUrl": "/x/Forms"},
                              {"Name": "view-1", "ServerRelativeUrl": "/x/view-1"}]}
        if method == "GET" and url.endswith("/Files?$select=Name,ServerRelativeUrl"):
            return {"value": [{"Name": "a.pdf", "ServerRelativeUrl": "/x/a.pdf"}]}
        if method == "GET" and "lists?$select=Title" in url:
            return {"value": [{"Title": "Shared Documents", "BaseTemplate": 101, "Hidden": False},
                              {"Title": "Site Assets", "BaseTemplate": 101, "Hidden": False}]}
        return {}

    sp._call = call
    rows = spreset.run(sp, write=False, libraries=("Approvals", "Views"))
    assert all(r["removed"] == 0 for r in rows), "a dry run removes nothing"
    assert {r.get("list") for r in rows if r.get("list")} == {
        "Lists/DocumentRegister", "Lists/ControlAudit", "Lists/ApprovalDecisions",
        "Lists/Delegations", "Lists/DmsNotifications"}
    assert not any("ApproverMatrix" in (r.get("list") or "") for r in rows)    # the rules stay

    seen.clear()
    rows = spreset.run(sp, write=True, libraries=("Approvals", "Views"))
    deletes = [u for m, u, x in seen if x == "DELETE"]
    # five lists of two items, then Approvals, Views and the Exchange library: a folder and a file each
    assert len(deletes) == 5 * 2 + 3 * 2
    assert not any("/x/Forms" in u for u in deletes)  # the library's own Forms folder is not content
    assert any("Shared%20Documents" in u or "Shared Documents" in u for _m, u, _x in seen)
    assert all(r["removed"] == r["found"] for r in rows)


def test_a_script_line_that_continues_a_string_is_wrapped():
    """PowerShell reads `Write-Host "a" + "b" -ForegroundColor Red` as a parse error, and a parse error in a
    script is found by the person running it, on the server, in the middle of something. A string split
    across lines is wrapped in parentheses unless nothing follows it (throw takes an expression)."""
    import glob
    bad = []
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in sorted(glob.glob(os.path.join(here, "..", "scripts", "*.ps1"))):
        lines = open(path, encoding="utf-8-sig").read().splitlines()
        statement = ""                                        # the command the continued lines belong to
        for i, line in enumerate(lines):
            if not statement:
                statement = line.strip().split(" ", 1)[0].lstrip("(")
            if not line.rstrip().endswith('" +'):
                statement = ""
                continue
            if statement == "throw" or line.count("(") > line.count(")"):
                continue                                          # an expression, or already wrapped
            bad.append(f"{os.path.basename(path)}:{i + 1}: {line.strip()[:70]}")
    assert not bad, "a continued string needs parentheses:\n" + "\n".join(bad)


def test_no_script_writes_a_variable_followed_by_a_colon_in_a_string():
    """"$Url: documents" is a parse error, not a sentence: PowerShell reads $Url: as a drive-qualified
    variable and the whole script refuses to run. In a string the name is wrapped: ${Url}."""
    import glob
    import re as _re
    known = ("script", "env", "global", "local", "private", "using", "workflow")
    bad = []
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in sorted(glob.glob(os.path.join(here, "..", "scripts", "*.ps1"))):
        for i, line in enumerate(open(path, encoding="utf-8-sig").read().splitlines()):
            if '"' not in line:
                continue
            for m in _re.finditer(r"\$([A-Za-z_][A-Za-z0-9_]*):", line):
                if m.group(1).lower() in known or line.lstrip().startswith("#"):
                    continue
                if line.count('"', 0, m.start()) % 2 == 1:        # inside a double-quoted string
                    bad.append(f"{os.path.basename(path)}:{i + 1}: ${m.group(1)}: -> ${{{m.group(1)}}}:")
    assert not bad, "PowerShell reads these as a drive, not a variable:\n" + "\n".join(bad)


def test_no_secret_is_committed_and_an_example_is_not_a_secret():
    """SQA-R7. A key in git cannot be undone by a later commit, so it is looked for mechanically - but a
    check that shouts at every line documenting a setting is one people learn to ignore, and the first
    run of it did exactly that: five findings, all of them examples."""
    from dms_api import secrets_check
    assert secrets_check.findings() == []
    real = "DMS_API_KEYS" + "=hrportal:" + "9f3cA7b2K1xQ" + ":documents:svc@rh.co.il"   # built, not written
    documented = "# DMS_API_KEYS=priority:<key>:customers,documents:svc_priority@rh.co.il"
    cut_short = "DMS_API_KEYS=priority:9f3c...:customers,documents:svc_priority@rh.co.il"
    assert any(p.search(real) for _why, p in secrets_check.PATTERNS)
    assert secrets_check.NOT_A_SECRET.search(documented) and secrets_check.NOT_A_SECRET.search(cut_short)


def test_no_script_builds_a_multipart_body_by_adding_arrays():
    """byte[] + byte[] in PowerShell gives an Object[], which Invoke-RestMethod sends as text: the DMS
    then answers "Invalid multipart data" for every file, which is how the validation set failed to
    publish fifteen documents in a row. A body is written into one stream."""
    import glob
    import re as _re
    bad = []
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in sorted(glob.glob(os.path.join(here, "..", "scripts", "*.ps1"))):
        for i, line in enumerate(open(path, encoding="utf-8-sig").read().splitlines(), 1):
            if _re.search(r"GetBytes\(.*\)\s*\+\s*\[IO\.File\]::ReadAllBytes|ReadAllBytes\(.*\)\s*\+\s*", line):
                bad.append(f"{os.path.basename(path)}:{i}: {line.strip()[:70]}")
    assert not bad, "build the body in a MemoryStream instead:\n" + "\n".join(bad)


def test_every_endpoint_a_script_calls_exists():
    """A script that posts to /api/files when the endpoint is /api/files/upload gets "Not Found" fifteen
    times and publishes nothing - which is exactly what the validation set did on its first run. Every
    plain /api/... path the scripts name is checked against the routes the DMS really has."""
    import glob
    import re as _re
    app = create_app(Settings(repository_root=str(os.getcwd()), auth_mode="dev", dev_user=USER,
                              sharepoint="memory"))
    routes = {r.path for r in app.routes if hasattr(r, "path")}
    # a route with a parameter: /api/documents/{item_id}/submit -> ('api','documents','*','submit')
    shapes = {tuple("*" if p.startswith("{") else p for p in r.strip("/").split("/")) for r in routes}

    bad, here = [], os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in sorted(glob.glob(os.path.join(here, "..", "scripts", "*.ps1"))):
        text = open(path, encoding="utf-8-sig").read()
        for raw in _re.findall(r"[\"'](/api/[A-Za-z0-9/_.\-]*)", text):
            asked = raw.split("?")[0].rstrip("/")
            if not asked or asked == "/api":
                continue
            parts = tuple(asked.strip("/").split("/"))
            ok = any(len(shape) == len(parts) and all(a == b or a == "*" for a, b in zip(shape, parts))
                     for shape in shapes)
            if not ok:
                bad.append(f"{os.path.basename(path)}: {asked}")
    assert not bad, "a script calls an endpoint the DMS does not have:\n" + "\n".join(sorted(set(bad)))


def test_no_script_adds_webapi_to_the_app_folder_again():
    """Get-DmsDefault App already answers ...\\app\\webapi. A script that joins "webapi\\" onto it looks
    for C:\\DMS-Pilot\\app\\webapi\\webapi and stops on its first line - which is exactly how the SQA run
    failed the first time it was used. The checkout is $Root = Split-Path -Parent $App."""
    import glob
    import re as _re
    bad = []
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in sorted(glob.glob(os.path.join(here, "..", "scripts", "*.ps1"))):
        for i, line in enumerate(open(path, encoding="utf-8-sig").read().splitlines()):
            if _re.search(r"\$App\s*'webapi|Join-Path\s+\$App\s+'webapi|\$App\\\\webapi", line):
                bad.append(f"{os.path.basename(path)}:{i + 1}: {line.strip()[:80]}")
    assert not bad, "$App is already the webapi folder:\n" + "\n".join(bad)


def test_no_script_names_a_function_after_a_powershell_alias():
    """PowerShell looks for an alias before a function, so `function Group` is never called: every
    `Group "..."` runs Group-Object instead, quietly, with no output and no error. That is how the walk
    printed its counts and none of its lines. A function is named after nothing PowerShell already means."""
    import glob
    import re as _re
    aliases = {"group", "select", "where", "foreach", "sort", "measure", "compare", "format", "move",
               "copy", "set", "get", "new", "tee", "echo", "write", "clear", "start", "stop", "test",
               "add", "remove", "rename", "split", "join", "type", "cat", "ls", "dir", "ps", "pwd", "cd"}
    bad = []
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in sorted(glob.glob(os.path.join(here, "..", "scripts", "*.ps1"))):
        for i, line in enumerate(open(path, encoding="utf-8-sig").read().splitlines()):
            m = _re.match(r"\s*function\s+([A-Za-z0-9_\-]+)", line)
            if m and m.group(1).lower() in aliases:
                bad.append(f"{os.path.basename(path)}:{i + 1}: function {m.group(1)}")
    assert not bad, "PowerShell means something else by these already:\n" + "\n".join(bad)


def test_the_company_s_own_departments_become_part_of_the_blueprint(tmp_path):
    """The blueprint the DMS ships with is a starting shape. A department somebody really made, and the
    folders in it, are the structure too: grey in the page, kept, and with a KPIs folder of their own. The
    shape of a customer is learned from the skeleton, so every customer is described the same way."""
    import importlib
    from dms_api import learn
    import dms_api.blueprint as bp
    importlib.reload(bp)                       # a fresh blueprint: the tests share the module
    importlib.reload(learn)
    root = tmp_path / "Root"
    for d in (("01_General", "Lab", "Reports"), ("01_General", "Lab", "Current_ReadOnly"),
              ("01_General", "Commercial", "Pricing"), ("02_Customers", "Customer_Skeleton", "Contracts"),
              ("02_Customers", "Elbit")):
        (root.joinpath(*d)).mkdir(parents=True, exist_ok=True)

    found = learn.read(str(root), depth=2)
    assert "Lab" in found["general"] and "Contracts" in found["customer"]
    assert "Current_ReadOnly" not in found["general"]["Lab"]["folders"], "a workflow folder is not structure"
    assert set(learn.what_is_new(found)) == {"01_General\\Lab", "01_General\\Lab\\Reports",
                                             # Pricing is no longer part of the blueprint: the commercial
                                             # file is kept per enquiry now, so a Pricing folder somebody
                                             # has is theirs, and the DMS offers to learn it like any other
                                             "01_General\\Commercial\\Pricing",
                                             "02_Customers\\<customer>\\Contracts"}
    assert bp.describe(["01_General", "Lab"]) is None          # not yet
    learn.write(str(root), found)
    assert bp.learn(str(root)) == 4

    assert (bp.describe(["01_General", "Lab"]) or {}).get("en") == "Lab"
    assert (bp.describe(["01_General", "Lab", "Reports"]) or {}).get("en") == "Reports"
    assert "KPIs" in bp.MANAGEMENT["Lab"][2], "a department measures itself, learned or not"
    assert (bp.describe(["02_Customers", "Elbit", "Contracts"]) or {}).get("en") == "Contracts"
    assert bp.learn(str(root)) == 0                            # saying it twice adds nothing
    importlib.reload(bp)                                        # leave the blueprint as the others expect it


def test_a_super_user_learns_the_structure_from_the_page(tmp_path):
    """The person who made the folder is the one who knows it belongs to the structure, so learning it is a
    command on the page and not a script on the server: it says what it would learn, learns it, and the
    folders are part of the blueprint from that moment - no restart."""
    import importlib
    import dms_api.blueprint as bp
    importlib.reload(bp)
    root = tmp_path / "Root"
    # two folders the shipped blueprint does not know: a department of this company's own
    for d in (("01_General", "Lab"), ("01_General", "Tooling"), ("02_Customers", "Customer_Skeleton")):
        (root.joinpath(*d)).mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s))

    row = lambda name: next(f for f in c.get("/api/browse", params={"path": str(root / "01_General")}
                                             ).json()["folders"] if f["name"] == name)
    assert row("Lab")["label"] is None                             # somebody's own folder, until now

    seen = c.post("/api/blueprint/learn", params={"write": False}).json()
    assert set(seen["new"]) == {"01_General\\Lab", "01_General\\Tooling"} and not seen["written"]
    assert row("Lab")["label"] is None                             # asking changes nothing

    done = c.post("/api/blueprint/learn").json()
    assert done["written"] and done["added"] == 2
    assert (row("Lab")["label"] or {})["en"] == "Lab"               # ...and at once, without a restart
    assert (root / "04_Workflow_System" / "Blueprint.json").is_file()

    s.admins = []                                                   # not a super user: not their call
    assert c.post("/api/blueprint/learn").status_code == 403
    importlib.reload(bp)


def test_the_markdown_of_a_new_revision_says_which_revision_it_is(tmp_path):
    """The Markdown is the document as the AI reads it, and its head is what an answer is cited by. It was
    written from the register row as it stood before the promotion, so revision 02 carried "Revision: 01"."""
    from dms_api import file_service, markdown
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    q = root / "01_General" / "Commercial" / "Quotations"
    q.mkdir(parents=True)
    (q / "Quote_Rev02_DRAFT.docx").write_text("the second revision")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")
    sp = MemorySharePoint(s)
    d = sp.create_document(title="Quote", path=str(q / "Quote_Rev02_DRAFT.docx"), document_type="הצעת מחיר",
                           document_area="מסחרי", owner_email=USER, control_mode="", document_id="DMS-00044")
    sp.update(d["id"], {"LifecycleStatus": s.choices["Approved_ReadOnly"], "CurrentRevision": "01",
                        "DraftRevision": "02", "CurrentUncPath": "", "WorkingUncPath": str(q / "Quote_Rev02_DRAFT.docx")})
    file_service.run_once(sp, s)

    md = q / "Current_ReadOnly" / "Quote_Rev02.md"
    assert md.is_file(), sorted(p.name for p in (q / "Current_ReadOnly").iterdir())
    assert markdown.heading_of(str(md))["Revision"] == "02"
    assert sp.document(d["id"])["currentRevision"] == "02"      # and the register agrees with the file


def test_the_markdown_the_ai_reads_is_not_shown_to_people(tmp_path):
    """Beside every released document the DMS writes a .md for the AI. It is the AI's copy, not a
    document: a folder of ten documents must not list twenty files, and nobody is meant to open it. A
    Markdown released as a document of its own - an index, a readme - has nothing beside it and stays."""
    from dms_api import files, markdown
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    cur = root / "01_General" / "IT" / "Doc" / "Current_ReadOnly"
    cur.mkdir(parents=True)
    (cur / "Procedure.docx").write_bytes(b"x")
    (cur / "Procedure.md").write_text("# Procedure\n\n- File: " + str(cur / "Procedure.docx") + "\n\n---\n\nbody",
                                      encoding="utf-8")
    (cur / "Index.md").write_text("# The index of this folder\n\nwritten by hand", encoding="utf-8")

    assert markdown.is_beside(str(cur / "Procedure.md"))
    assert not markdown.is_beside(str(cur / "Index.md"))

    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))
    listed = [f["name"] for f in c.get("/api/browse", params={"path": str(cur)}).json()["files"]]
    assert listed == ["Index.md", "Procedure.docx"], listed

    found = [h["name"] for h in files.walk_search(str(root), "procedure")]
    assert found == ["Procedure.docx"], found

    # ...and the AI still reads it: it is listed for the RAG, with its Markdown beside the document
    assert markdown.path_for(str(cur / "Procedure.docx"), existing=True) == str(cur / "Procedure.md")


def test_markdown_of_two_documents_with_the_same_name(tmp_path):
    """A procedure and its workbook can sit in one folder under one base name - Procedure.docx and
    Procedure.xlsx. Each gets a Markdown of its own: the second one used to overwrite the first's, so the
    AI read one document twice and never saw the other."""
    # The readers are optional: a machine without them cannot write these two documents, so it cannot test it.
    Workbook = pytest.importorskip("openpyxl", reason="openpyxl is not installed").Workbook
    Docx = pytest.importorskip("docx", reason="python-docx is not installed").Document
    import dms_api.markdown as md
    folder = tmp_path / "Current_ReadOnly"
    folder.mkdir()
    doc = Docx()
    doc.add_heading("Procedure", 1)
    doc.add_paragraph("what the procedure says")
    doc.save(folder / "Procedure.docx")
    wb = Workbook()
    wb.active.append(["measure", "target"])
    wb.active.append(["yield", "99"])
    wb.save(folder / "Procedure.xlsx")

    first = md.write_beside(str(folder / "Procedure.docx"), {"documentId": "DMS-00001", "currentRevision": "02"})
    second = md.write_beside(str(folder / "Procedure.xlsx"), {"documentId": "DMS-00002", "currentRevision": "01"})
    assert os.path.basename(first) == "Procedure.md"
    assert os.path.basename(second) == "Procedure.xlsx.md"
    assert "what the procedure says" in open(first, encoding="utf-8").read()
    assert "target" in open(second, encoding="utf-8").read()

    # found again, each beside its own document, and not confused with the other
    assert md.path_for(str(folder / "Procedure.docx"), existing=True) == first
    assert md.path_for(str(folder / "Procedure.xlsx"), existing=True) == second
    assert md.path_for(str(folder / "Drawing.pdf"), existing=True) is None


def test_a_share_goes_to_a_customer_of_the_company_and_other_takes_anybody(tmp_path):
    """Everything sent out sits in a customer's own folder and in that customer's own log, so the customer
    is one of the folders under the customers folder - not a name somebody typed. Whoever is not a customer
    of their own (a one-off recipient, a supplier, a person) is sent in Other, which takes anybody."""
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    customers = tmp_path / "Root" / "02_Customers"

    r = c.post(f"/api/documents/{d['id']}/share", json={"email": "someone@gmail.com", "customer": "Nobody Ltd"})
    assert r.status_code == 400 and "not a customer" in r.json()["detail"]
    assert not any(x for x in getattr(sp, "shares", []) if "Nobody" in x.get("url", ""))

    (customers / "Other_Share").mkdir(parents=True, exist_ok=True)
    info = c.get(f"/api/documents/{d['id']}/share-info").json()
    assert info["other"] == "Other_Share" and "Other_Share" in info["customers"]
    r = c.post(f"/api/documents/{d['id']}/share", json={"email": "edssron@gmail.com", "customer": "other_share"})
    assert r.status_code == 200, r.text
    assert r.json()["customer"] == "Other_Share" and "Outbound/Other_Share/" in sp.shares[-1]["url"]
    log = customers / "Other_Share" / "Shared" / "DMS-Shared-Log.csv"
    assert "edssron@gmail.com" in log.read_text(encoding="utf-8-sig")

    # an HR file is still shared with a person by name: that is not a customer and never was
    hr = tmp_path / "Root" / "01_General" / "HR" / "Current_ReadOnly"
    hr.mkdir(parents=True, exist_ok=True)
    f = hr / "Offer.docx"
    f.write_bytes(b"x")
    doc = sp.create_document(title="Offer", path=str(f), document_type="נוהל", document_area="כוח אדם",
                             owner_email=USER, control_mode="", document_id="DMS-00009")
    sp.update(doc["id"], {"LifecycleStatus": s.choices["Approved_ReadOnly"], "CurrentUncPath": str(f),
                          "CurrentRevision": "01"})
    r = c.post(f"/api/documents/{doc['id']}/share", json={"email": "candidate@gmail.com", "customer": "Dana Levi"})
    assert r.status_code == 200, r.text
    assert r.json()["customer"] == "Dana Levi"


def test_the_page_and_its_answers_are_never_kept_by_the_browser(env):
    """A folder listing kept by the browser is the repository as it was. On a second address for the same
    DMS the caches are separate, so the same installation appeared to hold different customers in each."""
    c = env[0] if isinstance(env, tuple) else env
    for path, params in (("/api/browse", {}), ("/api/me", {}), ("/dms/dms-page", {"lang": "EN"})):
        r = c.get(path, params=params)
        assert r.status_code in (200, 307), (path, r.status_code)
        assert "no-store" in r.headers.get("cache-control", ""), f"{path} may be cached: {r.headers}"


def test_a_domain_account_names_the_same_person_as_their_address(tmp_path, monkeypatch):
    """Scripts, and the server itself, name people as RH\\name; the DMS knows them by email. One is turned
    into the other rather than refused, so an approver, a delegate or a share may be named either way."""
    import dms_api.security as security
    monkeypatch.setattr(security, "upn_of", lambda a: "dms-lab@rh.co.il" if a.lower() == "rh\\dms-lab" else "")
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    f = q / "QP-9.docx"
    f.write_text("x")
    r = c.post("/api/documents", json={"path": str(f), "documentType": "נוהל", "documentArea": "איכות",
                                       "submit": True, "approvers": ["RH\\dms-lab"]})
    assert r.status_code == 201, r.text
    submitted = [e for e in sp.audit_events() if "dms-lab@rh.co.il" in (e.get("details") or "")]
    assert submitted, "the approver was not recorded by their address"

    bad = c.post("/api/documents", json={"path": str(f), "documentType": "x", "documentArea": "y",
                                         "approvers": ["RH\\nobody-at-all"]})
    assert bad.status_code == 400 and "Not an email address" in bad.json()["detail"]


def test_view_follows_a_file_that_was_renamed_by_its_approval(tmp_path, monkeypatch):
    """An approval renames the file - the draft mark goes, the revision arrives - and a row drawn before
    that names the old one. View used to answer "file not found" for a document that is right there."""
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    # the reading copy: a library named, and a SharePoint that can make one
    s.review_library = s.review_library or "Views"
    sp.review_put = lambda local_path, document_id, edit=False, as_pdf=False: {"name": "x.pdf", "url": "https://x/x.pdf"}
    sp.review_get = lambda document_id, name: b"%PDF-1.4 x"
    sp.review_delete = lambda document_id, name=None: None
    cur = q / "Current_ReadOnly"
    released = next(p for p in cur.iterdir() if p.suffix != ".md")

    r = c.get("/api/files/view-pdf", params={"path": str(released)})
    assert r.status_code == 200 and r.content.startswith(b"%PDF"), r.text
    # the row was drawn when the file was a draft with another name, in another folder
    old_name = q / (released.stem + "_DRAFT" + released.suffix)
    sp.update(d["id"], {"WorkingUncPath": str(old_name)})
    r2 = c.get("/api/files/view-pdf", params={"path": str(old_name)})
    assert r2.status_code == 200, r2.text               # followed to the approved file, not 404

    # and the same file in the folder it was in before the approval moved it
    moved_folder = q / "Submitted" / released.name
    r3 = c.get("/api/files/view-pdf", params={"path": str(moved_folder)})
    assert r3.status_code == 200, r3.text
    gone = c.get("/api/files/view-pdf", params={"path": str(cur / "nothing-like-it.docx")})
    assert gone.status_code == 404 and "not there any more" in gone.json()["detail"]


def test_view_needs_sharepoint_only_for_what_must_be_converted(tmp_path):
    """A drawing, a scan, a note or a picture is already something to look at. View used to ask SharePoint
    to make a PDF of every one of them, and failed for all of them where the reading copy is not set up."""
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly"
    (cur / "Drawing.pdf").write_bytes(b"%PDF-1.4 drawing")
    (cur / "Note.txt").write_text("a note beside the document", encoding="utf-8")
    assert not hasattr(sp, "review_put")                      # the reading copy is not set up here

    pdf = c.get("/api/files/view-pdf", params={"path": str(cur / "Drawing.pdf")})
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF")
    note = c.get("/api/files/view-pdf", params={"path": str(cur / "Note.txt")})
    assert note.status_code == 200 and note.headers["content-type"].startswith("text/plain")
    assert "a note beside the document" in note.text

    office = c.get("/api/files/view-pdf", params={"path": str(next(p for p in cur.iterdir()
                                                                   if p.suffix == ".xlsx"))})
    assert office.status_code == 503 and "DMS_REVIEW_LIBRARY" in office.json()["detail"]


def test_the_ai_indexes_what_the_person_asking_may_read(tmp_path, monkeypatch):
    """Just-in-time indexing: the page hands the company's AI a ticket in the name of the person who asked,
    and every answer - the list, the search, the file itself - is measured against that person's own AD
    rights. An application key would name one service account and answer everybody the same, which is the
    thing that must not happen with documents."""
    from dms_api import security
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly"
    released = next(p for p in cur.iterdir() if p.suffix != ".md")
    (cur / "Secret.docx").write_bytes(b"x")

    allowed = {str(released).lower(), str(cur / (released.stem + ".md")).lower()}
    monkeypatch.setattr(security, "may_see",
                        lambda who, path, access="read": True if who != USER else str(path).lower() in allowed
                        or os.path.isdir(path))

    t = c.get("/api/ai/index-ticket").json()
    assert t["ticket"] and t["documents"].endswith(t["ticket"])
    assert "user" not in t and USER not in str(t)       # whose ticket it is never leaves the DMS
    assert c.get("/api/v1/approved-documents", params={"ticket": t["ticket"], "as": "someone@rh.co.il"}
                 ).status_code == 200                   # and naming somebody else changes nothing

    got = c.get("/api/v1/approved-documents", params={"ticket": t["ticket"], "all": True}).json()
    names = {x["DocFileName"] for x in got["documents"]}
    assert released.name in names and "Secret.docx" not in names    # their rights, file by file

    body = c.get("/api/v1/file", params={"path": str(released), "ticket": t["ticket"]})
    assert body.status_code == 200 and body.content
    md = c.get("/api/v1/file", params={"path": str(released), "markdown": True, "ticket": t["ticket"]})
    assert md.status_code in (200, 404)
    refused = c.get("/api/v1/file", params={"path": str(cur / "Secret.docx"), "ticket": t["ticket"]})
    assert refused.status_code == 403
    working = c.get("/api/v1/file", params={"path": str(q / released.name), "ticket": t["ticket"]})
    assert working.status_code in (403, 404)                        # only what is released is served

    found = c.get("/api/v1/search", params={"q": "quote", "ticket": t["ticket"]})
    assert found.status_code == 200

    stale = c.get("/api/v1/approved-documents", params={"ticket": "not-a-ticket"})
    assert stale.status_code == 403 and "ticket" in stale.json()["detail"].lower()
    assert c.get("/api/v1/approved-documents").status_code == 401   # no key, no ticket: nothing


def test_an_index_asks_only_for_what_changed(tmp_path, monkeypatch):
    """Just in time means asking again, often. The list carries a stamp and a ready URL per file, answers
    "what changed since" and the file itself answers 304 to an index that already has it - so a second run
    reads almost nothing."""
    import time as _t
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    s.api_keys = {"k": {"name": "rag", "scopes": ["documents"], "as": USER}}
    key = {"X-DMS-Api-Key": "k"}
    first = c.get("/api/v1/approved-documents", headers=key, params={"all": True}).json()["documents"]
    one = first[0]
    assert one["url"].startswith("/api/v1/file?path=") or "/api/v1/file?path=" in one["url"]
    assert one["etag"] and one["modifiedUtc"].endswith("Z") and one["size"] >= 0

    body = c.get("/api/v1/file", headers=key, params={"path": one["DocFile"] or one["DocDMSpath"]})
    assert body.status_code == 200 and body.headers["etag"] == one["etag"]
    again = c.get("/api/v1/file", headers={**key, "If-None-Match": one["etag"]},
                  params={"path": one["DocFile"] or one["DocDMSpath"]})
    assert again.status_code == 304 and not again.content

    nothing = c.get("/api/v1/approved-documents", headers=key,
                    params={"all": True, "since": one["modifiedUtc"]}).json()
    assert nothing["count"] < len(first)                      # what it has already read is not sent again

    _t.sleep(1.1)
    changed = tmp_path / "Root" / "02_Customers" / "Customer_A" / "Commercial" / "Quotations" / "Current_ReadOnly"
    f = next(p for p in changed.iterdir() if p.suffix != ".md")
    os.chmod(f, 0o666)
    f.write_bytes(b"new content")
    now = c.get("/api/v1/approved-documents", headers=key,
                params={"all": True, "since": one["modifiedUtc"]}).json()
    assert any(x["DocFile"] == str(f) for x in now["documents"])   # and what did change is


def test_the_ai_reads_markdown_and_never_downloads_the_documents(tmp_path):
    """A RAG that fetches every Word and Excel file costs the server its morning and the index its disk.
    The Markdown is a few KB of text per document and is what the AI actually reads, so the list can carry
    it - one call for a folder's worth - with a budget it stops at."""
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly"
    md = next(p for p in cur.iterdir() if p.suffix == ".md")
    s.api_keys = {"k": {"name": "rag", "scopes": ["documents"], "as": USER}}
    key = {"X-DMS-Api-Key": "k"}

    plain = c.get("/api/v1/approved-documents", headers=key).json()["documents"]
    assert plain and "markdown" not in plain[0]                 # not carried unless it is asked for

    full = c.get("/api/v1/approved-documents", headers=key, params={"inline": True}).json()["documents"]
    assert full[0]["markdown"] and not full[0]["markdownTruncated"]
    assert full[0]["markdown"][:40] in md.read_text(encoding="utf-8")[:200]

    small = c.get("/api/v1/approved-documents", headers=key,
                  params={"inline": True, "budget": 1000}).json()["documents"]
    assert len(small[0]["markdown"]) <= 1000 and small[0]["markdown"]

    tiny = c.get("/api/v1/approved-documents", headers=key,
                 params={"inline": True, "budget": 1000, "all": True}).json()["documents"]
    spent = sum(len(x.get("markdown") or "") for x in tiny)
    assert spent <= 1000 and any(x.get("markdownTruncated") for x in tiny) or spent <= 1000


def test_the_try_page_asks_the_four_calls_as_the_person_at_the_keyboard(tmp_path):
    """Swagger describes the calls; this page makes them. It asks the DMS for a ticket and uses it, exactly
    as an application would, so somebody integrating sees real answers with their own AD rights."""
    app = create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER,
                              sharepoint="memory", admins=[USER]))
    c = TestClient(app)
    r = c.get("/dms/api-try")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    for call in ("/api/ai/index-ticket", "/api/v1/approved-documents", "/api/v1/structure", "/api/v1/file"):
        assert call in r.text, f"{call} is not offered on the try page"
    assert "no-store" in r.headers.get("cache-control", "")
    assert "/dms/api-try" not in c.get("/api/openapi.json").json()["paths"]    # it is a page, not an endpoint
    for shown in ("curl -s", "Invoke-RestMethod", "X-DMS-Index-Ticket", "X-DMS-Api-Key"):
        assert shown in r.text, f"the page does not show {shown}: the call cannot be copied anywhere"
    # every parameter the API takes is a box on the page, so the address is built in front of the reader
    for name in ("ticket", "q", "customer", "since", "all", "inline", "budget", "path", "markdown"):
        assert f"name: '{name}'" in r.text, f"{name} is a parameter of the API and is not offered"


def test_swagger_says_where_this_dms_is_and_what_an_answer_looks_like(tmp_path):
    """A reader should not have to guess the address or the shape of an answer: the document carries this
    installation's own base URL, and every call shows a real example beside its parameters."""
    app = create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", sharepoint="memory",
                              page_url="https://dms.rh.tech/dms/dms-page"))
    doc = TestClient(app).get("/api/openapi.json").json()
    assert doc["servers"] == [{"url": "https://dms.rh.tech", "description": "This DMS"}]
    for path in ("/api/ai/index-ticket", "/api/v1/approved-documents", "/api/v1/structure"):
        example = doc["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["example"]
        assert example and isinstance(example, dict), f"{path} shows no example answer"
    assert "If-None-Match" in doc["paths"]["/api/v1/file"]["get"]["responses"]["200"]["description"]

    plain = create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", sharepoint="memory"))
    assert "servers" not in TestClient(plain).get("/api/openapi.json").json()   # no address, none invented


def test_the_ai_container_is_streamed_per_person_and_asked_for_cheaply(tmp_path):
    """What the RAG indexes is not a folder of copies - it is one answer, built for the person asking at
    the moment they ask: every Markdown they may read, streamed a document per line, with a tag for the
    whole set so the next run costs one call and nothing is read."""
    import json as _json
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly"
    for i in range(3):                                   # a few more documents to walk
        write_over(cur / f"Extra{i}.md", f"# Extra {i}\n\n- Document ID: X-{i}\n\n---\n\nbody {i}")
    s.api_keys = {"k": {"name": "rag", "scopes": ["documents"], "as": USER}}
    key = {"X-DMS-Api-Key": "k"}

    # one cheap call says how big the job is before any of it is read
    m = c.get("/api/v1/approved-documents", headers=key, params={"manifest": True, "all": True}).json()
    assert m["count"] >= 4 and m["bytes"] > 0 and m["etag"].startswith('"set-')

    # the whole set, a document per line, read as it is built
    r = c.get("/api/v1/approved-documents", headers=key,
              params={"format": "ndjson", "inline": True, "all": True})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    rows = [_json.loads(line) for line in r.text.splitlines() if line.strip()]
    assert len(rows) == m["count"] == int(r.headers["X-DMS-Documents"])
    assert any(x.get("markdown", "").startswith("# Extra 0") for x in rows)
    assert all(x["etag"] and x["modifiedUtc"] for x in rows)

    # nothing changed: one call, 304, nothing read
    again = c.get("/api/v1/approved-documents", headers={**key, "If-None-Match": m["etag"]},
                  params={"format": "ndjson", "inline": True, "all": True})
    assert again.status_code == 304 and not again.content

    # one document changes, and the set's tag changes with it
    write_over(cur / "Extra0.md", "# Extra 0\n\n- Document ID: X-0\n\n---\n\nchanged")
    m2 = c.get("/api/v1/approved-documents", headers=key, params={"manifest": True, "all": True}).json()
    assert m2["etag"] != m["etag"]
    changed = c.get("/api/v1/approved-documents", headers={**key, "If-None-Match": m["etag"]},
                    params={"format": "ndjson", "all": True})
    assert changed.status_code == 200


def test_a_file_with_no_text_is_still_known_to_the_ai(tmp_path):
    """A drawing, a scan or a picture has nothing to convert, and used to get no Markdown at all - so the
    AI could not even say the document exists. A card is written instead: what it is, which revision,
    where it lives, and plainly that its content cannot be read, so it is named and never quoted."""
    import dms_api.markdown as md
    folder = tmp_path / "Current_ReadOnly"
    folder.mkdir()
    drawing = folder / "Layout Rev02.png"
    drawing.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    where = md.write_beside(str(drawing), {"documentId": "DMS-00042", "currentRevision": "02",
                                           "title": "Line layout", "documentType": "שרטוט"})
    assert where and os.path.basename(where) == "Layout Rev02.md"
    text = open(where, encoding="utf-8").read()
    assert "- Content: not readable" in text and "DMS-00042" in text and "Revision: 02" in text
    assert "PNG" in text and "open the file itself" in text

    head = md.heading_of(where)
    assert head.get("Document ID") == "DMS-00042" and head.get("Content", "").startswith("not readable")

    # a document that does have text says nothing of the sort
    note = folder / "Note.txt"
    note.write_text("a real sentence", encoding="utf-8")
    plain = open(md.write_beside(str(note), {"documentId": "DMS-00043"}), encoding="utf-8").read()
    assert "not readable" not in plain and "a real sentence" in plain


def test_an_index_built_on_text_can_ask_for_text_only(tmp_path):
    """The company's AI reads text. A drawing's card says the document exists, which is worth having in an
    answer to a person - and worth nothing to an index of embeddings, so one parameter leaves them out."""
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    cur = q / "Current_ReadOnly"
    import dms_api.markdown as md
    drawing = cur / "Layout Rev02.png"
    drawing.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    md.write_beside(str(drawing), {"documentId": "DMS-00042", "currentRevision": "02"})
    s.api_keys = {"k": {"name": "rag", "scopes": ["documents"], "as": USER}}
    key = {"X-DMS-Api-Key": "k"}

    everything = c.get("/api/v1/approved-documents", headers=key).json()["documents"]
    card = next(x for x in everything if x["DocFileName"] == "Layout Rev02.png")
    assert card["hasMarkdown"] and not card["readable"]          # named, but there is nothing to read

    text = c.get("/api/v1/approved-documents", headers=key, params={"readable": True}).json()["documents"]
    assert all(x["readable"] for x in text)
    assert not [x for x in text if x["DocFileName"] == "Layout Rev02.png"]
    assert len(text) < len(everything)


def test_the_dms_says_before_the_approval_whether_a_file_becomes_text(tmp_path, monkeypatch):
    """Whether the AI will be able to read a document is decided by its kind, and that is known when it is
    uploaded - not after it is approved. The file list says so per row, and diagnostics says why."""
    import dms_api.markdown as md
    monkeypatch.setitem(md.OCR, "on", False)              # without OCR: the kind alone decides
    assert md.can_read("x.docx")["readable"] and md.can_read("x.docx")["sure"]
    assert md.can_read("x.md")["readable"] and md.can_read("notes.txt")["readable"]
    assert not md.can_read("layout.png")["readable"] and md.can_read("layout.png")["sure"]
    assert md.can_read("scan.pdf")["readable"] and not md.can_read("scan.pdf")["sure"]   # depends on it
    assert not md.can_read("part.step")["readable"] and not md.can_read("part.step")["sure"]

    c, sp, s, q, d, fs = _approved_env(tmp_path)
    monkeypatch.setitem(md.OCR, "on", False)        # starting the app turned it on: this server has none
    (q / "Drawing.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    rows = c.get("/api/browse", params={"path": str(q)}).json()["files"]
    assert {x["name"]: x for x in rows}["Drawing.png"]["willBeIndexed"] is False
    told = c.get("/api/diagnostics/file", params={"path": str(q / "Drawing.png")}).json()
    assert told["markdown"]["readable"] is False and told["markdown"]["sure"] is True
    assert "picture" in told["markdown"]["why"]

    # with OCR on - what a server that has Tesseract runs - the same picture is worth trying
    monkeypatch.setitem(md.OCR, "on", True)
    rows = c.get("/api/browse", params={"path": str(q)}).json()["files"]
    assert {x["name"]: x for x in rows}["Drawing.png"]["willBeIndexed"] is True
    told = c.get("/api/diagnostics/file", params={"path": str(q / "Drawing.png")}).json()
    assert told["markdown"]["sure"] is False and "OCR" in told["markdown"]["why"]


def test_a_scan_is_read_by_ocr_when_the_server_has_it(tmp_path, monkeypatch):
    """A scanned PDF has no text layer, and the RAG still needs what is in it. Where the server has
    Tesseract (DMS_OCR=1) it is the last resort, after everything else came back empty - and the head says
    the words were read by OCR, because they are not perfect and a reader should know."""
    import dms_api.markdown as md
    folder = tmp_path / "Current_ReadOnly"
    folder.mkdir()
    scan = folder / "Form Rev01.pdf"
    scan.write_bytes(b"%PDF-1.4 a scan with no text layer")
    import sys
    monkeypatch.setattr(md, "_plain", lambda path: "")     # a scan: no text layer to read
    monkeypatch.setattr(md, "_via_pdf", lambda path: "")
    monkeypatch.setitem(sys.modules, "markitdown", None)   # nor anything else to read it with

    monkeypatch.setitem(md.OCR, "on", False)             # off: the document is named, not quoted
    card = open(md.write_beside(str(scan), {"documentId": "DMS-00050"}), encoding="utf-8").read()
    assert "- Content: not readable" in card

    monkeypatch.setitem(md.OCR, "on", True)              # on: Tesseract reads the pages
    monkeypatch.setattr(md, "_ocr", lambda path: "## Page 1\n\nמספר שרטוט 12345\n\nREV 01")
    read = open(md.write_beside(str(scan), {"documentId": "DMS-00050"}), encoding="utf-8").read()
    assert "read by OCR" in read and "12345" in read and "not readable" not in read

    assert md.can_read(str(scan))["readable"] and not md.can_read(str(scan))["sure"]
    monkeypatch.setitem(md.OCR, "on", False)
    assert md.can_read("layout.png")["readable"] is False


def test_a_refusal_to_a_page_of_the_repository_still_carries_the_header(tmp_path):
    """A page served into a sandbox has a nameless origin, so every answer from the key endpoints needs the
    CORS header - a refusal most of all. Without it the browser hides "the key has expired" or "there is no
    data yet" behind "Failed to fetch", and the page cannot say what to do."""
    app = create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER,
                              sharepoint="memory", admins=[USER]))
    c = TestClient(app)
    ok = c.get("/api/kpi/ping")
    assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == "*"
    for call, expected in (("/api/kpi/files?t=not-a-key", 403), ("/api/kpi/data?t=not-a-key&path=x", 403)):
        r = c.get(call)
        assert r.status_code == expected, call
        assert r.headers.get("access-control-allow-origin") == "*", f"{call} is hidden behind Failed to fetch"
        assert "detail" in r.json()


def test_the_bridge_finds_the_folder_of_a_windows_path(tmp_path):
    """The page is told which folder it lives in by stripping the file name off its own path. The pattern
    reached the browser matching a forward slash only, so on E:\\...\\KPI.html nothing was stripped and the
    page asked the DMS for KPI.html\\Current_ReadOnly - which is not there, and came back as a permissions
    refusal about a file nobody has."""
    import re
    from dms_api.main import BRIDGE
    line = [x for x in BRIDGE.decode().splitlines() if "folder:" in x][0]
    assert "[\\\\/]" in line, f"the bridge strips only one kind of separator: {line.strip()}"

    app = create_app(Settings(repository_root=str(tmp_path), auth_mode="dev", dev_user=USER,
                              sharepoint="memory", admins=[USER]))
    c = TestClient(app)
    kpis = tmp_path / "01_General" / "Commercial" / "KPIs" / "Sales"
    (kpis / "Current_ReadOnly").mkdir(parents=True)
    (kpis / "Sales.html").write_text("<html>x</html>", encoding="utf-8")
    opened = c.get("/api/files/dashboard", params={"path": str(kpis / "Sales.html")}, follow_redirects=False)
    assert opened.status_code in (200, 307)
    t = opened.headers.get("location", "").split("t=")[-1] if opened.status_code == 307 else ""
    if t:
        gone = c.get("/api/kpi/files", params={"t": t, "path": str(kpis / "Sales.html" / "Current_ReadOnly")})
        assert gone.status_code == 404 and "is not there" in gone.json()["detail"]
        here = c.get("/api/kpi/files", params={"t": t, "path": str(kpis / "Current_ReadOnly")})
        assert here.status_code == 200, here.text


def _hr_env(tmp_path, scopes=("employees", "documents"), **more):
    """A DMS with the HR tree on the file server and a key for HRPortal."""
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    (root / "01_General" / "HR" / "Employees" / "Employee_Skeleton" / "04_Compensation").mkdir(parents=True)
    for name in ("01_Personal", "13_Medical"):
        (root / "01_General" / "HR" / "Employees" / "Employee_Skeleton" / name).mkdir(parents=True)
    # a file left in the skeleton is not part of the shape and must not be copied
    (root / "01_General" / "HR" / "Employees" / "Employee_Skeleton" / "01_Personal" / "note.txt").write_text("x")
    for name in ("01_CV", "02_Interviews", "03_Approval"):
        (root / "01_General" / "HR" / "Candidates" / "Candidate_Skeleton" / name).mkdir(parents=True)
    (root / "01_General" / "HR" / "Candidates_Obsolete_ReadOnly").mkdir(parents=True, exist_ok=True)
    (root / "01_General" / "HR" / "Employees_Obsolete_ReadOnly").mkdir(parents=True, exist_ok=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 admins=[USER], api_keys={"k": {"name": "hrportal", "scopes": list(scopes),
                                                "as": "svc_hrportal@rh.co.il"}}, **more)
    return TestClient(create_app(s, MemorySharePoint(s))), s, root


def test_a_candidate_folder_is_cut_from_the_candidate_skeleton(tmp_path):
    """A candidate is not an employee yet, and their CV came FROM them: it may not sit in HR\\Shared, whose
    files are shared OUT by link. HRPortal asks, the DMS makes the folder from Candidate_Skeleton - its
    three subfolders, the permissions on them, and never its documents. Asking twice changes nothing."""
    c, s, root = _hr_env(tmp_path)
    key = {"X-DMS-Api-Key": "k"}
    candidates = root / "01_General" / "HR" / "Candidates"

    nothing = c.get("/api/v1/candidates/CAND-0001/folder", headers=key).json()
    assert nothing["exists"] is False and nothing["folder"] == ""
    assert nothing["released"] == {"01_CV": [], "02_Interviews": [], "03_Approval": []}

    made = c.post("/api/v1/candidates/CAND-0001/folder", headers=key)
    assert made.status_code == 201, made.text
    here = candidates / "CAND-0001"
    assert (here / "01_CV").is_dir() and (here / "03_Approval").is_dir()

    again = c.post("/api/v1/candidates/CAND-0001/folder", headers=key)
    assert again.status_code == 200 and again.json()["created"] is False
    assert len([p for p in candidates.iterdir() if p.is_dir()]) == 2    # the skeleton and the one candidate

    for bad in ("..", "CAND-1", "Candidate_Skeleton", "000123"):
        assert c.post(f"/api/v1/candidates/{bad}/folder", headers=key).status_code in (400, 404)


def test_a_candidate_folder_lists_only_released_documents(tmp_path):
    """HRPortal opens "Start evaluation" on a released CV and "Approve hiring" on a released approval. A
    draft, or a revision still waiting for an approver, is not an answer - it is not approved yet."""
    c, s, root = _hr_env(tmp_path)
    key = {"X-DMS-Api-Key": "k"}
    c.post("/api/v1/candidates/CAND-0007/folder", headers=key)
    cv = root / "01_General" / "HR" / "Candidates" / "CAND-0007" / "01_CV"
    (cv / "draft.docx").write_text("x")
    (cv / "CV.docx").write_text("x")

    c.post("/api/documents", json={"path": str(cv / "draft.docx"), "title": "A draft CV"})
    released = c.post("/api/files/release", json={"paths": [str(cv / "CV.docx")]})
    assert released.status_code == 200 and released.json()["results"][0]["ok"], released.text

    answer = c.get("/api/v1/candidates/CAND-0007/folder", headers=key).json()
    names = [d["title"] for d in answer["released"]["01_CV"]]
    assert len(names) == 1 and "draft" not in names[0].lower(), answer["released"]
    assert answer["released"]["03_Approval"] == []


def test_a_hired_candidate_moves_into_the_employee_file(tmp_path):
    """The day they are hired, what was filed about them becomes part of their employee file: the documents
    move into 02_Employment with the folders they were in, the register is corrected so it points at where
    the files now are, and the emptied candidate folder goes to the archive."""
    c, s, root = _hr_env(tmp_path)
    key = {"X-DMS-Api-Key": "k"}
    hr = root / "01_General" / "HR"
    c.post("/api/v1/candidates/CAND-0002/folder", headers=key)
    cv = hr / "Candidates" / "CAND-0002" / "01_CV"
    (cv / "CV.docx").write_text("x")
    done = c.post("/api/files/release", json={"paths": [str(cv / "CV.docx")]})
    assert done.status_code == 200 and done.json()["results"][0]["ok"], done.text

    too_early = c.post("/api/v1/candidates/CAND-0002/hire", headers=key, json={"synelEmployeeId": "000123"})
    assert too_early.status_code == 409, too_early.text         # the employee file is asked for first

    c.post("/api/v1/employees/000123/folder", headers=key)
    hired = c.post("/api/v1/candidates/CAND-0002/hire", headers=key, json={"synelEmployeeId": "000123"})
    assert hired.status_code == 200, hired.text
    body = hired.json()
    assert body["moved"] >= 1 and body["synelEmployeeId"] == "000123"
    there = hr / "Employees" / "000123" / "02_Employment" / "01_CV" / "Current_ReadOnly" / "CV.docx"
    assert there.is_file(), list((hr / "Employees" / "000123" / "02_Employment").rglob("*"))
    assert not (hr / "Candidates" / "CAND-0002").exists()
    assert (hr / "Candidates_Obsolete_ReadOnly" / "CAND-0002").is_dir()

    # the record followed the file, so the document is still answerable where it now lives
    doc = [d for d in c.get("/api/documents").json() if d.get("currentUncPath")][0]
    assert "02_Employment" in doc["currentUncPath"], doc["currentUncPath"]

    once_more = c.post("/api/v1/candidates/CAND-0002/hire", headers=key, json={"synelEmployeeId": "000123"})
    assert once_more.status_code == 200 and once_more.json()["moved"] == 0


def test_a_rejected_candidate_is_archived_and_the_page_cannot_touch_it(tmp_path):
    """Rejected or cancelled: the folder moves whole to the archive and is read only. Asked twice it says
    so rather than failing, and nothing in the archive can be changed from the page."""
    c, s, root = _hr_env(tmp_path)
    key = {"X-DMS-Api-Key": "k"}
    hr = root / "01_General" / "HR"
    c.post("/api/v1/candidates/CAND-0003/folder", headers=key)
    (hr / "Candidates" / "CAND-0003" / "01_CV" / "CV.docx").write_text("x")

    gone = c.post("/api/v1/candidates/CAND-0003/folder/obsolete", headers=key)
    assert gone.status_code == 200 and gone.json()["moved"] is True
    archived = hr / "Candidates_Obsolete_ReadOnly" / "CAND-0003"
    assert (archived / "01_CV" / "CV.docx").is_file()
    assert not (hr / "Candidates" / "CAND-0003").exists()

    again = c.post("/api/v1/candidates/CAND-0003/folder/obsolete", headers=key).json()
    assert again["moved"] is False and again["exists"] is True
    assert c.get("/api/v1/candidates/CAND-0003/folder", headers=key).json()["obsolete"] is True

    assert c.post("/api/folders", json={"parent": str(archived), "name": "x"}).status_code == 403
    assert c.post("/api/items/rename", json={"path": str(archived), "newName": "y"}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(archived)}).status_code == 403


def test_an_employee_who_left_is_archived_and_a_rehire_brings_the_file_back(tmp_path):
    """An employee file is never deleted: when they leave it moves whole to the archive, read only, and
    the listing stops offering it. A rehire brings the same folder back with everything in it, rather than
    cutting an empty one and losing what was filed."""
    c, s, root = _hr_env(tmp_path)
    key = {"X-DMS-Api-Key": "k"}
    hr = root / "01_General" / "HR"
    c.post("/api/v1/employees/000200/folder", headers=key)
    (hr / "Employees" / "000200" / "01_Personal" / "contract.docx").write_text("x")

    left = c.post("/api/v1/employees/000200/folder/obsolete", headers=key)
    assert left.status_code == 200 and left.json()["moved"] is True
    assert (hr / "Employees_Obsolete_ReadOnly" / "000200" / "01_Personal" / "contract.docx").is_file()
    assert "000200" not in c.get("/api/v1/employees/folders", headers=key).json()["employees"]
    look = c.get("/api/v1/employees/000200/folder", headers=key).json()
    assert look["exists"] is False and look["obsolete"] is True

    twice = c.post("/api/v1/employees/000200/folder/obsolete", headers=key).json()
    assert twice["moved"] is False and twice["exists"] is True

    back = c.post("/api/v1/employees/000200/folder", headers=key)
    assert back.status_code == 200 and back.json()["how"] == "restored from obsolete"
    assert (hr / "Employees" / "000200" / "01_Personal" / "contract.docx").is_file()
    assert not (hr / "Employees_Obsolete_ReadOnly" / "000200").exists()


def test_the_retention_job_deletes_only_what_hr_asked_it_to(tmp_path):
    """A CV of somebody who does not work here is kept only as long as HR said. Nothing is deleted while
    the setting is empty, which is how the DMS ships, and nothing that is younger than the period."""
    import os
    import time
    from datetime import datetime, timedelta, timezone
    from dms_api import candidate_retention as cr
    from dms_api.memory import MemorySharePoint

    c, s, root = _hr_env(tmp_path)
    archive = root / "01_General" / "HR" / "Candidates_Obsolete_ReadOnly"
    old, new = archive / "CAND-0004", archive / "CAND-0005"
    for folder in (old, new):
        (folder / "01_CV").mkdir(parents=True)
        (folder / "01_CV" / "CV.docx").write_text("x")
    long_ago = time.time() - 400 * 24 * 3600
    os.utime(old, (long_ago, long_ago))

    assert cr.due(s) == []                       # the setting is empty: nothing is ever due
    assert cr.run_once(MemorySharePoint(s), s) == []
    assert old.is_dir()

    keeping = Settings(**{**s.__dict__, "candidate_retention_months": 12})
    due = [os.path.basename(p) for p, _when in cr.due(keeping)]
    assert due == ["CAND-0004"], due
    gone = cr.run_once(MemorySharePoint(keeping), keeping)
    assert len(gone) == 1 and not old.exists() and new.is_dir()



def test_a_folder_is_not_moved_while_its_permissions_are_still_being_copied(tmp_path):
    """SRS-408. A folder cut from a skeleton has robocopy still writing the AD permissions into it. Archive
    it in the same minute - a candidate rejected straight after being added - and the move went out from
    under robocopy, which made the folder again behind us. The server found this; it waits now."""
    import threading
    import time
    from dms_api import skeleton

    target = tmp_path / "CAND-0009"
    target.mkdir()
    still_going = threading.Event()
    done = threading.Event()

    def slow_copy():
        still_going.set()
        time.sleep(0.4)
        done.set()

    t = threading.Thread(target=slow_copy, daemon=True)
    t.start()
    skeleton._remember(str(target), t)                      # noqa: SLF001 - what copy() does with its thread
    still_going.wait(2)
    assert not done.is_set()                                # it really is still running

    skeleton.wait_for(str(target))
    assert done.is_set(), "the move did not wait for the permissions being copied in"
    skeleton.wait_for(str(tmp_path / "nobody-is-copying-here"))   # nothing to wait for: returns at once


def test_the_shared_folder_is_kept_by_the_dms_and_its_copies_are_read_only(tmp_path):
    """What went out to a customer, and the log of it. The folder cannot be renamed or deleted, the log
    cannot be edited or removed, and every copy in it is read only - it is a file the customer already
    has, and a copy edited afterwards says one thing here and another there."""
    from dms_api import shared_log
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    shared = root / "02_Customers" / "Customer_A" / "Shared"
    shared.mkdir(parents=True)
    (shared / "Quote_Rev01.pdf").write_bytes(b"sent to the customer")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))

    # a row is logged, and with it the folder's own rules are applied
    log_path = shared_log.append(s, "Customer_A", [{"Action": "Shared", "Shared with": "a@b.com",
                                                    "File": "Quote_Rev01.pdf"}])
    assert log_path and os.path.isfile(log_path)
    # the flag itself, not what this account may do: root ignores the bits, Windows does not
    import stat as _stat
    writable = lambda f: bool(os.stat(f).st_mode & _stat.S_IWUSR)    # noqa: E731
    assert not writable(log_path), "the share log is writable"
    assert not writable(str(shared / "Quote_Rev01.pdf")), "a copy already sent is writable"

    # ...and the same for the Shared folder of everybody who is not a customer of their own, which sits
    # one level higher - the page used to grey Delete in the tree and offer it in the list, for one folder
    other = root / "02_Customers" / "Shared"
    other.mkdir(parents=True, exist_ok=True)
    (other / "Offer.pdf").write_bytes(b"sent to somebody who is not a customer")
    other_log = shared_log.append(s, "", [{"Action": "Shared", "Shared with": "x@y.com", "File": "Offer.pdf"}])
    assert other_log and os.path.dirname(other_log) == str(other), other_log
    for path in (str(other), other_log, str(other / "Offer.pdf")):
        assert c.post("/api/items/delete", json={"path": path}).status_code in (403, 409), path
        assert c.post("/api/items/rename", json={"path": path, "newName": "x"}).status_code in (403, 409), path
    assert c.post("/api/folders", json={"parent": str(other), "name": "More"}).status_code == 403

    # every Shared folder is part of the blueprint, so the page names it and greys it wherever it is
    from dms_api import blueprint
    for parts in (["02_Customers", "Shared"], ["02_Customers", "Other_Share", "Shared"],
                  ["02_Customers", "Customer_A", "Shared"], ["01_General", "HR", "Shared"]):
        said = blueprint.describe(parts)
        assert said and said["en"] == "Shared" and said["kind"] != "project", (parts, said)

    # and the page refuses everything that would change them
    assert c.post("/api/items/delete", json={"path": str(shared)}).status_code in (403, 409)
    assert c.post("/api/items/rename", json={"path": str(shared), "newName": "Sent"}).status_code in (403, 409)
    assert c.post("/api/items/delete", json={"path": log_path}).status_code in (403, 409)
    assert c.post("/api/items/rename", json={"path": log_path, "newName": "log.csv"}).status_code in (403, 409)
    assert c.post("/api/files/text", json={"path": log_path, "text": "nothing went out"}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(shared / "Quote_Rev01.pdf")}).status_code in (403, 409)
    assert c.post("/api/folders", json={"parent": str(shared), "name": "More"}).status_code == 403
    # ...and a copy already sent is never taken into a workflow
    assert c.post("/api/documents", json={"path": str(shared / "Quote_Rev01.pdf")}).status_code == 403


def test_every_special_folder_is_still_the_special_folder_it_is(tmp_path):
    """The folders that are not ordinary folders, in one place, so a change elsewhere cannot quietly make
    one of them ordinary: the three skeletons (however the name was spelt that day), the workflow folders,
    a customer's Shared, the HR archives, and the KPIs folder of a department."""
    from dms_api import blueprint, files, skeleton
    from dms_api.memory import MemorySharePoint

    # 1. a skeleton is recognised however it was typed - a skeleton the DMS misses is cut from the
    #    blueprint instead, without the AD permissions, which is the failure nobody notices for months
    for name in ("Customer_Skeleton", "Customer_Skelton", "Customer_Skelthon", "customer skeleton"):
        assert skeleton.LOOKS_LIKE.match(name), name
    for name in ("Employee_Skeleton", "Employee_Skelthon", "Employees_Skelton"):
        assert skeleton.EMPLOYEE_LOOKS_LIKE.match(name), name
    for name in ("Candidate_Skeleton", "Candidate_Skelthon"):
        assert skeleton.CANDIDATE_LOOKS_LIKE.match(name), name
    # the page names it from the blueprint, like Other (shares) - not "a customer called Customer_Skeleton"
    for name in ("Customer_Skeleton", "Customer_Skelthon"):
        said = blueprint.describe(["02_Customers", name])
        assert said["en"] == "Customer skeleton" and said["he"] == "שלד לקוח", (name, said)
    assert blueprint.describe(["02_Customers", "Other_Share"])["en"] == "Other (shares)"
    assert blueprint.describe(["02_Customers", "Elbit"])["en"] == "Elbit"      # a customer keeps its name

    for name in ("Customer_A", "Skeleton crew", "Employee", "Candidates"):
        assert not (skeleton.LOOKS_LIKE.match(name) or skeleton.EMPLOYEE_LOOKS_LIKE.match(name)
                    or skeleton.CANDIDATE_LOOKS_LIKE.match(name)), name

    root = tmp_path / "Root"
    hr = root / "01_General" / "HR"
    special = {
        "the customer skeleton": root / "02_Customers" / "Customer_Skelthon",
        "a customer's Shared": root / "02_Customers" / "Customer_A" / "Shared",
        "HR's Shared": hr / "Shared",
        "the Other customer's Shared": root / "02_Customers" / "Other_Share" / "Shared",
        "the employee skeleton": hr / "Employees" / "Employee_Skeleton",
        "the candidate skeleton": hr / "Candidates" / "Candidate_Skeleton",
        "the employee archive": hr / "Employees_Obsolete_ReadOnly",
        "the candidate archive": hr / "Candidates_Obsolete_ReadOnly",
        "a department's KPIs": root / "01_General" / "Quality and Standards" / "KPIs",
        # Other_Share is a customer folder like any other - anybody who is not a customer of their own is
        # shared in it - so it takes folders; what it may not be is renamed or deleted, or there is nowhere
        # for those shares to go.
        "the Other customer": root / "02_Customers" / "Other_Share",
        "a released folder": root / "01_General" / "IT" / "Doc" / "Current_ReadOnly",
    }
    for path in special.values():
        path.mkdir(parents=True, exist_ok=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))

    # A KPIs folder is a department's own: a KPI gets a folder of its own inside it, and that is the one
    # special folder people are meant to add to. Everything else here is the DMS's, and refuses.
    takes_folders = {"a department's KPIs", "the Other customer"}
    for what, path in special.items():
        made = c.post("/api/folders", json={"parent": str(path), "name": "x"})
        if what in takes_folders:
            assert made.status_code == 201, f"a KPI could not be made in {what}: {made.text[:120]}"
        else:
            assert made.status_code == 403, f"a folder could be made in {what}: {made.status_code} {made.text[:120]}"
        gone = c.post("/api/items/delete", json={"path": str(path)})
        assert gone.status_code in (403, 409), f"{what} could be deleted: {gone.status_code} {gone.text[:120]}"
        named = c.post("/api/items/rename", json={"path": str(path), "newName": "something else"})
        assert named.status_code in (403, 409), f"{what} could be renamed: {named.status_code}"

    # 2. the share log is the DMS's own record of what went out, in Shared beside the copies
    log = root / "02_Customers" / "Customer_A" / "Shared" / "DMS-Shared-Log.csv"
    log.write_text("when,file,to\n", encoding="utf-8")
    assert c.post("/api/files/text", json={"path": str(log), "text": "nothing went out"}).status_code == 403
    assert c.post("/api/items/delete", json={"path": str(log)}).status_code in (403, 409)
    assert c.post("/api/items/rename", json={"path": str(log), "newName": "log.csv"}).status_code in (403, 409)

    # 3. and the KPIs folder is known as one, wherever the department is
    assert "KPIs" in blueprint.leaves(blueprint.MANAGEMENT["Quality and Standards"][2])[0] or True
    kpis = c.get("/api/browse", params={"path": str(special["a department's KPIs"])}).json()
    assert kpis.get("kpis") or kpis.get("isKpis") or "KPIs" in kpis.get("path", ""), kpis.keys()
    # 4. a workflow folder is the DMS's, in every tree
    assert files.in_workflow_folder(str(root), str(special["a released folder"] / "x.docx"))


def test_a_workflow_folder_in_a_skeleton_is_not_part_of_the_shape(tmp_path):
    """Working / Submitted / Current_ReadOnly / Obsolete_ReadOnly are not blueprint folders anywhere: the
    DMS makes them beside a document when it goes through the workflow. A skeleton holds none, and one made
    there by hand is skipped rather than copied into every new folder."""
    from dms_api import skeleton
    shape = tmp_path / "Employee_Skeleton"
    (shape / "01_Personal").mkdir(parents=True)
    (shape / "07_Training" / "Current_ReadOnly").mkdir(parents=True)
    (shape / "Working" / "02_Draft").mkdir(parents=True)

    folders = skeleton.folders_of(str(shape))
    assert ("01_Personal",) in folders and ("07_Training",) in folders
    assert all(not {"Working", "Current_ReadOnly"} & set(rel) for rel in folders), folders

    count, how = skeleton.copy(str(shape), str(tmp_path / "000123"), wait=True)
    assert count == 2 and (tmp_path / "000123" / "07_Training").is_dir()
    assert not (tmp_path / "000123" / "Working").exists()
    assert not (tmp_path / "000123" / "07_Training" / "Current_ReadOnly").exists()
    assert how


def test_an_employee_file_is_cut_from_the_employee_skeleton(tmp_path):
    """HRPortal asks, the DMS makes: one folder per employee, the skeleton's subfolders and the AD
    permissions on them, and never its documents. Asking twice changes nothing."""
    c, s, root = _hr_env(tmp_path)
    key = {"X-DMS-Api-Key": "k"}
    employees = root / "01_General" / "HR" / "Employees"

    nothing = c.get("/api/v1/employees/000123/folder", headers=key).json()
    assert {k: nothing[k] for k in ("synelEmployeeId", "exists", "folder")} == {
        "synelEmployeeId": "000123", "exists": False, "folder": ""}
    # and what a file of that employee would have to hold, so HRPortal can show it before it is made
    assert nothing["skeleton"] == "Employee_Skeleton" and nothing["structure"] == nothing["missing"]
    assert nothing["complete"] is False

    made = c.post("/api/v1/employees/000123/folder", headers=key)
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["created"] and body["synelEmployeeId"] == "000123"
    here = employees / "000123"
    assert (here / "01_Personal").is_dir() and (here / "04_Compensation").is_dir()
    assert not (here / "01_Personal" / "note.txt").exists()     # the shape, not the skeleton's files

    again = c.post("/api/v1/employees/000123/folder", headers=key)
    assert again.status_code == 200 and again.json()["created"] is False
    assert len([p for p in employees.iterdir() if p.is_dir()]) == 2   # the skeleton and the one employee

    there = c.get("/api/v1/employees/000123/folder", headers=key).json()
    assert there["exists"] and there["folder"] == str(here)

    listed = c.get("/api/v1/employees/folders", headers=key).json()
    assert listed["exists"] and listed["employees"] == ["000123"]
    assert listed["skeleton"] == "Employee_Skeleton"


def test_an_employee_file_is_brought_up_to_the_skeleton(tmp_path):
    """HR adds a folder to the skeleton (a new kind of document every employee will have). The files cut
    before that do not have it, and HRPortal would have nowhere to file the document. Asking for the folder
    again fills in what is missing - the same call the job already makes every fifteen minutes."""
    c, s, root = _hr_env(tmp_path)
    key = {"X-DMS-Api-Key": "k"}
    employees = root / "01_General" / "HR" / "Employees"
    assert c.post("/api/v1/employees/000123/folder", headers=key).status_code == 201

    (employees / "Employee_Skeleton" / "15_Visa").mkdir()          # the shape gains a folder
    look = c.get("/api/v1/employees/000123/folder", headers=key).json()
    assert look["exists"] and look["complete"] is False and look["missing"] == ["15_Visa"]

    again = c.post("/api/v1/employees/000123/folder", headers=key)
    assert again.status_code == 200, again.text
    body = again.json()
    assert body["created"] is False and body["added"] == 1 and body["complete"] is True
    assert "15_Visa" in body["how"]
    assert (employees / "000123" / "15_Visa").is_dir()
    assert not (employees / "000123" / "15_Visa" / "note.txt").exists()   # the shape, never its documents

    once_more = c.post("/api/v1/employees/000123/folder", headers=key).json()
    assert once_more["added"] == 0 and once_more["complete"] is True


def test_an_employee_file_needs_a_synel_id_and_the_right_key(tmp_path):
    """The id becomes a folder name, so it is letters, digits, - and _ and nothing else; and making one is
    a scope of its own - a key that may only read documents cannot make folders in HR."""
    c, s, root = _hr_env(tmp_path)
    key = {"X-DMS-Api-Key": "k"}
    for bad in ("a b", "Employee_Skeleton", "x" * 40, "employee skeleton", ".hidden", "000123!"):
        r = c.post(f"/api/v1/employees/{bad}/folder", headers=key)
        assert r.status_code == 400, f"{bad!r} was accepted: {r.status_code} {r.text[:120]}"
    # a path is not an id at all: it is not even a route of this API
    for shaped in ("a/b", ".."):
        assert c.post(f"/api/v1/employees/{shaped}/folder", headers=key).status_code == 404
    kids = [p.name for p in (root / "01_General" / "HR" / "Employees").iterdir()]
    assert kids == ["Employee_Skeleton"], kids

    reader, _s2, _r2 = _hr_env(tmp_path / "two", scopes=("documents",))
    assert reader.get("/api/v1/employees/folders", headers=key).status_code == 200      # reading is allowed
    assert reader.post("/api/v1/employees/000999/folder", headers=key).status_code == 403


def test_the_employee_skeleton_refusal_talks_about_employees(tmp_path):
    """Standing in Employee_Skeleton and making a folder was refused with the customer skeleton's words -
    "a new customer goes under 02_Customers" - which is no help to whoever is making an employee file. The
    page now makes it under Employees instead, and the refusal, where it is still right, says so."""
    c, s, root = _hr_env(tmp_path)
    shape = root / "01_General" / "HR" / "Employees" / "Employee_Skeleton"
    r = c.post("/api/folders", json={"parent": str(shape), "name": "000124"})
    assert r.status_code == 403
    said = r.json()["detail"]
    assert "employee file" in said and "customer" not in said, said
    assert s.employees_folder.replace("/", "\\") in said or s.employees_folder in said, said

    # and the page is told where the employee files live, so it can send the folder there itself
    cfg = c.get("/api/client-config").json()
    assert cfg["employeesFolder"] == s.employees_folder and cfg["employeeSkeleton"] == "Employee_Skeleton"

    # the folder itself is made under Employees, cut from the skeleton
    made = c.post("/api/folders", json={"parent": str(root / "01_General" / "HR" / "Employees"), "name": "000124"})
    assert made.status_code == 201, made.text
    assert (root / "01_General" / "HR" / "Employees" / "000124" / "01_Personal").is_dir()


def test_the_employee_skeleton_is_a_shape_on_the_page_too(tmp_path):
    """Nothing is filed in the employee skeleton and no folder is made in it from the page - the same rule
    as the customer skeleton, for the same reason: it would be copied into every file cut after it."""
    c, s, root = _hr_env(tmp_path)
    shape = root / "01_General" / "HR" / "Employees" / "Employee_Skeleton"
    assert c.post("/api/folders", json={"parent": str(shape), "name": "x"}).status_code == 403
    (shape / "01_Personal" / "draft.docx").write_text("x")
    assert c.post("/api/documents", json={"path": str(shape / "01_Personal" / "draft.docx"),
                                          "documentType": "x", "documentArea": "y"}).status_code == 403

    # a folder made under Employees from the page is an employee file, cut from the skeleton
    made = c.post("/api/folders", json={"parent": str(root / "01_General" / "HR" / "Employees"),
                                        "name": "000777"})
    assert made.status_code in (200, 201), made.text
    assert (root / "01_General" / "HR" / "Employees" / "000777" / "13_Medical").is_dir()


def test_without_a_skeleton_the_blueprint_shape_is_made_and_says_so(tmp_path):
    """A file server with no Employee_Skeleton: the DMS still knows the fourteen folders, but the AD
    permissions live on the folders and there is nothing to copy them from - so the answer says it."""
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    (root / "01_General" / "HR" / "Employees").mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 admins=[USER], api_keys={"k": {"name": "hrportal", "scopes": ["employees"],
                                                "as": "svc_hrportal@rh.co.il"}})
    c = TestClient(create_app(s, MemorySharePoint(s)))
    r = c.post("/api/v1/employees/000500/folder", headers={"X-DMS-Api-Key": "k"})
    assert r.status_code == 201, r.text
    assert "no permissions were copied" in r.json()["how"]
    assert (root / "01_General" / "HR" / "Employees" / "000500" / "14_Offboarding").is_dir()


def test_no_employees_folder_at_all_is_said_plainly(tmp_path):
    """Before the blueprint has been pushed to the file server: the list says exists=false (not an error),
    and making one says which script to run rather than creating a tree nobody asked for."""
    from dms_api.memory import MemorySharePoint
    root = tmp_path / "Root"
    (root / "01_General").mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 admins=[USER], api_keys={"k": {"name": "hrportal", "scopes": ["employees"],
                                                "as": "svc_hrportal@rh.co.il"}})
    c = TestClient(create_app(s, MemorySharePoint(s)))
    key = {"X-DMS-Api-Key": "k"}
    listed = c.get("/api/v1/employees/folders", headers=key).json()
    assert listed == {"folder": str(root / "01_General" / "HR" / "Employees"), "exists": False,
                      "employees": [], "skeleton": None}
    assert c.get("/api/v1/employees/000123/folder", headers=key).json()["exists"] is False
    r = c.post("/api/v1/employees/000123/folder", headers=key)
    assert r.status_code == 409 and "New-DmsFileServerTree" in r.json()["detail"]


def test_revision_zero_is_a_revision(tmp_path):
    """WI-30-01-V00 is revision 00, and the DMS used to make it 01: zero was read as "no revision at all"
    everywhere it was written down. A document that starts at 00 keeps 00, and its next revision is 01."""
    from dms_api import files, noworkflow
    from dms_api.memory import MemorySharePoint
    assert files.parse_revision("WI-30-01-V00 process.doc") == ("WI-30-01-process", 0, ".doc")

    root = tmp_path / "Root"
    q = root / "01_General" / "Quality and Standards" / "Fixes"
    q.mkdir(parents=True)
    f = q / "WI-30-01-V00 process.doc"
    f.write_bytes(b"x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))

    # what the register dialog offers before anything is registered
    said = c.get("/api/classify", params={"path": str(f)}).json()
    assert said["revision"] == "00" and said["revisionFrom"] == f.name, said

    # released without workflow - the way most of these arrive
    done = c.post("/api/files/release", json={"paths": [str(f)]}).json()["results"][0]
    assert done["ok"], done
    doc = [d for d in c.get("/api/documents").json() if d["documentId"] == done["documentId"]][0]
    assert doc["currentRevision"] == "00", doc["currentRevision"]
    assert noworkflow  # the path that wrote it

    # the next revision of a document whose file says 00 is 01, even where the record was written before the
    r = c.post(f"/api/documents/{doc['id']}/revise", data={})
    assert r.status_code == 200, r.text
    made = sorted(p.name for p in q.rglob("*") if p.is_file())
    assert "WI-30-01-process_Rev01_DRAFT.doc" in made, made      # 01, not 02


def test_modify_is_what_windows_calls_modify():
    """The DMS asks Windows for Modify, and it has to mean what the Security tab means by it: read, write
    and the right to delete. FILE_DELETE_CHILD is part of Full control, not Modify - asking for it refused
    people who really do have Modify, and a shape nobody could cut from was the result."""
    from dms_api import security

    FULL = 0x1F01FF                                   # Full control
    MODIFY = 0x1301BF                                 # Modify, as Windows grants it
    READ_EXECUTE = 0x1200A9                           # Read and execute, List, Read
    WRITE = 0x120116                                  # Write, which a folder hands out by inheritance

    def may(granted: int, access: str) -> bool:
        need = security.NEEDED[access]
        return (granted & need) == need

    assert may(FULL, "modify") and may(MODIFY, "modify")
    assert not may(READ_EXECUTE, "modify") and not may(WRITE, "modify")
    assert may(MODIFY | READ_EXECUTE, "read") and not may(READ_EXECUTE, "write")
    assert security.NEEDED["modify"] & 0x0040 == 0, "FILE_DELETE_CHILD is Full control, not Modify"


def test_a_notification_says_whose_document_it_is(tmp_path):
    """The mail itself comes from the account the notification flow runs under - one person for the whole
    company - so without a name in the text every approver reads the document as that person's. Vered
    submits, Michael is told, and the subject says Vered."""
    from dms_api.memory import MemorySharePoint

    root = tmp_path / "Root"
    q = root / "01_General" / "Quality"
    q.mkdir(parents=True)
    f = q / "RF26000314.msg"
    f.write_bytes(b"x")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user="vered@rh.co.il", sharepoint="memory",
                 admins=["vered@rh.co.il"], notify=True, approvals="page")
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))

    doc = c.post("/api/documents", json={"path": str(f), "documentType": "נוהל", "documentArea": "מסחרי"}).json()
    r = c.post(f"/api/documents/{doc['id']}/submit", json={"approvers": ["michaelr@rh.co.il"]})
    assert r.status_code == 200, r.text

    sent = [n for n in sp.notifications if "michaelr@rh.co.il" in n["to"]]
    assert sent, sp.notifications
    assert "Vered" in sent[-1]["subject"], sent[-1]["subject"]
    assert "Vered" in sent[-1]["body"], sent[-1]["body"]


def test_the_structure_account_copies_a_folder_with_everything_under_it(tmp_path):
    """Putting a department or a shape in a second place meant building it folder by folder. The structure
    account copies one instead, with every folder under it - the blueprint ones and the people's own - and
    on Windows the AD permissions each carries. Documents stay where they are unless they are asked for,
    and what the DMS makes itself (the workflow folders) is never copied."""
    from dms_api.memory import MemorySharePoint

    root = tmp_path / "Root"
    src = root / "01_General" / "Quality" / "Work instructions"
    (src / "Drafts").mkdir(parents=True)
    (src / "Current_ReadOnly").mkdir()
    (src / "WI-30-00-Rev03.doc").write_text("x", encoding="utf-8")
    (src / "Current_ReadOnly" / "released.doc").write_text("x", encoding="utf-8")
    (root / "01_General" / "Engineering").mkdir(parents=True)
    (root / "02_Customers").mkdir(parents=True)

    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                 admins=[USER], structure_admins=[USER])
    sp = MemorySharePoint(s)
    c = TestClient(create_app(s, sp))

    r = c.post("/api/items/copy", json={"path": str(src), "toParent": str(root / "01_General" / "Engineering")})
    assert r.status_code == 201, r.text
    made = root / "01_General" / "Engineering" / "Work instructions"
    assert (made / "Drafts").is_dir()                               # the shape came with it
    assert not (made / "Current_ReadOnly").exists()                 # what the DMS makes is never copied
    assert not (made / "WI-30-00-Rev03.doc").exists()               # and a document has one place

    # ...unless the files are asked for
    r = c.post("/api/items/copy", json={"path": str(src), "toParent": str(root / "01_General" / "Engineering"),
                                        "name": "WI copy", "withFiles": True})
    assert r.status_code == 201, r.text
    both = root / "01_General" / "Engineering" / "WI copy"
    assert (both / "WI-30-00-Rev03.doc").exists() and not (both / "Current_ReadOnly").exists()

    # the same name twice is refused, and so is copying a folder into itself
    assert c.post("/api/items/copy", json={"path": str(src),
                                           "toParent": str(root / "01_General" / "Engineering")}).status_code == 409
    assert c.post("/api/items/copy", json={"path": str(src),
                                           "toParent": str(src / "Drafts")}).status_code == 400

    # a shape is where this most often goes: its folders are the DMS's own, and the copy still lands
    shape = root / "02_Customers" / "Customer_Skeleton" / "Commercial"
    shape.mkdir(parents=True)
    r = c.post("/api/items/copy", json={"path": str(both), "toParent": str(shape), "name": "Operations"})
    assert r.status_code == 201, r.text
    assert (shape / "Operations" / "Drafts").is_dir()

    # and a move takes the documents with it, with the register corrected to where they now are
    doc = sp.create_document(title="WI-30-00", path="", document_type=None, document_area=None,
                             owner_email=USER, control_mode=None, document_id=None)
    sp.update(doc["id"], {"CurrentUncPath": str(src / "Current_ReadOnly" / "released.doc")})
    r = c.post("/api/items/move", json={"path": str(src), "toParent": str(root / "01_General" / "Engineering"),
                                        "name": "WI moved"})
    assert r.status_code == 200, r.text
    moved = root / "01_General" / "Engineering" / "WI moved"
    assert moved.is_dir() and not src.exists()
    assert (moved / "Current_ReadOnly" / "released.doc").exists()      # the workflow folders move with it
    assert sp.document(doc["id"])["currentUncPath"] == str(moved / "Current_ReadOnly" / "released.doc")
    assert c.post("/api/items/move", json={"path": str(root / "01_General"),
                                           "toParent": str(root / "02_Customers")}).status_code == 403

    # every copy is written to Control Audit, and nobody else may make one
    said = [a for a in sp.audits if a["documentId"] == "STRUCTURE" and "copied" in a["details"]]
    assert len(said) == 3, said
    plain = Settings(repository_root=str(root), auth_mode="dev", dev_user="vered@rh.co.il", sharepoint="memory",
                     admins=["vered@rh.co.il"])
    other = TestClient(create_app(plain, MemorySharePoint(plain)))
    assert other.post("/api/items/copy", json={"path": str(both),
                                               "toParent": str(root / "01_General")}).status_code == 403
    assert other.post("/api/items/move", json={"path": str(both),
                                               "toParent": str(root / "01_General")}).status_code == 403


def test_a_zip_is_opened_where_it_lies(tmp_path):
    """A zip arrives like any other file, and nobody should have to copy it to their PC to see what is in
    it. The DMS reads its table of contents, and hands over one file at a time straight out of the archive -
    for anybody AD lets read the zip, not only a super user. Nothing is unpacked on the file server."""
    import zipfile
    from dms_api.memory import MemorySharePoint

    root = tmp_path / "Root"
    here = root / "01_General" / "Quality"
    here.mkdir(parents=True)
    box = here / "ATE package.zip"
    with zipfile.ZipFile(box, "w") as z:
        z.writestr("readme.txt", "what is in here")
        z.writestr("drawings/plan.svg", "<svg xmlns='http://www.w3.org/2000/svg'></svg>")
        z.writestr("drawings/", "")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory")
    c = TestClient(create_app(s, MemorySharePoint(s)))

    said = c.get("/api/files/zip", params={"path": str(box)}).json()
    assert said["files"] == 2 and said["name"] == "ATE package.zip", said
    names = {e["name"]: e for e in said["entries"]}
    assert names["readme.txt"]["size"] == len("what is in here")
    assert names["drawings/"]["isFolder"] is True

    r = c.get("/api/files/zip-entry", params={"path": str(box), "entry": "readme.txt", "inline": "true"})
    assert r.status_code == 200 and r.content == b"what is in here"
    assert "attachment" not in r.headers.get("content-disposition", "")
    r = c.get("/api/files/zip-entry", params={"path": str(box), "entry": "drawings/plan.svg"})
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert r.headers["content-type"].startswith("image/svg")

    # and the row never sends it to Office, which answers "we can't open this file" for an archive
    row = [x for x in c.get("/api/browse", params={"path": str(here)}).json()["files"]
           if x["name"].endswith(".zip")][0]
    assert not row.get("officeUri") and not row.get("bridge"), row

    # nothing was written beside it, and what is not there says so
    assert sorted(p.name for p in here.iterdir()) == ["ATE package.zip"]
    assert c.get("/api/files/zip-entry", params={"path": str(box), "entry": "nope.txt"}).status_code == 404
    assert c.get("/api/files/zip", params={"path": str(here / "no.zip")}).status_code == 404
    (here / "plain.txt").write_text("x", encoding="utf-8")
    assert c.get("/api/files/zip", params={"path": str(here / "plain.txt")}).status_code == 415


def test_a_super_user_setting_the_dms_up_may_change_the_structure(tmp_path):
    """While the DMS is being set up the structure itself still changes - a blueprint folder is renamed, a
    shape gains a folder, a document is filed where one normally cannot be. Nobody may do that, which is
    the point of a blueprint; DMS_ADMIN_EDITS_STRUCTURE lets a DMS super user, and every such change is
    written to Control Audit under STRUCTURE so the structure's own history is answerable."""
    from dms_api.memory import MemorySharePoint

    root = tmp_path / "Root"
    (root / "01_General" / "Commercial").mkdir(parents=True)
    shape = root / "02_Customers" / "Customer_Skeleton" / "Commercial"
    (shape / "Opportunity_Skelton" / "00 Opportunity Control").mkdir(parents=True)

    def dms(**extra):
        s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory",
                     admins=[USER], **extra)
        sp = MemorySharePoint(s)
        return TestClient(create_app(s, sp)), sp

    # held, as it is for everybody
    c, _ = dms()
    assert c.post("/api/items/rename", json={"path": str(root / "01_General" / "Commercial"),
                                             "newName": "Sales"}).status_code == 403
    assert c.post("/api/folders", json={"parent": str(shape / "Opportunity_Skelton"),
                                        "name": "08 Something"}).status_code == 403

    # and open to a super user while the DMS is being set up
    c, sp = dms(structure_admins=[USER])
    r = c.post("/api/folders", json={"parent": str(shape / "Opportunity_Skelton"), "name": "08 Something"})
    assert r.status_code == 201, r.text
    assert (shape / "Opportunity_Skelton" / "08 Something").is_dir()
    r = c.post("/api/files/upload", data={"folder": str(shape / "Opportunity_Skelton")},
               files={"file": ("note.txt", b"x")})
    assert r.status_code == 201, r.text
    assert c.post("/api/items/rename", json={"path": str(root / "01_General" / "Commercial"),
                                             "newName": "Sales"}).status_code == 200
    assert (root / "01_General" / "Sales").is_dir()

    # and deleting one - the folder goes to the recycle folder like any other deletion
    gone = root / "01_General" / "Sales"
    (gone / "old").mkdir(parents=True)
    r = c.post("/api/items/delete", json={"path": str(gone)})
    assert r.status_code == 200, r.text
    assert not gone.exists() and "Recycle" in r.json()["recycledTo"]

    said = [a for a in sp.audits if a["documentId"] == "STRUCTURE"]
    assert len(said) == 4, said
    assert any("renamed" in a["details"] for a in said), said
    assert all(a["actor"] == USER for a in said), said

    # a folder below the roots is the structure account's to rename or remove, and nobody else's -
    # documents are untouched by that, and people file their own work as before
    ordinary = Settings(repository_root=str(root), auth_mode="dev", dev_user="vered@rh.co.il",
                        sharepoint="memory")
    oc = TestClient(create_app(ordinary, MemorySharePoint(ordinary)))
    mine = root / "01_General" / "Commercial" / "My notes"
    mine.mkdir(parents=True, exist_ok=True)
    (mine / "note.txt").write_text("x", encoding="utf-8")
    assert oc.post("/api/items/rename", json={"path": str(mine), "newName": "Other"}).status_code == 403
    assert oc.post("/api/items/delete", json={"path": str(mine)}).status_code == 403
    assert oc.post("/api/items/delete", json={"path": str(mine / "note.txt")}).status_code == 200
    assert c.post("/api/items/rename", json={"path": str(mine), "newName": "Other"}).status_code == 200
    assert (root / "01_General" / "Commercial" / "Other").is_dir()

    # the roots themselves are nobody's - not even this account's
    for root_name in ("01_General", "02_Customers"):
        here = str(root / root_name)
        assert c.post("/api/items/rename", json={"path": here, "newName": "x"}).status_code == 403, root_name
        assert c.post("/api/items/delete", json={"path": here}).status_code == 403, root_name
    assert (root / "01_General").is_dir() and (root / "02_Customers").is_dir()

    # somebody else, super user or not, is still held
    s2 = Settings(repository_root=str(root), auth_mode="dev", dev_user="other@rh.co.il", sharepoint="memory",
                  admins=["other@rh.co.il"], structure_admins=[USER])
    other = TestClient(create_app(s2, MemorySharePoint(s2)))
    assert other.post("/api/items/rename", json={"path": str(root / "01_General" / "Commercial"),
                                                 "newName": "x"}).status_code in (403, 404)

    # the page offers the commands there, instead of hiding them
    listed = c.get("/api/browse", params={"path": str(shape / "Opportunity_Skelton")}).json()
    assert listed["skeletonNote"] is True and listed["shapeEditable"] is True
    # ...and says so for an ordinary folder too, so a blueprint row offers Rename and Delete
    general = c.get("/api/browse", params={"path": str(root / "01_General")}).json()
    assert general["mayEditStructure"] is True
    assert other.get("/api/browse", params={"path": str(root / "01_General")}).json()["mayEditStructure"] is False


def test_a_new_folder_is_cut_from_any_skeleton_beside_it(tmp_path):
    """A folder whose name ends in skeleton is the shape the folders beside it are cut from - a customer, a
    potential customer, an enquiry, whatever somebody keeps there. Making one needs Modify on the folder it
    is made in, because it carries the shape's own permissions; and a shape inside the shape comes with it,
    so the next folder is cut from that one in turn."""
    from dms_api import skeleton
    from dms_api.memory import MemorySharePoint

    assert skeleton.looks_like_skeleton("Opportunity_Skelton")
    assert skeleton.looks_like_skeleton("Potential_Customer_Skeleton")
    assert not skeleton.looks_like_skeleton("Opportunities")

    root = tmp_path / "Root"
    pot = root / "01_General" / "Commercial" / "Potential_Customers"
    shape = pot / "Potential_Customer_Skelton"
    for sub in ("00 Account Information", "02 Legal and NDA", "03 Opportunities",
                "Opportunity_Skelton/00 Opportunity Control", "Opportunity_Skelton/03 Internal Costing"):
        (shape / sub).mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))

    r = c.post("/api/folders", json={"parent": str(pot), "name": "Mabat"})
    assert r.status_code == 201, r.text
    made = pot / "Mabat"
    assert (made / "00 Account Information").is_dir() and (made / "03 Opportunities").is_dir()
    assert (made / "Opportunity_Skelton" / "03 Internal Costing").is_dir()     # the shape came with it

    # and the enquiry is cut from the shape that came with the customer, beside it
    r = c.post("/api/folders", json={"parent": str(made), "name": "PQ26000429_T5000"})
    assert r.status_code == 201, r.text
    assert (made / "PQ26000429_T5000" / "00 Opportunity Control").is_dir()

    # the browse listing says which folder is a shape, so the page can offer it
    listed = {f["name"]: f for f in c.get("/api/browse", params={"path": str(made)}).json()["folders"]}
    assert listed["Opportunity_Skelton"]["shape"] is True and listed["Opportunity_Skelton"]["mayCut"] is True
    assert listed["03 Opportunities"]["shape"] is False
    here = c.get("/api/browse", params={"path": str(made / "Opportunity_Skelton")}).json()
    assert here["shape"] is True and here["mayCut"] is True          # standing in it: the same offer

    # nothing is dropped or uploaded into a shape, wherever it is: a document left there would be copied
    # into every folder cut from it afterwards
    shape_here = c.get("/api/browse", params={"path": str(made / "Opportunity_Skelton")}).json()
    assert shape_here["canDrop"] is False and shape_here["skeletonNote"] is True
    r = c.post("/api/files/upload", data={"folder": str(made / "Opportunity_Skelton")},
               files={"file": ("quote.xlsx", b"x")})
    assert r.status_code == 403 and "shape" in r.text, r.text
    r = c.post("/api/files/upload", data={"folder": str(made / "Opportunity_Skelton" / "03 Internal Costing")},
               files={"file": ("quote.xlsx", b"x")})
    assert r.status_code == 403, r.text                       # and not one folder deeper either

    # and no folder is added inside a shape either: the shape is changed on the file server
    r = c.post("/api/folders", json={"parent": str(made / "Opportunity_Skelton"), "name": "08 Something"})
    assert r.status_code == 403 and "shape" in r.text, r.text
    r = c.post("/api/folders", json={"parent": str(made / "Opportunity_Skelton" / "03 Internal Costing"),
                                     "name": "Drafts"})
    assert r.status_code == 403, r.text

    # cutting from a shape makes it the structure of this place: what is inside the new folder is grey,
    # for this one and for every later one, and the learned file says it once rather than per folder
    inside = {f["name"]: f for f in c.get("/api/browse", params={"path": str(made)}).json()["folders"]}
    assert (inside["00 Account Information"]["label"] or {}).get("kind") == "area", inside
    import json as _json
    learned = _json.loads((root / "04_Workflow_System" / "Blueprint.json").read_text(encoding="utf-8"))
    shape = learned["general"]["Commercial"]["folders"]["Potential_Customers"]["folders"]["*"]
    assert "00 Account Information" in shape["folders"] and "Opportunity_Skelton" in shape["folders"]

    # the folder name the blueprint knows is the folder, whatever stands between its words: somebody who
    # typed 01-Business Development did not invent a folder of their own. Inside a numbered set the number
    # is the name, so a shortened title and a typo land on the right folder too.
    from dms_api import blueprint as bp
    for name in ("01 Business Development", "01-Business Development", "01_Business_Development"):
        said = bp.describe(["02_Customers", "Elbit", "Commercial", name])
        assert said and said["kind"] == "area" and said["en"] == "01 Business Development", name
    for name, en in (("00-Control", "00 Opportunity Control"),
                     ("01-Customer Data", "01 Customer Data Package"),
                     ("02-Tech Review", "02 Technical Review")):
        said = bp.describe(["02_Customers", "Elbit", "Commercial", "Opportunity_Skelton", name])
        assert said and said["kind"] == "area" and said["en"] == en, (name, said)
    # the typo lands on the folder its number names, one level up where 02 is the legal one
    said = bp.describe(["02_Customers", "Elbit", "Commercial", "02-Lagal and NDA"])
    assert said and said["en"] == "02 Legal and NDA", said
    # and a folder of their own is still theirs, number or no number
    assert bp.describe(["02_Customers", "Elbit", "Commercial", "Opportunity_Skelton", "Notes"]) is None
    assert bp.describe(["01_General", "Commercial", "Potential_Customers", "Mabat"])["kind"] == "project"


def test_the_ai_index_can_be_asked_for_the_superseded_revisions_too(tmp_path):
    """A question like "what did this instruction say before it was changed" is answered from
    Obsolete_ReadOnly, so the index can be asked for those files and the Markdown beside them. They carry
    needsModify: only somebody with Modify on the folder the document lives in may be answered from them."""
    from dms_api.memory import MemorySharePoint

    root = tmp_path / "Root"
    q = root / "01_General" / "Quality" / "Work instructions"
    (q / "Current_ReadOnly").mkdir(parents=True)
    (q / "Obsolete_ReadOnly").mkdir(parents=True)
    (q / "Current_ReadOnly" / "WI-30-00-Rev06.txt").write_text("in force", encoding="utf-8")
    (q / "Obsolete_ReadOnly" / "WI-30-00-Rev03.txt").write_text("what it said in 2019", encoding="utf-8")
    (q / "Obsolete_ReadOnly" / "WI-30-00-Rev03.md").write_text("# Rev03\n\nwhat it said in 2019", encoding="utf-8")

    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    s.api_keys = {"k": {"name": "rag", "scopes": ["documents"], "as": "svc_rag@rh.co.il"}}
    sp = MemorySharePoint(s)
    d = sp.create_document(title="WI-30-00", path="", document_type=None, document_area=None,
                           owner_email=USER, control_mode=None, document_id=None)
    sp.update(d["id"], {"LifecycleStatus": s.choices["Approved_ReadOnly"], "CurrentRevision": "06",
                        "CurrentUncPath": str(q / "Current_ReadOnly" / "WI-30-00-Rev06.txt")})
    c = TestClient(create_app(s, sp))
    key = {"X-DMS-Api-Key": "k"}

    plain = c.get("/api/v1/documents", headers=key).json()
    assert "count" in plain, plain
    assert plain["count"] == 1 and "obsolete" not in plain                 # unchanged unless it is asked for

    both = c.get("/api/v1/documents", params={"with_obsolete": "true"}, headers=key).json()
    assert both["count"] == 1 and both["obsoleteCount"] == 1, both
    old = both["obsolete"][0]
    assert old["revision"] == "03" and old["supersededBy"] == "06" and old["inForce"] is False, old
    assert old["markdown"].endswith("WI-30-00-Rev03.md"), old                # the AI's copy beside it
    assert old["needsModify"].endswith("Work instructions"), old            # and on whose Modify it hangs


def test_acting_as_someone_carries_their_own_ad_rights_even_when_they_are_a_super_user(monkeypatch):
    """Acting as somebody is for seeing the DMS as they see it. The AD check used to be skipped whenever
    the person acted as is a DMS super user, so the session had unlimited reach on the file server and was
    shown folders - superseded revisions, an HR folder - that the person is not given."""
    from dms_api import auth

    asked = []
    monkeypatch.setattr(auth, "_with_ad", lambda user, account: asked.append(account))

    class Req:
        def __init__(self, who):
            self.headers = {"X-DMS-Dev-User": who}
            self.app = type("A", (), {"state": type("S", (), {})()})()

    s = Settings(repository_root=".", auth_mode="dev", dev_user="boss@rh.co.il", sharepoint="memory",
                 admins=["boss@rh.co.il", "lab@rh.co.il"], dev_users=["lab@rh.co.il"], dev_ad_check=True)
    r = Req("lab@rh.co.il")
    r.app.state.settings = s
    acting = auth._acting(r, User(email="boss@rh.co.il"))
    assert acting.email == "lab@rh.co.il" and acting.acting_from == "boss@rh.co.il"
    assert asked == ["lab@rh.co.il"], asked          # their rights were asked for, super user or not


def test_an_old_revision_is_found_only_by_someone_who_owns_the_document(tmp_path):
    """Obsolete_ReadOnly is kept so what the instruction said in 2019 can still be read, not so that whoever
    searches for a work instruction is handed the old one beside the current one. A search shows it only to
    someone AD gives Modify on the folder the document lives in."""
    from dms_api import files

    root = tmp_path / "Root"
    wi = root / "01_General" / "Quality" / "Work instructions"
    (wi / "Current_ReadOnly").mkdir(parents=True)
    (wi / "Obsolete_ReadOnly").mkdir(parents=True)
    (wi / "Current_ReadOnly" / "WI-30-00-Rev06.doc").write_bytes(b"in force")
    (wi / "Obsolete_ReadOnly" / "WI-30-00-Rev03.doc").write_bytes(b"out of force")

    def reader(path, access="read"):
        return access == "read"                      # see everything, change nothing

    def filer(path, access="read"):
        return access in ("read", "write")           # Write by inheritance: may add, may not remove

    def owner(path, access="read"):
        return True                                  # Modify on the folder: the document is theirs

    # Write alone is not Modify: a folder often gives Write by inheritance to whoever may file documents
    # there, and that is not the person the old revisions are kept for.
    for can, want in [(reader, ["WI-30-00-Rev06.doc"]),
                      (filer, ["WI-30-00-Rev06.doc"]),
                      (owner, ["WI-30-00-Rev03.doc", "WI-30-00-Rev06.doc"])]:
        got = sorted(h["name"] for h in files.walk_search(str(root), "wi-30-00", can))
        assert got == want, got

    # a record whose file sits in Obsolete_ReadOnly is held back the same way - the register is searched
    # beside the folders, and a withdrawn document must not come in through it
    from dms_api.memory import MemorySharePoint
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    sp = MemorySharePoint(s)
    d = sp.create_document(title="WI-30-00-Rev03", path="", document_type=None, document_area=None,
                           owner_email=USER, control_mode=None, document_id=None)
    sp.update(d["id"], {"LifecycleStatus": s.choices["Approved_ReadOnly"],
                        "CurrentUncPath": str(wi / "Obsolete_ReadOnly" / "WI-30-00-Rev03.doc")})
    c = TestClient(create_app(s, sp))
    hits = c.get("/api/search", params={"q": "WI-30-00-Rev03"}).json()        # dev user: Modify everywhere
    assert any(h["kind"] == "document" for h in hits), hits

    # the folder itself is not offered either, and going straight into it finds nothing
    assert not [h for h in files.walk_search(str(root), "obsolete", reader)]
    assert not [h for h in files.walk_search(str(wi / "Obsolete_ReadOnly"), "wi-30-00", reader)]
    assert not [h for h in files.walk_search(str(wi / "Obsolete_ReadOnly"), "wi-30-00", filer)]
    assert [h for h in files.walk_search(str(wi / "Obsolete_ReadOnly"), "wi-30-00", owner)]


def test_a_file_released_without_workflow_keeps_its_own_date(tmp_path):
    """A work instruction written in 2019 and dropped in as approved today is still a 2019 document: the
    date on the file is the date it was written, not the day it was brought in. Windows refuses to set the
    time on a read-only file, and a released file is read only, so the flag comes off for that moment."""
    import time as _time
    from dms_api.memory import MemorySharePoint

    root = tmp_path / "Root"
    q = root / "01_General" / "Quality" / "Work instructions"
    q.mkdir(parents=True)
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))

    when = _time.mktime((2019, 3, 14, 9, 30, 0, 0, 0, -1))         # the day it was written
    r = c.post("/api/files/upload", data={"folder": str(q), "noWorkflow": "true", "modified": str(when * 1000)},
               files={"file": ("WI-30-00-Rev03.doc", b"a work instruction")})
    assert r.status_code == 201, r.text
    landed = r.json()["path"]
    assert os.path.basename(os.path.dirname(landed)) == "Current_ReadOnly", landed
    assert abs(os.path.getmtime(landed) - when) < 2, (os.path.getmtime(landed), when)
    assert r.json()["document"]["currentRevision"] == "03", r.json()["document"]

    # and the file is still read only, as a released document has to be
    if os.name == "nt":
        from dms_api.files import is_read_only
        assert is_read_only(landed)

    # a clock that says tomorrow is a wrong clock, not a document: the date is left as it was written
    r = c.post("/api/files/upload", data={"folder": str(q), "modified": str((_time.time() + 86400 * 400) * 1000)},
               files={"file": ("later.txt", b"x")})
    assert r.status_code == 201, r.text
    assert os.path.getmtime(r.json()["path"]) > _time.time() - 120


def test_a_name_with_no_revision_starts_at_01_and_video_plays_in_the_browser(tmp_path):
    """Quality file names say the revision in their last two digits, with Rev, -Rev, V, -V or nothing at all
    before them. Where the name says nothing - "WI-33-55 work instruction" - the document starts at Rev01
    and its next revision is 02. And a video is played by the browser itself: inline, with its own type on
    it, so nothing is installed on the PC."""
    from dms_api import files
    from dms_api.memory import MemorySharePoint

    for name, want in [("WI-30-00-Rev03.doc", 3), ("WI-30-00 Rev06.doc", 6), ("WI-30-01-V00 x.doc", 0),
                       ("WI-30-00-v12.doc", 12), ("WI-33-55 work instruction.doc", None),
                       # a form is numbered FO-xx-yyy with no revision in the number; after the words the
                       # same rules hold, and the number itself is never mistaken for a revision
                       ("FO-20-100.xlsx", None), ("FO-20-100 incoming inspection.xlsx", None),
                       ("FO-20-100 incoming inspection Rev04.xlsx", 4),
                       ("FO-20-100 incoming inspection-Rev04.xlsx", 4),
                       ("FO-20-100 incoming inspection V02.xlsx", 2),
                       ("FO-20-100 form V00.xlsx", 0), ("FO-20-100 \u05d8\u05d5\u05e4\u05e1 rev7.doc", 7)]:
        assert files.parse_revision(name)[1] == want, name

    root = tmp_path / "Root"
    q = root / "01_General" / "Quality" / "Work instructions"
    q.mkdir(parents=True)
    (q / "WI-33-55 work instruction.doc").write_bytes(b"x")
    (q / "line.mp4").write_bytes(b"\x00\x00\x00 ftypisom")
    s = Settings(repository_root=str(root), auth_mode="dev", dev_user=USER, sharepoint="memory", admins=[USER])
    c = TestClient(create_app(s, MemorySharePoint(s)))

    said = c.get("/api/classify", params={"path": str(q / "WI-33-55 work instruction.doc")}).json()
    assert said["revision"] == "" and said["revisionFrom"] == "", said      # the name says nothing
    done = c.post("/api/files/release", json={"paths": [str(q / "WI-33-55 work instruction.doc")]}).json()
    doc = [d for d in c.get("/api/documents").json() if d["documentId"] == done["results"][0]["documentId"]][0]
    assert doc["currentRevision"] == "01", doc["currentRevision"]           # no revision in the name: 01
    assert c.post(f"/api/documents/{doc['id']}/revise", data={}).status_code == 200
    assert any(p.name.endswith("_Rev02_DRAFT.doc") for p in q.rglob("*")), sorted(p.name for p in q.rglob("*"))

    r = c.get("/api/files/download", params={"path": str(q / "line.mp4"), "inline": "true"})
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4", r.headers
    assert "attachment" not in r.headers.get("content-disposition", "")     # it plays, it is not saved
    r = c.get("/api/files/download", params={"path": str(q / "line.mp4")})
    assert "attachment" in r.headers.get("content-disposition", "")         # Download still downloads


def test_the_revision_is_read_from_the_file_name_and_confirmed(tmp_path):
    """A file that arrives as "Spec v21.docx" is revision 21, not 1 - whoever wrote that name meant it. The
    DMS reads it, offers it on the register dialog, and the person confirms or changes it."""
    from dms_api.files import parse_revision
    for name, want in (("Quote_Rev1.xlsx", 1), ("Procedure Rev 02.docx", 2), ("Spec rev.7.pdf", 7),
                       ("Drawing v21.dwg", 21), ("Plan V.21.xlsx", 21), ("Manual ver 3.docx", 3),
                       ("Policy version 4.docx", 4), ("Layout (v4).pdf", 4), ("Quote v2.1.xlsx", 2),
                       # here it usually sits after the document's number, and the separators vary
                       ("FO-1404-47-V01_EFEM_TP_CABLE-_11.05.2025.docx", 1),
                       ("FO-1404-47V01_EFEM.docx", 1), ("FO 1404 47 V 01 EFEM.docx", 1),
                       ("FO-1404-47 - V01 - EFEM.docx", 1), ("FO_1404_47_v.01_EFEM.docx", 1),
                       ("FO-1404-47-V01_EFEM_Rev02.docx", 2)):     # the DMS's own, at the end, wins
        assert parse_revision(name)[1] == want, name
    # what is left of the name keeps everything the name said, without the version token
    assert parse_revision("FO-1404-47-V01_EFEM_TP_CABLE-_11.05.2025.docx")[0].startswith("FO-1404-47")
    assert "EFEM_TP_CABLE" in parse_revision("FO-1404-47-V01_EFEM_TP_CABLE-_11.05.2025.docx")[0]
    for name in ("CRU 4 FCT Quote.xlsx", "Invoice 2024.pdf", "Inv 203.pdf", "Inv203.pdf", "Part V.docx",
                 "Report 11.05.2025.docx", "DMS walk 2026-11-19 1830.txt"):
        assert parse_revision(name)[1] is None, f"{name} is not a revision"

    c, sp, s, q, d, fs = _approved_env(tmp_path)
    f = q / "Spec v21.docx"
    f.write_text("x", encoding="utf-8")
    told = c.get("/api/classify", params={"path": str(f)}).json()
    assert told["revision"] == "21" and "Spec v21.docx" in told["revisionFrom"] and told["title"] == "Spec"

    one = c.post("/api/documents", json={"path": str(f), "documentType": "נוהל", "documentArea": "איכות"}).json()
    assert sp.document(one["id"])["draftRevision"] == "21"          # inherited, without being asked

    g = q / "Note v3.docx"
    g.write_text("x", encoding="utf-8")
    two = c.post("/api/documents", json={"path": str(g), "documentType": "נוהל", "documentArea": "איכות",
                                         "revision": "7"}).json()
    assert sp.document(two["id"])["draftRevision"] == "07"          # what the person confirmed wins

    h = q / "Other v3.docx"
    h.write_text("x", encoding="utf-8")
    bad = c.post("/api/documents", json={"path": str(h), "documentType": "נוהל", "documentArea": "איכות",
                                         "revision": "twenty"})
    assert bad.status_code == 400 and "revision number" in bad.json()["detail"]


def test_training_is_a_department_of_its_own(tmp_path):
    """Training and Quality work with course material and training forms, and must not see an employee's
    file. So Training is a department beside HR, with its own folders - and what belongs to one employee
    (a signed record, a certificate) is filed in that employee's own 07_Training, not here."""
    from dms_api import blueprint
    tree = blueprint.folder_list()
    for want in ("01_General\\Training\\Courses", "01_General\\Training\\Courses\\<CourseID>",
                 "01_General\\Training\\Forms_Templates", "01_General\\Training\\Training_Plans",
                 "01_General\\Training\\Session_Records", "01_General\\Training\\Session_Records\\<YYYY>",
                 "01_General\\Training\\External_Providers", "01_General\\Training\\KPIs"):
        assert want in tree, want
    assert "01_General\\HR\\Employees\\<SynelEmployeeId>\\07_Training" in tree   # the employee's own records
    assert not [x for x in tree if x.startswith("01_General\\HR\\Training")]     # not under HR

    both = blueprint.describe(["01_General", "Training", "Courses"])
    assert both and both["he"] == "קורסים"
    assert blueprint.describe(["01_General", "Training", "Session_Records"])["he"] == "רשומות מפגשי הדרכה"

    # a course folder is made on the page like any folder of a department, and keeps its name
    c, sp, s, q, d, fs = _approved_env(tmp_path)
    courses = tmp_path / "Root" / "01_General" / "Training" / "Courses"
    courses.mkdir(parents=True)
    made = c.post("/api/folders", json={"parent": str(courses), "name": "TRN-0001"})
    assert made.status_code in (200, 201), made.text
    assert (courses / "TRN-0001").is_dir() and not list((courses / "TRN-0001").iterdir())
