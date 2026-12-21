"""The repository tree from blueprint IT-DOC-BP-001 Appendix A (the same tree that
scripts/New-DmsFileServerTree.ps1 creates), with English and Hebrew names and short hints, so the
page can guide users to the right folder. "*" stands for any customer or project folder."""
from __future__ import annotations

import re

import os

# name: (English, Hebrew, children) or (English, Hebrew, children, hint EN, hint HE)
N = dict


def _dev_stages() -> dict:
    return N({
        "01_Quotation": ("01 Quotation", "01 הצעת מחיר", {}),
        "02_SOW": ("02 Statement of work", "02 תכולת עבודה (SOW)", {}),
        "03_SRS": ("03 Requirements (SRS)", "03 דרישות מערכת (SRS)", {}),
        "04_PDR": ("04 Preliminary design review", "04 סקר תכן מקדים (PDR)", {}),
        "05_CDR": ("05 Critical design review", "05 סקר תכן קריטי (CDR)", {}),
        "06_Implementation": ("06 Implementation", "06 מימוש", {}),
        "07_FAT": ("07 Factory acceptance (FAT)", "07 בדיקות קבלה במפעל (FAT)", {}),
        "08_SAT": ("08 Site acceptance (SAT)", "08 בדיקות קבלה באתר (SAT)", {}),
        "09_FDR": ("09 Final design review", "09 סקר תכן סופי (FDR)", {}),
        "10_Project_Deliverables": ("10 Project deliverables", "10 תוצרי פרויקט", {}),
        "Archive": ("Archive", "ארכיון", {}),
    })


def _same(*names: str) -> dict:
    return {n: (n.replace("_", " "), n.replace("_", " "), {}) for n in names}


# A product of a customer: 02_Customers\<Customer>\Develop\Products\<Product>, with the development stages.
# (Called "project" in the code and the API: the customer's unit of work.)
PRODUCTS = ("Develop", "Products")
PROJECT = _dev_stages()


def _ate() -> dict:
    return N({
        "FCT": ("FCT", "FCT", _dev_stages()), "FTP": ("FTP", "FTP", {}),
        "ICT": ("ICT", "ICT", _same("Logging", "Source", "T1", "T4", "T5", "T9", "T10")),
        "JTAG": ("JTAG", "JTAG", _same("CopyToCurrent", "Logging", "T1", "T2"))})


# A single enquiry (PQ...): the gates it goes through, from Go/No-Go to the kickoff of the project. One of
# these is cut per enquiry from Opportunity_Skelton, which stands beside them in the customer's Commercial.
OPPORTUNITY = N({
    "00 Opportunity Control": ("00 Opportunity Control", "00 בקרת הזדמנות", {}, "G0 - Go/No-Go, the customer questionnaire", "G0 - Go/No-Go, שאלון לקוח"),
    "01 Customer Data Package": ("01 Customer Data Package", "01 חבילת נתוני לקוח", {}, "G1 - data register, the source files", "G1 - Data Register, תיקיית מקור"),
    "02 Technical Review": ("02 Technical Review", "02 סקר טכני", N({
        "02.1 Engineering Questionnaire": ("02.1 Engineering Questionnaire", "02.1 שאלון הנדסה", {}, "Engineering", "הנדסה"),
        "02.2 Quality Questionnaire": ("02.2 Quality Questionnaire", "02.2 שאלון איכות", {}, "Quality", "איכות"),
        "02.3 Operations Questionnaire": ("02.3 Operations Questionnaire", "02.3 שאלון תפעול", {}, "Operations", "תפעול")}),
        "G2 - DFM/DFT, NRE and the questionnaires", "G2 - DFM/DFT, NRE ושאלונים"),
    "03 Internal Costing": ("03 Internal Costing", "03 תמחיר פנימי", {}, "G3 - costing and the baseline - restricted", "G3 - תמחיר, Baseline - מוגבל"),
    "04 Proposals and Quotations": ("04 Proposals and Quotations", "04 הצעות מחיר", {}, "G4 - the signed PRR, the locked PDF", "G4 - PRR חתום, PDF נעול"),
    "05 Negotiation and Revisions": ("05 Negotiation and Revisions", "05 משא ומתן ומהדורות", {}, "The rounds with the customer", "מהדורות"),
    "06 Orders and Contracts": ("06 Orders and Contracts", "06 הזמנות וחוזים", {}, "G5 - the PO and the order review", "G5 - PO, סקר הזמנה"),
    "07 Project Handover": ("07 Project Handover", "07 מסירה לפרויקט", {}, "G6 - the kickoff", "G6 - Kickoff"),
    "99 Opportunity Archive": ("99 Opportunity Archive", "99 ארכיון הזדמנות", {}, "Lost, or No-Go", "הפסד / No-Go")})


