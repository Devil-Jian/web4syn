"""Arm-specific center-out WebP volume container (.w4v) for low-bandwidth reading.

Each .w4v file holds ONLY the authorized phases for one patient's assigned arm
(NCCT: 1 phase; REAL/AI: 4 phases), pre-windowed to [-160, 240] HU and encoded
as WebP q=90. Headers contain no patient IDs, arm labels, or source paths.
"""
from __future__ import annotations

import csv
import functools
import io
import json
import os
import struct
from contextlib import ExitStack
from pathlib import Path

import h5py
import numpy as np
from PIL import Image

from app import h5_source

MAGIC = b"W4V1"
VALID_ARMS = ("NCCT", "AI", "REAL")
_W4V_ENV = os.getenv("WEB4SYN_W4V_PACKS_ROOT", "").strip()
W4V_ROOT: Path | None = Path(_W4V_ENV).resolve() if _W4V_ENV else None
_MANIFEST_CACHE: dict[str, tuple[int, int, list[dict]]] = {}


def arm_phases(arm: str) -> tuple[str, ...]:
    if arm == "NCCT":
        return ("NCCT",)
    if arm in ("AI", "REAL"):
        return ("NCCT", "AP", "PVP", "DP")
    raise ValueError(f"Unknown arm: {arm}")


def center_out_order(depth: int) -> list[int]:
    if depth < 1:
        raise ValueError("Invalid depth")
    mid = depth // 2
    order = [mid]
    for delta in range(1, depth):
        if mid + delta < depth:
            order.append(mid + delta)
        if mid - delta >= 0:
            order.append(mid - delta)
    return order


def w4v_filename(pack_filename: str) -> str:
    if not isinstance(pack_filename, str) or Path(pack_filename).name != pack_filename:
        raise ValueError("Invalid pack filename")
    stem = pack_filename[:-3] if pack_filename.endswith(".h5") else (
        pack_filename[:-4] if pack_filename.endswith(".w4v") else pack_filename
    )
    if not stem or stem in (".", "..") or "/" in stem or "\\" in stem:
        raise ValueError("Invalid pack filename")
    return stem + ".w4v"


def resolve_w4v(pack_filename: str, root: Path | None = None) -> Path:
    base = W4V_ROOT if root is None else root
    if base is None:
        raise FileNotFoundError("W4V pack root is not configured")
    name = w4v_filename(pack_filename)
    path = (base / name).resolve()
    if path.parent != base or not path.is_file():
        raise FileNotFoundError(f"W4V pack unavailable: {name}")
    if path.is_symlink():
        raise ValueError("Symlink W4V files are not allowed")
    return path


def resolve_manifest_path(root: Path | None = None) -> Path | None:
    """Resolve arm manifest CSV path (WEB4SYN_W4V_MANIFEST_PATH overrides <W4V_ROOT>/arm_manifest.csv)."""
    if root is None:
        override = os.getenv("WEB4SYN_W4V_MANIFEST_PATH", "").strip()
        if override:
            p = Path(override).resolve()
            return p if p.is_file() and not p.is_symlink() else None
    base = W4V_ROOT if root is None else root
    if base is None:
        return None
    manifest = base / "arm_manifest.csv"
    return manifest if manifest.is_file() and not manifest.is_symlink() else None


def load_manifest_rows(root: Path | None = None) -> list[dict]:
    """Load validated rows from the configured arm manifest CSV (mtime-cached)."""
    manifest = resolve_manifest_path(root)
    if manifest is None:
        return []
    stat = manifest.stat()
    key = str(manifest)
    cached = _MANIFEST_CACHE.get(key)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]
    rows: list[dict] = []
    seen: set[str] = set()
    with manifest.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            fn = (row.get("pack_filename") or "").strip()
            arm = (row.get("arm") or "").strip()
            if not fn or arm not in VALID_ARMS:
                raise ValueError(f"Invalid manifest row: {row}")
            if fn in seen:
                raise ValueError(f"Duplicate manifest entry: {fn}")
            seen.add(fn)
            code = (row.get("patient_code") or Path(fn).stem).strip()
            center = (row.get("center") or "GX").strip() or "GX"
            label = (row.get("label_type") or row.get("tri_class") or "").strip() or None
            disease = (row.get("disease") or "").strip() or None
            depth_raw = (row.get("depth") or "").strip()
            depth = int(depth_raw) if depth_raw else None
            rows.append({
                "pack_filename": fn,
                "patient_code": code,
                "center": center,
                "arm": arm,
                "label_type": label,
                "disease": disease,
                "depth": depth,
            })
    _MANIFEST_CACHE[key] = (stat.st_mtime_ns, stat.st_size, rows)
    return rows


