"""
auth_api.py - Application tier (LOCAL DEV BUILD).

One server for everything so far: the login endpoint, plus the requisition
list endpoints. Runs against your existing SQL Server. Same command as before:

    set CTC_DEV_AUTH=1
    uvicorn auth_api:app --reload
"""
# deploy test
import os
import hashlib

import bcrypt
import pyodbc
from fastapi import FastAPI, HTTPException, Depends, Request, Query
from pydantic import BaseModel

app = FastAPI()

from fastapi.middleware.cors import CORSMiddleware

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://black-ocean-002f0dc10.7.azurestaticapps.net"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

ADMIN_GROUP = "Administration"
VIEW_ALL_GROUPS = ("VP", "Principal")

LOCAL_CONN = (
    "Driver={ODBC Driver 18 for SQL Server};"
    "Server=Chris;"
    "Database=ChurchTeachersCollegeDB;"
    "Trusted_Connection=yes;"
    "Encrypt=Optional;"
)


# DEV ONLY - token format "dev:<user_id>", gated by an env flag so it can't ship.
# Resolves an auth token to a user id, or None to reject (-> 401).
# Real path: verify a signed JWT. Dev path: accept "dev:<id>" only when CTC_DEV_AUTH=1.
def resolve_user_id(token: str) -> int | None:
    # Dev shortcut — only when explicitly enabled, never in production.
    if os.environ.get("CTC_DEV_AUTH") == "1" and token.startswith("dev:"):
        try:
            return int(token.split(":", 1)[1])
        except ValueError:
            return None

    # Real path: a signed JWT issued by /auth/login.
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALG])
        return int(payload["sub"])
    except (jwt.InvalidTokenError, KeyError, ValueError):
        return None

def get_connection():
    return pyodbc.connect(os.environ.get("DB_CONNECTION_STRING", LOCAL_CONN))


# Reads the bearer token and turns it into the caller's user id.
def current_user_id(request: Request) -> int:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "Missing token")
    uid = resolve_user_id(auth[7:])
    if uid is None:
        raise HTTPException(401, "Invalid token")
    return uid


def _caller_name(cur, user_id):
    cur.execute("SELECT FirstName + ' ' + LastName "
                "FROM Administration.Users WHERE UserID = ?", (user_id,))
    row = cur.fetchone()
    return row[0] if row else None


def _in_any_group(cur, user_id, groups) -> bool:
    if not groups:
        return False
    placeholders = ",".join("?" * len(groups))
    cur.execute(
        "SELECT 1 FROM Administration.UserGroups ug "
        "JOIN Administration.Groups g ON g.GroupID = ug.GroupID "
        f"WHERE ug.UserID = ? AND g.GroupName IN ({placeholders})",
        (user_id, *groups))
    return cur.fetchone() is not None


def _is_hod(cur, user_id) -> bool:
    """True if the user belongs to any group that has a Department set,
    i.e. they are the Head of Department for something. Matches the same
    rule the requisition list uses to scope an HOD's visibility."""
    cur.execute(
        "SELECT 1 FROM Administration.Groups g "
        "JOIN Administration.UserGroups ug ON ug.GroupID = g.GroupID "
        "WHERE ug.UserID = ? AND g.Department IS NOT NULL AND g.Department <> ''",
        (user_id,))
    return cur.fetchone() is not None


# ── Login ──────────────────────────────────────────────────────────────────
class LoginRequest(BaseModel):
    username: str
    password: str
    os_user: str | None = None


class LoginResponse(BaseModel):
    user_id: int
    full_name: str
    is_admin: bool
    token: str


def verify_password(plain: str, stored_hash) -> bool:
    plain = (plain or "").strip()
    stored_s = stored_hash.strip() if isinstance(stored_hash, str) else stored_hash
    try:
        stored_bytes = stored_hash.encode() if isinstance(stored_hash, str) else stored_hash
        if bcrypt.checkpw(plain.encode(), stored_bytes):
            return True
    except (ValueError, TypeError):
        pass
    if isinstance(stored_s, str) and \
            hashlib.sha256(plain.encode()).hexdigest() == stored_s:
        return True
    # DEV ONLY: accept legacy plain-text passwords during local testing.
    if os.environ.get("CTC_DEV_AUTH") == "1" and isinstance(stored_s, str) \
            and plain == stored_s:
        return True
    return False


def register_logon(cursor, user_id, user_name, os_user):
    cursor.execute("SELECT Logon_ID FROM Administration.LogOnUser WHERE OSuser = ?",
                   (os_user,))
    if cursor.fetchone():
        cursor.execute("UPDATE Administration.LogOnUser "
                       "SET UserID=?, UserName=?, DocNumber=NULL WHERE OSuser=?",
                       (user_id, user_name, os_user))
    else:
        cursor.execute("INSERT INTO Administration.LogOnUser "
                       "(UserID, UserName, OSuser, DocNumber) VALUES (?, ?, ?, NULL)",
                       (user_id, user_name, os_user))


def issue_token(user_id: int, is_admin: bool) -> str:
    # Real signed JWT (was the dev:<id> string). is_admin is intentionally not
    # encoded — the server re-checks group membership per request, so the token
    # only proves identity, not privileges.
    return create_token(user_id)

@app.post("/auth/login", response_model=LoginResponse)
def login(req: LoginRequest):
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT UserID, FirstName, LastName, Password_hash, Enabled "
                        "FROM Administration.Users WHERE UserName = ?", (req.username,))
            row = cur.fetchone()
            if row is None or not verify_password(req.password, row.Password_hash):
                raise HTTPException(status_code=401, detail="Incorrect username or password.")
            if not row.Enabled:
                raise HTTPException(status_code=403, detail="This account has been disabled. Contact an administrator.")
            user_id, first, last, _, _ = row
            full_name = f"{first} {last}"
            cur.execute("SELECT 1 FROM Administration.UserGroups ug "
                        "JOIN Administration.Groups g ON g.GroupID = ug.GroupID "
                        "WHERE ug.UserID = ? AND g.GroupName = ?", (user_id, ADMIN_GROUP))
            is_admin = cur.fetchone() is not None
            if req.os_user:
                register_logon(cur, user_id, full_name, req.os_user)
            conn.commit()
    except pyodbc.Error as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return LoginResponse(user_id=user_id, full_name=full_name,
                         is_admin=is_admin, token=issue_token(user_id, is_admin))


# ── Requisition list ───────────────────────────────────────────────────────
@app.get("/auth/me")
def me(user_id: int = Depends(current_user_id)):
    with get_connection() as conn:
        name = _caller_name(conn.cursor(), user_id)
    return {"user_id": user_id, "full_name": name or ""}


@app.get("/auth/in-any-group")
def in_any_group(group: list[str] = Query(default=[]),
                 user_id: int = Depends(current_user_id)):
    with get_connection() as conn:
        return {"in_any": _in_any_group(conn.cursor(), user_id, group)}


@app.get("/auth/is-hod")
def is_hod(user_id: int = Depends(current_user_id)):
    with get_connection() as conn:
        return {"is_hod": _is_hod(conn.cursor(), user_id)}