CUSTOMER = N({
    "Customer_Profile": ("Customer profile", "פרופיל לקוח", {}, "Contacts, requirements, general agreements", "אנשי קשר, דרישות, הסכמים כלליים"),
    "Commercial": ("Commercial", "מסחרי", N({
        "00 Account Information": ("00 Account Information", "00 פרטי לקוח", {}, "Customer details and the customer questionnaire", "פרטי לקוח, שאלון לקוח"),
        "01 Business Development": ("01 Business Development", "01 פיתוח עסקי", {}, "Meetings and correspondence", "פגישות ותכתובת"),
        "02 Legal and NDA": ("02 Legal and NDA", "02 משפטי ו-NDA", {}, "NDA and framework agreements - restricted", "NDA והסכמי מסגרת - מוגבל"),
        "03 Opportunities": ("03 Opportunities", "03 הזדמנויות", {"*": ("", "", OPPORTUNITY, "One file per enquiry, cut from Opportunity_Skelton", "תיק לכל פנייה, נגזר מ-Opportunity_Skelton")},
                             "One file per enquiry", "תיק לכל פנייה"),
        "Opportunity_Skelton": ("Opportunity_Skelton", "Opportunity_Skelton", OPPORTUNITY,
                                "The shape every enquiry file is cut from", "השלד שכל תיק פנייה נגזר ממנו"),
        "99 Account Archive": ("99 Account Archive", "99 ארכיון לקוח", {}, "Not held any more", "ללא מחזיקה")}),
        "The customer file: details, legal, and one file per enquiry",
        "תיק הלקוח: פרטים, משפטי, ותיק לכל פנייה"),
    "Program": ("Program", "תוכנית", {}, "Program management of the customer", "ניהול התוכנית של הלקוח"),
    "Develop": ("Develop", "פיתוח", N({
        "AI_Automation": ("AI and automation", "AI ואוטומציה", {}),
        "ATEFiles": ("ATE files", "קבצי ATE", _ate(), "FCT, ICT, JTAG and FTP programs", "תוכניות FCT, ICT, JTAG ו-FTP"),
        "Products": ("Products", "מוצרים", {"*": ("", "", PROJECT, "Product: development stages 01-10", "מוצר: שלבי פיתוח 01-10")},
                     "One folder per product", "תיקייה לכל מוצר")}),
        "Products, ATE files, AI and automation", "מוצרים, קבצי ATE, AI ואוטומציה"),
    "Engineering": ("Engineering", "הנדסה", {}, "Engineering data of the customer's products", "נתוני הנדסה של מוצרי הלקוח"),
    "DFM": ("DFM", "DFM", {}, "Design for manufacturing reviews", "סקרי התאמה לייצור"),
    "DFT": ("DFT", "DFT", {}, "Design for test reviews", "סקרי התאמה לבדיקה"),
    "NPI": ("NPI", "הכנסת מוצר חדש (NPI)", {}, "New product introduction", "הכנסת מוצר חדש"),
    "Process_Engineering": ("Process engineering", "הנדסת תהליך", N({
        "Assembly_Drawings": ("Assembly drawings", "שרטוטי הרכבה", {}),
        "Work_Instructions": ("Work instructions", "הוראות עבודה", {}),
        "Process_Flow": ("Process flow", "תהליך ייצור", {}), "Machine_Programs": ("Machine programs", "תוכניות מכונה", {}),
        "Stencil": ("Stencil", "סטנסיל", {}), "Pick_and_Place": ("Pick and place", "Pick and Place", {}),
        "Fixtures": ("Fixtures", "מתקנים", {}), "Photos": ("Photos", "תמונות", {}), "Videos": ("Videos", "סרטונים", {})}),
        "Work instructions, assembly drawings, machine programs", "הוראות עבודה, שרטוטי הרכבה, תוכניות מכונה"),
    "QC": ("QC", "בקרת איכות", N({
        "PPAP": ("PPAP", "PPAP", {}), "PFMEA": ("PFMEA", "PFMEA", {}), "Control_Plan": ("Control plan", "תוכנית בקרה", {}),
        "NCR": ("NCR", "אי-התאמה (NCR)", {}), "CAR": ("CAR", "פעולה מתקנת (CAR)", {}), "8D": ("8D", "8D", {}),
        "Certificates": ("Certificates", "תעודות", {}), "Audits": ("Audits", "מבדקים", {})}),
        "PPAP, PFMEA, NCR, certificates", "PPAP, PFMEA, אי-התאמות, תעודות"),
    "QC_Standards": ("QC standards", "תקני בקרת איכות", {}, "The customer's quality standards", "תקני האיכות של הלקוח"),
    "Supply_chain": ("Supply chain", "שרשרת אספקה", {}, "Customer-supplied material, forecasts, logistics", "חומר מהלקוח, תחזיות, לוגיסטיקה"),
    "IT": ("IT", "מערכות מידע", {}),
    "Shared": ("Shared", "משותף", {}, "Files shared with the customer", "קבצים משותפים עם הלקוח"),
    "Archive": ("Archive", "ארכיון", {}),
})


MANAGEMENT = N({k: (en, he, {}) for k, en, he in (
    ("Company_Profile", "Company profile", "פרופיל חברה"), ("Company_Strategy", "Company strategy", "אסטרטגיה"),
    ("Commercial", "Commercial", "מסחרי"), ("Sales_Marketing", "Sales and marketing", "מכירות ושיווק"),
    ("Engineering", "Engineering", "הנדסה"), ("Process_Engineering", "Process engineering", "הנדסת תהליך"),
    ("Production", "Production", "ייצור"),
    ("Project_Management", "Project management", "ניהול פרויקטים"), ("Supply_chain", "Supply chain", "שרשרת אספקה"),
    ("Quality and Standards", "Quality and standards", "איכות ותקנים"), ("RA_Certifications", "RA and certifications", "רגולציה והסמכות"),
    ("HR", "HR", "משאבי אנוש"), ("Training", "Training", "הדרכה"), ("Finance", "Finance", "כספים"), ("Legal", "Legal", "משפטי"),
    ("IT", "IT", "מערכות מידע"), ("DB_Management", "DB_Management", "DB_Management"),
    ("Archive", "Archive", "ארכיון"))})