def load_arm_manifest(root: Path | None = None) -> dict[str, str]:
    """Load filename -> arm mapping from the active arm manifest."""
    return {row["pack_filename"]: row["arm"] for row in load_manifest_rows(root)}


def load_disease_map(root: Path | None = None) -> dict[str, str]:
    """Load filename -> disease mapping from the active arm manifest."""
    return {
        row["pack_filename"]: row["disease"]
        for row in load_manifest_rows(root)
        if row.get("disease")
    }


@functools.lru_cache(maxsize=64)
def _read_header_cached(path_str: str, mtime_ns: int, size: int) -> tuple[dict, int, dict[int, list[tuple[int, int, int]]]]:
    with open(path_str, "rb") as f:
        prefix = f.read(8)
        if len(prefix) != 8 or prefix[:4] != MAGIC:
            raise ValueError("Invalid W4V magic")
        header_len = struct.unpack("<I", prefix[4:8])[0]
        if header_len < 2 or header_len > 16 * 1024 * 1024:
            raise ValueError("Invalid W4V header length")
        header_bytes = f.read(header_len)
        if len(header_bytes) != header_len:
            raise ValueError("Truncated W4V header")
    header = json.loads(header_bytes.decode("utf-8"))
    if header.get("v") != 1:
        raise ValueError("Unsupported W4V version")
    depth = header.get("depth")
    phases = header.get("phases")
    frames = header.get("frames")
    if (not isinstance(depth, int) or depth < 1 or
            not isinstance(phases, list) or not phases or
            not isinstance(frames, list) or len(frames) != depth * len(phases)):
        raise ValueError("Corrupt W4V header")
    by_z: dict[int, list[tuple[int, int, int]]] = {}
    for fr in frames:
        by_z.setdefault(fr["z"], []).append((fr["p"], fr["o"], fr["l"]))
    for entries in by_z.values():
        entries.sort(key=lambda item: item[0])
    payload_offset = 8 + header_len
    return header, payload_offset, by_z


def read_header(path: Path) -> tuple[dict, int]:
    stat = path.stat()
    header, payload_offset, _ = _read_header_cached(str(path), stat.st_mtime_ns, stat.st_size)
    return header, payload_offset


def _validate_w4v_indexed(path: Path, arm: str, expected_depth: int | None = None):
    stat = path.stat()
    header, payload_offset, by_z = _read_header_cached(str(path), stat.st_mtime_ns, stat.st_size)
    expected_phases = list(arm_phases(arm))
    if header.get("phases") != expected_phases:
        raise ValueError(f"W4V phases mismatch for arm {arm}: {header.get('phases')}")
    if expected_depth is not None and header.get("depth") != expected_depth:
        raise ValueError(f"W4V depth mismatch: expected {expected_depth}, got {header.get('depth')}")
    return header, payload_offset, by_z


def validate_w4v_for_arm(path: Path, arm: str, expected_depth: int | None = None) -> tuple[dict, int]:
    header, payload_offset, _ = _validate_w4v_indexed(path, arm, expected_depth)
    return header, payload_offset


def read_slice_frames(path: Path, arm: str, z: int) -> tuple[str, list[tuple[str, int, bytes]]]:
    """Read all authorized phases for a single z slice directly by byte offset (O(1) lookup)."""
    return read_slice_range(path, arm, z, z + 1)


def read_slice_range(path: Path, arm: str, start: int, end: int) -> tuple[str, list[tuple[str, int, bytes]]]:
    """Read contiguous slices [start, end) directly from .w4v in a single file open."""
    header, payload_offset, by_z = _validate_w4v_indexed(path, arm)
    depth = header["depth"]
    if not (0 <= start < end <= depth):
        raise IndexError("Slice index out of range")
    phases = header["phases"]
    n_phases = len(phases)
    out: list[tuple[str, int, bytes]] = []
    with open(path, "rb") as f:
        for z in range(start, end):
            targets = by_z.get(z)
            if not targets or len(targets) != n_phases:
                raise ValueError("Incomplete W4V slice")
            for p_idx, offset, length in targets:
                f.seek(payload_offset + offset)
                data = f.read(length)
                if len(data) != length:
                    raise ValueError("Truncated W4V frame payload")
                out.append((phases[p_idx], z, data))
    return header.get("mime", "image/webp"), out


