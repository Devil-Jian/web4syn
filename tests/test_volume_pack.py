"""Tests for arm-specific WebP q=90 .w4v pre-packing, fixed_arm allocation, and streaming."""
import collections
import csv
import io
import json
import struct

import h5py
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app import dataset_manager, h5_source, rct, volume_pack


def _make_pair(base_root, syn_root, filename, depth=6, label="恶性",
               ncct_val=10, real_val=80, syn_val=140):
    with h5py.File(base_root / filename, "w") as f:
        f.attrs["label_type"] = label
        f.attrs["spacing_xyz"] = [0.8, 0.8, 1.0]
        f.create_dataset("ncct", shape=(depth, 512, 512), dtype="f2", fillvalue=ncct_val)
        f.create_dataset("real_cect", shape=(depth, 3, 512, 512), dtype="f2", fillvalue=real_val)
        f.create_dataset("syn_cect", shape=(depth, 3, 512, 512), dtype="f2", fillvalue=-50)
    with h5py.File(syn_root / filename, "w") as sf:
        sf.attrs["label_type"] = label
        sf.create_dataset("syn_cect", shape=(depth, 3, 512, 512), dtype="f2", fillvalue=syn_val)
        sf.create_dataset("pred_spatial_gate", shape=(depth, 512, 512), dtype="u1")


def test_build_and_verify_w4v_arms_center_out_and_blinding(tmp_path, monkeypatch):
    base_root = tmp_path / "base"
    syn_root = tmp_path / "syn"
    w4v_root = tmp_path / "w4v"
    base_root.mkdir()
    syn_root.mkdir()
    w4v_root.mkdir()
    monkeypatch.setattr(h5_source, "ROOT", base_root.resolve())
    monkeypatch.setattr(h5_source, "SYN_ROOT", syn_root.resolve())
    monkeypatch.setattr(volume_pack, "W4V_ROOT", w4v_root.resolve())

    for arm, name in [("NCCT", "P001.h5"), ("REAL", "P002.h5"), ("AI", "P003.h5")]:
        _make_pair(base_root, syn_root, name, depth=6)
        out = w4v_root / volume_pack.w4v_filename(name)
        info = volume_pack.build_w4v(name, arm, out, quality=90)
        assert info["depth"] == 6
        assert info["phases"] == (1 if arm == "NCCT" else 4)
        verified = volume_pack.verify_w4v(out, expected_arm=arm, expected_depth=6)
        assert verified == info

        header, payload_offset = volume_pack.read_header(out)
        header_text = json.dumps(header)
        assert name[:-3] not in header_text
        assert "REAL" not in header_text and "AI" not in header_text
        # Center-out slice order: mid=3 -> [3, 4, 2, 5, 1, 0]
        seen_z = []
        for fr in header["frames"]:
            if not seen_z or seen_z[-1] != fr["z"]:
                seen_z.append(fr["z"])
        assert seen_z == [3, 4, 2, 5, 1, 0]

        mime, frames = volume_pack.read_slice_frames(out, arm, 0)
        assert mime == "image/webp"
        assert len(frames) == (1 if arm == "NCCT" else 4)
        for ph, z, raw in frames:
            assert raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
            with Image.open(io.BytesIO(raw)) as img:
                assert img.size == (512, 512)
                px = img.convert("L").getpixel((10, 10))
                if ph == "NCCT":
                    expected = int(np.uint8(np.clip((10 + 160) * 255.0 / 400.0, 0, 255)))
                elif arm == "REAL":
                    expected = int(np.uint8(np.clip((80 + 160) * 255.0 / 400.0, 0, 255)))
                else:
                    expected = int(np.uint8(np.clip((140 + 160) * 255.0 / 400.0, 0, 255)))
                assert abs(px - expected) <= 2

    # Arm mismatch must be rejected
    with pytest.raises(ValueError, match="phases mismatch"):
        volume_pack.validate_w4v_for_arm(w4v_root / "P001.w4v", "AI")