# What this company really has under General, beside the areas every company has. The folders are here
# rather than learned from the file server so that a new installation - and every customer cut from the
# skeleton - starts with the same structure, named in both languages.
MANAGEMENT["Management"] = ("Management", "הנהלה", {}, "Management's own documents", "מסמכי ההנהלה")
MANAGEMENT["Develop"] = ("Develop", "פיתוח", {}, "Development across the company's products", "פיתוח החוצה את מוצרי החברה")
MANAGEMENT["Operations"] = ("Operations", "תפעול", N({
    "Production": ("Production", "ייצור", {}, "The production floor", "רצפת הייצור"),
    "Program Management": ("Program management", "ניהול תוכניות", {}, "Programs across customers", "תוכניות החוצות לקוחות"),
    "Project_Management": ("Project management", "ניהול פרויקטים", {}, "Projects, schedules, follow-up", "פרויקטים, לוחות זמנים ומעקב")}),
    "Production, programs and projects", "ייצור, תוכניות ופרויקטים")
MANAGEMENT["Production_Engineering"] = ("Production engineering", "הנדסת ייצור", N({
    "Process_Engineering": ("Process engineering", "הנדסת תהליך", {}, "Process flow, work instructions, machine programs", "תהליך ייצור, הוראות עבודה, תוכניות מכונה"),
    "Configuration": ("Configuration", "ניהול תצורה", {}, "What is in force, and what changed", "מה בתוקף ומה השתנה"),
    "Opex": ("Opex", "הוצאות תפעול", {}, "Operating cost and continuous improvement", "עלות תפעול ושיפור מתמיד")}),
    "Process engineering, configuration, operating cost", "הנדסת תהליך, ניהול תצורה, עלות תפעול")
# One folder of Quality is the DMS's own: the validation of the DMS itself - the specification, the SQA,
# the protocols and the signed reports - is a controlled document set like any other, and it is kept where
# QA keeps its records. Each revision of the software is a revision of these, released into their
# Current_ReadOnly, and the revision it replaces moves to Obsolete_ReadOnly beside it.
MANAGEMENT["Quality"] = ("Quality", "איכות", N({
    "DMS_Validation": ("DMS validation", "ולידציה של ה-DMS", {},
                       "The validation of the DMS itself: specification, SQA, protocols, signed reports - "
                       "one revision per software revision",
                       "הוולידציה של ה-DMS עצמו: מפרט, SQA, פרוטוקולים ודוחות חתומים, גרסה לכל גרסת תוכנה")}),
                         "The quality of what is made", "האיכות של מה שמיוצר")
MANAGEMENT["Supply_Chain"] = ("Supply chain", "שרשרת אספקה", N({
    "Purchasing": ("Purchasing", "רכש", {}, "Suppliers, orders, prices", "ספקים, הזמנות, מחירים"),
    "Planning_logistic": ("Planning and logistics", "תכנון ולוגיסטיקה", {}, "Planning, forecasts, shipping", "תכנון, תחזיות, משלוחים")}),
    "Purchasing, planning and logistics", "רכש, תכנון ולוגיסטיקה")

# One folder per employee, and one folder that is the shape they are cut from - the same idea as the
# customer skeleton: the folders are here, the AD permissions on them live on the file server and are
# copied from the skeleton, so the three restricted folders stay restricted in every employee's file.
EMPLOYEE = N({k: (en, he, {}, note, note_he) for k, en, he, note, note_he in (
    ("01_Personal", "Personal details and contact", "פרטים אישיים ויצירת קשר", "", ""),
    ("02_Employment", "Employment details", "פרטי העסקה", "", ""),
    ("03_Contracts", "Contracts and amendments", "חוזים ותיקונים", "", ""),
    ("04_Compensation", "Pay and compensation", "מסמכי שכר ותגמול",
     "Restricted HR group only", "לקבוצת משאבי אנוש המורשית בלבד"),
    ("05_Attendance_Leave", "Attendance and leave", "נוכחות והיעדרויות", "", ""),
    ("06_Onboarding", "Onboarding", "קליטה", "", ""),
    ("07_Training", "Training and certification", "הדרכות והסמכות", "", ""),
    ("08_Performance", "Performance reviews", "הערכת ביצועים", "", ""),
    ("09_Equipment", "Equipment issued", "ציוד מוקצה", "", ""),
    ("10_Correspondence", "HR correspondence", "התכתבויות משאבי אנוש", "", ""),
    ("11_Acknowledgments", "Acknowledgments", "אישורי קריאה", "", ""),
    ("12_Disciplinary", "Disciplinary", "משמעת",
     "Restricted HR group only", "לקבוצת משאבי אנוש המורשית בלבד"),
    ("13_Medical", "Medical", "רפואי",
     "Restricted HR group only", "לקבוצת משאבי אנוש המורשית בלבד"),
    ("14_Offboarding", "Offboarding", "סיום העסקה", "", ""))})

# A candidate is not an employee yet: no Synel number, so no employee file - and a CV that came FROM a
# person must not sit in Shared, whose files are shared OUT by link. So candidates have folders of their
# own, cut from a skeleton of their own, and on the day the person is hired what was filed there moves into
# their employee file. Rejected or cancelled, the folder is moved whole to the obsolete tree, read only.
CANDIDATE = N({k: (en, he, {}, "", "") for k, en, he in (
    ("01_CV", "CV", "קורות חיים"),
    ("02_Interviews", "Interviews", "ראיונות"),
    ("03_Approval", "Hiring approval", "אישור גיוס"))})

