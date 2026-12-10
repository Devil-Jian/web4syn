"""Isolated, authenticated three-arm single-read study for Web4Syn.

No legacy public reader endpoints are reused. All images are served only after
checking the authenticated reader's immutable patient-level assignment.
"""
import csv
import threading
import hashlib
import hmac
import io
import json
import os
import random
import re
import secrets
import sqlite3
import struct
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from app import volume_pack
from app.h5_source import describe, encode, patient_files, render, render_batch, resolve_h5

router = APIRouter(prefix="/api/rct", tags=["three-arm-study"])
ROOT = Path(os.getenv("WEB4SYN_DATA", Path(__file__).resolve().parents[1] / "data"))
ROOT.mkdir(parents=True, exist_ok=True)
DATABASE = ROOT / "rct.sqlite"
ARMS = ("NCCT", "AI", "REAL")
LABELS = {"HCC", "ICC", "MET", "FNH", "HEM", "CYST", "OTHER", "UNSURE"}
PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
SESSION_SECONDS = 12 * 3600
ITERATIONS = 260000
MAX_RCT_READERS = 9
RESET_LOCK = threading.Lock()
RESET_CONFIRM = "RESET TEST STUDY"


def register_code() -> str:
    return os.getenv("WEB4SYN_REGISTER_CODE", "").strip()


def _is_placeholder_sql(alias: str = "") -> str:
    p = f"{alias}." if alias else ""
    return f"({p}registration_status='placeholder' OR ({p}username GLOB 'slot[0-9][0-9]' AND {p}display_name LIKE '预留槽位%'))"


@contextmanager
def database(immediate=False):
    conn = sqlite3.connect(DATABASE, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ITERATIONS)
    return "pbkdf2_sha256:" + salt + ":" + digest.hex()


def check_password(password, stored):
    try:
        _, salt, _ = stored.split(":")
        return hmac.compare_digest(password_hash(password, salt), stored)
    except (ValueError, TypeError):
        return False


def audit(c, who, action, detail):
    c.execute("INSERT INTO rct_audit(actor_id,action,detail,created_at) VALUES(?,?,?,?)",
              (who, action, json.dumps(detail, ensure_ascii=False), int(time.time())))