def verify_w4v(path: Path, expected_arm: str | None = None, expected_depth: int | None = None) -> dict:
    """Validate structural integrity of a .w4v file without decoding images."""
    stat = path.stat()
    header, payload_offset = (
        validate_w4v_for_arm(path, expected_arm, expected_depth)
        if expected_arm is not None else read_header(path)
    )
    if expected_depth is not None and header["depth"] != expected_depth:
        raise ValueError(f"Depth mismatch: {header['depth']} != {expected_depth}")
    n_phases = len(header["phases"])
    max_end = 0
    seen = set()
    for fr in header["frames"]:
        z, p, o, l = fr["z"], fr["p"], fr["o"], fr["l"]
        if not (0 <= z < header["depth"] and 0 <= p < n_phases and o >= 0 and l > 12):
            raise ValueError(f"Invalid frame entry: {fr}")
        if (z, p) in seen:
            raise ValueError(f"Duplicate frame: {(z, p)}")
        seen.add((z, p))
        if o + l > max_end:
            max_end = o + l
    if payload_offset + max_end != stat.st_size:
        raise ValueError(f"Size mismatch: expected {payload_offset + max_end}, got {stat.st_size}")
    return {"depth": header["depth"], "phases": len(header["phases"]), "bytes": stat.st_size}


def _encode_slice(arr, lo: float, hi: float, quality: int, method: int) -> bytes:
    img = np.asarray(arr, dtype=np.float32)
    img = np.nan_to_num(img, nan=lo, posinf=hi, neginf=lo)
    pixels = np.clip((img - lo) * (255.0 / (hi - lo)), 0, 255).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(pixels).save(buf, format="WEBP", quality=quality, method=method)
    return buf.getvalue()


def build_w4v(pack_filename: str, arm: str, output_path: Path,
              lo: float = -160.0, hi: float = 240.0,
              quality: int = 90, method: int = 4) -> dict:
    """Build one arm-specific, center-out WebP .w4v file atomically."""
    phases = list(arm_phases(arm))
    with ExitStack() as stack:
        base_f = stack.enter_context(h5py.File(h5_source.resolve_h5(pack_filename), "r"))
        ncct_ds = base_f["ncct"]
        depth, height, width = (int(x) for x in ncct_ds.shape)
        if depth < 1 or (height, width) != (512, 512):
            raise ValueError(f"Invalid NCCT shape: {ncct_ds.shape}")
        ncct_vol = np.asarray(ncct_ds[:], dtype=np.float16)

        ce_vol = None
        ce_layout = None
        if arm in ("AI", "REAL"):
            if arm == "AI" and h5_source.SYN_ROOT is not None:
                syn_f = stack.enter_context(h5py.File(h5_source.resolve_h5(pack_filename, h5_source.SYN_ROOT), "r"))
                ce_ds = syn_f["syn_cect"]
            else:
                ce_ds = base_f["syn_cect" if arm == "AI" else "real_cect"]
            ce_layout = h5_source._cect_layout(ce_ds, depth, height, width)
            ce_vol = np.asarray(ce_ds[:], dtype=np.float16)

    order = center_out_order(depth)
    frames = []
    chunks: list[bytes] = []
    offset = 0
    for z in order:
        for p_idx, phase in enumerate(phases):
            if phase == "NCCT":
                sl = ncct_vol[z]
            else:
                ch = h5_source.PHASES.index(phase)
                sl = ce_vol[z, ch] if ce_layout == "DCHW" else ce_vol[ch, z]
            payload = _encode_slice(sl, lo, hi, quality, method)
            frames.append({"z": z, "p": p_idx, "o": offset, "l": len(payload)})
            chunks.append(payload)
            offset += len(payload)

    # Header intentionally omits patient_code, arm name, and HDF5 paths to preserve blinding.
    header = {
        "v": 1,
        "depth": depth,
        "phases": phases,
        "mime": "image/webp",
        "quality": quality,
        "window": [lo, hi],
        "frames": frames,
    }
    header_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(f".{os.getpid()}.tmp")
    try:
        with open(tmp_path, "wb") as out:
            out.write(MAGIC)
            out.write(struct.pack("<I", len(header_bytes)))
            out.write(header_bytes)
            for chunk in chunks:
                out.write(chunk)
        os.replace(tmp_path, output_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return {"depth": depth, "phases": len(phases), "bytes": 8 + len(header_bytes) + offset}