@app.get("/requisitions")
def list_requisitions(scope: str = "mine", user_id: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        name = _caller_name(cur, user_id)
        view_all = scope == "all" and _in_any_group(cur, user_id, VIEW_ALL_GROUPS)

        # (Department, SubDepartment) pairs this user is an HOD for.
        cur.execute(
            "SELECT DISTINCT g.Department, g.SubDepartment FROM Administration.Groups g "
            "JOIN Administration.UserGroups ug ON ug.GroupID = g.GroupID "
            "WHERE ug.UserID = ? AND g.Department IS NOT NULL AND g.Department <> ''",
            (user_id,))
        hod_pairs = cur.fetchall()   # rows of (Department, SubDepartment)

        if view_all:
            cur.execute("SELECT * FROM REQUISITION.REQUISITION_TABLE")
        elif scope == "all" and hod_pairs:
            # Build an OR of conditions: main-dept HODs match Department;
            # sub-dept HODs additionally match the Academic (sub) field.
            clauses, params = [], []
            for dept, sub in hod_pairs:
                if sub:
                    clauses.append("(Department = ? AND Academic = ?)")
                    params.extend([dept, sub])
                else:
                    clauses.append("(Department = ?)")
                    params.append(dept)
            where = " OR ".join(clauses)
            cur.execute(
                f"SELECT * FROM REQUISITION.REQUISITION_TABLE WHERE {where}",
                tuple(params))
        elif scope == "submitted":
            cur.execute("SELECT * FROM REQUISITION.REQUISITION_TABLE WHERE Created_By = ?",
                        (name,))
        elif scope == "completed":
            cur.execute("SELECT * FROM REQUISITION.REQUISITION_TABLE WHERE Phase = 'Completed'")
        else:
            cur.execute("SELECT * FROM REQUISITION.REQUISITION_TABLE WHERE Assign_To = ?",
                        (name,))
        return [list(r) for r in cur.fetchall()]
        
       
@app.get("/requisitions/summary")
def summary(user_id: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        name = _caller_name(cur, user_id)
        cur.execute("SELECT COUNT(*) FROM REQUISITION.REQUISITION_TABLE "
                    "WHERE Assign_To = ? AND Phase != 'Accounts'", (name,))
        my_open = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM REQUISITION.REQUISITION_TABLE "
                    "WHERE Assign_To = ? AND Phase = 'Draft'", (name,))
        pending = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM REQUISITION.REQUISITION_TABLE "
                    "WHERE MONTH(Submit_Date) = MONTH(GETDATE()) "
                    "AND YEAR(Submit_Date) = YEAR(GETDATE())")
        total_month = cur.fetchone()[0]
    return {"my_open": my_open, "pending": pending, "total_month": total_month}


class SessionIn(BaseModel):
    os_user: str


@app.post("/session")
def register_session(body: SessionIn, user_id: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        name = _caller_name(cur, user_id)
        cur.execute("SELECT Logon_ID FROM Administration.LogOnUser WHERE OSuser = ?",
                    (body.os_user,))
        if cur.fetchone():
            cur.execute("UPDATE Administration.LogOnUser "
                        "SET UserID=?, UserName=?, DocNumber=NULL WHERE OSuser=?",
                        (user_id, name, body.os_user))
        else:
            cur.execute("INSERT INTO Administration.LogOnUser "
                        "(UserID, UserName, OSuser, DocNumber) VALUES (?, ?, ?, NULL)",
                        (user_id, name, body.os_user))
        conn.commit()
    return {"ok": True}


class DocOpenIn(BaseModel):
    os_user: str
    doc_number: str


@app.put("/session/document")
def log_document_open(body: DocOpenIn, user_id: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE Administration.LogOnUser SET DocNumber = ? WHERE OSuser = ?",
                    (body.doc_number, body.os_user))
        conn.commit()
    return {"ok": True}
    
# ── User management (admin-only) ───────────────────────────────────────────
def require_admin(user_id: int = Depends(current_user_id)) -> int:
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM Administration.UserGroups ug "
                        "JOIN Administration.Groups g ON g.GroupID = ug.GroupID "
                        "WHERE ug.UserID = ? AND g.GroupName = ?", (user_id, ADMIN_GROUP))
            if cur.fetchone() is None:
                raise HTTPException(403, "Not a member of the Administration group.")
    except pyodbc.Error as exc:
        raise HTTPException(503, "Database unavailable") from exc
    return user_id


class UserIn(BaseModel):
    first: str
    last: str
    email: str
    username: str
    osuser: str | None = None
    password: str | None = None


@app.get("/users")
def list_users(_: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT UserID, FirstName, LastName, UserName, Email, OSuser, Enabled "
                    "FROM Administration.Users ORDER BY LastName, FirstName")
        return [list(r) for r in cur.fetchall()]


@app.get("/users/{user_id}")
def get_user(user_id: int, _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT UserID, FirstName, LastName, UserName, Email, OSuser, Enabled "
                    "FROM Administration.Users WHERE UserID = ?", (user_id,))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(404, "User not found")
    return list(row)


@app.post("/users")
def create_user(body: UserIn, _: int = Depends(require_admin)):
    if not body.password:
        raise HTTPException(400, "Password is required for new users.")
    pw_hash = bcrypt.hashpw(body.password.encode(), bcrypt.gensalt()).decode()
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO Administration.Users "
                    "(FirstName, LastName, Email, UserName, Password_hash, OSuser) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (body.first, body.last, body.email, body.username,
                     pw_hash, body.osuser or None))
        conn.commit()
    return {"ok": True}


