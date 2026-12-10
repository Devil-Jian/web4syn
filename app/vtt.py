"""Isolated, authenticated Visual Turing Test (VTT) multi-reader module for Web4Syn.

Completely separate from /rct and rct.sqlite. Stores ZERO ground-truth source/disease
labels in the runtime database so API responses and database reads can never leak
Real vs Synthetic status to readers.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import random
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/vtt", tags=["vtt-turing-test"])

ROOT = Path(os.getenv("WEB4SYN_DATA", Path(__file__).resolve().parents[1] / "data"))
ROOT.mkdir(parents=True, exist_ok=True)
VTT_DB = ROOT / "vtt.sqlite"

DEFAULT_PACK = Path("/dataset/RCTs/vtt_pack")
PACK_DIR = Path(os.getenv("WEB4SYN_VTT_PACK_DIR", str(DEFAULT_PACK)))

SESSION_SECONDS = 12 * 3600
ITERATIONS = 260000
MAX_VTT_READERS = 3
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,40}$")


def register_code() -> str:
    return os.getenv("WEB4SYN_REGISTER_CODE", "").strip()


def resolve_vtt_image(filename: str) -> Path:
    """Resolve a blinded PNG strictly under PACK_DIR/images without traversal or symlinks."""
    if (not isinstance(filename, str)
            or Path(filename).name != filename
            or filename in (".", "..")
            or not filename.lower().endswith(".png")):
        raise ValueError("Invalid VTT image filename")
    images_root = (PACK_DIR / "images").resolve()
    path = (images_root / filename).resolve()
    if path.parent != images_root or not path.is_file():
        raise FileNotFoundError("Image file missing on server")
    if path.is_symlink():
        raise ValueError("Symlink image files are not allowed")
    return path


@contextmanager
def vtt_db(immediate: bool = False):
    conn = sqlite3.connect(VTT_DB, timeout=30)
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


def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), ITERATIONS)
    return f"pbkdf2_sha256:{salt}:{digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt, _ = stored.split(":")
        return hmac.compare_digest(hash_password(password, salt), stored)
    except (ValueError, TypeError):
        return False


def audit(c: sqlite3.Connection, actor_id: Optional[int], action: str, detail: dict) -> None:
    c.execute(
        "INSERT INTO vtt_audit(actor_id, action, detail, created_at) VALUES (?,?,?,?)",
        (actor_id, action, json.dumps(detail, ensure_ascii=False), int(time.time())),
    )


def init_vtt_db() -> None:
    with vtt_db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS vtt_users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin','reader')),
                display_name TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                slot_no INTEGER,
                active INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vtt_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                FOREIGN KEY(user_id) REFERENCES vtt_users(id)
            );
            CREATE TABLE IF NOT EXISTS vtt_cases (
                id INTEGER PRIMARY KEY,
                vtt_id TEXT NOT NULL UNIQUE,
                filename TEXT NOT NULL,
                phase TEXT NOT NULL DEFAULT 'AP+PVP',
                window_spec TEXT NOT NULL DEFAULT 'WW400_WL40',
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vtt_assignments (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                case_id INTEGER NOT NULL,
                display_order INTEGER NOT NULL,
                public_code TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','opened','submitted')),
                assigned_at INTEGER NOT NULL,
                opened_at INTEGER,
                submitted_at INTEGER,
                UNIQUE(user_id, case_id),
                FOREIGN KEY(user_id) REFERENCES vtt_users(id),
                FOREIGN KEY(case_id) REFERENCES vtt_cases(id)
            );
            CREATE INDEX IF NOT EXISTS idx_vtt_assign_user_order
                ON vtt_assignments(user_id, display_order);
            CREATE TABLE IF NOT EXISTS vtt_reviews (
                id INTEGER PRIMARY KEY,
                assignment_id INTEGER NOT NULL UNIQUE,
                submission_key TEXT UNIQUE,
                guessed_source TEXT NOT NULL CHECK(guessed_source IN ('real','virtual')),
                quality_score INTEGER NOT NULL CHECK(quality_score BETWEEN 1 AND 5),
                confidence INTEGER CHECK(confidence IS NULL OR (confidence BETWEEN 1 AND 5)),
                duration_sec REAL,
                created_at INTEGER NOT NULL,
                FOREIGN KEY(assignment_id) REFERENCES vtt_assignments(id)
            );
            CREATE TABLE IF NOT EXISTS vtt_audit (
                id INTEGER PRIMARY KEY,
                actor_id INTEGER,
                action TEXT NOT NULL,
                detail TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            """
        )
        # Non-destructive migration for existing vtt.sqlite files.
        user_cols = {row["name"] for row in c.execute("PRAGMA table_info(vtt_users)")}
        if "slot_no" not in user_cols:
            c.execute("ALTER TABLE vtt_users ADD COLUMN slot_no INTEGER")
        existing_readers = c.execute(
            "SELECT id, slot_no FROM vtt_users WHERE role='reader' ORDER BY id ASC"
        ).fetchall()
        used_slots = {r["slot_no"] for r in existing_readers if r["slot_no"] is not None}
        for r in existing_readers:
            if r["slot_no"] is None:
                for cand in range(1, MAX_VTT_READERS + 100):
                    if cand not in used_slots:
                        c.execute("UPDATE vtt_users SET slot_no=? WHERE id=?", (cand, r["id"]))
                        used_slots.add(cand)
                        break
        review_cols = {row["name"] for row in c.execute("PRAGMA table_info(vtt_reviews)")}
        if "submission_key" not in review_cols:
            c.execute("ALTER TABLE vtt_reviews ADD COLUMN submission_key TEXT")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_vtt_reviews_subkey ON vtt_reviews(submission_key)")
        # Bootstrap admin if env password (>=12 chars) is set and no admin exists
        admin_pw = os.getenv("WEB4SYN_VTT_ADMIN_PASSWORD") or os.getenv("WEB4SYN_RCT_ADMIN_PASSWORD")
        if admin_pw and len(admin_pw) >= 12:
            exists = c.execute("SELECT 1 FROM vtt_users WHERE role='admin' LIMIT 1").fetchone()
            if not exists:
                c.execute(
                    """INSERT INTO vtt_users(username, password_hash, role, display_name, title, active, created_at)
                       VALUES ('admin', ?, 'admin', 'VTT Administrator', 'Admin', 1, ?)""",
                    (hash_password(admin_pw), int(time.time())),
                )