MANAGEMENT["HR"] = ("HR", "משאבי אנוש", N({
    "Shared": ("Shared", "משותף", {}, "Files shared with potential employees and the share log",
               "קבצים ששותפו עם מועמדים לעבודה ויומן השיתופים"),
    "Candidates": ("Candidates", "מועמדים", N({
        "Candidate_Skeleton": ("Candidate skeleton", "שלד תיק מועמד", CANDIDATE,
                               "The shape every candidate folder is cut from: its folders and the AD "
                               "permissions on them, never a document",
                               "השלד שכל תיק מועמד נגזר ממנו: התיקיות וההרשאות עליהן, ללא מסמכים"),
        "*": ("", "", CANDIDATE, "One candidate, by their HRPortal candidate number (CAND-0001)",
              "מועמד אחד, לפי מספר המועמד ב-HRPortal")}),
        "One folder per candidate, cut from the skeleton", "תיקייה לכל מועמד, נגזרת מהשלד"),
    "Candidates_Obsolete_ReadOnly": ("Candidates - archive (read only)", "מועמדים - ארכיון לקריאה בלבד", {},
                                     "Rejected or cancelled candidates, moved here whole and read only",
                                     "מועמדים שנדחו או שהגיוס בוטל, מועברים לכאן בשלמותם ולקריאה בלבד"),
    "Employees_Obsolete_ReadOnly": ("Employees - archive (read only)", "תיקי עובדים - ארכיון לקריאה בלבד", {},
                                    "Former employees' files, moved here whole and read only, never deleted",
                                    "תיקי עובדים שעזבו, מועברים לכאן בשלמותם ולקריאה בלבד, ואינם נמחקים"),
    "Employees": ("Employees", "תיקי עובדים", N({
        "Employee_Skeleton": ("Employee skeleton", "שלד תיק עובד", EMPLOYEE,
                              "The shape every employee file is cut from: its folders and the AD "
                              "permissions on them, never a document",
                              "השלד שכל תיק עובד נגזר ממנו: התיקיות וההרשאות עליהן, ללא מסמכים"),
        "*": ("", "", EMPLOYEE, "One employee, by their Synel employee ID", "עובד אחד, לפי מספר עובד בסינל")}),
        "One folder per employee, cut from the skeleton", "תיקייה לכל עובד, נגזרת מהשלד"),
    "Forms_Templates": ("HR forms and templates", "טפסי משאבי אנוש", {},
                        "The forms HR offers; only a released revision is offered to an employee",
                        "הטפסים של משאבי אנוש; מוצעת רק גרסה משוחררת"),
    "Policies": ("HR policies", "נהלי משאבי אנוש", {},
                 "Controlled HR policies employees read and acknowledge",
                 "נהלי משאבי אנוש מבוקרים שהעובדים קוראים ומאשרים")}))
# A customer who is not a customer yet: the same file, kept under Commercial until there is an order and
# the customer gets a folder of their own under 02_Customers.
POTENTIAL_CUSTOMER = N({
    "00 Account Information": ("00 Account Information", "00 פרטי לקוח", {}, "Customer details and the customer questionnaire", "פרטי לקוח, שאלון לקוח"),
    "01 Business Development": ("01 Business Development", "01 פיתוח עסקי", {}, "Meetings and correspondence", "פגישות ותכתובת"),
    "02 Legal and NDA": ("02 Legal and NDA", "02 משפטי ו-NDA", {}, "NDA and framework agreements - restricted", "NDA והסכמי מסגרת - מוגבל"),
    "03 Opportunities": ("03 Opportunities", "03 הזדמנויות", {"*": ("", "", OPPORTUNITY, "One file per enquiry", "תיק לכל פנייה")},
                         "One file per enquiry", "תיק לכל פנייה"),
    "Opportunity_Skelton": ("Opportunity_Skelton", "Opportunity_Skelton", OPPORTUNITY,
                            "The shape every enquiry file is cut from", "השלד שכל תיק פנייה נגזר ממנו"),
    "99 Account Archive": ("99 Account Archive", "99 ארכיון לקוח", {}, "Not held any more", "ללא מחזיקה")})
MANAGEMENT["Commercial"] = ("Commercial", "מסחרי", N({
    "Potential_Customers": ("Potential_Customers", "לקוחות פוטנציאליים", N({
        "Potential_Customer_Skelton": ("Potential_Customer_Skelton", "Potential_Customer_Skelton",
                                       POTENTIAL_CUSTOMER,
                                       "The shape every potential customer is cut from",
                                       "השלד שכל לקוח פוטנציאלי נגזר ממנו"),
        "*": ("", "", POTENTIAL_CUSTOMER, "One file per potential customer", "תיק לכל לקוח פוטנציאלי")}),
        "One file per potential customer, cut from the shape beside them",
        "תיק לכל לקוח פוטנציאלי, נגזר מהשלד שלצידם)")}))
MANAGEMENT["Supply_chain"] = ("Supply chain", "שרשרת אספקה", N({"Planners": ("Planners", "תכנון", {})}))
# Quality and Standards is a department of the skeleton; what people arrange inside it is theirs. Those
# folders used to be part of the blueprint, which made them grey - not to be renamed or deleted by anyone -
# and that is not what they are.
MANAGEMENT["Quality and Standards"] = ("Quality and standards", "איכות ותקנים", {},
                                       "Company quality procedures and standards", "נהלי האיכות והתקנים של החברה")