@app.put("/users/{user_id}")
def update_user(user_id: int, body: UserIn, _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        if body.password:
            pw_hash = bcrypt.hashpw(body.password.encode(), bcrypt.gensalt()).decode()
            cur.execute("UPDATE Administration.Users SET "
                        "FirstName=?, LastName=?, Email=?, UserName=?, "
                        "Password_hash=?, OSuser=? WHERE UserID=?",
                        (body.first, body.last, body.email, body.username,
                         pw_hash, body.osuser or None, user_id))
        else:
            cur.execute("UPDATE Administration.Users SET "
                        "FirstName=?, LastName=?, Email=?, UserName=?, OSuser=? "
                        "WHERE UserID=?",
                        (body.first, body.last, body.email, body.username,
                         body.osuser or None, user_id))
        conn.commit()
    return {"ok": True}

class EnabledIn(BaseModel):
    enabled: bool
@app.put("/users/{user_id}/enabled")
def set_user_enabled(user_id: int, body: EnabledIn, _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE Administration.Users SET Enabled=? WHERE UserID=?",
                    (1 if body.enabled else 0, user_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "User not found")
        conn.commit()
    return {"ok": True, "enabled": body.enabled}

import base64
CORE_GROUPS = ("Administration", "HOD", "VP", "Principal")

# ── Admin: keyword tables ──────────────────────────────────────────────────
def _require_keyword_table(cur, table):
    cur.execute("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
                "WHERE TABLE_SCHEMA = 'Keywords' AND TABLE_TYPE = 'BASE TABLE'")
    if table not in {r[0] for r in cur.fetchall()}:
        raise HTTPException(404, f"Unknown keyword table: {table}")


@app.get("/keywords/tables")
def keyword_tables(_: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
                    "WHERE TABLE_SCHEMA = 'Keywords' AND TABLE_TYPE = 'BASE TABLE' "
                    "ORDER BY TABLE_NAME")
        return [r[0] for r in cur.fetchall()]


@app.get("/keywords/{table}")
def keyword_rows(table: str, _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        _require_keyword_table(cur, table)
        cur.execute(f"SELECT Id, keywordName, isActive FROM Keywords.[{table}]")
        return [list(r) for r in cur.fetchall()]


class KeywordChangesIn(BaseModel):
    updated: list[tuple[int, str, bool]]
    deleted: list[int]
    inserted: list[tuple[str, bool]]


@app.put("/keywords/{table}")
def save_keywords(table: str, changes: KeywordChangesIn,
                  _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        _require_keyword_table(cur, table)
        tbl = f"Keywords.[{table}]"
        for row_id in changes.deleted:
            cur.execute(f"DELETE FROM {tbl} WHERE Id = ?", (row_id,))
        for row_id, name, active in changes.updated:
            cur.execute(f"UPDATE {tbl} SET keywordName = ?, isActive = ? WHERE Id = ?",
                        (name, 1 if active else 0, row_id))
        for name, active in changes.inserted:
            cur.execute(f"INSERT INTO {tbl} (keywordName, isActive) VALUES (?, ?)",
                        (name, 1 if active else 0))
        conn.commit()
    return {"ok": True}


# ── Admin: groups ──────────────────────────────────────────────────────────
@app.post("/groups/ensure-core")
def ensure_core_groups(_: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        for name in CORE_GROUPS:
            cur.execute("IF NOT EXISTS "
                        "(SELECT 1 FROM Administration.Groups WHERE GroupName = ?) "
                        "INSERT INTO Administration.Groups (GroupName) VALUES (?)",
                        (name, name))
        conn.commit()
    return {"ok": True}


@app.get("/groups")
def fetch_groups(_: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT g.GroupID, g.GroupName, COUNT(ug.UserID), g.Department, g.SubDepartment "
                    "FROM Administration.Groups g "
                    "LEFT JOIN Administration.UserGroups ug ON ug.GroupID = g.GroupID "
                    "GROUP BY g.GroupID, g.GroupName, g.Department, g.SubDepartment ORDER BY g.GroupName")
        return [list(r) for r in cur.fetchall()]


class GroupIn(BaseModel):
    name: str
    department: str | None = None


@app.post("/groups")
def create_group(body: GroupIn, _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO Administration.Groups (GroupName, Department) VALUES (?, ?)",
                    (body.name, body.department or None))
        conn.commit()
    return {"ok": True}

class GroupDeptIn(BaseModel):
    department: str | None = None
    sub_department: str | None = None

@app.put("/groups/{group_id}/department")
def set_group_department(group_id: int, body: GroupDeptIn, _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE Administration.Groups SET Department = ?, SubDepartment = ? WHERE GroupID = ?",
                    (body.department or None, body.sub_department or None, group_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "Group not found")
        conn.commit()
    return {"ok": True}
    
@app.get("/groups/{group_id}/members")
def group_member_ids(group_id: int, _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT UserID FROM Administration.UserGroups WHERE GroupID = ?",
                    (group_id,))
        return [r[0] for r in cur.fetchall()]


class MembershipIn(BaseModel):
    add: list[int]
    remove: list[int]


@app.put("/groups/{group_id}/members")
def set_group_membership(group_id: int, body: MembershipIn,
                         _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        for uid in body.remove:
            cur.execute("DELETE FROM Administration.UserGroups "
                        "WHERE GroupID = ? AND UserID = ?", (group_id, uid))
        for uid in body.add:
            cur.execute("IF NOT EXISTS (SELECT 1 FROM Administration.UserGroups "
                        "WHERE GroupID = ? AND UserID = ?) "
                        "INSERT INTO Administration.UserGroups (GroupID, UserID) "
                        "VALUES (?, ?)", (group_id, uid, group_id, uid))
        conn.commit()
    return {"ok": True}


# ── Admin: signatures ──────────────────────────────────────────────────────
@app.get("/users/{user_id}/signature")
def get_signature(user_id: int, _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT SignatureData, ContentType "
                    "FROM Administration.UserSignatures WHERE UserID = ?", (user_id,))
        row = cur.fetchone()
    if row is None or row[0] is None:
        return {"data": None, "content_type": None}
    return {"data": base64.b64encode(bytes(row[0])).decode("ascii"),
            "content_type": row[1]}


class SignatureIn(BaseModel):
    data: str
    content_type: str


@app.put("/users/{user_id}/signature")
def save_signature(user_id: int, body: SignatureIn,
                   caller: int = Depends(require_admin)):
    blob = pyodbc.Binary(base64.b64decode(body.data))
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE Administration.UserSignatures "
                    "SET SignatureData = ?, ContentType = ?, "
                    "UpdatedDate = SYSUTCDATETIME(), UpdatedBy = ? WHERE UserID = ?",
                    (blob, body.content_type, caller, user_id))
        if cur.rowcount == 0:
            cur.execute("INSERT INTO Administration.UserSignatures "
                        "(UserID, SignatureData, ContentType, UpdatedBy) "
                        "VALUES (?, ?, ?, ?)", (user_id, blob, body.content_type, caller))
        conn.commit()
    return {"ok": True}


@app.delete("/users/{user_id}/signature")
def delete_signature(user_id: int, _: int = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM Administration.UserSignatures WHERE UserID = ?",
                    (user_id,))
        conn.commit()
    return {"ok": True}

import re
import uuid
import shutil
from datetime import date
from fastapi import UploadFile, File
from fastapi.responses import FileResponse

STORAGE_DIR = os.environ.get(
    "CTC_ATTACH_DIR", os.path.join(os.path.expanduser("~"), "CTC_Attachments"))

DOC_PREFIXES = {"Transport": "TRAN-", "Infrastructure": "INFR-",
                "Household": "HSLD-", "Kitchen": "KTCN-"}
PHASES_STANDARD    = ["Draft", "HOD Review", "VP Review",
                      "Procurement", "Principal Approval", "Accounts", "Completed"]
PHASES_MAINTENANCE = ["Draft", "HOD Review", "VP Review", "Maintenance Unit",
                      "VP Approval", "Procurement", "Principal Approval", "Accounts", "Completed"]
PHASES_TRANSPORT   = ["Draft", "HOD Review", "VP Approval", "Accounts", "Completed"]
APPROVER_PHASE_COLUMN = {
    "HOD Review": "HOD_Approver_ID", "VP Review": "VP_Approver_ID",
    "VP Approval": "VP_Approver_ID", "Principal Approval": "Principal_Approver_ID"}


def _form_phases(category, via_maintenance=False):
    if category == "Transport":
        return PHASES_TRANSPORT
    return PHASES_MAINTENANCE if via_maintenance else PHASES_STANDARD


class ReqFields(BaseModel):
    Site: str = ""; Category: str = ""; Maintenance: str = ""
    Department: str = ""; Academic: str = ""; Supplier: str = ""
    Purpose: str = ""; Requesting: str = ""; HOD_Comment: str = ""
    VP_Comment: str = ""; Request_Type: str = ""; Scope: str = ""
    Contractor: str = ""; Material: str = ""; VP_Approval: str = ""
    Principal_Comment: str = ""; Maintenance_Unit: int = 0
    Trip_Date: str = ""; Destination: str = ""; Departure_Time: str = ""
    Cost: str = ""; VP_Signature: str = ""; Principal_Signature: str = ""
    Accounts_Acknowledged: int = 0
    Send_Departments: str = ""  # ';'-separated departments to fulfil this requisition
    Processed_Refs: str = ""
    Needed_By: str = ""        # date items/services are required by (ISO yyyy-mm-dd)
    Committee: str = ""        # committee name, used when Department = Committee

class ReqItem(BaseModel):
    Item_Name: str = ""; Amt_In_Stock: str = ""; Quantity_Requested: str = ""
    Comments: str = ""; Broiler: int = 0; Layer: int = 0
    Pigs: int = 0; Gen_Supply: int = 0


class SaveReqIn(BaseModel):
    fields: ReqFields
    items: list[ReqItem] = []


class SubmitReqIn(BaseModel):
    fields: ReqFields
    items: list[ReqItem] = []
    assignee: str = ""
    completed_phase: str = ""
    comments: str = ""
    next_phase: str = ""
    
_REQ_SET = ("Site=?,Category=?,Maintenance=?,Department=?,Academic=?,Supplier=?,"
            "Purpose=?,Requesting=?,HOD_Comment=?,VP_Comment=?,Request_Type=?,Scope=?,"
            "Contractor=?,Material=?,VP_Approval=?,Principal_Comment=?,Maintenance_Unit=?,"
            "Trip_Date=?,Destination=?,Departure_Time=?,Cost=?,VP_Signature=?,"
            "Principal_Signature=?,Accounts_Acknowledged=?,"
            "Send_Departments=?,Processed_Refs=?,"
            "Needed_By=?,Committee=?")


def _req_params(f):
    return (f.Site, f.Category, f.Maintenance, f.Department, f.Academic, f.Supplier,
            f.Purpose, f.Requesting, f.HOD_Comment, f.VP_Comment, f.Request_Type, f.Scope,
            f.Contractor, f.Material, f.VP_Approval, f.Principal_Comment, f.Maintenance_Unit,
            f.Trip_Date, f.Destination, f.Departure_Time, f.Cost, f.VP_Signature,
            f.Principal_Signature, f.Accounts_Acknowledged,
            f.Send_Departments,
            f.Processed_Refs, f.Needed_By, f.Committee)

def _req_log_history(cur, doc, phase, action, action_by, assigned_to="", comments=""):
    cur.execute("INSERT INTO REQUISITION.REQUISITION_HISTORY "
                "(Document_Number, Phase, Action, Action_Date, Action_By, "
                "Assigned_To, Comments) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (doc, phase, action, date.today().isoformat(),
                 action_by, assigned_to, comments))


def _req_sync_items(cur, doc, items):
    cur.execute("DELETE FROM REQUISITION.REQUISITION_ITEMS WHERE Document_Number = ?", (doc,))
    for d in items:
        cur.execute("INSERT INTO REQUISITION.REQUISITION_ITEMS "
                    "(Document_Number, Item_Name, Amt_In_Stock, Quantity_Requested, "
                    "Comments, Broiler, Layer, Pigs, Gen_Supply) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (doc, d.Item_Name, d.Amt_In_Stock, d.Quantity_Requested, d.Comments,
                     d.Broiler, d.Layer, d.Pigs, d.Gen_Supply))


# Phases at which an HOD or VP may adjust the items requested.
REVIEW_PHASES = ("HOD Review", "VP Review", "VP Approval")


def _norm_item(row):
    """Normalize an item (DB row or ReqItem) to a comparable tuple so saved
    and incoming items can be diffed regardless of None/bit/str quirks."""
    if isinstance(row, (tuple, list)):
        name, stock, qty, comm, br, la, pg, gs = row
    else:
        name, stock, qty, comm = (row.Item_Name, row.Amt_In_Stock,
                                  row.Quantity_Requested, row.Comments)
        br, la, pg, gs = row.Broiler, row.Layer, row.Pigs, row.Gen_Supply
    txt = lambda v: ("" if v is None else str(v)).strip()
    flag = lambda v: int(bool(v))
    return (txt(name), txt(stock), txt(qty), txt(comm),
            flag(br), flag(la), flag(pg), flag(gs))


def _items_differ(cur, doc, new_items):
    cur.execute("SELECT Item_Name, Amt_In_Stock, Quantity_Requested, Comments, "
                "Broiler, Layer, Pigs, Gen_Supply "
                "FROM REQUISITION.REQUISITION_ITEMS WHERE Document_Number = ?", (doc,))
    old = sorted(_norm_item(r) for r in cur.fetchall())
    new = sorted(_norm_item(i) for i in new_items)
    return old != new


def _requesting_of(cur, doc):
    cur.execute("SELECT Requesting FROM REQUISITION.REQUISITION_TABLE "
                "WHERE Document_Number = ?", (doc,))
    r = cur.fetchone()
    return ("" if not r or r[0] is None else str(r[0])).strip()


def _items_adjusted(cur, doc, phase, fields, items):
    """True if, at a review phase, the incoming items or the free-text
    'Items Requested' differ from what is currently stored. Must be called
    BEFORE the row and its items are overwritten."""
    if phase not in REVIEW_PHASES:
        return False
    if _items_differ(cur, doc, items):
        return True
    return _requesting_of(cur, doc) != (fields.Requesting or "").strip()


def _return_target(cur, doc):
    """Who to return a requisition to, and the phase to put it back at: the
    most recent submission's submitter and the phase it was submitted from."""
    cur.execute("SELECT TOP 1 Phase, Action_By FROM REQUISITION.REQUISITION_HISTORY "
                "WHERE Document_Number = ? AND Action = 'Submitted' "
                "ORDER BY History_ID DESC", (doc,))
    r = cur.fetchone()
    if r and r[0]:
        return r[0], (r[1] or "")
    return None, None


@app.get("/lists")
def req_lists(_: int = Depends(current_user_id)):
    out = {}
    with get_connection() as conn:
        cur = conn.cursor()
        for key, table in (("site", "Site"), ("category", "Category"),
                           ("maintenance", "Maintenance"), ("department", "Department"),
                           ("academic", "Academic")):
            cur.execute(f"SELECT KeywordName FROM Keywords.{table} "
                        f"WHERE isActive = 0 ORDER BY KeywordName")  # mirrors original
            out[key] = [r[0] for r in cur.fetchall()]
    return out


@app.get("/user-names")
def req_user_names(_: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT FirstName, LastName FROM Administration.Users")
        return [f"{r[0]} {r[1]}" for r in cur.fetchall()]


@app.get("/doc-number")
def req_doc_number(category: str = "", _: int = Depends(current_user_id)):
    prefix = DOC_PREFIXES.get(category, "OFFS-") if category else ""
    if not prefix:
        return {"doc_number": ""}
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT MAX(Document_Number) FROM REQUISITION.REQUISITION_TABLE "
                    "WHERE Document_Number LIKE ?", (f"%{prefix}%",))
        row = cur.fetchone()
        counter = 0
        if row and row[0]:
            nums = re.findall(r"\d+", row[0]); counter = int(nums[-1]) if nums else 0
    return {"doc_number": f"{prefix}{counter + 1:05d}"}


@app.get("/session")
def req_session(os_user: str, _: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT DocNumber FROM Administration.LogOnUser WHERE OSuser = ?",
                    (os_user,))
        row = cur.fetchone()
    return {"doc_number": (row[0] if row else None)}


@app.get("/requisitions/{doc}")
def req_get(doc: str, _: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM REQUISITION.REQUISITION_TABLE WHERE Document_Number = ?",
                    (doc,))
        row = cur.fetchone()
        if row is None:
            return None
        return {d[0]: v for d, v in zip(cur.description, row)}


@app.get("/requisitions/{doc}/items")
def req_items(doc: str, _: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT Item_Name, Amt_In_Stock, Quantity_Requested, Comments, "
                    "Broiler, Layer, Pigs, Gen_Supply FROM REQUISITION.REQUISITION_ITEMS "
                    "WHERE Document_Number = ? ORDER BY Item_ID ASC", (doc,))
        return [{"Item_Name": r[0] or "", "Amt_In_Stock": r[1] or "",
                 "Quantity_Requested": r[2] or "", "Comments": r[3] or "",
                 "Broiler": bool(r[4]), "Layer": bool(r[5]),
                 "Pigs": bool(r[6]), "Gen_Supply": bool(r[7])} for r in cur.fetchall()]


@app.get("/requisitions/{doc}/history")
def req_history(doc: str, _: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT Phase, Action, Action_Date, Action_By, Assigned_To, Comments "
                    "FROM REQUISITION.REQUISITION_HISTORY WHERE Document_Number = ? "
                    "ORDER BY History_ID ASC", (doc,))
        return [list(r) for r in cur.fetchall()]


def _dept_list(value):
    """Split a ';'-separated department string into a clean list."""
    return [p.strip() for p in (value or "").split(";") if p.strip()]


@app.get("/requisitions/by-department/{dept}")
def list_by_department(dept: str, _: int = Depends(current_user_id)):
    dept = dept.strip()
    if not dept:
        raise HTTPException(404, "Unknown department.")
    like = f"%;{dept};%"
    with get_connection() as conn:
        cur = conn.cursor()
        # Completed requisitions sent to this department. A parent drops off
        # once THIS department has a completed child requisition for it. A
        # trailing "Being_Processed" column flags parents whose child for this
        # department is still in progress (not Completed, not Void).
        cur.execute(
            "SELECT t.*, "
            "  CASE WHEN EXISTS (SELECT 1 FROM REQUISITION.REQUISITION_TABLE c "
            "       WHERE c.Parent_Doc = t.Document_Number AND c.Parent_Department = ? "
            "         AND c.Phase NOT IN ('Completed','Void')) THEN 1 ELSE 0 END "
            "  AS Being_Processed "
            "FROM REQUISITION.REQUISITION_TABLE t "
            "WHERE t.Phase = 'Completed' "
            "AND ';' + ISNULL(t.Send_Departments, '') + ';' LIKE ? "
            "AND NOT EXISTS (SELECT 1 FROM REQUISITION.REQUISITION_TABLE c2 "
            "     WHERE c2.Parent_Doc = t.Document_Number AND c2.Parent_Department = ? "
            "       AND c2.Phase = 'Completed')",
            (dept, like, dept))
        return [list(r) for r in cur.fetchall()]


class CreateChildIn(BaseModel):
    department: str = ""


@app.post("/requisitions/{doc}/create-child")
def create_child(doc: str, body: CreateChildIn, caller: int = Depends(current_user_id)):
    """Create a new, blank requisition linked back to `doc` (its parent),
    defaulting its Department to the fulfilment department it was raised from."""
    dept = (body.department or "").strip()
    with get_connection() as conn:
        cur = conn.cursor()
        name = _caller_name(cur, caller)
        cur.execute("SELECT Category FROM REQUISITION.REQUISITION_TABLE "
                    "WHERE Document_Number = ?", (doc,))
        prow = cur.fetchone()
        if not prow:
            raise HTTPException(404, "Parent requisition not found.")
        # The child inherits the parent's category (and so its doc-number
        # prefix). An existing doc number is never regenerated on the form.
        category = prow[0] or ""
        prefix = DOC_PREFIXES.get(category, "OFFS-")
        cur.execute("SELECT MAX(Document_Number) FROM REQUISITION.REQUISITION_TABLE "
                    "WHERE Document_Number LIKE ?", (f"%{prefix}%",))
        row = cur.fetchone()
        counter = 0
        if row and row[0]:
            nums = re.findall(r"\d+", row[0])
            counter = int(nums[-1]) if nums else 0
        new_doc = f"{prefix}{counter + 1:05d}"
        # Blank except the inherited category and the default department.
        child = ReqFields(Department=dept, Category=category)
        cur.execute(
            "INSERT INTO REQUISITION.REQUISITION_TABLE "
            "(Created_By, Document_Number, Site, Category, Maintenance, Department, "
            "Academic, Supplier, Purpose, Requesting, HOD_Comment, VP_Comment, "
            "Request_Type, Scope, Contractor, Material, VP_Approval, Principal_Comment, "
            "Maintenance_Unit, Trip_Date, Destination, Departure_Time, Cost, "
            "VP_Signature, Principal_Signature, Accounts_Acknowledged, "
            "Send_Departments, Processed_Refs, Needed_By, Committee, "
            "Parent_Doc, Parent_Department, Phase, Submit_Date, Assign_To) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, new_doc, *_req_params(child), doc, dept, "Draft",
             date.today().isoformat(), name))
        _req_log_history(cur, new_doc, "Draft", f"Created from {doc}", name)
        conn.commit()
        return {"doc_number": new_doc, "parent": doc}


class ProcessReqIn(BaseModel):
    department: str
    doc_numbers: list[str] = []


@app.post("/requisitions/mark-processed")
def mark_processed(body: ProcessReqIn, _: int = Depends(current_user_id)):
    dept = (body.department or "").strip()
    if not dept or not body.doc_numbers:
        return {"updated": 0}
    with get_connection() as conn:
        cur = conn.cursor()
        updated = 0
        for doc in body.doc_numbers:
            cur.execute("SELECT ISNULL(Processed_Departments, '') "
                        "FROM REQUISITION.REQUISITION_TABLE WHERE Document_Number = ?",
                        (doc,))
            row = cur.fetchone()
            if not row:
                continue
            done = _dept_list(row[0])
            if dept not in done:
                done.append(dept)
                cur.execute("UPDATE REQUISITION.REQUISITION_TABLE "
                            "SET Processed_Departments = ? WHERE Document_Number = ?",
                            (";".join(done), doc))
                updated += 1
        conn.commit()
        return {"updated": updated}

@app.put("/requisitions/{doc}")
def req_save(doc: str, body: SaveReqIn, caller: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        name = _caller_name(cur, caller)
        cur.execute("SELECT Phase FROM REQUISITION.REQUISITION_TABLE "
                    "WHERE Document_Number = ?", (doc,))
        prow = cur.fetchone()
        items_adjusted = False
        if prow is not None:
            phase, action = prow[0] or "Draft", "Updated"
            # Check for an HOD/VP items change BEFORE overwriting the row.
            items_adjusted = _items_adjusted(cur, doc, phase, body.fields, body.items)
            cur.execute(f"UPDATE REQUISITION.REQUISITION_TABLE SET {_REQ_SET} "
                        "WHERE Document_Number=?", (*_req_params(body.fields), doc))
        else:
            cur.execute(
                "INSERT INTO REQUISITION.REQUISITION_TABLE "
                "(Created_By, Document_Number, Site, Category, Maintenance, Department, "
                "Academic, Supplier, Purpose, Requesting, HOD_Comment, VP_Comment, "
                "Request_Type, Scope, Contractor, Material, VP_Approval, Principal_Comment, "
                "Maintenance_Unit, Trip_Date, Destination, Departure_Time, Cost, "
                "VP_Signature, Principal_Signature, Accounts_Acknowledged, "
                "Send_Departments, Processed_Refs, "
                "Needed_By, Committee, Phase, "
                "Submit_Date, Assign_To) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (name, doc, *_req_params(body.fields), "Draft",
                 date.today().isoformat(), name))
            phase, action = "Draft", "Saved"
        _req_log_history(cur, doc, phase, action, name)
        if items_adjusted:
            _req_log_history(cur, doc, phase, "Items Adjusted", name,
                             comments="Items requested changed")
        _req_sync_items(cur, doc, body.items)
        conn.commit()
    return {"ok": True}


@app.post("/requisitions/{doc}/submit")
def req_submit(doc: str, body: SubmitReqIn, caller: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        name = _caller_name(cur, caller)
        cur.execute("SELECT Phase, Assign_To, Category, Maintenance_Unit "
                    "FROM REQUISITION.REQUISITION_TABLE WHERE Document_Number = ?", (doc,))
        row = cur.fetchone()
        if row is None:
            raise HTTPException(404, "Save the requisition before submitting.")
        current_phase, assign_to, category = row[0], row[1], row[2]
        maint = bool(body.fields.Maintenance_Unit)
        if (assign_to or "").strip() != (name or "").strip():
            raise HTTPException(403, "This requisition is not assigned to you.")
        if body.completed_phase != current_phase:
            raise HTTPException(409, "Phase changed - reload and try again.")
        phases = _form_phases(category, maint)
        idx = phases.index(current_phase) if current_phase in phases else 0
        if idx + 1 >= len(phases):
            raise HTTPException(409, "Already at the final phase.")
        natural_next = phases[idx + 1]
        # A Committee requisition always skips HOD Review and goes straight to
        # the VP phase, whoever submits it.
        is_committee = (body.fields.Department or "").strip().lower() == "committee"
        if current_phase == "Draft" and is_committee and idx + 2 < len(phases):
            natural_next = phases[idx + 2]     # skip HOD Review -> VP phase
        allowed = [natural_next]
        if current_phase == "VP Review":
            allowed.append("Completed")
        # An HOD submitting their own (non-committee) Draft can optionally skip
        # HOD Review and send it straight to the VP phase. They are the HOD, so
        # there is no separate HOD approval step to wait on.
        vp_skip_target = None
        if (current_phase == "Draft" and idx + 2 < len(phases)
                and not is_committee and _is_hod(cur, caller)):
            vp_skip_target = phases[idx + 2]   # "VP Review" (or "VP Approval")
            allowed.append(vp_skip_target)
        # Voiding (strict): an HOD may void only at HOD Review; a VP may void
        # only at VP Review or VP Approval. Void is a terminal state like
        # Completed - the requisition drops out of all active queues.
        # Void / Return (strict): an HOD may act only at HOD Review; a VP only
        # at VP Review or VP Approval. Void is terminal; Return sends the
        # requisition back to whoever last submitted it, for corrections.
        can_act = (
            (current_phase == "HOD Review" and _is_hod(cur, caller)) or
            (current_phase in ("VP Review", "VP Approval")
             and _in_any_group(cur, caller, ("VP",))))
        if can_act:
            allowed.append("Void")
            allowed.append("Return")
        requested = (body.next_phase or "").strip()
        next_phase = requested if requested in allowed else natural_next
        if next_phase in ("Void", "Return") and not (body.comments or "").strip():
            raise HTTPException(
                400, f"A reason is required to {next_phase.lower()} a requisition.")

        is_return = (next_phase == "Return")
        ret_phase = ret_person = None
        if is_return:
            ret_phase, ret_person = _return_target(cur, doc)
            if not ret_phase:
                raise HTTPException(409, "There is no submitter to return this to.")

        # Note an HOD/VP items change (checked before the row is overwritten).
        items_adjusted = (next_phase not in ("Void", "Return") and
                          _items_adjusted(cur, doc, current_phase,
                                          body.fields, body.items))

        approver_col = APPROVER_PHASE_COLUMN.get(current_phase)
        # When an HOD skips straight to the VP, stamp them into the HOD
        # approver slot so their name and signature still show in the HOD box.
        if vp_skip_target and next_phase == vp_skip_target:
            approver_col = "HOD_Approver_ID"
        if next_phase in ("Void", "Return"):
            approver_col = None            # neither a void nor a return approves
        extra = f",{approver_col}=?" if approver_col else ""
        extra_params = (caller,) if approver_col else ()

        if is_return:
            effective_phase, effective_assignee = ret_phase, ret_person
        else:
            terminal = next_phase in ("Completed", "Void")
            effective_phase = next_phase
            effective_assignee = "" if terminal else body.assignee
        cur.execute(
            f"UPDATE REQUISITION.REQUISITION_TABLE SET {_REQ_SET},"
            "Phase=?,Assign_To=?,Submit_Date=?,Complete_Date=?" + extra +
            " WHERE Document_Number=?",
            (*_req_params(body.fields), effective_phase, effective_assignee,
             date.today().isoformat(), date.today().isoformat(), *extra_params, doc))
        if items_adjusted:
            _req_log_history(cur, doc, current_phase, "Items Adjusted", name,
                             comments="Items requested changed")
        action = ("Returned" if is_return else
                  "Voided" if next_phase == "Void" else "Submitted")
        _req_log_history(cur, doc, current_phase, action, name,
                         effective_assignee, body.comments)
        _req_sync_items(cur, doc, body.items)
        conn.commit()
    return {"next_phase": effective_phase}

# ============================================================================
#  ATTACHMENTS (Azure Blob Storage version)
#  Replaces the four local-disk attachment endpoints.
#  Requires 'azure-storage-blob' in requirements.txt and the
#  AZURE_STORAGE_CONNECTION_STRING app setting.
# ============================================================================
from azure.storage.blob import BlobServiceClient
from fastapi import Response as _Response

_BLOB_CONTAINER = "attachments"

def _blob_container_client():
    conn_str = os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
    if not conn_str:
        raise HTTPException(500, "Attachment storage is not configured.")
    svc = BlobServiceClient.from_connection_string(conn_str)
    return svc.get_container_client(_BLOB_CONTAINER)


@app.get("/requisitions/{doc}/attachments")
def req_attachments(doc: str, _: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT Attachment_ID, File_Name, Uploaded_By, Upload_Date "
                    "FROM REQUISITION.REQUISITION_ATTACHMENTS WHERE Document_Number = ? "
                    "ORDER BY Upload_Date ASC", (doc,))
        return [list(r) for r in cur.fetchall()]


@app.post("/requisitions/{doc}/attachments")
def req_upload_attachment(doc: str, file: UploadFile = File(...),
                          caller: int = Depends(current_user_id)):
    key = f"{doc}/{uuid.uuid4().hex}_{file.filename}"
    # Upload the file to blob storage
    container = _blob_container_client()
    data = file.file.read()
    container.upload_blob(name=key, data=data, overwrite=True)
    # Record it in the database (File_Path stores the blob key)
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO REQUISITION.REQUISITION_ATTACHMENTS "
                    "(Document_Number, File_Name, File_Path, Uploaded_By, Upload_Date) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (doc, file.filename, key, _caller_name(cur, caller),
                     date.today().isoformat()))
        conn.commit()
    return {"ok": True}


@app.get("/attachments/{att_id}/download")
def req_download_attachment(att_id: int, _: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT File_Name, File_Path FROM REQUISITION.REQUISITION_ATTACHMENTS "
                    "WHERE Attachment_ID = ?", (att_id,))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(404, "Attachment not found")
    file_name, blob_key = row[0], row[1]
    container = _blob_container_client()
    try:
        stream = container.download_blob(blob_key)
        content = stream.readall()
    except Exception:
        raise HTTPException(404, "File missing from storage")
    return _Response(
        content=content, media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{file_name}"'})


@app.delete("/attachments/{att_id}")
def req_delete_attachment(att_id: int, _: int = Depends(current_user_id)):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT File_Path FROM REQUISITION.REQUISITION_ATTACHMENTS "
                    "WHERE Attachment_ID = ?", (att_id,))
        row = cur.fetchone()
        # Delete the blob (best-effort; ignore if already gone)
        if row and row[0]:
            try:
                _blob_container_client().delete_blob(row[0])
            except Exception:
                pass
        cur.execute("DELETE FROM REQUISITION.REQUISITION_ATTACHMENTS WHERE Attachment_ID = ?",
                    (att_id,))
        conn.commit()
    return {"ok": True}
    
import jwt
from datetime import datetime, timezone, timedelta
# ============================================================================
#  PDF EXPORT  — paste this whole block into auth_api.py
#  Suggested location: near the end, just before the token-helper section
#  (before the "if not ... CTC_JWT_SECRET" area, ~line 883).
#  Requires 'reportlab' in requirements.txt.
# ============================================================================
import io as _io


def build_requisition_pdf(data: dict) -> bytes:
    """Render a requisition to PDF bytes. Mirrors the desktop build_requisition_pdf."""
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from reportlab.lib.utils import ImageReader
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                     Table, TableStyle, Image as RLImage)

    NAVY = colors.HexColor("#1A2B4A")
    styles = getSampleStyleSheet()
    title = ParagraphStyle("t", parent=styles["Title"], fontSize=16, spaceAfter=2)
    sub = ParagraphStyle("s", parent=styles["Heading2"], fontSize=12,
                         textColor=NAVY, spaceAfter=8)
    head = ParagraphStyle("h", parent=styles["Heading4"], textColor=NAVY,
                          spaceBefore=10, spaceAfter=3)
    body = styles["BodyText"]

    def para(text):
        return Paragraph(str(text or "").replace("\n", "<br/>"), body)

    buf = _io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=letter, title=f"Requisition {data.get('document_number','')}",
        leftMargin=0.7 * inch, rightMargin=0.7 * inch,
        topMargin=0.7 * inch, bottomMargin=0.7 * inch)
    elems = [Paragraph("Church Teachers College", title),
             Paragraph("Requisition", sub)]

    def info_block(pairs):
        rows = [[Paragraph(f"<b>{k}</b>", body), para(v)]
                for k, v in pairs if v not in (None, "")]
        if not rows:
            return
        t = Table(rows, colWidths=[1.7 * inch, 5.0 * inch])
        t.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        elems.append(t)

    summary = [
        ("Document #", data.get("document_number")),
        ("Created By", data.get("created_by")),
        ("Site", data.get("site")),
        ("Category", data.get("category")),
        ("Dept & Units", data.get("department")),
        ("Maintenance Area", data.get("maintenance")),
        ("Academic Dept", data.get("academic")),
        ("Purchased At", data.get("supplier")),
        ("Purpose", data.get("purpose")),
        ("Cost", data.get("cost")),
        ("Needed By", data.get("needed_by")),
        ("Current Phase", data.get("phase")),
    ]
    if data.get("parent_doc"):
        summary.append(("Created From", data.get("parent_doc")))
    if data.get("committee"):
        summary.append(("Committee", data.get("committee")))
    if data.get("sent_to"):
        summary.append(("Sent To", str(data.get("sent_to")).replace(";", ", ")))
    if data.get("category") == "Transport":
        summary += [("Date of Trip", data.get("trip_date")),
                    ("Destination", data.get("destination")),
                    ("Time of Departure", data.get("departure_time"))]
    info_block(summary)

    def items_table(header, rows, weights):
        avail = 7.0 * inch
        widths = [avail * w / sum(weights) for w in weights]
        tdata = [[Paragraph(f"<b>{h}</b>", body) for h in header]]
        tdata += rows
        t = Table(tdata, colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D8D0C8")),
            ("BACKGROUND", (0, 0), (-1, 0), NAVY),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (1, 1), (-1, -1), "CENTER"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        elems.append(t)

    mode = data.get("items_mode")
    items = data.get("items") or []
    if mode == "farm":
        elems.append(Paragraph("Items", head))
        rows = [[para(it.get("Item_Name")), it.get("Amt_In_Stock", ""),
                 it.get("Quantity_Requested", ""),
                 "X" if it.get("Broiler") else "", "X" if it.get("Layer") else "",
                 "X" if it.get("Pigs") else "", "X" if it.get("Gen_Supply") else ""]
                for it in items]
        items_table(["Items to be purchased", "Amt. In Stock", "Quantity Requested",
                     "Broiler", "Layer", "Pigs", "Gen. Sup/main"],
                    rows, [6, 2, 2, 1, 1, 1, 1.5])
    elif mode == "comments":
        elems.append(Paragraph("Items", head))
        rows = [[para(it.get("Item_Name")), it.get("Amt_In_Stock", ""),
                 it.get("Quantity_Requested", ""), para(it.get("Comments"))]
                for it in items]
        items_table(["Items to be purchased", "Amt. In Stock",
                     "Quantity Requested", "Comments"], rows, [5, 2, 2, 5])
    elif data.get("requesting"):
        elems.append(Paragraph("Items Requested", head))
        elems.append(para(data.get("requesting")))

    for label, key in [("Scope of Work", "scope"), ("Contractor(s)", "contractor"),
                       ("List of Materials", "material"),
                       ("HOD Comment", "hod_comment"),
                       ("VP Reviewer Notes", "vp_comment"),
                       ("VP Approver Comments", "vp_approval"),
                       ("Principal Comments", "principal_comment")]:
        if data.get(key):
            elems.append(Paragraph(label, head))
            elems.append(para(data.get(key)))

    elems.append(Spacer(1, 16))
    elems.append(Paragraph("Approvals & Accounts", head))

    approvers = data.get("approvers") or {}

    def sig_flowable(info):
        if info and info.get("image"):
            try:
                bio = _io.BytesIO(info["image"])
                iw, ih = ImageReader(bio).getSize()
                h = 0.5 * inch
                w = min(2.0 * inch, h * iw / ih) if ih else 1.5 * inch
                bio.seek(0)
                return RLImage(bio, width=w, height=h)
            except Exception:
                pass
        return Spacer(1, 0.5 * inch)

    sig_imgs, sig_caps = [], []
    for key, label in (("hod", "HOD"), ("vp", "VP"), ("principal", "Principal")):
        info = approvers.get(key)
        sig_imgs.append(sig_flowable(info))
        name = (info or {}).get("name") or ""
        sig_caps.append(Paragraph(f"<b>{label}</b><br/>{name}", body))
    sig_table = Table([sig_imgs, sig_caps], colWidths=[2.33 * inch] * 3)
    sig_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, 0), "BOTTOM"),
        ("VALIGN", (0, 1), (-1, 1), "TOP"),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("LINEABOVE", (0, 1), (-1, 1), 0.5, NAVY),
        ("TOPPADDING", (0, 1), (-1, 1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 2),
    ]))
    elems.append(sig_table)
    elems.append(Spacer(1, 8))
    info_block([
        ("Receipt Acknowledged (Accounts)",
         "Yes" if data.get("accounts_acknowledged") else "No"),
    ])
    doc.build(elems)
    return buf.getvalue()