def test_fixed_arm_allocation_preserves_arms_and_balances_doctors():
    arms = ["NCCT"] * 526 + ["AI"] * 526 + ["REAL"] * 525
    patients = [{"id": i + 1, "center": "GX", "fixed_arm": a} for i, a in enumerate(arms)]
    doctors = [{"id": i + 1, "level": ("junior", "intermediate", "senior")[i % 3]} for i in range(9)]
    plan, counts = rct.allocation_plan(patients, doctors, "fixed-arm-seed")
    assert len(plan) == 1577
    assert counts == {"NCCT": 526, "AI": 526, "REAL": 525}
    assigned_by_pid = {t[0]: t[2] for t in plan}
    assert all(assigned_by_pid[p["id"]] == p["fixed_arm"] for p in patients)
    workloads = collections.Counter(t[1] for t in plan)
    assert max(workloads.values()) - min(workloads.values()) <= 1
    for d in doctors:
        d_arms = collections.Counter(t[2] for t in plan if t[1] == d["id"])
        assert max(d_arms.values()) - min(d_arms.values()) <= 1


def test_end_to_end_manifest_scan_launch_and_volume_streaming(tmp_path, monkeypatch):
    base_root = tmp_path / "base"
    syn_root = tmp_path / "syn"
    w4v_root = tmp_path / "w4v"
    for d in (base_root, syn_root, w4v_root):
        d.mkdir()
    monkeypatch.setattr(rct, "DATABASE", tmp_path / "rct.sqlite")
    monkeypatch.setattr(h5_source, "ROOT", base_root.resolve())
    monkeypatch.setattr(h5_source, "SYN_ROOT", syn_root.resolve())
    monkeypatch.setattr(volume_pack, "W4V_ROOT", w4v_root.resolve())
    monkeypatch.setenv("WEB4SYN_RCT_ADMIN_PASSWORD", "volume-test-admin-password")
    rct.initialize()
    dataset_manager.init_dataset_tables()

    # Build 6 valid paired cases across all 3 arms + 1 missing w4v
    manifest_rows = []
    for i in range(6):
        arm = ("NCCT", "AI", "REAL")[i % 3]
        fn = f"CASE{i:02d}.h5"
        _make_pair(base_root, syn_root, fn, depth=5, label=("恶性", "良性", "正常")[i % 3])
        volume_pack.build_w4v(fn, arm, w4v_root / volume_pack.w4v_filename(fn), quality=90)
        manifest_rows.append({"patient_code": fn[:-3], "pack_filename": fn, "arm": arm, "depth": 5})
    _make_pair(base_root, syn_root, "UNPACKED.h5", depth=5, label="正常")
    manifest_rows.append({"patient_code": "UNPACKED", "pack_filename": "UNPACKED.h5", "arm": "NCCT", "depth": 5})

    with (w4v_root / "arm_manifest.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["patient_code", "pack_filename", "arm", "depth"])
        writer.writeheader()
        writer.writerows(manifest_rows)

    app = FastAPI()
    app.include_router(rct.router)
    app.include_router(dataset_manager.router)
    with TestClient(app) as client:
        admin_tok = client.post("/api/rct/auth/login", json={
            "username": "admin", "password": "volume-test-admin-password"
        }).json()["token"]
        admin_h = {"Authorization": "Bearer " + admin_tok}

        assert dataset_manager.run_scan()
        st = client.get("/api/rct/admin/dataset/status", headers=admin_h).json()
        assert st["counts"]["included"] == 6
        assert st["counts"]["unreadable"] == 1

        for i in range(6):
            assert client.post("/api/rct/admin/readers", headers=admin_h, json={
                "username": f"Doc{i}", "display_name": f"Doctor {i}",
                "level": "senior", "password": "doc-password-123"
            }).status_code == 200
        launched = client.post("/api/rct/admin/dataset/launch", headers=admin_h)
        assert launched.status_code == 200, launched.text
        assert launched.json()["arms"] == {"NCCT": 2, "AI": 2, "REAL": 2}

        # Verify manifest arms were preserved exactly on rct_tasks
        expected_arms = {r["pack_filename"]: r["arm"] for r in manifest_rows[:6]}
        with rct.database() as c:
            rows = c.execute("""SELECT p.pack_filename, t.arm FROM rct_tasks t
                                JOIN rct_patients p ON p.id=t.patient_id""").fetchall()
        assert {r["pack_filename"]: r["arm"] for r in rows} == expected_arms

        # Reader opens their task and streams full volume + urgent slice seek
        r0_tok = client.post("/api/rct/auth/login", json={"username": "Doc0", "password": "doc-password-123"}).json()["token"]
        r1_tok = client.post("/api/rct/auth/login", json={"username": "Doc1", "password": "doc-password-123"}).json()["token"]
        r0_h = {"Authorization": "Bearer " + r0_tok}
        r1_h = {"Authorization": "Bearer " + r1_tok}

        task_id = client.get("/api/rct/tasks/next", headers=r0_h).json()["task"]["id"]
        assert client.get(f"/api/rct/tasks/{task_id}/volume", headers=r0_h).status_code == 403
        assert client.get(f"/api/rct/tasks/{task_id}/volume").status_code == 401

        detail = client.get(f"/api/rct/tasks/{task_id}", headers=r0_h).json()
        assert client.get(f"/api/rct/tasks/{task_id}/volume", headers=r1_h).status_code == 404

        vol = client.get(f"/api/rct/tasks/{task_id}/volume", headers=r0_h)
        assert vol.status_code == 200
        assert vol.headers["cache-control"] == "private, no-store"
        assert int(vol.headers["content-length"]) == len(vol.content)
        assert vol.content[:4] == b"W4V1"
        hlen = struct.unpack_from("<I", vol.content, 4)[0]
        hdr = json.loads(vol.content[8:8 + hlen])
        assert hdr["phases"] == detail["phases"]
        assert hdr["depth"] == detail["depth"] == 5
        assert hdr["mime"] == "image/webp"

        # Urgent slice seek endpoint
        sl = client.get(f"/api/rct/tasks/{task_id}/volume/slice/0", headers=r0_h)
        assert sl.status_code == 200
        mlen = struct.unpack_from("<I", sl.content, 0)[0]
        man = json.loads(sl.content[4:4 + mlen])
        assert man["mime"] == "image/webp"
        assert [x["phase"] for x in man["images"]] == detail["phases"]
        for item in man["images"]:
            off = 4 + mlen + item["offset"]
            assert sl.content[off:off + 4] == b"RIFF"
        assert client.get(f"/api/rct/tasks/{task_id}/volume/slice/99", headers=r0_h).status_code == 404


def test_upcoming_two_case_prefetch_window_security_and_timing(tmp_path, monkeypatch):
    base_root = tmp_path / "base"
    syn_root = tmp_path / "syn"
    w4v_root = tmp_path / "w4v"
    for d in (base_root, syn_root, w4v_root):
        d.mkdir()
    monkeypatch.setattr(rct, "DATABASE", tmp_path / "rct-prefetch.sqlite")
    monkeypatch.setattr(h5_source, "ROOT", base_root.resolve())
    monkeypatch.setattr(h5_source, "SYN_ROOT", syn_root.resolve())
    monkeypatch.setattr(volume_pack, "W4V_ROOT", w4v_root.resolve())
    monkeypatch.setenv("WEB4SYN_RCT_ADMIN_PASSWORD", "prefetch-test-admin-password")
    rct.initialize()
    dataset_manager.init_dataset_tables()

    # 24 cases across 6 doctors -> 4 cases per doctor (1 active + 2 upcoming + 1 outside window)
    manifest_rows = []
    for i in range(24):
        arm = ("NCCT", "AI", "REAL")[i % 3]
        fn = f"PF{i:02d}.h5"
        _make_pair(base_root, syn_root, fn, depth=4)
        volume_pack.build_w4v(fn, arm, w4v_root / volume_pack.w4v_filename(fn), quality=90)
        manifest_rows.append({"patient_code": fn[:-3], "pack_filename": fn, "arm": arm, "depth": 4})
    with (w4v_root / "arm_manifest.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["patient_code", "pack_filename", "arm", "depth"])
        writer.writeheader()
        writer.writerows(manifest_rows)

    app = FastAPI()
    app.include_router(rct.router)
    app.include_router(dataset_manager.router)
    with TestClient(app) as client:
        admin_tok = client.post("/api/rct/auth/login", json={
            "username": "admin", "password": "prefetch-test-admin-password"
        }).json()["token"]
        admin_h = {"Authorization": "Bearer " + admin_tok}
        assert dataset_manager.run_scan()
        for i in range(6):
            assert client.post("/api/rct/admin/readers", headers=admin_h, json={
                "username": f"PFDoc{i}", "display_name": f"Doctor {i}",
                "level": "senior", "password": "doc-password-123"
            }).status_code == 200
        assert client.post("/api/rct/admin/dataset/launch", headers=admin_h).status_code == 200

        r0_h = {"Authorization": "Bearer " + client.post("/api/rct/auth/login", json={
            "username": "PFDoc0", "password": "doc-password-123"}).json()["token"]}
        r1_h = {"Authorization": "Bearer " + client.post("/api/rct/auth/login", json={
            "username": "PFDoc1", "password": "doc-password-123"}).json()["token"]}

        with rct.database() as c:
            r0_id = c.execute("SELECT id FROM rct_users WHERE username='PFDoc0'").fetchone()["id"]
            ordered = [r["id"] for r in c.execute(
                "SELECT id FROM rct_tasks WHERE reader_id=? ORDER BY sort_order", (r0_id,)).fetchall()]
        assert len(ordered) == 4
        active_id, next1_id, next2_id, far_id = ordered

        # Open active case
        assert client.get(f"/api/rct/tasks/{active_id}", headers=r0_h).status_code == 200
        upcoming = client.get("/api/rct/tasks/upcoming?limit=2", headers=r0_h).json()["tasks"]
        assert [t["id"] for t in upcoming] == [next1_id, next2_id]

        # Normal /volume still requires opened; prefetch=1 allows next 2 without opening them
        assert client.get(f"/api/rct/tasks/{next1_id}/volume", headers=r0_h).status_code == 403
        pf1 = client.get(f"/api/rct/tasks/{next1_id}/volume?prefetch=1", headers=r0_h)
        assert pf1.status_code == 200 and pf1.content[:4] == b"W4V1"
        pf2 = client.get(f"/api/rct/tasks/{next2_id}/volume?prefetch=1", headers=r0_h)
        assert pf2.status_code == 200 and pf2.content[:4] == b"W4V1"

        # 4th case (outside 2-case upcoming window) and another reader's case are rejected
        assert client.get(f"/api/rct/tasks/{far_id}/volume?prefetch=1", headers=r0_h).status_code == 403
        assert client.get(f"/api/rct/tasks/{next1_id}/volume?prefetch=1", headers=r1_h).status_code == 404

        # Prefetched cases remain strictly 'assigned' with opened_at=NULL
        with rct.database() as c:
            rows = c.execute("SELECT id,status,opened_at FROM rct_tasks WHERE id IN (?,?)",
                             (next1_id, next2_id)).fetchall()
        assert all(r["status"] == "assigned" and r["opened_at"] is None for r in rows)


def test_cloud_w4v_only_mode_runs_end_to_end_without_hdf5(tmp_path, monkeypatch):
    """Cloud deployment with ONLY .w4v + arm_manifest.csv and zero HDF5 files on disk."""
    tmp_base = tmp_path / "tmp_h5_base"
    tmp_syn = tmp_path / "tmp_h5_syn"
    w4v_root = tmp_path / "w4v_only"
    empty_h5_root = tmp_path / "empty_packs"
    for d in (tmp_base, tmp_syn, w4v_root, empty_h5_root):
        d.mkdir()

    # Build 9 pre-packed .w4v files first, then completely detach from HDF5.
    monkeypatch.setattr(h5_source, "ROOT", tmp_base.resolve())
    monkeypatch.setattr(h5_source, "SYN_ROOT", tmp_syn.resolve())
    manifest_rows = []
    for i in range(9):
        arm = ("NCCT", "AI", "REAL")[i % 3]
        fn = f"CLOUD{i:02d}.h5"
        _make_pair(tmp_base, tmp_syn, fn, depth=5, label=("恶性", "良性", "正常")[i % 3])
        volume_pack.build_w4v(fn, arm, w4v_root / volume_pack.w4v_filename(fn), quality=90)
        manifest_rows.append({
            "patient_code": fn[:-3], "pack_filename": fn, "center": "GX",
            "depth": 5, "tri_class": ("恶性", "良性", "正常")[i % 3], "arm": arm,
        })
    with (w4v_root / "arm_manifest.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["patient_code", "pack_filename", "center", "depth", "tri_class", "arm"])
        writer.writeheader()
        writer.writerows(manifest_rows)

    # Point h5_source to an empty /packs directory (exact Docker image state) and SYN_ROOT=None.
    monkeypatch.setattr(h5_source, "ROOT", empty_h5_root.resolve())
    monkeypatch.setattr(h5_source, "SYN_ROOT", None)
    monkeypatch.setattr(volume_pack, "W4V_ROOT", w4v_root.resolve())
    monkeypatch.setattr(rct, "DATABASE", tmp_path / "cloud.sqlite")
    monkeypatch.setenv("WEB4SYN_RCT_ADMIN_PASSWORD", "cloud-admin-password-12345")
    rct.initialize()
    dataset_manager.init_dataset_tables()

    app = FastAPI()
    app.include_router(rct.router)
    app.include_router(dataset_manager.router)
    with TestClient(app) as client:
        admin_tok = client.post("/api/rct/auth/login", json={
            "username": "admin", "password": "cloud-admin-password-12345"
        }).json()["token"]
        admin_h = {"Authorization": "Bearer " + admin_tok}

        assert dataset_manager.run_scan()
        st = client.get("/api/rct/admin/dataset/status", headers=admin_h).json()
        assert st["mode"] == "w4v_only"
        assert st["counts"]["included"] == 9 and st["counts"]["unreadable"] == 0

        # Pre-publish 9 fixed slots and let a doctor self-register and read purely from .w4v
        assert client.post("/api/rct/admin/readers/placeholders", headers=admin_h, json={"target_total": 9}).status_code == 200
        launched = client.post("/api/rct/admin/dataset/launch", headers=admin_h)
        assert launched.status_code == 200 and launched.json()["arms"] == {"NCCT": 3, "AI": 3, "REAL": 3}

        reg = client.post("/api/rct/auth/register", json={
            "username": "cloud_doc1", "display_name": "Cloud Doctor", "password": "cloud-doc-password"
        })
        assert reg.status_code == 201 and reg.json()["assigned_tasks"] == 1
        doc_h = {"Authorization": "Bearer " + client.post("/api/rct/auth/login", json={
            "username": "cloud_doc1", "password": "cloud-doc-password"
        }).json()["token"]}

        tid = client.get("/api/rct/tasks/next", headers=doc_h).json()["task"]["id"]
        assert client.get(f"/api/rct/tasks/{tid}", headers=doc_h).status_code == 200
        assert client.get(f"/api/rct/tasks/{tid}/volume", headers=doc_h).content[:4] == b"W4V1"
        assert client.get(f"/api/rct/tasks/{tid}/volume/slice/0", headers=doc_h).status_code == 200
        # Even single-slice fallback works without HDF5!
        single = client.get(f"/api/rct/tasks/{tid}/images/NCCT/0", headers=doc_h)
        assert single.status_code == 200 and single.content[:4] == b"RIFF"