# Every department measures itself, and the numbers belong where the work is: one KPIs folder in each, so a
# KPI pack is looked for in the same place whichever department it is, and nobody invents a name for it.
# Training stays a department of its own, beside HR and not under it: Training and Quality work with course
# material and training forms, and must not see an employee's file (pay, CV, medical). What belongs to one
# employee - a signed record, a certificate, an OJT sign-off - is filed in that employee's own 07_Training.
MANAGEMENT["Training"] = ("Training", "הדרכה", N({
    "Courses": ("Courses", "קורסים", N({
        "*": ("", "", {}, "One course, by its HRPortal course id (TRN-0001)", "קורס אחד, לפי מזהה הקורס")}),
        "Course content, one folder per course", "תוכן הקורסים, תיקייה לכל קורס"),
    "Forms_Templates": ("Training forms", "טפסי הדרכה", {},
                        "The controlled training forms; only a released revision is offered",
                        "טפסי ההדרכה המבוקרים; מוצעת רק גרסה משוחררת"),
    "Training_Plans": ("Training plans", "תוכניות הדרכה", {},
                       "The annual plan and the approved training matrix", "התוכנית השנתית ומטריצת ההדרכה"),
    "Session_Records": ("Session records", "רשומות מפגשי הדרכה", N({
        "*": ("", "", {}, "One year of signed attendance sheets", "שנה אחת של דפי נוכחות חתומים")}),
        "Signed attendance sheets of group sessions", "דפי נוכחות חתומים של מפגשים קבוצתיים"),
    "External_Providers": ("External providers", "ספקי הדרכה חיצוניים", {},
                           "Agreements and course descriptions of external trainers, with nobody's certificates",
                           "הסכמים ותיאורי קורסים של מדריכים חיצוניים, ללא תעודות אישיות")}),
    "Courses, forms, plans and the records of what was taught", "קורסים, טפסים, תוכניות ורשומות ההדרכה")

KPIS = ("KPIs", "מדדים", {}, "The department's measures and the data behind them", "המדדים של המחלקה והנתונים שמאחוריהם")
for _k, _n in list(MANAGEMENT.items()):
    MANAGEMENT[_k] = (_n[0], _n[1], N({**(_n[2] or {}), "KPIs": KPIS})) + tuple(_n[3:])
# A customer is measured the same way, in the same place: one KPIs folder in the customer's own folder.
CUSTOMER["KPIs"] = ("KPIs", "מדדים", {}, "The measures of this customer and the data behind them",
                    "המדדים של הלקוח הזה והנתונים שמאחוריהם")

ROOT = N({
    "01_General": ("General", "כללי", MANAGEMENT, "Company-wide areas: procedures, standards, HR, finance",
                   "תחומי החברה: נהלים, תקנים, משאבי אנוש, כספים"),
    "02_Customers": ("Customers", "לקוחות",
                     # Other is not a customer: it is where anybody who is not a customer of their own is
                     # sent - a one-off recipient, a supplier, somebody asking for a document once. A share
                     # goes to a folder of this list and to that folder's own log, so there is one place to
                     # look afterwards instead of a folder invented from a name somebody typed.
                     N({"Other_Share": ("Other (shares)", "אחר (שיתופים)", N({
                                            "Shared": ("Shared", "משותף", {},
                                                       "The files shared with them and the share log",
                                                       "הקבצים ששותפו איתם ויומן השיתופים")}),
                                        "Anybody who is not a customer of their own: the files shared with them and the log",
                                        "כל מי שאינו לקוח בפני עצמו: הקבצים ששותפו איתם והיומן"),
                        # ...and the log of a share to somebody with no folder of their own at all, which
                        # the DMS keeps here, beside the customers rather than inside one of them.
                        "Shared": ("Shared", "משותף", {},
                                   "Files shared with somebody who is not a customer, and the share log",
                                   "קבצים ששותפו עם מי שאינו לקוח, ויומן השיתופים"),
                        # The skeleton is part of the structure, like the employees' and the candidates':
                        # it is the shape every new customer is cut from, so it is named by the blueprint
                        # and shown by its name, not left looking like a customer called Customer_Skeleton.
                        "Customer_Skeleton": ("Customer skeleton", "שלד לקוח", CUSTOMER,
                                              "The shape every new customer is cut from: its folders and "
                                              "the AD permissions on them, never a document",
                                              "השלד שכל לקוח חדש נגזר ממנו: התיקיות וההרשאות עליהן, ללא מסמכים"),
                        "*": ("", "", CUSTOMER, "Customer", "לקוח")}),
                     "One folder per customer, with its commercial files and products", "תיקייה לכל לקוח, עם המסמכים המסחריים והמוצרים"),
})
# 03_Operations_Staging, 04_Workflow_System and 05_Exchange_Quarantine are system folders, not shown to users.
HIDDEN_AT_ROOT = ("03_Operations_Staging", "04_Workflow_System", "05_Exchange_Quarantine")


# ---------------------------------------------------------------- what this company really has
# The blueprint above is the shape the DMS was written with; a company's own departments and the folders
# inside them are learned from the file server and kept beside it, so that a department somebody really
# made is as much "the structure" as one written here: grey in the page, not renamed or deleted from a
# row, with its own KPIs folder. scripts\Update-DmsBlueprint.ps1 (py -m dms_api.learn) writes the file.
LEARNED = os.path.join("04_Workflow_System", "Blueprint.json")