def _signature_bytes(cur, user_id):
    """Return raw signature image bytes for a user, or None."""
    if not user_id:
        return None
    cur.execute("SELECT SignatureData FROM Administration.UserSignatures WHERE UserID = ?",
                (user_id,))
    r = cur.fetchone()
    return bytes(r[0]) if r and r[0] is not None else None


def _gather_approvers(cur, req: dict) -> dict:
    """Build {hod,vp,principal} -> {name, image bytes} from approver-ID columns."""
    out = {"hod": None, "vp": None, "principal": None}
    mapping = [("hod", "HOD_Approver_ID"),
               ("vp", "VP_Approver_ID"),
               ("principal", "Principal_Approver_ID")]
    for key, col in mapping:
        uid = req.get(col)
        if not uid:
            continue
        cur.execute("SELECT FirstName, LastName FROM Administration.Users WHERE UserID = ?",
                    (uid,))
        nm = cur.fetchone()
        name = f"{nm[0]} {nm[1]}" if nm else ""
        out[key] = {"name": name, "image": _signature_bytes(cur, uid)}
    return out


@app.get("/requisitions/{doc}/approvers")
def req_approvers(doc: str, _: int = Depends(current_user_id)):
    """Return approver names + base64 signature images for a requisition."""
    import base64 as _b64
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM REQUISITION.REQUISITION_TABLE WHERE Document_Number = ?",
                    (doc,))
        row = cur.fetchone()
        if row is None:
            raise HTTPException(404, "Requisition not found")
        req = {d[0]: v for d, v in zip(cur.description, row)}
        gathered = _gather_approvers(cur, req)
    result = {}
    for key, info in gathered.items():
        if info and info.get("image") is not None:
            result[key] = {"name": info["name"],
                           "image": _b64.b64encode(info["image"]).decode("ascii")}
        elif info:
            result[key] = {"name": info["name"], "image": None}
        else:
            result[key] = None
    return result


