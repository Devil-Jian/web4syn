"""Integration tests for isolated Visual Turing Test (/vtt) module."""
import json
import secrets

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import vtt

PNG_STUB = b"\x89PNG\r\n\x1a\nstub-vtt-png"


@pytest.fixture()
def vtt_client(tmp_path, monkeypatch):
    pack = tmp_path / "vtt_pack"
    (pack / "images").mkdir(parents=True)
    manifest = []
    for i in range(1, 5):
        fn = f"VTT_{i:03d}.png"
        (pack / "images" / fn).write_bytes(PNG_STUB)
        manifest.append({"vtt_id": f"VTT_{i:03d}", "filename": fn, "phase": "AP+PVP", "window": "WW400_WL40"})
    (pack / "vtt_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr(vtt, "VTT_DB", tmp_path / "vtt-test.sqlite")
    monkeypatch.setattr(vtt, "PACK_DIR", pack.resolve())
    monkeypatch.setenv("WEB4SYN_RCT_ADMIN_PASSWORD", "vtt-admin-secret-12345")
    vtt.init_vtt_db()

    app = FastAPI()
    app.include_router(vtt.router)
    with TestClient(app) as client:
        yield client, pack


def _login(client, username, password):
    res = client.post("/api/vtt/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": "Bearer " + res.json()["token"]}


def test_vtt_full_workflow_security_idempotency_and_csv_escaping(vtt_client):
    client, pack = vtt_client
    admin_h = _login(client, "admin", "vtt-admin-secret-12345")

    imp = client.post("/api/vtt/admin/import", headers=admin_h)
    assert imp.status_code == 200 and imp.json()["inserted"] == 4
    # Second import is idempotent
    imp2 = client.post("/api/vtt/admin/import", headers=admin_h)
    assert imp2.status_code == 200 and imp2.json()["inserted"] == 0 and imp2.json()["skipped"] == 4

    # Create 2 readers (including formula-like title to test CSV escaping)
    for uname, title in [("r1", "=HYPERLINK(\"http://evil\")"), ("r2", "Senior")]:
        res = client.post("/api/vtt/admin/users", headers=admin_h, json={
            "username": uname, "password": "reader-password-123",
            "display_name": f"Dr {uname}", "title": title, "role": "reader",
        })
        assert res.status_code == 200, res.text

    asg = client.post("/api/vtt/admin/assign", headers=admin_h)
    assert asg.status_code == 200 and asg.json()["created"] == 8

    r1_h = _login(client, "r1", "reader-password-123")
    r2_h = _login(client, "r2", "reader-password-123")

    # Query-string ?token= must NOT authenticate image requests
    r1_token = r1_h["Authorization"].split(" ", 1)[1]
    nxt = client.get("/api/vtt/tasks/next", headers=r1_h).json()
    task_id = nxt["task"]["id"]
    assert client.get(f"/api/vtt/tasks/{task_id}/image?token={r1_token}").status_code == 401
    # Other reader cannot view r1's task
    assert client.get(f"/api/vtt/tasks/{task_id}/image", headers=r2_h).status_code == 404
    # Assigned reader fetches PNG cleanly
    img = client.get(f"/api/vtt/tasks/{task_id}/image", headers=r1_h)
    assert img.status_code == 200 and img.content == PNG_STUB

    # Cannot submit an unopened (pending) task
    with vtt.vtt_db() as c:
        pending_id = c.execute(
            "SELECT id FROM vtt_assignments WHERE status='pending' AND user_id=(SELECT id FROM vtt_users WHERE username='r1') LIMIT 1"
        ).fetchone()["id"]
    assert client.post(f"/api/vtt/tasks/{pending_id}/submit", headers=r1_h, json={
        "submission_key": secrets.token_hex(16), "guessed_source": "real", "quality_score": 4, "confidence": 4
    }).status_code == 409

    # Idempotent submission with same submission_key succeeds; altered key returns 409
    sub_key = secrets.token_hex(16)
    payload = {"submission_key": sub_key, "guessed_source": "virtual", "quality_score": 4, "confidence": 5}
    s1 = client.post(f"/api/vtt/tasks/{task_id}/submit", headers=r1_h, json=payload)
    assert s1.status_code == 200 and s1.json() == {"ok": True, "already_saved": False}
    s2 = client.post(f"/api/vtt/tasks/{task_id}/submit", headers=r1_h, json=payload)
    assert s2.status_code == 200 and s2.json() == {"ok": True, "already_saved": True}
    assert client.post(f"/api/vtt/tasks/{task_id}/submit", headers=r1_h, json={
        **payload, "submission_key": secrets.token_hex(16)
    }).status_code == 409
    # Locked after submission
    assert client.get(f"/api/vtt/tasks/{task_id}/image", headers=r1_h).status_code == 403

    # Export CSV escapes formula prefix and logs audit event
    csv_res = client.get("/api/vtt/admin/export.csv", headers=admin_h)
    assert csv_res.status_code == 200
    assert "'=HYPERLINK" in csv_res.text
    with vtt.vtt_db() as c:
        assert c.execute("SELECT COUNT(*) FROM vtt_audit WHERE action='export'").fetchone()[0] == 1


def test_vtt_rejects_path_traversal_on_import(vtt_client):
    client, pack = vtt_client
    (pack / "ground_truth_key.csv").write_text("secret", encoding="utf-8")
    (pack / "vtt_manifest.json").write_text(json.dumps([
        {"vtt_id": "VTT_EVIL", "filename": "../ground_truth_key.csv"}
    ]), encoding="utf-8")
    admin_h = _login(client, "admin", "vtt-admin-secret-12345")
    res = client.post("/api/vtt/admin/import", headers=admin_h)
    assert res.status_code == 400


def test_vtt_create_reader_without_name_and_edit_later(vtt_client):
    client, _ = vtt_client
    admin_h = _login(client, "admin", "vtt-admin-secret-12345")
    assert client.post("/api/vtt/admin/import", headers=admin_h).status_code == 200

    # Create reader with username & password only (empty display_name and title)
    created = client.post("/api/vtt/admin/users", headers=admin_h, json={
        "username": "reader_later", "password": "reader-password-123",
    })
    assert created.status_code == 200, created.text
    uid = created.json()["id"]
    assert client.post("/api/vtt/admin/assign", headers=admin_h).status_code == 200

    # Reader completes a task first, then admin fills in name & title later
    r_h = _login(client, "reader_later", "reader-password-123")
    tid = client.get("/api/vtt/tasks/next", headers=r_h).json()["task"]["id"]
    assert client.post(f"/api/vtt/tasks/{tid}/submit", headers=r_h, json={
        "submission_key": secrets.token_hex(16), "guessed_source": "real", "quality_score": 5
    }).status_code == 200

    upd = client.patch(f"/api/vtt/admin/users/{uid}", headers=admin_h, json={
        "display_name": "王主任", "title": "主任医师"
    })
    assert upd.status_code == 200, upd.text
    ov = client.get("/api/vtt/admin/overview", headers=admin_h).json()
    row = next(r for r in ov["readers"] if r["id"] == uid)
    assert row["display_name"] == "王主任" and row["title"] == "主任医师" and row["submitted"] == 1
    csv_text = client.get("/api/vtt/admin/export.csv", headers=admin_h).text
    assert "王主任,主任医师" in csv_text