# The Hebrew of a folder learned from the file server. A company names its folders in English and the page
# is read in both languages, so a word the DMS knows is translated rather than left in English. What is not
# here keeps its own name, and the Hebrew written into Blueprint.json is never overwritten: correct it once
# in that file (or here, for everybody) and learning again keeps it.
HEBREW = {
    "operations": "תפעול", "production": "ייצור", "production engineering": "הנדסת ייצור",
    "manufacturing": "ייצור", "quality": "איכות", "quality assurance": "אבטחת איכות",
    "quality control": "בקרת איכות", "develop": "פיתוח", "development": "פיתוח", "r&d": "מחקר ופיתוח",
    "management": "הנהלה", "engineering": "הנדסה", "mechanics": "מכניקה", "electronics": "אלקטרוניקה",
    "software": "תוכנה", "hardware": "חומרה", "testing": "בדיקות", "test": "בדיקות", "lab": "מעבדה",
    "maintenance": "תחזוקה", "logistics": "לוגיסטיקה", "purchasing": "רכש", "procurement": "רכש",
    "warehouse": "מחסן", "shipping": "משלוחים", "planning": "תכנון", "planners": "תכנון",
    "projects": "פרויקטים", "project management": "ניהול פרויקטים", "products": "מוצרים",
    "customers": "לקוחות", "suppliers": "ספקים", "contracts": "חוזים", "quotations": "הצעות מחיר",
    "quotes": "הצעות מחיר", "rfq": "בקשות להצעת מחיר", "orders": "הזמנות", "pricing": "תמחור",
    "invoices": "חשבוניות", "finance": "כספים", "accounting": "הנהלת חשבונות", "budget": "תקציב",
    "hr": "משאבי אנוש", "training": "הדרכה", "safety": "בטיחות", "legal": "משפטי",
    "procedures": "נהלים", "instructions": "הוראות עבודה", "forms": "טפסים", "templates": "תבניות",
    "reports": "דוחות", "audits": "מבדקים", "certifications": "הסמכות", "standards": "תקנים",
    "drawings": "שרטוטים", "specifications": "מפרטים", "datasheets": "דפי נתונים", "manuals": "מדריכים",
    "presentations": "מצגות", "meetings": "ישיבות", "archive": "ארכיון", "shared": "משותף",
    "general": "כללי", "marketing": "שיווק", "sales": "מכירות", "support": "תמיכה", "service": "שירות",
    "it": "מערכות מידע", "security": "אבטחה", "kpis": "מדדים", "dashboards": "לוחות מחוונים",
}


def hebrew_of(name: str) -> str:
    """The Hebrew for a folder name, or the name itself. Underscores and case do not matter."""
    plain = name.replace("_", " ").replace("-", " ").strip()
    return HEBREW.get(plain.lower(), "")


def learn(root: str) -> int:
    """Merge the folders this company really has into the blueprint. Returns how many were added."""
    import json
    try:
        with open(os.path.join(root, LEARNED), encoding="utf-8") as f:
            found = json.load(f)
    except (OSError, ValueError):
        return 0
    added = 0

    def put(tree: dict, parts: list, names: dict) -> int:
        n = 0
        for name, kids in sorted(names.items()):
            node = tree.get(name) or next((v for k, v in tree.items() if k.lower() == name.lower()), None)
            if node is None:
                # "*" is "any folder in this place": it keeps its own name on the page, as a customer and a
                # product do, so it is learned with no label of its own.
                label = "" if name == "*" else (kids.get("en") or name.replace("_", " "))
                tree[name] = (label, "" if name == "*" else (kids.get("he") or hebrew_of(name) or label), N({}),
                              kids.get("hintEn", ""), kids.get("hintHe", ""))
                node = tree[name]
                n += 1
            n += put(node[2], parts + [name], kids.get("folders") or {})
        return n

    added += put(MANAGEMENT, ["01_General"], (found.get("general") or {}))
    added += put(CUSTOMER, ["02_Customers", "*"], (found.get("customer") or {}))
    for key, value in list(MANAGEMENT.items()):          # a department learned now gets its KPIs folder too
        if "KPIs" not in (value[2] or {}):
            MANAGEMENT[key] = (value[0], value[1], N({**(value[2] or {}), "KPIs": KPIS})) + tuple(value[3:])
    return added


# A folder the skeleton once made under another spelling. It is the same place, so it keeps its label and
# stays part of the skeleton instead of turning into somebody's own folder; new ones are made spelt properly.
ALIAS = {"enginnering": "Engineering"}


def _plain(name: str) -> str:
    """A folder name as the blueprint compares it: case, and what stands between the words, do not decide
    whether a folder is part of the structure. "01 Business Development", "01-Business Development" and
    "01_Business_Development" are the same folder - somebody typed it, and the DMS is not going to call a
    department its own invention over a hyphen."""
    return re.sub(r"[ _\-]+", " ", (name or "").strip()).casefold()


def _numbered(children: dict, name: str):
    """A folder named 00-Control where the blueprint says 00 Opportunity Control.

    Inside a numbered set of folders the number is the name: whoever typed 00-Control, 01-Customer Data or
    02-Lagal and NDA meant that folder, and the DMS is not going to call it a folder of their own over a
    shortened title or a typo. Only when exactly one folder in that place carries the number, so a number
    never decides between two of them.
    """
    head = re.match(r"\s*(\d{2})\b", name or "")
    if not head:
        return None
    same = [v for k, v in children.items()
            if k != "*" and re.match(rf"\s*{head.group(1)}\b", k)]
    return same[0] if len(same) == 1 else None


def _node(parts: list[str]):
    """The blueprint node for a folder path (parts relative to the root), or None."""
    node: tuple | None = ("", "", ROOT)
    for p in parts:
        children = node[2] if node else {}
        node = (children.get(p) or next((v for k, v in children.items() if k.lower() == p.lower()), None)
                or next((v for k, v in children.items() if _plain(k) == _plain(p)), None)
                or children.get(ALIAS.get(p.lower(), "\0")) or _numbered(children, p)
                or children.get("*"))
        if node is None:
            return None
    return node


def product_index(parts: list[str]) -> int | None:
    """Index of the product folder in a path (02_Customers/<c>/Develop/Products/<product>/...), else None."""
    n = 2 + len(PRODUCTS)
    if len(parts) > n and parts[0].lower() == "02_customers" and [p.lower() for p in parts[2:n]] == [p.lower() for p in PRODUCTS]:
        return n
    return None