init_vtt_db()


def _extract_token(authorization: Optional[str]) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing Bearer token")
    return authorization[7:].strip()


def current_user(authorization: Optional[str] = Header(default=None)) -> dict:
    token = _extract_token(authorization)
    th = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = int(time.time())
    with vtt_db() as c:
        row = c.execute(
            """SELECT u.id, u.username, u.role, u.display_name, u.title, u.active, s.expires_at
               FROM vtt_sessions s JOIN vtt_users u ON u.id = s.user_id
               WHERE s.token_hash = ?""",
            (th,),
        ).fetchone()
        if not row or not row["active"] or row["expires_at"] < now:
            raise HTTPException(401, "Session expired or invalid")
        return dict(row)


def require_admin(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "Admin role required")
    return user


def require_reader(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "reader":
        raise HTTPException(403, "Reader role required")
    return user


class LoginPayload(BaseModel):
    username: str
    password: str


class RegisterPayload(BaseModel):
    username: str
    password: str = Field(min_length=6, max_length=256)
    display_name: str = Field(default="", max_length=80)
    title: str = Field(default="", max_length=80)
    invite_code: Optional[str] = Field(default=None, max_length=120)


class CreateUserPayload(BaseModel):
    username: str
    password: str = Field(min_length=6)
    display_name: str = Field(default="", max_length=80)
    title: str = Field(default="", max_length=80)
    role: Literal["reader", "admin"] = "reader"


class UpdateUserPayload(BaseModel):
    display_name: str = Field(default="", max_length=80)
    title: str = Field(default="", max_length=80)


class SubmitPayload(BaseModel):
    submission_key: Optional[str] = Field(default=None, min_length=12, max_length=120)
    guessed_source: Literal["real", "virtual"]
    quality_score: int = Field(ge=1, le=5)
    confidence: Optional[int] = Field(default=None, ge=1, le=5)


def _next_available_slot(c: sqlite3.Connection) -> int:
    rows = c.execute("SELECT slot_no FROM vtt_users WHERE role='reader'").fetchall()
    if len(rows) >= MAX_VTT_READERS:
        raise HTTPException(409, f"名额已满，最多仅支持 {MAX_VTT_READERS} 名医生注册")
    used = {r["slot_no"] for r in rows if r["slot_no"] is not None}
    for cand in range(1, MAX_VTT_READERS + 1):
        if cand not in used:
            return cand
    raise HTTPException(409, f"名额已满，最多仅支持 {MAX_VTT_READERS} 名医生注册")


def _assign_fixed_slot_cases(c: sqlite3.Connection, user_id: int, slot_no: int) -> int:
    """Assign all imported VTT cases to a reader in their slot's fixed deterministic order."""
    cases = [dict(r) for r in c.execute("SELECT id, vtt_id FROM vtt_cases ORDER BY id ASC").fetchall()]
    if not cases:
        return 0
    existing_case_ids = {
        row["case_id"]
        for row in c.execute("SELECT case_id FROM vtt_assignments WHERE user_id=?", (user_id,)).fetchall()
    }
    missing = [cs for cs in cases if cs["id"] not in existing_case_ids]
    if not missing:
        return 0
    max_order = c.execute(
        "SELECT COALESCE(MAX(display_order), 0) FROM vtt_assignments WHERE user_id=?",
        (user_id,),
    ).fetchone()[0]
    seed_int = int(hashlib.sha256(f"vtt_order::slot_{slot_no}".encode()).hexdigest()[:12], 16)
    rng = random.Random(seed_int)
    rng.shuffle(missing)
    now = int(time.time())
    for idx, cs in enumerate(missing, start=max_order + 1):
        pub_code = f"CASE-{idx:03d}-{secrets.token_hex(2).upper()}"
        c.execute(
            """INSERT INTO vtt_assignments(user_id, case_id, display_order, public_code, status, assigned_at)
               VALUES (?,?,?,?,'pending',?)""",
            (user_id, cs["id"], idx, pub_code, now),
        )
    return len(missing)


@router.get("/auth/registration-info")
def registration_info():
    with vtt_db() as c:
        registered = c.execute("SELECT COUNT(*) FROM vtt_users WHERE role='reader'").fetchone()[0]
    remaining = max(0, MAX_VTT_READERS - registered)
    return {
        "limit": MAX_VTT_READERS,
        "registered": registered,
        "remaining": remaining,
        "open": remaining > 0,
        "invite_code_required": bool(register_code()),
    }


@router.post("/auth/register", status_code=201)
def register_reader(payload: RegisterPayload):
    """Self-register a VTT reader (max 3) and immediately assign their fixed slot task pack."""
    expected_code = register_code()
    if expected_code and not hmac.compare_digest((payload.invite_code or "").strip(), expected_code):
        raise HTTPException(403, "注册邀请码错误")
    uname = payload.username.strip()
    if not USERNAME_RE.match(uname):
        raise HTTPException(422, "账号需为 2-40 位字母、数字或 _.-")
    with vtt_db(immediate=True) as c:
        slot_no = _next_available_slot(c)
        if c.execute("SELECT 1 FROM vtt_users WHERE username=?", (uname,)).fetchone():
            raise HTTPException(409, "账号已存在")
        cur = c.execute(
            """INSERT INTO vtt_users(username, password_hash, role, display_name, title, slot_no, active, created_at)
               VALUES (?,?,'reader',?,?,?,1,?)""",
            (uname, hash_password(payload.password), payload.display_name.strip(),
             payload.title.strip(), slot_no, int(time.time())),
        )
        new_id = cur.lastrowid
        assigned = _assign_fixed_slot_cases(c, new_id, slot_no)
        audit(c, None, "reader_self_registered", {
            "user_id": new_id, "username": uname, "slot_no": slot_no, "assigned": assigned,
        })
    msg = f"注册成功（槽位 #{slot_no}），已自动分配 {assigned} 例固定任务，请直接登录" if assigned else f"注册成功（槽位 #{slot_no}），请直接登录"
    return {"ok": True, "id": new_id, "username": uname, "slot_no": slot_no, "assigned": assigned, "message": msg}


@router.post("/auth/login")
def login(payload: LoginPayload):
    uname = payload.username.strip()
    with vtt_db() as c:
        row = c.execute(
            "SELECT id, username, password_hash, role, display_name, title, active FROM vtt_users WHERE username=?",
            (uname,),
        ).fetchone()
        if not row or not row["active"] or not verify_password(payload.password, row["password_hash"]):
            raise HTTPException(401, "用户名或密码错误")
        token = secrets.token_urlsafe(32)
        th = hashlib.sha256(token.encode("utf-8")).hexdigest()
        exp = int(time.time()) + SESSION_SECONDS
        c.execute(
            "INSERT INTO vtt_sessions(token_hash, user_id, expires_at) VALUES (?,?,?)",
            (th, row["id"], exp),
        )
        audit(c, row["id"], "login", {"username": uname})
    return {
        "token": token,
        "user": {
            "id": row["id"],
            "username": row["username"],
            "role": row["role"],
            "display_name": row["display_name"],
            "title": row["title"],
        },
    }


@router.post("/auth/logout")
def logout(authorization: Optional[str] = Header(default=None)):
    token = _extract_token(authorization)
    th = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with vtt_db() as c:
        c.execute("DELETE FROM vtt_sessions WHERE token_hash=?", (th,))
    return {"ok": True}


@router.get("/me")
def me(user: dict = Depends(current_user)):
    return {
        "id": user["id"],
        "username": user["username"],
        "role": user["role"],
        "display_name": user["display_name"],
        "title": user["title"],
    }


@router.get("/tasks/summary")
def task_summary(user: dict = Depends(require_reader)):
    with vtt_db() as c:
        rows = c.execute(
            "SELECT status, COUNT(*) AS n FROM vtt_assignments WHERE user_id=? GROUP BY status",
            (user["id"],),
        ).fetchall()
    total = sum(r["n"] for r in rows)
    submitted = sum(r["n"] for r in rows if r["status"] == "submitted")
    return {"total": total, "submitted": submitted, "remaining": total - submitted}


@router.get("/tasks/next")
def next_task(user: dict = Depends(require_reader)):
    now = int(time.time())
    with vtt_db(immediate=True) as c:
        total = c.execute(
            "SELECT COUNT(*) FROM vtt_assignments WHERE user_id=?", (user["id"],)
        ).fetchone()[0]
        submitted = c.execute(
            "SELECT COUNT(*) FROM vtt_assignments WHERE user_id=? AND status='submitted'",
            (user["id"],),
        ).fetchone()[0]
        row = c.execute(
            """SELECT a.id, a.display_order, a.public_code, a.status, c.phase, c.window_spec
               FROM vtt_assignments a JOIN vtt_cases c ON c.id = a.case_id
               WHERE a.user_id=? AND a.status != 'submitted'
               ORDER BY a.display_order ASC LIMIT 1""",
            (user["id"],),
        ).fetchone()
        if not row:
            return {"done": True, "total": total, "submitted": submitted, "task": None}
        if row["status"] == "pending":
            c.execute(
                "UPDATE vtt_assignments SET status='opened', opened_at=? WHERE id=?",
                (now, row["id"]),
            )
        return {
            "done": False,
            "total": total,
            "submitted": submitted,
            "task": {
                "id": row["id"],
                "display_order": row["display_order"],
                "public_code": row["public_code"],
                "phase": row["phase"],
                "window_spec": row["window_spec"],
                "image_url": f"/api/vtt/tasks/{row['id']}/image",
            },
        }


@router.get("/tasks/{assignment_id}/image")
def task_image(assignment_id: int, user: dict = Depends(require_reader)):
    with vtt_db() as c:
        row = c.execute(
            """SELECT a.status, c.filename
               FROM vtt_assignments a JOIN vtt_cases c ON c.id = a.case_id
               WHERE a.id=? AND a.user_id=?""",
            (assignment_id, user["id"]),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Task not found")
    if row["status"] == "submitted":
        raise HTTPException(403, "Task already submitted and locked")
    if row["status"] != "opened":
        raise HTTPException(403, "Open assigned task before viewing image")

    try:
        img_path = resolve_vtt_image(row["filename"])
    except FileNotFoundError:
        raise HTTPException(404, "Image file missing on server")
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return FileResponse(
        img_path,
        media_type="image/png",
        headers={
            "Cache-Control": "private, no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/tasks/{assignment_id}/submit")
def submit_task(assignment_id: int, payload: SubmitPayload, user: dict = Depends(require_reader)):
    now = int(time.time())
    with vtt_db(immediate=True) as c:
        row = c.execute(
            "SELECT id, status, opened_at FROM vtt_assignments WHERE id=? AND user_id=?",
            (assignment_id, user["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        previous = c.execute(
            "SELECT submission_key FROM vtt_reviews WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        if previous:
            if (payload.submission_key and previous["submission_key"]
                    and hmac.compare_digest(previous["submission_key"], payload.submission_key)):
                return {"ok": True, "already_saved": True}
            raise HTTPException(409, "Task already submitted")
        if row["status"] != "opened":
            raise HTTPException(409, "Task must be opened before submission")
        duration = float(max(0, now - row["opened_at"])) if row["opened_at"] else None
        try:
            c.execute(
                """INSERT INTO vtt_reviews(assignment_id, submission_key, guessed_source, quality_score, confidence, duration_sec, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (assignment_id, payload.submission_key, payload.guessed_source, payload.quality_score, payload.confidence, duration, now),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Duplicate submission key")
        c.execute(
            "UPDATE vtt_assignments SET status='submitted', submitted_at=? WHERE id=?",
            (now, assignment_id),
        )
        audit(
            c,
            user["id"],
            "submit",
            {"assignment_id": assignment_id, "quality_score": payload.quality_score},
        )
    return {"ok": True, "already_saved": False}


# --------------------------- Admin Endpoints ---------------------------

@router.get("/admin/overview")
def admin_overview(admin: dict = Depends(require_admin)):
    with vtt_db() as c:
        total_cases = c.execute("SELECT COUNT(*) FROM vtt_cases").fetchone()[0]
        readers = c.execute(
            """SELECT u.id, u.username, u.display_name, u.title, u.slot_no, u.active,
                      COUNT(a.id) AS assigned,
                      SUM(CASE WHEN a.status='opened' THEN 1 ELSE 0 END) AS opened,
                      SUM(CASE WHEN a.status='submitted' THEN 1 ELSE 0 END) AS submitted,
                      MAX(a.submitted_at) AS last_submitted_at
               FROM vtt_users u
               LEFT JOIN vtt_assignments a ON a.user_id = u.id
               WHERE u.role = 'reader'
               GROUP BY u.id
               ORDER BY u.slot_no ASC, u.id ASC"""
        ).fetchall()
    return {
        "pack_dir": str(PACK_DIR),
        "total_cases": total_cases,
        "reader_limit": MAX_VTT_READERS,
        "readers": [
            {
                "id": r["id"],
                "username": r["username"],
                "display_name": r["display_name"],
                "title": r["title"],
                "slot_no": r["slot_no"],
                "active": bool(r["active"]),
                "assigned": int(r["assigned"] or 0),
                "opened": int(r["opened"] or 0),
                "submitted": int(r["submitted"] or 0),
                "last_submitted_at": r["last_submitted_at"],
            }
            for r in readers
        ],
    }


@router.post("/admin/users")
def admin_create_user(payload: CreateUserPayload, admin: dict = Depends(require_admin)):
    uname = payload.username.strip()
    if not USERNAME_RE.match(uname):
        raise HTTPException(422, "Username must be 2-40 alphanumeric/_.- chars")
    with vtt_db(immediate=True) as c:
        exists = c.execute("SELECT 1 FROM vtt_users WHERE username=?", (uname,)).fetchone()
        if exists:
            raise HTTPException(409, "Username already exists")
        slot_no = _next_available_slot(c) if payload.role == "reader" else None
        cur = c.execute(
            """INSERT INTO vtt_users(username, password_hash, role, display_name, title, slot_no, active, created_at)
               VALUES (?,?,?,?,?,?,1,?)""",
            (uname, hash_password(payload.password), payload.role,
             payload.display_name.strip(), payload.title.strip(), slot_no, int(time.time())),
        )
        new_id = cur.lastrowid
        assigned = _assign_fixed_slot_cases(c, new_id, slot_no) if (payload.role == "reader" and slot_no is not None) else 0
        audit(c, admin["id"], "create_user", {
            "username": uname, "role": payload.role, "slot_no": slot_no, "assigned": assigned,
        })
        return {"ok": True, "id": new_id, "username": uname, "slot_no": slot_no, "assigned": assigned}


@router.delete("/admin/users/{user_id}")
def admin_delete_user(user_id: int, admin: dict = Depends(require_admin)):
    """Delete an untouched reader (0 opened/submitted) and free their slot for another registrant."""
    with vtt_db(immediate=True) as c:
        row = c.execute(
            "SELECT id, username, slot_no FROM vtt_users WHERE id=? AND role='reader'",
            (user_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Reader not found")
        started = c.execute(
            "SELECT COUNT(*) FROM vtt_assignments WHERE user_id=? AND status!='pending'",
            (user_id,),
        ).fetchone()[0]
        if started > 0:
            raise HTTPException(409, "该医生已有已打开或已提交的评阅记录，禁止删除")
        c.execute("DELETE FROM vtt_assignments WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM vtt_sessions WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM vtt_users WHERE id=? AND role='reader'", (user_id,))
        audit(c, admin["id"], "delete_user", {"user_id": user_id, "username": row["username"], "slot_no": row["slot_no"]})
    return {"ok": True, "username": row["username"], "freed_slot": row["slot_no"]}


@router.patch("/admin/users/{user_id}")
def admin_update_user(user_id: int, payload: UpdateUserPayload, admin: dict = Depends(require_admin)):
    dname = payload.display_name.strip()
    title = payload.title.strip()
    with vtt_db(immediate=True) as c:
        row = c.execute(
            "SELECT id, username FROM vtt_users WHERE id=? AND role='reader'",
            (user_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Reader not found")
        c.execute(
            "UPDATE vtt_users SET display_name=?, title=? WHERE id=?",
            (dname, title, user_id),
        )
        audit(c, admin["id"], "update_user", {"user_id": user_id, "username": row["username"]})
    return {"ok": True, "id": user_id, "username": row["username"], "display_name": dname, "title": title}


@router.post("/admin/import")
def admin_import_pack(admin: dict = Depends(require_admin)):
    manifest_path = PACK_DIR / "vtt_manifest.json"
    if not manifest_path.exists():
        raise HTTPException(404, f"Manifest not found at {manifest_path}")
    items = json.loads(manifest_path.read_text(encoding="utf-8"))
    now = int(time.time())
    inserted = 0
    skipped = 0
    with vtt_db(immediate=True) as c:
        for it in items:
            vtt_id = str(it["vtt_id"]).strip()
            filename = str(it["filename"]).strip()
            try:
                resolve_vtt_image(filename)
            except (FileNotFoundError, ValueError) as exc:
                raise HTTPException(400, f"Invalid or missing image file {filename}: {exc}")
            exists = c.execute("SELECT 1 FROM vtt_cases WHERE vtt_id=?", (vtt_id,)).fetchone()
            if exists:
                skipped += 1
                continue
            c.execute(
                "INSERT INTO vtt_cases(vtt_id, filename, phase, window_spec, created_at) VALUES (?,?,?,?,?)",
                (vtt_id, filename, str(it.get("phase", "AP+PVP")), str(it.get("window", "WW400_WL40")), now),
            )
            inserted += 1
        # Auto-assign imported cases to any already-registered readers.
        auto_assigned = 0
        for r in c.execute("SELECT id, slot_no FROM vtt_users WHERE role='reader' AND active=1 ORDER BY id ASC").fetchall():
            auto_assigned += _assign_fixed_slot_cases(c, r["id"], r["slot_no"] or r["id"])
        audit(c, admin["id"], "import_pack", {"inserted": inserted, "skipped": skipped, "auto_assigned": auto_assigned})
    return {"ok": True, "inserted": inserted, "skipped": skipped, "total": inserted + skipped, "auto_assigned": auto_assigned}


@router.post("/admin/assign")
def admin_assign_all(admin: dict = Depends(require_admin)):
    """Ensure all active readers (up to 3) have their fixed slot task pack assigned."""
    created_total = 0
    with vtt_db(immediate=True) as c:
        n_cases = c.execute("SELECT COUNT(*) FROM vtt_cases").fetchone()[0]
        if not n_cases:
            raise HTTPException(400, "No cases imported yet")
        readers = [dict(r) for r in c.execute(
            "SELECT id, username, slot_no FROM vtt_users WHERE role='reader' AND active=1 ORDER BY slot_no ASC, id ASC"
        ).fetchall()]
        if not readers:
            raise HTTPException(400, "No active readers found")
        for r in readers:
            created_total += _assign_fixed_slot_cases(c, r["id"], r["slot_no"] or r["id"])
        audit(c, admin["id"], "assign_all", {"readers": len(readers), "cases": n_cases, "created": created_total})
    return {"ok": True, "readers": len(readers), "cases": n_cases, "created": created_total}


@router.get("/admin/export.csv")
def admin_export_csv(admin: dict = Depends(require_admin)):
    with vtt_db() as c:
        rows = c.execute(
            """SELECT u.username AS reader_username,
                      u.display_name AS reader_name,
                      u.title AS reader_title,
                      a.display_order,
                      a.public_code,
                      cs.vtt_id,
                      r.guessed_source,
                      r.quality_score,
                      r.confidence,
                      r.duration_sec,
                      a.submitted_at
               FROM vtt_reviews r
               JOIN vtt_assignments a ON a.id = r.assignment_id
               JOIN vtt_users u ON u.id = a.user_id
               JOIN vtt_cases cs ON cs.id = a.case_id
               ORDER BY u.id ASC, a.display_order ASC"""
        ).fetchall()
        audit(c, admin["id"], "export", {"rows": len(rows)})

    buf = io.StringIO()
    writer = csv.writer(buf)
    cols = [
        "reader_username",
        "reader_name",
        "reader_title",
        "display_order",
        "public_code",
        "vtt_id",
        "guessed_source",
        "quality_score",
        "confidence",
        "duration_sec",
        "submitted_at",
    ]
    writer.writerow(cols)
    for row in rows:
        # Prevent spreadsheet formula injection.
        writer.writerow([
            "'" + row[k] if isinstance(row[k], str) and row[k].startswith(("=", "+", "-", "@")) else row[k]
            for k in cols
        ])

    return StreamingResponse(
        iter([buf.getvalue().encode("utf-8-sig")]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="vtt_reviews_export.csv"'},
    )