def _items_mode_for(req: dict, items: list) -> str | None:
    """Mirror the desktop _items_mode: farm / comments / None."""
    ITEMS_CATEGORIES = ("Kitchen", "Household", "Stationery")
    site = (req.get("Site") or "")
    category = (req.get("Category") or "")
    if site == "Farm":
        return "farm"
    if category in ITEMS_CATEGORIES:
        return "comments"
    return None


@app.get("/requisitions/{doc}/pdf")
def req_pdf(doc: str, _: int = Depends(current_user_id)):
    from fastapi import Response
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM REQUISITION.REQUISITION_TABLE WHERE Document_Number = ?",
                    (doc,))
        row = cur.fetchone()
        if row is None:
            raise HTTPException(404, "Requisition not found")
        req = {d[0]: v for d, v in zip(cur.description, row)}

        if (req.get("Phase") or "") != "Completed":
            raise HTTPException(400, "A PDF is only available for completed requisitions.")

        # items
        cur.execute("SELECT Item_Name, Amt_In_Stock, Quantity_Requested, Comments, "
                    "Broiler, Layer, Pigs, Gen_Supply FROM REQUISITION.REQUISITION_ITEMS "
                    "WHERE Document_Number = ? ORDER BY Item_ID ASC", (doc,))
        items = [{"Item_Name": r[0] or "", "Amt_In_Stock": r[1] or "",
                  "Quantity_Requested": r[2] or "", "Comments": r[3] or "",
                  "Broiler": bool(r[4]), "Layer": bool(r[5]),
                  "Pigs": bool(r[6]), "Gen_Supply": bool(r[7])} for r in cur.fetchall()]

        approvers = _gather_approvers(cur, req)

    mode = _items_mode_for(req, items)
    data = {
        "document_number": req.get("Document_Number"),
        "created_by":      req.get("Created_By"),
        "site":            req.get("Site"),
        "category":        req.get("Category"),
        "department":      req.get("Department"),
        "maintenance":     req.get("maintenance"),
        "academic":        req.get("Academic"),
        "supplier":        req.get("Supplier"),
        "purpose":         req.get("Purpose"),
        "cost":            req.get("Cost"),
        "needed_by":       req.get("Needed_By"),
        "committee":       req.get("Committee"),
        "sent_to":         req.get("Send_Departments"),
        "parent_doc":      req.get("Parent_Doc"),
        "phase":           req.get("Phase"),
        "trip_date":       req.get("Trip_Date"),
        "destination":     req.get("Destination"),
        "departure_time":  req.get("Departure_Time"),
        "items_mode":      mode,
        "items":           items if mode else [],
        "requesting":      req.get("Requesting") if mode is None else "",
        "scope":           req.get("Scope"),
        "contractor":      req.get("Contractor"),
        "material":        req.get("Material"),
        "hod_comment":     req.get("HOD_Comment"),
        "vp_comment":      req.get("VP_Comment"),
        "vp_approval":     req.get("VP_Approval"),
        "principal_comment": req.get("Principal_Comment"),
        "accounts_acknowledged": req.get("Accounts_Acknowledged"),
        "approvers":       approvers,
    }
    pdf_bytes = build_requisition_pdf(data)
    return Response(
        content=pdf_bytes, media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{doc}.pdf"'})
JWT_ALG = "HS256"
JWT_TTL_HOURS = 12
JWT_SECRET = os.environ.get("CTC_JWT_SECRET")
if not JWT_SECRET:
    if os.environ.get("CTC_DEV_AUTH") == "1":
        JWT_SECRET = "dev-only-insecure-secret"   # local convenience ONLY
    else:
        raise RuntimeError("CTC_JWT_SECRET must be set (no insecure default outside dev mode).")


def create_token(user_id, full_name=""):
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {"sub": str(user_id), "name": full_name or "",
         "iat": now, "exp": now + timedelta(hours=JWT_TTL_HOURS)},
        JWT_SECRET, algorithm=JWT_ALG)