def describe(parts: list[str]) -> dict | None:
    """Names and hint for a folder. A customer or project folder keeps its own name."""
    node = _node(parts)
    if not node or not parts:
        return None
    name = parts[-1]
    en, he = node[0] or name, node[1] or name           # customers and projects keep their own names
    if not node[0] and len(parts) == 2 and parts[0] == "02_Customers":
        # ...and a skeleton is not a customer, however that folder was spelt on this file server
        from .skeleton import LOOKS_LIKE
        if LOOKS_LIKE.match(name):
            node = ROOT["02_Customers"][2]["Customer_Skeleton"]
            en, he = node[0], node[1]
            hint = (node[3], node[4])
            return {"en": en, "he": he, "hintEn": hint[0], "hintHe": hint[1], "kind": "customer"}
    hint = (node[3], node[4]) if len(node) > 3 else ("", "")
    # A folder the blueprint matched with "*" is an instance, not structure: one product, one enquiry file,
    # one employee. It carries its own name and it is the people's to rename, move or remove - as a product
    # folder always was. Only the folders the blueprint names are held.
    above = _node(parts[:-1]) if len(parts) > 1 else None
    children = (above[2] if above else ROOT) or {}
    an_instance = ("*" in children and not any(_plain(k) == _plain(name) for k in children)
                   and _numbered(children, name) is None)
    kind = "customer" if len(parts) == 2 and parts[0] == "02_Customers" else \
           "project" if an_instance or product_index(parts) == len(parts) - 1 else "area"
    return {"en": en, "he": he, "hintEn": hint[0], "hintHe": hint[1], "kind": kind}


def leaves(tree: dict, prefix: tuple = ()) -> list[tuple]:
    """Every folder path (as name tuples) of a blueprint subtree, parents before children; "*" is skipped."""
    out = []
    for name, v in tree.items():
        if name == "*":
            continue
        out.append(prefix + (name,))
        out += leaves(v[2], prefix + (name,))
    return out


def order(parts: list[str]) -> list[str]:
    """Blueprint order of the expected subfolders of a folder (empty when not in the blueprint)."""
    node = _node(parts)
    return [k for k in (node[2] if node else {}) if k != "*"]


# "What are you saving?" -> where it belongs. {c} = the customer folder, {p} = the project folder.
SAVE_GUIDE = [
    ("rfq", "RFQ from the customer", "בקשה להצעת מחיר מהלקוח", "{c}/Commercial/03 Opportunities"),
    ("quotation", "Quotation", "הצעת מחיר", "{c}/Commercial/03 Opportunities"),
    ("contract", "Contract or purchase order", "חוזה או הזמנת רכש", "{c}/Commercial/03 Opportunities"),
    ("nda", "NDA", "הסכם סודיות", "{c}/Commercial/02 Legal and NDA"),
    ("pricing", "Pricing / costing", "תמחור", "{c}/Commercial/03 Opportunities"),
    ("sow", "Statement of work (SOW)", "תכולת עבודה (SOW)", "{p}/02_SOW"),
    ("srs", "Requirements (SRS)", "דרישות מערכת (SRS)", "{p}/03_SRS"),
    ("pdr", "Preliminary design review (PDR)", "סקר תכן מקדים (PDR)", "{p}/04_PDR"),
    ("cdr", "Critical design review (CDR)", "סקר תכן קריטי (CDR)", "{p}/05_CDR"),
    ("fat", "Factory acceptance test (FAT)", "בדיקות קבלה במפעל (FAT)", "{p}/07_FAT"),
    ("deliverable", "Product deliverable", "תוצר מוצר", "{p}/10_Project_Deliverables"),
    ("fct", "FCT program", "תוכנית FCT", "{c}/Develop/ATEFiles/FCT"),
    ("ict", "ICT program", "תוכנית ICT", "{c}/Develop/ATEFiles/ICT"),
    ("dfm", "DFM report", "דוח DFM", "{c}/DFM"),
    ("dft", "DFT report", "דוח DFT", "{c}/DFT"),
    ("npi", "NPI document", "מסמך NPI", "{c}/NPI"),
    ("work_instruction", "Work instruction", "הוראת עבודה", "{c}/Process_Engineering/Work_Instructions"),
    ("assembly", "Assembly drawing", "שרטוט הרכבה", "{c}/Process_Engineering/Assembly_Drawings"),
    ("ppap", "PPAP", "PPAP", "{c}/QC/PPAP"),
    ("pfmea", "PFMEA / control plan", "PFMEA / תוכנית בקרה", "{c}/QC/PFMEA"),
    ("ncr", "Non-conformance (NCR)", "אי-התאמה (NCR)", "{c}/QC/NCR"),
]