def initialize():
    with database() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS rct_users (
            id INTEGER PRIMARY KEY,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin','reader')),
            display_name TEXT NOT NULL,
            level TEXT,
            enabled INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS rct_sessions (
            token_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES rct_users(id),
            expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rct_studies (
            id INTEGER PRIMARY KEY CHECK(id=1),
            name TEXT NOT NULL,
            target INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('draft','published','locked')),
            randomization_digest TEXT,
            created_at INTEGER NOT NULL,
            locked_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS rct_patients (
            id INTEGER PRIMARY KEY,
            patient_code TEXT NOT NULL UNIQUE,
            pack_filename TEXT NOT NULL UNIQUE,
            center TEXT NOT NULL,
            depth INTEGER NOT NULL,
            fixed_arm TEXT CHECK(fixed_arm IN ('NCCT','AI','REAL')),
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rct_tasks (
            id INTEGER PRIMARY KEY,
            patient_id INTEGER NOT NULL UNIQUE REFERENCES rct_patients(id),
            reader_id INTEGER NOT NULL REFERENCES rct_users(id),
            arm TEXT NOT NULL CHECK(arm IN ('NCCT','AI','REAL')),
            public_code TEXT NOT NULL UNIQUE,
            sort_order INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'assigned' CHECK(status IN ('assigned','opened','submitted')),
            assigned_at INTEGER NOT NULL,
            opened_at INTEGER,
            submitted_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_rct_reader ON rct_tasks(reader_id,status,sort_order);
        CREATE TABLE IF NOT EXISTS rct_results (
            id INTEGER PRIMARY KEY,
            task_id INTEGER NOT NULL UNIQUE REFERENCES rct_tasks(id),
            submission_key TEXT NOT NULL UNIQUE,
            lesion_visible TEXT NOT NULL,
            lesion_nature TEXT,
            diagnosis TEXT,
            malignancy_risk INTEGER,
            diagnostic_confidence INTEGER,
            client_active_seconds REAL,
            server_elapsed_seconds INTEGER,
            submitted_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rct_round_archives (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            end_reason TEXT NOT NULL,
            ended_early INTEGER NOT NULL,
            ended_at INTEGER NOT NULL,
            actor_id INTEGER NOT NULL,
            original_status TEXT NOT NULL,
            target INTEGER NOT NULL,
            assigned INTEGER NOT NULL,
            completed INTEGER NOT NULL,
            randomization_digest TEXT,
            cohort_digest TEXT
        );
        CREATE TABLE IF NOT EXISTS rct_round_archive_tasks (
            archive_id INTEGER NOT NULL REFERENCES rct_round_archives(id),
            task_id INTEGER NOT NULL,
            snapshot_json TEXT NOT NULL,
            PRIMARY KEY(archive_id,task_id)
        );
        CREATE INDEX IF NOT EXISTS idx_rct_archives_time ON rct_round_archives(ended_at);
        CREATE TABLE IF NOT EXISTS rct_audit (
            id INTEGER PRIMARY KEY,
            actor_id INTEGER,
            action TEXT NOT NULL,
            detail TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        INSERT OR IGNORE INTO rct_studies(id,name,target,status,created_at)
        VALUES(1,'Three-Arm RW-RCT',1600,'draft',strftime('%s','now'));
        """)
        # Non-destructive migration: old submitted reports retain NULL for newly added fields.
        result_columns={row["name"] for row in c.execute("PRAGMA table_info(rct_results)")}
        if "lesion_nature" not in result_columns:
            c.execute("ALTER TABLE rct_results ADD COLUMN lesion_nature TEXT")
        if "diagnostic_confidence" not in result_columns:
            c.execute("ALTER TABLE rct_results ADD COLUMN diagnostic_confidence INTEGER")
        patient_columns={row["name"] for row in c.execute("PRAGMA table_info(rct_patients)")}
        if "fixed_arm" not in patient_columns:
            c.execute("ALTER TABLE rct_patients ADD COLUMN fixed_arm TEXT")
        # Preserve existing accounts and migrate the registration status in place.
        columns={row["name"] for row in c.execute("PRAGMA table_info(rct_users)")}
        if "registration_status" not in columns:
            c.execute("ALTER TABLE rct_users ADD COLUMN registration_status TEXT NOT NULL DEFAULT 'approved'")
        exists = c.execute("SELECT 1 FROM rct_users WHERE role='admin' LIMIT 1").fetchone()
        if not exists:
            bootstrap = os.getenv("WEB4SYN_RCT_ADMIN_PASSWORD", "")
            if len(bootstrap) >= 12:
                c.execute("""INSERT INTO rct_users(username,password_hash,role,display_name)
                             VALUES (?,?,?,?)""",
                          ("admin", password_hash(bootstrap), "admin", "Study administrator"))
            else:
                # Never create a known/default admin password.
                print("RCT admin disabled until WEB4SYN_RCT_ADMIN_PASSWORD (>=12 chars) is configured.", flush=True)


initialize()


class Credentials(BaseModel):
    username: str
    password: str


class ReaderRegistration(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    display_name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=6, max_length=256)
    invite_code: str | None = Field(default=None, max_length=120)


class ReaderCreate(BaseModel):
    username: str
    password: str = Field(min_length=6, max_length=256)
    display_name: str = Field(min_length=1, max_length=80)
    level: Literal["junior", "intermediate", "senior"]


class ReaderUpdate(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)
    level: Literal["junior", "intermediate", "senior"] | None = None


class ReaderStatusUpdate(BaseModel):
    enabled: bool


class ReaderPasswordReset(BaseModel):
    password: str = Field(min_length=6, max_length=256)
    admin_password: str = Field(min_length=1)


class PlaceholderSlotsRequest(BaseModel):
    target_total: int = Field(default=9, ge=6, le=9)


class SlotTransferRequest(BaseModel):
    target_reader_id: int
    remove_source: bool = True


class PatientRow(BaseModel):
    patient_code: str
    pack_filename: str
    center: str = Field(min_length=1, max_length=40)


class PatientImport(BaseModel):
    patients: list[PatientRow] = Field(min_length=1, max_length=10000)


class StudyConfig(BaseModel):
    target: int = Field(ge=3, le=10000)


class RandomizationRequest(BaseModel):
    seed: str | None = Field(default=None, max_length=256)


class EndRoundRequest(BaseModel):
    confirm: Literal["END CURRENT ROUND"]
    admin_password: str = Field(min_length=1)
    reason: str = Field(default="管理员提前结束本轮任务", min_length=1, max_length=250)


class StudyResetRequest(BaseModel):
    confirm: Literal["RESET TEST STUDY"]
    password: str = Field(min_length=1)


def reset_enabled():
    return os.getenv("WEB4SYN_RCT_ALLOW_TEST_RESET", "0") == "1"


class DiagnosisSubmission(BaseModel):
    submission_key: str = Field(min_length=12, max_length=120)
    lesion_visible: Literal["yes", "no", "unsure"]
    lesion_nature: Literal["benign", "malignant", "unsure"] | None = None
    diagnosis: str | None = None
    # Legacy field retained for compatibility with historical submissions/clients.
    # The current reading form no longer collects malignancy risk.
    malignancy_risk: int | None = Field(default=None, ge=1, le=5)
    diagnostic_confidence: int = Field(ge=1, le=5)
    client_active_seconds: float | None = Field(default=None, ge=0, le=86400)


def current_user(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Login required")
    token = authorization[7:].strip()
    if len(token) != 64:
        raise HTTPException(401, "Invalid session")
    digest = hashlib.sha256(token.encode()).hexdigest()
    with database() as c:
        row = c.execute("""SELECT u.id,u.username,u.role,u.display_name,u.level FROM rct_sessions s
             JOIN rct_users u ON u.id=s.user_id
             WHERE s.token_hash=? AND s.expires_at>? AND u.enabled=1""",
                        (digest, int(time.time()))).fetchone()
    if not row:
        raise HTTPException(401, "Session expired")
    return dict(row)


def admin(user=Depends(current_user)):
    if user["role"] != "admin":
        raise HTTPException(403, "Admin required")
    return user


def reader(user=Depends(current_user)):
    if user["role"] != "reader":
        raise HTTPException(403, "Reader required")
    return user


def study(c):
    return c.execute("SELECT * FROM rct_studies WHERE id=1").fetchone()


def require_draft(c):
    if study(c)["status"] != "draft":
        raise HTTPException(409, "Study is already published")


def _claim_fixed_slot_for_reader(c, new_reader_id: int, new_username: str, actor_id):
    """Atomically bind the next untouched placeholder slot (if any) to a newly added reader."""
    placeholder = c.execute(f"""
        SELECT u.id, u.username, COUNT(t.id) AS total,
               SUM(CASE WHEN t.status!='assigned' THEN 1 ELSE 0 END) AS started
        FROM rct_users u
        LEFT JOIN rct_tasks t ON t.reader_id = u.id
        WHERE u.role='reader' AND {_is_placeholder_sql('u')}
        GROUP BY u.id
        HAVING started = 0 OR started IS NULL
        ORDER BY CASE WHEN total > 0 THEN 0 ELSE 1 END, u.id ASC
        LIMIT 1
    """).fetchone()
    if not placeholder:
        return 0, None
    moved = int(placeholder["total"] or 0)
    if moved > 0:
        c.execute("UPDATE rct_tasks SET reader_id=? WHERE reader_id=?",
                  (new_reader_id, placeholder["id"]))
    c.execute("DELETE FROM rct_sessions WHERE user_id=?", (placeholder["id"],))
    c.execute("DELETE FROM rct_users WHERE id=? AND role='reader'", (placeholder["id"],))
    if moved > 0:
        audit(c, actor_id, "slot_auto_assigned", {
            "from_slot": placeholder["username"],
            "to_reader_id": new_reader_id,
            "to_username": new_username,
            "tasks": moved,
        })
    return moved, placeholder["username"]


def _count_real_readers(c) -> int:
    return c.execute(
        f"SELECT COUNT(*) FROM rct_users WHERE role='reader' AND NOT {_is_placeholder_sql()}"
    ).fetchone()[0]


@router.get("/auth/registration-info")
def registration_info():
    with database() as c:
        real_count = _count_real_readers(c)
        remaining = max(0, MAX_RCT_READERS - real_count)
    return {
        "limit": MAX_RCT_READERS,
        "registered": real_count,
        "remaining": remaining,
        "open": remaining > 0,
        "invite_code_required": bool(register_code()),
    }


@router.post("/auth/register", status_code=201)
def register_reader(payload: ReaderRegistration):
    """Self-registration creates an active reader (max 9) and auto-claims the next fixed slot."""
    expected_code = register_code()
    if expected_code and not hmac.compare_digest((payload.invite_code or "").strip(), expected_code):
        raise HTTPException(403, "注册邀请码错误")
    username = payload.username.strip()
    display_name = payload.display_name.strip()
    if not PATTERN.fullmatch(username) or len(username) < 3 or not display_name:
        raise HTTPException(422, "Invalid username or display name")
    with database(immediate=True) as c:
        if _count_real_readers(c) >= MAX_RCT_READERS:
            raise HTTPException(409, f"名额已满，最多仅支持 {MAX_RCT_READERS} 名医生注册")
        try:
            cursor = c.execute("""INSERT INTO rct_users
              (username,password_hash,role,display_name,level,enabled,registration_status)
              VALUES(?,?,'reader',?,?,1,'approved')""",
              (username, password_hash(payload.password), display_name, None))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Username already exists")
        new_id = cursor.lastrowid
        moved, slot_name = _claim_fixed_slot_for_reader(c, new_id, username, None)
        audit(c, None, "reader_self_registered", {
            "reader_id": new_id, "assigned_tasks": moved, "claimed_slot": slot_name,
        })
    msg = f"注册成功，已自动分配 {moved} 例固定任务，请直接登录" if moved else "注册成功，请直接登录"
    return {"ok": True, "status": "approved", "assigned_tasks": moved, "message": msg}


@router.post("/auth/login")
def login(payload: Credentials):
    with database(immediate=True) as c:
        row = c.execute("SELECT * FROM rct_users WHERE username=? AND enabled=1",
                        (payload.username,)).fetchone()
        if not row or not check_password(payload.password, row["password_hash"]):
            raise HTTPException(401, "Invalid credentials")
        token = secrets.token_hex(32)
        c.execute("INSERT INTO rct_sessions(token_hash,user_id,expires_at) VALUES (?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), row["id"],
                   int(time.time()) + SESSION_SECONDS))
        audit(c, row["id"], "login", {})
    return {"token": token, "role": row["role"], "display_name": row["display_name"]}


@router.post("/auth/logout")
def logout(authorization: str | None = Header(default=None), user=Depends(current_user)):
    with database() as c:
        c.execute("DELETE FROM rct_sessions WHERE token_hash=?",
                  (hashlib.sha256(authorization[7:].strip().encode()).hexdigest(),))
    return {"ok": True}


@router.get("/me")
def me(user=Depends(current_user)):
    with database() as c:
        s = study(c)
    return {**user, "study": {"name": s["name"], "target": s["target"], "status": s["status"]}}


@router.get("/admin/study")
def admin_study(user=Depends(admin)):
    with database() as c:
        s = dict(study(c))
        counts = {
            "patients": c.execute("SELECT COUNT(*) FROM rct_patients").fetchone()[0],
            "readers": c.execute("SELECT COUNT(*) FROM rct_users WHERE role='reader' AND enabled=1").fetchone()[0],
            "tasks": c.execute("SELECT COUNT(*) FROM rct_tasks").fetchone()[0],
        }
    return {**s, **counts, "test_reset_enabled": reset_enabled()}


@router.post("/admin/end-round")
def end_round(payload: EndRoundRequest, user=Depends(admin)):
    """Archive every assignment and completed report, then free the active slot.

    The archive and the new draft are committed atomically. Pending assignments
    are marked incomplete in their archived snapshots; no diagnosis is invented.
    """
    with database(immediate=True) as c:
        st=study(c)
        if st["status"]!="published":
            raise HTTPException(409,"Only published reading rounds may be ended early")
        administrator=c.execute("SELECT password_hash FROM rct_users WHERE id=? AND role='admin'",
                                (user["id"],)).fetchone()
        if not administrator or not check_password(payload.admin_password,administrator["password_hash"]):
            raise HTTPException(403,"Administrator password incorrect")
        rows=c.execute("""SELECT t.id AS task_id,t.patient_id,t.reader_id,t.arm,t.public_code,
                  t.sort_order,t.status,t.assigned_at,t.opened_at,t.submitted_at,
                  p.patient_code,p.pack_filename,p.center,p.depth,
                  u.username AS reader,u.display_name AS reader_name,u.level AS reader_level,
                  r.submission_key,r.lesion_visible,r.lesion_nature,r.diagnosis,r.malignancy_risk,
                  r.diagnostic_confidence,r.client_active_seconds,r.server_elapsed_seconds,
                  r.submitted_at AS result_submitted_at
                  FROM rct_tasks t JOIN rct_patients p ON p.id=t.patient_id
                  JOIN rct_users u ON u.id=t.reader_id
                  LEFT JOIN rct_results r ON r.task_id=t.id ORDER BY t.id""").fetchall()
        if not rows:
            raise HTTPException(409,"No assignments to end")
        assigned=len(rows)
        completed=sum(row["result_submitted_at"] is not None for row in rows)
        now=int(time.time())
        snapshot=c.execute("SELECT frozen_digest FROM rct_scan_state WHERE id=1").fetchone()
        result=c.execute("""INSERT INTO rct_round_archives
            (name,end_reason,ended_early,ended_at,actor_id,original_status,
             target,assigned,completed,randomization_digest,cohort_digest)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (st["name"],payload.reason.strip(),int(completed<assigned),now,user["id"],
             st["status"],st["target"],assigned,completed,st["randomization_digest"],
             snapshot["frozen_digest"] if snapshot else None))
        archive_id=result.lastrowid
        c.executemany("""INSERT INTO rct_round_archive_tasks(archive_id,task_id,snapshot_json)
                         VALUES(?,?,?)""",
            [(archive_id,row["task_id"],json.dumps(dict(row),ensure_ascii=False)) for row in rows])
        # Delete only the active round: archived JSON and audit survive.
        c.execute("DELETE FROM rct_results")
        c.execute("DELETE FROM rct_tasks")
        c.execute("DELETE FROM rct_patients")
        c.execute("""UPDATE rct_scan_state SET frozen_at=NULL,
                     frozen_count=NULL,frozen_digest=NULL WHERE id=1""")
        c.execute("""UPDATE rct_studies SET status='draft',target=1600,
                     randomization_digest=NULL,locked_at=NULL,created_at=? WHERE id=1""",(now,))
        c.execute("""DELETE FROM rct_sessions WHERE user_id IN
                     (SELECT id FROM rct_users WHERE role='reader')""")
        audit(c,user["id"],"round_ended_and_archived",{
            "archive_id":archive_id,"assigned":assigned,
            "completed":completed,"incomplete":assigned-completed,
            "reason":payload.reason.strip()})
    return {"ok":True,"archive_id":archive_id,"assigned":assigned,
            "completed":completed,"incomplete":assigned-completed}


@router.get("/admin/round-archives")
def round_archives(user=Depends(admin)):
    with database() as c:
        rows=c.execute("""SELECT id,name,end_reason,ended_early,ended_at,
                   original_status,target,assigned,completed
                   FROM rct_round_archives ORDER BY id DESC LIMIT 100""").fetchall()
    return [dict(row) for row in rows]


@router.get("/admin/round-archives/{archive_id}/export.csv")
def export_round_archive(archive_id: int, user=Depends(admin)):
    with database() as c:
        archived=c.execute("SELECT id FROM rct_round_archives WHERE id=?",(archive_id,)).fetchone()
        if not archived:
            raise HTTPException(404,"Archived round not found")
        rows=c.execute("""SELECT snapshot_json FROM rct_round_archive_tasks
                          WHERE archive_id=? ORDER BY task_id""",(archive_id,)).fetchall()
        audit(c,user["id"],"round_archive_export",{"archive_id":archive_id,"rows":len(rows)})
    columns=["patient_code","center","public_code","arm","reader","reader_level",
             "status","lesion_visible","lesion_nature","diagnosis","malignancy_risk",
             "diagnostic_confidence","client_active_seconds","server_elapsed_seconds",
             "opened_at","result_submitted_at"]
    output=io.StringIO()
    writer=csv.writer(output);writer.writerow(columns)
    for row in rows:
        data=json.loads(row["snapshot_json"])
        writer.writerow(["'"+str(data.get(k)) if isinstance(data.get(k),str)
                         and data[k].startswith(("=","+","-","@")) else data.get(k)
                         for k in columns])
    return Response(output.getvalue(),media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="rct_round_{archive_id}_partial.csv"'})


@router.post("/admin/reset-test-study")
def reset_test_study(payload: StudyResetRequest, user=Depends(admin)):
    """Destructive test-only reset with a private SQLite backup.

    Does not delete the file catalog, inclusion decisions, users or audit history.
    Formally locked studies cannot be reset, even in test mode.
    """
    if not reset_enabled():
        raise HTTPException(403, "Test reset disabled by server configuration")
    if not RESET_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Another reset is already running")
    try:
        # Verify the administrator's password, not merely possession of a session.
        with database() as c:
            record = c.execute(
                "SELECT password_hash FROM rct_users WHERE id=? AND role='admin'",
                (user["id"],)).fetchone()
            if not record or not check_password(payload.password, record["password_hash"]):
                raise HTTPException(403, "Administrator password incorrect")
            if study(c)["status"] == "locked":
                raise HTTPException(409, "Locked studies must not be reset")
            prior = c.execute(
                "SELECT COUNT(*) AS n, COALESCE(MAX(id),0) AS last_id FROM rct_results"
            ).fetchone()
            expected = (prior["n"], prior["last_id"])

        # Preserve a complete rollback copy before any deletion. Backup is private:
        # It may contain study assignments and medical labels.
        archive_dir = DATABASE.parent / "rct_backups"
        archive_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        archive_path = archive_dir / ("rct_before_test_reset_" +
            str(int(time.time())) + "_" + secrets.token_hex(6) + ".sqlite")
        src = sqlite3.connect(DATABASE, timeout=30)
        dst = sqlite3.connect(archive_path)
        try:
            src.backup(dst)
        except Exception:
            dst.close()
            archive_path.unlink(missing_ok=True)
            raise
        finally:
            src.close()
            dst.close()
        archive_path.chmod(0o600)

        with database(immediate=True) as c:
            if study(c)["status"] == "locked":
                raise HTTPException(409, "Study became locked during backup")
            current = c.execute(
                "SELECT COUNT(*) AS n, COALESCE(MAX(id),0) AS last_id FROM rct_results"
            ).fetchone()
            if (current["n"], current["last_id"]) != expected:
                raise HTTPException(409, "Results changed during backup; retry reset")
            tasks = c.execute("SELECT COUNT(*) FROM rct_tasks").fetchone()[0]
            submissions = current["n"]
            c.execute("DELETE FROM rct_results")
            c.execute("DELETE FROM rct_tasks")
            c.execute("DELETE FROM rct_patients")
            # Keep file catalog and per-file include/exclude decisions so that
            # an administrator can reselect cases from the existing index.
            c.execute("""UPDATE rct_scan_state SET
                frozen_at=NULL,frozen_count=NULL,frozen_digest=NULL WHERE id=1""")
            c.execute("""UPDATE rct_studies SET status='draft',target=1600,
                randomization_digest=NULL,locked_at=NULL WHERE id=1""")
            c.execute("""DELETE FROM rct_sessions WHERE user_id IN
                (SELECT id FROM rct_users WHERE role='reader')""")
            audit(c,user["id"],"test_study_reset",{
                "removed_tasks":tasks,"removed_results":submissions,
                "backup_name":archive_path.name
            })
        return {"ok":True,"removed_tasks":tasks,"removed_results":submissions,
                "backup_name":archive_path.name}
    finally:
        RESET_LOCK.release()


@router.put("/admin/study")
def configure_study(payload: StudyConfig, user=Depends(admin)):
    with database(immediate=True) as c:
        require_draft(c)
        try:
            frozen = c.execute("SELECT frozen_at FROM rct_scan_state WHERE id=1").fetchone()
        except sqlite3.OperationalError:
            frozen = None
        if frozen and frozen["frozen_at"] is not None:
            raise HTTPException(409, "Study cohort already frozen")
        if c.execute("SELECT 1 FROM rct_tasks LIMIT 1").fetchone():
            raise HTTPException(409, "Tasks already randomized")
        c.execute("UPDATE rct_studies SET target=? WHERE id=1", (payload.target,))
        audit(c, user["id"], "study_target", {"target": payload.target})
    return {"ok": True, "target": payload.target}


@router.post("/admin/readers")
def create_reader(payload: ReaderCreate, user=Depends(admin)):
    if not PATTERN.fullmatch(payload.username):
        raise HTTPException(422, "Invalid reader username")
    with database(immediate=True) as c:
        if _count_real_readers(c) >= MAX_RCT_READERS:
            raise HTTPException(409, f"名额已满，最多仅支持 {MAX_RCT_READERS} 名医生")
        try:
            cursor = c.execute("""INSERT INTO rct_users(username,password_hash,role,display_name,level,registration_status)
                         VALUES(?,?,'reader',?,?,'approved')""",
                      (payload.username, password_hash(payload.password),
                       payload.display_name, payload.level))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Username already exists")
        new_id = cursor.lastrowid
        moved, slot_name = _claim_fixed_slot_for_reader(c, new_id, payload.username, user["id"])
        audit(c, user["id"], "reader_created", {
            "username": payload.username, "level": payload.level,
            "assigned_tasks": moved, "claimed_slot": slot_name,
        })
    return {"ok": True, "assigned_tasks": moved}


@router.get("/admin/readers")
def list_readers(user=Depends(admin)):
    with database() as c:
        rows = c.execute("""SELECT u.id,u.username,u.display_name,u.level,u.enabled,u.registration_status,
                COUNT(t.id) AS assigned,
                SUM(CASE WHEN t.status='opened' THEN 1 ELSE 0 END) AS opened,
                SUM(CASE WHEN t.status='submitted' THEN 1 ELSE 0 END) AS completed
                FROM rct_users u LEFT JOIN rct_tasks t ON t.reader_id=u.id
                WHERE u.role='reader'
                GROUP BY u.id ORDER BY u.id""").fetchall()
    return [{**dict(r), "opened": r["opened"] or 0, "completed": r["completed"] or 0} for r in rows]


@router.post("/admin/readers/placeholders")
def create_placeholder_slots(payload: PlaceholderSlotsRequest, user=Depends(admin)):
    """Create unassigned placeholder reader accounts to pre-allocate 6-9 balanced task slots."""
    with database(immediate=True) as c:
        require_draft(c)
        if c.execute("SELECT 1 FROM rct_tasks LIMIT 1").fetchone():
            raise HTTPException(409, "Tasks already randomized")
        active = c.execute("SELECT COUNT(*) FROM rct_users WHERE role='reader' AND enabled=1").fetchone()[0]
        needed = payload.target_total - active
        if needed <= 0:
            return {"ok": True, "created": [], "active": active}
        existing = {r["username"] for r in c.execute("SELECT username FROM rct_users")}
        created = []
        idx = 1
        while len(created) < needed:
            uname = f"slot{idx:02d}"
            idx += 1
            if uname in existing:
                continue
            existing.add(uname)
            # High-entropy random password prevents unintended login into unclaimed slots.
            pw = secrets.token_urlsafe(18)
            c.execute("""INSERT INTO rct_users
                         (username,password_hash,role,display_name,level,enabled,registration_status)
                         VALUES(?,?,'reader',?,NULL,1,'placeholder')""",
                      (uname, password_hash(pw), f"预留槽位 {idx - 1:02d}"))
            created.append(uname)
        audit(c, user["id"], "placeholder_slots_created", {"created": created})
    return {"ok": True, "created": created, "active": active + len(created)}


@router.post("/admin/readers/{reader_id}/release")
def release_untouched_reader_slot(reader_id: int, user=Depends(admin)):
    """Recycle an untouched doctor's fixed tasks (0 opened/submitted) back into a placeholder slot and delete the doctor."""
    with database(immediate=True) as c:
        if study(c)["status"] == "locked":
            raise HTTPException(409, "Study is locked")
        record = require_managed_reader(c, reader_id)
        if record["registration_status"] == "placeholder":
            raise HTTPException(409, "该账号本身已是空闲预留槽位")
        total = c.execute("SELECT COUNT(*) FROM rct_tasks WHERE reader_id=?", (reader_id,)).fetchone()[0]
        if total == 0:
            raise HTTPException(409, "该账号没有分配任务，请直接删除")
        started = c.execute(
            "SELECT COUNT(*) FROM rct_tasks WHERE reader_id=? AND status!='assigned'", (reader_id,)
        ).fetchone()[0]
        if started > 0:
            raise HTTPException(409, "该医生已有已打开或已完成的阅片任务，禁止释放回收")
        existing = {r["username"] for r in c.execute("SELECT username FROM rct_users")}
        idx = 1
        while f"slot{idx:02d}" in existing:
            idx += 1
        slot_name = f"slot{idx:02d}"
        cur = c.execute("""INSERT INTO rct_users
            (username,password_hash,role,display_name,level,enabled,registration_status)
            VALUES(?,?,'reader',?,NULL,1,'placeholder')""",
            (slot_name, password_hash(secrets.token_urlsafe(18)), f"预留槽位 {idx:02d}"))
        slot_id = cur.lastrowid
        c.execute("UPDATE rct_tasks SET reader_id=? WHERE reader_id=?", (slot_id, reader_id))
        c.execute("DELETE FROM rct_sessions WHERE user_id=?", (reader_id,))
        c.execute("DELETE FROM rct_users WHERE id=? AND role='reader'", (reader_id,))
        audit(c, user["id"], "slot_recycled", {
            "removed_username": record["username"], "slot": slot_name, "tasks": total,
        })
    return {"ok": True, "slot": slot_name, "tasks": total}


@router.post("/admin/readers/{source_id}/transfer")
def transfer_untouched_slot(source_id: int, payload: SlotTransferRequest, user=Depends(admin)):
    """Reassign an untouched pre-allocated slot (0 opened/submitted tasks) to a real doctor."""
    if source_id == payload.target_reader_id:
        raise HTTPException(422, "Source and target reader must differ")
    with database(immediate=True) as c:
        if study(c)["status"] == "locked":
            raise HTTPException(409, "Study is locked")
        source = require_managed_reader(c, source_id)
        target = require_managed_reader(c, payload.target_reader_id)
        if not target["enabled"]:
            raise HTTPException(409, "Target reader account is disabled")
        if reader_has_assignments(c, payload.target_reader_id):
            raise HTTPException(409, "目标医生已有分配任务，不能重复移交")
        total = c.execute("SELECT COUNT(*) FROM rct_tasks WHERE reader_id=?", (source_id,)).fetchone()[0]
        if total == 0:
            raise HTTPException(409, "该账号没有可移交的任务")
        started = c.execute(
            "SELECT COUNT(*) FROM rct_tasks WHERE reader_id=? AND status!='assigned'", (source_id,)
        ).fetchone()[0]
        if started > 0:
            raise HTTPException(409, "该账号已有已打开或已完成的阅片任务，禁止移交")
        c.execute("UPDATE rct_tasks SET reader_id=? WHERE reader_id=?", (payload.target_reader_id, source_id))
        c.execute("DELETE FROM rct_sessions WHERE user_id=?", (source_id,))
        if payload.remove_source:
            c.execute("DELETE FROM rct_users WHERE id=? AND role='reader'", (source_id,))
        audit(c, user["id"], "slot_transferred", {
            "from_id": source_id, "from_username": source["username"],
            "to_id": payload.target_reader_id, "to_username": target["username"],
            "tasks": total, "removed_source": payload.remove_source,
        })
    return {"ok": True, "moved": total, "from": source["username"], "to": target["username"]}


def require_managed_reader(c, reader_id):
    record = c.execute(
        "SELECT id,username,display_name,level,enabled,registration_status FROM rct_users "
        "WHERE id=? AND role='reader'", (reader_id,)).fetchone()
    if record is None:
        raise HTTPException(404, "Reader not found")
    return record


def reader_has_assignments(c, reader_id):
    return c.execute("SELECT 1 FROM rct_tasks WHERE reader_id=? LIMIT 1",
                     (reader_id,)).fetchone() is not None


@router.delete("/admin/readers/{reader_id}")
def delete_reader(reader_id: int, user=Depends(admin)):
    """Delete unassigned doctor accounts without changing any clinical assignments."""
    with database(immediate=True) as c:
        record=require_managed_reader(c,reader_id)
        if reader_has_assignments(c,reader_id):
            raise HTTPException(409,"该医生已有本轮阅片任务，请先结束并归档本轮任务")
        c.execute("DELETE FROM rct_sessions WHERE user_id=?",(reader_id,))
        c.execute("DELETE FROM rct_users WHERE id=? AND role='reader'",(reader_id,))
        audit(c,user["id"],"reader_deleted",{
            "reader_id":reader_id,"username":record["username"],
            "display_name":record["display_name"]})
    return {"ok":True,"username":record["username"]}


@router.patch("/admin/readers/{reader_id}")
def update_reader(reader_id: int, payload: ReaderUpdate, user=Depends(admin)):
    name = payload.display_name.strip()
    if not name:
        raise HTTPException(422, "Display name required")
    with database(immediate=True) as c:
        old = require_managed_reader(c, reader_id)
        # Once a reader has assigned tasks with an established grade (or study is locked), grade is fixed.
        # Filling in an unset grade (None) for a newly self-registered doctor remains allowed before lock.
        if payload.level != old["level"] and (
            study(c)["status"] == "locked"
            or (old["level"] is not None and reader_has_assignments(c, reader_id))
        ):
            raise HTTPException(409, "Reader grade cannot change after randomization")
        c.execute("UPDATE rct_users SET display_name=?,level=? WHERE id=?",
                  (name, payload.level, reader_id))
        audit(c, user["id"], "reader_updated", {"reader_id": reader_id,
              "previous_level": old["level"], "level": payload.level})
    return {"ok": True}


@router.patch("/admin/readers/{reader_id}/status")
def set_reader_status(reader_id: int, payload: ReaderStatusUpdate, user=Depends(admin)):
    with database(immediate=True) as c:
        old = require_managed_reader(c, reader_id)
        enabled = int(payload.enabled)
        if enabled != old["enabled"]:
            # Never strand assigned patients with a disabled doctor.
            if reader_has_assignments(c, reader_id):
                raise HTTPException(409, "Reader has assigned tasks; reset the test round before disabling")
            if study(c)["status"] != "draft":
                raise HTTPException(409, "Account status cannot change after publication")
            c.execute("""UPDATE rct_users SET enabled=?,
                registration_status=CASE WHEN ?=1 THEN 'approved' ELSE registration_status END
                WHERE id=?""",(enabled,enabled,reader_id))
            if not enabled:
                c.execute("DELETE FROM rct_sessions WHERE user_id=?", (reader_id,))
            audit(c, user["id"], "reader_status_changed",
                  {"reader_id": reader_id, "enabled": bool(enabled),
                   "registration_approved":bool(enabled) and old["registration_status"]=="pending"})
    return {"ok": True, "enabled": bool(enabled)}


@router.post("/admin/readers/{reader_id}/password")
def reset_reader_password(reader_id: int, payload: ReaderPasswordReset, user=Depends(admin)):
    with database(immediate=True) as c:
        require_managed_reader(c,reader_id)
        administrator = c.execute(
            "SELECT password_hash FROM rct_users WHERE id=? AND role='admin'",
            (user["id"],)).fetchone()
        if administrator is None or not check_password(payload.admin_password,
                                                         administrator["password_hash"]):
            raise HTTPException(403, "Administrator password incorrect")
        c.execute("UPDATE rct_users SET password_hash=? WHERE id=?",
                  (password_hash(payload.password), reader_id))
        # Invalidate prior login tokens without affecting assigned tasks/results.
        c.execute("DELETE FROM rct_sessions WHERE user_id=?", (reader_id,))
        audit(c, user["id"], "reader_password_reset", {"reader_id": reader_id})
    return {"ok": True, "sessions_revoked": True}


@router.get("/admin/packs")
def list_packs(user=Depends(admin)):
    return {"packs": [p.name for p in patient_files()[:10000]]}


@router.post("/admin/patients/import")
def import_patients(payload: PatientImport, user=Depends(admin)):
    rows = []
    seen_codes = set()
    seen_files = set()
    for item in payload.patients:
        code, filename = item.patient_code, item.pack_filename
        if not PATTERN.fullmatch(code) or Path(filename).name != filename or not filename.endswith(".h5"):
            raise HTTPException(422, "Invalid patient code or HDF5 filename")
        if code in seen_codes or filename in seen_files:
            raise HTTPException(422, "Duplicate patient or pack in batch")
        seen_codes.add(code)
        seen_files.add(filename)
        try:
            depth, _, _ = describe(resolve_h5(filename))
        except (ValueError, KeyError, OSError, IndexError) as exc:
            raise HTTPException(422, f"Invalid HDF5 pack for {code}: {str(exc)[:100]}")
        rows.append((code, filename, item.center.strip(), depth, int(time.time())))
    with database(immediate=True) as c:
        require_draft(c)
        if c.execute("SELECT 1 FROM rct_tasks LIMIT 1").fetchone():
            raise HTTPException(409, "Cannot import after randomization")
        old_count = c.execute("SELECT COUNT(*) FROM rct_patients").fetchone()[0]
        if old_count + len(rows) > study(c)["target"]:
            raise HTTPException(422, "Import exceeds configured target")
        try:
            c.executemany("""INSERT INTO rct_patients(patient_code,pack_filename,center,depth,created_at)
                             VALUES(?,?,?,?,?)""", rows)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Patient or pack already imported")
        audit(c, user["id"], "patients_imported", {"count": len(rows)})
    return {"ok": True, "imported": len(rows)}


def allocation_plan(patients, doctors, seed):
    """Balance each center across arms, keep exact global arm totals, and balance doctors.

    When patients carry a pre-stratified `fixed_arm` (from arm_manifest.csv),
    preserve each patient's exact arm and randomize/balance only doctor assignment
    and per-doctor presentation order.
    """
    rng = random.Random(seed)
    fixed_arms = [p.get("fixed_arm") for p in patients]
    has_fixed = any(a is not None for a in fixed_arms)
    if has_fixed:
        if not all(a in ARMS for a in fixed_arms):
            raise ValueError("All patients must have valid fixed_arm when manifest grouping is active")
        # Stratify by (arm, disease) so every doctor gets exact arm balance AND exact disease balance.
        by_arm_stratum = defaultdict(list)
        arm_totals = Counter()
        strata_set = set()
        for p in patients:
            arm = p["fixed_arm"]
            stratum = p.get("disease") or p.get("label_type") or ""
            by_arm_stratum[(arm, stratum)].append(p)
            arm_totals[arm] += 1
            strata_set.add(stratum)
        for bucket in by_arm_stratum.values():
            rng.shuffle(bucket)

        n_docs = len(doctors)
        reader_counts = Counter()
        reader_arm = defaultdict(Counter)
        reader_stratum = defaultdict(Counter)
        reader_arm_stratum = defaultdict(Counter)
        per_reader = defaultdict(list)

        # Phase 1: deal equal full shares of each (arm, stratum) to every doctor.
        leftovers = []
        for stratum in sorted(strata_set):
            for arm in ARMS:
                bucket = by_arm_stratum[(arm, stratum)]
                full = len(bucket) // n_docs
                if full:
                    for doc in doctors:
                        rid = doc["id"]
                        for _ in range(full):
                            patient = bucket.pop()
                            reader_counts[rid] += 1
                            reader_arm[rid][arm] += 1
                            reader_stratum[rid][stratum] += 1
                            reader_arm_stratum[rid][(arm, stratum)] += 1
                            per_reader[rid].append((patient["id"], rid, arm))
                for patient in bucket:
                    leftovers.append((stratum, arm, patient))

        # Phase 2: distribute remainders keeping exact per-reader disease AND arm quotas.
        by_stratum_rem = defaultdict(list)
        for stratum, arm, patient in leftovers:
            by_stratum_rem[stratum].append((arm, patient))
        rem_strata = list(by_stratum_rem.keys())
        rng.shuffle(rem_strata)
        arm_target_min = {arm: arm_totals[arm] // n_docs for arm in ARMS}
        arm_target_max = {arm: (arm_totals[arm] + n_docs - 1) // n_docs for arm in ARMS}
        rem_assigned = []  # [stratum, arm, pid, rid]
        for stratum in rem_strata:
            items = by_stratum_rem[stratum]
            slots = []
            q_s, r_s = divmod(len(items), n_docs)
            for _ in range(q_s):
                slots.extend(doc["id"] for doc in doctors)
            if r_s:
                extra_docs = list(doctors)
                rng.shuffle(extra_docs)
                extra_docs.sort(key=lambda r: (reader_counts[r["id"]], reader_stratum[r["id"]][stratum]))
                slots.extend(doc["id"] for doc in extra_docs[:r_s])
            rng.shuffle(items)
            for arm, patient in items:
                rng.shuffle(slots)
                best_idx = min(
                    range(len(slots)),
                    key=lambda idx: (
                        1 if reader_arm[slots[idx]][arm] >= arm_target_max[arm] else 0,
                        reader_arm[slots[idx]][arm],
                        reader_arm_stratum[slots[idx]][(arm, stratum)],
                        reader_counts[slots[idx]],
                    ),
                )
                rid = slots.pop(best_idx)
                reader_counts[rid] += 1
                reader_arm[rid][arm] += 1
                reader_stratum[rid][stratum] += 1
                reader_arm_stratum[rid][(arm, stratum)] += 1
                rem_assigned.append([stratum, arm, patient["id"], rid])

        # Exact same-stratum arm swap repair: preserves exact disease counts while fixing any ±1 arm drift.
        for _ in range(len(rem_assigned) * 2 + 1):
            over = next(
                ((doc["id"], a) for doc in doctors for a in ARMS if reader_arm[doc["id"]][a] > arm_target_max[a]),
                None,
            )
            if over is None:
                break
            rid_hi, arm_hi = over
            swapped = False
            for a_idx, rec_a in enumerate(rem_assigned):
                if rec_a[3] != rid_hi or rec_a[1] != arm_hi:
                    continue
                st = rec_a[0]
                for b_idx, rec_b in enumerate(rem_assigned):
                    if rec_b[0] != st or rec_b[3] == rid_hi:
                        continue
                    rid_lo, arm_lo = rec_b[3], rec_b[1]
                    if arm_lo == arm_hi:
                        continue
                    if (reader_arm[rid_hi][arm_lo] < arm_target_max[arm_lo]
                            and reader_arm[rid_lo][arm_hi] < arm_target_max[arm_hi]):
                        rec_a[3], rec_b[3] = rid_lo, rid_hi
                        reader_arm[rid_hi][arm_hi] -= 1
                        reader_arm[rid_hi][arm_lo] += 1
                        reader_arm[rid_lo][arm_lo] -= 1
                        reader_arm[rid_lo][arm_hi] += 1
                        swapped = True
                        break
                if swapped:
                    break
            if not swapped:
                break

        for stratum, arm, pid, rid in rem_assigned:
            per_reader[rid].append((pid, rid, arm))

        now = int(time.time())
        results = []
        for reader_id in sorted(per_reader):
            items = per_reader[reader_id]
            rng.shuffle(items)
            for idx, (pid, rid, arm) in enumerate(items):
                results.append((pid, rid, arm, "CASE-" + secrets.token_hex(5).upper(), idx, now))
        return results, {arm: arm_totals.get(arm, 0) for arm in ARMS}

    n = len(patients)
    base, extra = divmod(n, 3)
    targets = {arm: base + (i >= len(ARMS) - extra) for i, arm in enumerate(ARMS)}
    remaining = targets.copy()
    by_center = defaultdict(list)
    for p in patients:
        by_center[p["center"]].append(p)
    for bucket in by_center.values():
        rng.shuffle(bucket)
    centers = list(by_center)
    rng.shuffle(centers)
    order = []
    while any(by_center.values()):
        for center in centers:
            if by_center[center]:
                order.append(by_center[center].pop())
    local_counts = defaultdict(Counter)
    reader_counts = Counter()
    reader_arm = defaultdict(Counter)
    results = []
    for index, patient in enumerate(order):
        center = patient["center"]
        available = [arm for arm in ARMS if remaining[arm] > 0]
        rng.shuffle(available)
        # Minimize imbalance inside each center, then use global remaining quota.
        arm = min(available, key=lambda a: (local_counts[center][a], -remaining[a]))
        remaining[arm] -= 1
        local_counts[center][arm] += 1
        choices = list(doctors)
        rng.shuffle(choices)
        person = min(choices, key=lambda r: (
            reader_arm[r["id"]][arm], reader_counts[r["id"]]))
        reader_counts[person["id"]] += 1
        reader_arm[person["id"]][arm] += 1
        results.append((patient["id"], person["id"], arm,
                        "CASE-" + secrets.token_hex(5).upper(), index, int(time.time())))
    assert not any(remaining.values())
    return results, dict(targets)


@router.post("/admin/randomize")
def randomize(payload: RandomizationRequest, user=Depends(admin)):
    with database(immediate=True) as c:
        require_draft(c)
        if c.execute("SELECT 1 FROM rct_tasks LIMIT 1").fetchone():
            raise HTTPException(409, "Randomization is immutable and already exists")
        patients = [dict(x) for x in c.execute("SELECT id,center,fixed_arm,pack_filename FROM rct_patients ORDER BY id")]
        disease_map = volume_pack.load_disease_map()
        for p in patients:
            if p.get("pack_filename") in disease_map:
                p["disease"] = disease_map[p["pack_filename"]]
        doctors = [dict(x) for x in c.execute(
            "SELECT id,level FROM rct_users WHERE role='reader' AND enabled=1 ORDER BY id")]
        # Auto-indexed datasets require an explicitly frozen cohort.
        try:
            snapshot = c.execute("SELECT frozen_at FROM rct_scan_state WHERE id=1").fetchone()
            discovered = c.execute("SELECT COUNT(*) FROM rct_source_files").fetchone()[0]
        except sqlite3.OperationalError:
            snapshot, discovered = None, 0
        if discovered and (not snapshot or snapshot["frozen_at"] is None):
            raise HTTPException(409, "Freeze the selected dataset before randomization")
        if len(patients) != study(c)["target"]:
            raise HTTPException(422, f"Expected {study(c)['target']} eligible patients; got {len(patients)}")
        if not 6 <= len(doctors) <= 9:
            raise HTTPException(422, "Six to nine active readers required")
        seed = payload.seed if payload.seed is not None else secrets.token_hex(32)
        plan, arm_counts = allocation_plan(patients, doctors, seed)
        c.executemany("""INSERT INTO rct_tasks(patient_id,reader_id,arm,public_code,sort_order,assigned_at)
                         VALUES(?,?,?,?,?,?)""", plan)
        # Store only a commitment, not the secret randomization seed.
        commitment = hashlib.sha256(seed.encode()).hexdigest()
        c.execute("UPDATE rct_studies SET randomization_digest=? WHERE id=1", (commitment,))
        audit(c, user["id"], "randomized", {"arms": arm_counts, "sha256_seed": commitment})
    return {"ok": True, "tasks": len(plan), "arms": arm_counts, "seed_sha256": commitment}


@router.post("/admin/publish")
def publish(user=Depends(admin)):
    with database(immediate=True) as c:
        require_draft(c)
        if c.execute("SELECT COUNT(*) FROM rct_tasks").fetchone()[0] != study(c)["target"]:
            raise HTTPException(409, "Complete randomization first")
        c.execute("UPDATE rct_studies SET status='published' WHERE id=1")
        audit(c, user["id"], "published", {})
    return {"ok": True}


@router.get("/admin/progress")
def progress(user=Depends(admin)):
    with database() as c:
        s = dict(study(c))
        by_arm = [dict(r) for r in c.execute(
            "SELECT arm,status,COUNT(*) AS total FROM rct_tasks GROUP BY arm,status ORDER BY arm,status")]
        by_reader = [dict(r) for r in c.execute("""SELECT u.username,u.level,t.arm,t.status,COUNT(*) total
                FROM rct_tasks t JOIN rct_users u ON u.id=t.reader_id
                GROUP BY t.reader_id,t.arm,t.status ORDER BY u.username,t.arm""")]
    return {"study": s, "by_arm": by_arm, "by_reader": by_reader}


@router.post("/admin/lock")
def lock_study(user=Depends(admin)):
    with database(immediate=True) as c:
        if study(c)["status"] != "published":
            raise HTTPException(409, "Study must be published")
        incomplete = c.execute("SELECT COUNT(*) FROM rct_tasks WHERE status!='submitted'").fetchone()[0]
        if incomplete:
            raise HTTPException(409, f"{incomplete} unfinished tasks")
        if c.execute("SELECT COUNT(*) FROM rct_results").fetchone()[0] != study(c)["target"]:
            raise HTTPException(409, "Result count mismatch")
        now = int(time.time())
        c.execute("UPDATE rct_studies SET status='locked',locked_at=? WHERE id=1", (now,))
        audit(c, user["id"], "locked", {"at": now})
    return {"ok": True}


@router.get("/admin/export.csv")
def export_csv(user=Depends(admin)):
    with database() as c:
        if study(c)["status"] != "locked":
            raise HTTPException(403, "Export requires a locked study")
        rows = c.execute("""SELECT p.patient_code,p.center,t.public_code,t.arm,
                u.username reader,u.level reader_level,r.lesion_visible,r.lesion_nature,r.diagnosis,
                r.malignancy_risk,r.diagnostic_confidence,r.client_active_seconds,r.server_elapsed_seconds,
                t.opened_at,r.submitted_at
                FROM rct_tasks t JOIN rct_patients p ON p.id=t.patient_id
                JOIN rct_users u ON u.id=t.reader_id
                JOIN rct_results r ON r.task_id=t.id
                ORDER BY t.id""").fetchall()
        audit(c, user["id"], "export", {"rows": len(rows)})
    columns = ["patient_code", "center", "public_code", "arm", "reader", "reader_level",
               "lesion_visible", "lesion_nature", "diagnosis", "malignancy_risk",
               "diagnostic_confidence", "client_active_seconds",
               "server_elapsed_seconds", "opened_at", "submitted_at"]
    file = io.StringIO()
    writer = csv.writer(file)
    writer.writerow(columns)
    for row in rows:
        # Prevent formula injection when viewing CSV with spreadsheet software.
        writer.writerow(["'" + str(v) if isinstance(v, str) and v.startswith(("=", "+", "-", "@"))
                         else v for v in row])
    return Response(file.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="rct_results.csv"'})


def owned_task(c, task_id, user):
    if study(c)["status"] != "published":
        raise HTTPException(409, "Study is not accepting readings")
    task = c.execute("""SELECT t.*,p.depth,p.pack_filename FROM rct_tasks t
                        JOIN rct_patients p ON p.id=t.patient_id
                        WHERE t.id=? AND t.reader_id=?""", (task_id, user["id"])).fetchone()
    if not task:
        raise HTTPException(404, "Task not assigned")
    return task


@router.get("/tasks/summary")
def my_summary(user=Depends(reader)):
    with database() as c:
        rows = c.execute("SELECT status,COUNT(*) n FROM rct_tasks WHERE reader_id=? GROUP BY status",
                         (user["id"],)).fetchall()
    counts = {r["status"]: r["n"] for r in rows}
    return {"total": sum(counts.values()), "completed": counts.get("submitted", 0),
            "remaining": counts.get("assigned", 0) + counts.get("opened", 0)}


@router.get("/tasks/next")
def next_task(user=Depends(reader)):
    with database() as c:
        if study(c)["status"] != "published":
            raise HTTPException(409, "Study not published")
        item = c.execute("""SELECT id,public_code,status FROM rct_tasks
             WHERE reader_id=? AND status!='submitted'
             ORDER BY CASE status WHEN 'opened' THEN 0 ELSE 1 END,sort_order LIMIT 1""",
                         (user["id"],)).fetchone()
    return {"task": dict(item) if item else None}


@router.get("/tasks/upcoming")
def upcoming_tasks(limit: int = 2, user=Depends(reader)):
    """Return up to 2 upcoming assigned tasks after the active case for background prefetch.

    Does not mark tasks as opened or record opened_at so reading time stays accurate.
    """
    limit = min(max(limit, 1), 2)
    with database() as c:
        if study(c)["status"] != "published":
            raise HTTPException(409, "Study not published")
        rows = c.execute("""SELECT t.id,t.public_code,t.arm,t.status,p.depth
             FROM rct_tasks t JOIN rct_patients p ON p.id=t.patient_id
             WHERE t.reader_id=? AND t.status!='submitted'
             ORDER BY CASE t.status WHEN 'opened' THEN 0 ELSE 1 END,t.sort_order
             LIMIT ?""", (user["id"], limit + 1)).fetchall()
    # Skip index 0 (the current active case) and expose only the next upcoming cases.
    result = []
    for row in rows[1:]:
        phases = ["NCCT"] if row["arm"] == "NCCT" else ["NCCT", "AP", "PVP", "DP"]
        result.append({
            "id": row["id"], "public_code": row["public_code"],
            "depth": row["depth"], "phases": phases, "status": row["status"],
        })
    return {"tasks": result}


@router.get("/tasks/{task_id}")
def task_detail(task_id: int, user=Depends(reader)):
    with database(immediate=True) as c:
        task = owned_task(c, task_id, user)
        if task["status"] == "submitted":
            raise HTTPException(409, "Reading already submitted")
        if task["status"] == "assigned":
            c.execute("UPDATE rct_tasks SET status='opened',opened_at=? WHERE id=?",
                      (int(time.time()), task_id))
            audit(c, user["id"], "opened", {"task_id": task_id})
        phases = ["NCCT"] if task["arm"] == "NCCT" else ["NCCT", "AP", "PVP", "DP"]
        return {"id": task["id"], "public_code": task["public_code"],
                "depth": task["depth"], "phases": phases, "status": "opened"}


def _stream_file(path: Path, chunk_size: int = 262144):
    with open(path, "rb") as f:
        while chunk := f.read(chunk_size):
            yield chunk


@router.get("/tasks/{task_id}/volume")
def image_volume(task_id: int, prefetch: bool = False, user=Depends(reader)):
    """Stream the pre-packed arm-specific .w4v volume (center-out WebP q=90).

    Performs zero HDF5 reads or image encoding on the request path. Returns 404
    when pre-packed volumes are unavailable so clients fall back to batch mode.
    When prefetch=True, allows streaming the reader's next 2 upcoming assigned
    cases without changing their opened status or opened_at timestamp.
    """
    with database() as c:
        task = owned_task(c, task_id, user)
        if task["status"] == "submitted":
            raise HTTPException(403, "Task already submitted")
        if task["status"] != "opened":
            if not prefetch:
                raise HTTPException(403, "Open assigned task before viewing images")
            window = [r["id"] for r in c.execute("""SELECT id FROM rct_tasks
                WHERE reader_id=? AND status!='submitted'
                ORDER BY CASE status WHEN 'opened' THEN 0 ELSE 1 END,sort_order LIMIT 3""",
                (user["id"],)).fetchall()]
            if task_id not in window:
                raise HTTPException(403, "Task outside upcoming prefetch window")
        filename = task["pack_filename"]
        arm = task["arm"]
        depth = task["depth"]
    try:
        w4v_path = volume_pack.resolve_w4v(filename)
    except FileNotFoundError:
        raise HTTPException(404, "Pre-packed volume unavailable")
    except ValueError as exc:
        raise HTTPException(422, str(exc)[:120])
    try:
        volume_pack.validate_w4v_for_arm(w4v_path, arm, expected_depth=depth)
    except (ValueError, OSError) as exc:
        raise HTTPException(422, f"Invalid volume pack: {str(exc)[:120]}")
    return FileResponse(
        w4v_path,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/tasks/{task_id}/volume/slice/{z}")
def image_volume_slice(task_id: int, z: int, user=Depends(reader)):
    """Urgent seek endpoint reading one slice (1-4 phases) directly by byte offset from .w4v."""
    with database() as c:
        task = owned_task(c, task_id, user)
        if task["status"] != "opened":
            raise HTTPException(403, "Open assigned task before viewing images")
        if not 0 <= z < task["depth"]:
            raise HTTPException(404, "Image not in assigned task")
        filename = task["pack_filename"]
        arm = task["arm"]
    try:
        w4v_path = volume_pack.resolve_w4v(filename)
    except FileNotFoundError:
        raise HTTPException(404, "Pre-packed volume unavailable")
    except ValueError as exc:
        raise HTTPException(422, str(exc)[:120])
    try:
        mime, frames = volume_pack.read_slice_frames(w4v_path, arm, z)
    except (ValueError, IndexError, OSError) as exc:
        raise HTTPException(422, f"Unable to read volume slice: {str(exc)[:120]}")
    manifest = {"version": 1, "mime": mime, "images": []}
    offset = 0
    chunks = []
    for phase, zz, raw in frames:
        manifest["images"].append({"phase": phase, "z": zz, "offset": offset, "length": len(raw)})
        offset += len(raw)
        chunks.append(raw)
    header = json.dumps(manifest, separators=(",", ":")).encode("utf-8")
    return Response(
        struct.pack("<I", len(header)) + header + b"".join(chunks),
        media_type="application/octet-stream",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/tasks/{task_id}/images/batch")
def image_batch(task_id: int, start: int, end: int,
                lo: float = -160, hi: float = 240,
                user=Depends(reader)):
    """Read at most 12 contiguous z slices and their authorized phases.

    Wire format: uint32 little-endian manifest byte length, UTF-8 JSON manifest
    (images include relative offsets and lengths), concatenated PNG payloads.
    No actual patient paths or identifying labels appear in the manifest.
    """
    with database() as c:
        task=owned_task(c,task_id,user)
        if task["status"]!="opened":
            raise HTTPException(403,"Open assigned task before viewing images")
        if not (0<=start<end<=task["depth"] and end-start<=12):
            raise HTTPException(422,"Batch must contain 1–12 valid slices")
        phases=["NCCT"] if task["arm"]=="NCCT" else ["NCCT","AP","PVP","DP"]
        dataset="ncct" if task["arm"]=="NCCT" else (
            "syn_cect" if task["arm"]=="AI" else "real_cect")
        filename=task["pack_filename"]
        arm=task["arm"]
    mime="image/png"
    images=None
    if volume_pack.W4V_ROOT is not None and lo==-160 and hi==240:
        try:
            w4v_path=volume_pack.resolve_w4v(filename)
            mime,images=volume_pack.read_slice_range(w4v_path,arm,start,end)
        except (FileNotFoundError,ValueError,IndexError,OSError):
            images=None
    if images is None:
        try:
            images=render_batch(filename,dataset,phases,start,end,lo,hi)
        except (ValueError,KeyError,IndexError,OSError,TypeError) as exc:
            raise HTTPException(422,f"Unable to render batch: {str(exc)[:120]}")
    manifest={"version":1,"mime":mime,"images":[]}
    offset=0
    chunks=[]
    for phase,z,png in images:
        manifest["images"].append({"phase":phase,"z":z,"offset":offset,"length":len(png)})
        offset+=len(png)
        chunks.append(png)
    header=json.dumps(manifest,separators=(",",":")).encode("utf-8")
    return Response(struct.pack("<I",len(header))+header+b"".join(chunks),
                    media_type="application/octet-stream",
                    headers={"Cache-Control":"private, no-store",
                             "X-Content-Type-Options":"nosniff"})


@router.get("/tasks/{task_id}/images/{phase}/{z}")
def image_slice(task_id: int, phase: str, z: int, lo: float = -160, hi: float = 240,
                user=Depends(reader)):
    with database() as c:
        task = owned_task(c, task_id, user)
        if task["status"] != "opened":
            raise HTTPException(403, "Open assigned task before viewing images")
        phases = ("NCCT",) if task["arm"] == "NCCT" else ("NCCT", "AP", "PVP", "DP")
        if phase not in phases or not 0 <= z < task["depth"]:
            raise HTTPException(404, "Image not in assigned task")
        modality = "ncct" if phase == "NCCT" else (
            "syn_cect" if task["arm"] == "AI" else "real_cect")
        filename = task["pack_filename"]
        arm = task["arm"]
    # In W4V-only cloud mode (no HDF5 mounted), serve single-slice fallback directly from .w4v.
    if volume_pack.W4V_ROOT is not None and lo == -160 and hi == 240:
        try:
            w4v_path = volume_pack.resolve_w4v(filename)
            mime, frames = volume_pack.read_slice_frames(w4v_path, arm, z)
            for ph, _, raw in frames:
                if ph == phase:
                    return Response(raw, media_type=mime, headers={"Cache-Control": "private, no-store"})
        except (FileNotFoundError, ValueError, IndexError, OSError):
            pass
    try:
        pixels = render(encode(filename, modality, z, phase), lo, hi)
    except (ValueError, KeyError, IndexError, OSError, TypeError) as exc:
        raise HTTPException(422, f"Unable to render assigned image: {str(exc)[:120]}")
    return Response(pixels, media_type="image/png", headers={"Cache-Control": "private, no-store"})


@router.post("/tasks/{task_id}/submit")
def submit(task_id: int, payload: DiagnosisSubmission, user=Depends(reader)):
    if payload.diagnosis not in LABELS | {None}:
        raise HTTPException(422, "Invalid diagnosis category")
    if payload.lesion_visible == "yes":
        if payload.lesion_nature is None or payload.diagnosis is None:
            raise HTTPException(422, "Nature and diagnosis required for visible lesion")
    elif payload.lesion_visible == "no" and any(value is not None for value in (
            payload.lesion_nature,payload.diagnosis,payload.malignancy_risk)):
        raise HTTPException(422, "Further lesion ratings must be empty for absent lesion")
    # If lesion existence is unsure, downstream assessments are optional and
    # recorded exactly as supplied, without inferring a missing diagnosis.
    with database(immediate=True) as c:
        task = owned_task(c, task_id, user)
        previous = c.execute("SELECT submission_key FROM rct_results WHERE task_id=?",
                             (task_id,)).fetchone()
        if previous:
            if hmac.compare_digest(previous["submission_key"], payload.submission_key):
                return {"ok": True, "already_saved": True}
            raise HTTPException(409, "Task already submitted")
        if task["status"] != "opened":
            raise HTTPException(409, "Task must be opened before submission")
        now = int(time.time())
        try:
            c.execute("""INSERT INTO rct_results(task_id,submission_key,lesion_visible,
                        lesion_nature,diagnosis,malignancy_risk,diagnostic_confidence,
                        client_active_seconds,server_elapsed_seconds,submitted_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?)""",
                      (task_id, payload.submission_key, payload.lesion_visible,
                       payload.lesion_nature, payload.diagnosis, payload.malignancy_risk,
                       payload.diagnostic_confidence, payload.client_active_seconds,
                       max(0, now - (task["opened_at"] or now)), now))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Duplicate submission key")
        c.execute("UPDATE rct_tasks SET status='submitted',submitted_at=? WHERE id=?",
                  (now, task_id))
        audit(c, user["id"], "submitted", {"task_id": task_id})
    return {"ok": True, "already_saved": False}