# Document type and area inherited from the blueprint folder (English keys of the SharePoint choices;
# LABELS gives the Hebrew value used on a Hebrew site). The deepest matching folder wins.
_C = "02_Customers/*"
_P = "02_Customers/*/Develop/Products/*"
CLASSIFY = {
    "01_General": ("Management", None),
    "01_General/Company_Profile": ("Management", "Company Profile"),
    "01_General/Company_Strategy": ("Management", "Strategy"),
    "01_General/RA_Certifications": ("Quality", None),
    "01_General/Process_Engineering": ("Manufacturing", "Procedure"),
    "01_General/Quality and Standards": ("Quality", "Procedure"),
    "01_General/Engineering": ("Development", "Procedure"),
    "01_General/Production": ("Manufacturing", "Procedure"),
    "01_General/Enginnering": ("Development", "Procedure"),      # the folder an older skeleton made
    "01_General/Commercial": ("Commercial", None),
    "01_General/Supply_chain/Planners": ("Manufacturing", None),
    "01_General/Supply_chain": ("Manufacturing", None),
    "01_General/Project_Management": ("Management", "Procedure"),
    "01_General/HR": ("Management", "Policy"),
    "01_General/IT": ("IT", "IT Procedure"),
    "01_General/DB_Management": ("IT", "IT Procedure"),
    _C: ("Commercial", None),
    f"{_C}/Commercial/RFQ": ("Commercial", "Quotation"),
    f"{_C}/Commercial/Quotations": ("Commercial", "Quotation"),
    f"{_C}/Commercial/Contracts": ("Commercial", "Contract / NDA"),
    f"{_C}/Commercial/NDA": ("Commercial", "Contract / NDA"),
    f"{_C}/Commercial/Pricing": ("Commercial", "Quotation"),
    f"{_C}/Develop": ("Development", None),
    f"{_C}/Develop/ATEFiles": ("Test Engineering", None),
    f"{_C}/Engineering": ("Development", None),
    f"{_C}/DFM": ("Manufacturing", None),
    f"{_C}/DFT": ("Test Engineering", None),
    f"{_C}/NPI": ("Development", None),
    f"{_C}/Process_Engineering": ("Manufacturing", None),
    f"{_C}/Process_Engineering/Work_Instructions": ("Manufacturing", "Work Instruction"),
    f"{_C}/QC": ("Quality", None),
    f"{_C}/QC/PFMEA": ("Quality", "PFMEA / Control Plan"),
    f"{_C}/QC/Control_Plan": ("Quality", "PFMEA / Control Plan"),
    f"{_C}/QC_Standards": ("Quality", None),
    f"{_C}/Program": ("Management", None),
    f"{_C}/Supply_chain": ("Manufacturing", None),
    _P: ("Development", None),
    f"{_P}/01_Quotation": ("Commercial", "Quotation"),
    f"{_P}/02_SOW": ("Development", "SOW"),
    f"{_P}/03_SRS": ("Development", "SRS"),
    f"{_P}/04_PDR": ("Development", "PDR / CDR"),
    f"{_P}/05_CDR": ("Development", "PDR / CDR"),
    f"{_P}/07_FAT": ("Development", "FAT / SAT / FDR"),
    f"{_P}/08_SAT": ("Development", "FAT / SAT / FDR"),
    f"{_P}/09_FDR": ("Development", "FAT / SAT / FDR"),
}
LABELS = {
    "Management": "ניהול", "Commercial": "מסחרי", "Development": "פיתוח", "Manufacturing": "ייצור",
    "Test Engineering": "הנדסת בדיקות", "Quality": "איכות", "Changes": "שינויים", "IT": "מערכות מידע",
    "Company Profile": "פרופיל חברה", "Strategy": "אסטרטגיה", "Policy": "מדיניות", "Procedure": "נוהל",
    "Quotation": "הצעת מחיר", "Contract / NDA": "חוזה / NDA", "SOW": "SOW - הגדרת עבודה", "SRS": "SRS - דרישות מערכת",
    "PDR / CDR": "PDR / CDR - סקר תכן", "FAT / SAT / FDR": "FAT / SAT / FDR - בדיקות קבלה",
    "Work Instruction": "הוראת עבודה", "Test Procedure": "נוהל בדיקה", "PFMEA / Control Plan": "PFMEA / תוכנית בקרה",
    "ECO / ECN": "ECO / ECN - הודעת שינוי", "IT Procedure": "נוהל מערכות מידע",
    "Workflow Required": "תהליך אישור חובה",
    "Collaboration": "שיתופי ללא תהליך",
}


def classify(parts: list[str]) -> dict:
    """{'area', 'type'} (English keys or None) for a folder (parts relative to the root). Customer and
    project names and the DMS workflow folders do not count."""
    from .config import WORKFLOW_FOLDERS
    parts = [p for p in parts if p not in WORKFLOW_FOLDERS]
    norm = list(parts)
    if len(norm) > 1 and norm[0].lower() == "02_customers":
        norm[1] = "*"
        k = product_index(norm)
        if k is not None:
            norm[k] = "*"
    keys = {k.lower(): v for k, v in CLASSIFY.items()}
    for n in range(len(norm), 0, -1):
        hit = keys.get("/".join(norm[:n]).lower())
        if hit:
            return {"area": hit[0], "type": hit[1]}
    return {"area": None, "type": None}


def choice(key: str | None, values: list[str]) -> str | None:
    """The site's value of a choice: the English key or its Hebrew label, whichever the site uses."""
    if not key:
        return None
    for v in (key, LABELS.get(key)):
        if v and v in values:
            return v
    return None


def folder_list() -> list[str]:
    """Every blueprint folder as a Windows path relative to the root, with <Customer> and <Project>
    for the instance folders. scripts/blueprint-folders.txt is this list (the tree script reads it)."""
    out = []

    def walk(tree, prefix):
        for name, v in tree.items():
            key = {"02_Customers": "<Customer>", PRODUCTS[-1]: "<Product>",
                   "Employees": "<SynelEmployeeId>", "Candidates": "<CandidateId>",
                   "Courses": "<CourseID>",
                   "Session_Records": "<YYYY>"}.get(prefix[-1] if prefix else "", None) \
                if name == "*" else name
            if key is None:
                continue
            path = prefix + [key]
            out.append("\\".join(path))
            walk(v[2], path)
    walk(ROOT, [])
    return out


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    print("\n".join(folder_list()))
