"""Foreground multi-process pre-packer for arm-specific WebP q=90 .w4v volumes.

Usage:
    python3 scripts/prepack_w4v.py \
        --manifest /dataset/RCTs/data_w4v_isb_v4/arm_manifest.csv \
        --packs-root /dataset/RCTs/data_h5_v2_full_liver \
        --syn-root /dataset/RCTs/data_h5_isb_v4 \
        --output-dir /dataset/RCTs/data_w4v_isb_v4 \
        --workers 16 --quality 90
"""
from __future__ import annotations

import argparse
import collections
import csv
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _worker_init(packs_root: str, syn_root: str):
    os.environ["WEB4SYN_PACKS_ROOT"] = packs_root
    os.environ["WEB4SYN_SYN_PACKS_ROOT"] = syn_root
    from app import h5_source
    h5_source.ROOT = Path(packs_root).resolve()
    h5_source.SYN_ROOT = Path(syn_root).resolve() if syn_root else None


def _pack_one(args: tuple[str, str, int, str, int, int, bool]) -> tuple[str, str, str, int, float]:
    pack_filename, arm, expected_depth, output_dir, quality, method, force = args
    from app import volume_pack

    t0 = time.perf_counter()
    out_path = Path(output_dir) / volume_pack.w4v_filename(pack_filename)
    if not force and out_path.is_file():
        try:
            info = volume_pack.verify_w4v(out_path, expected_arm=arm, expected_depth=expected_depth)
            return pack_filename, arm, "skipped", info["bytes"], time.perf_counter() - t0
        except Exception:
            pass
    info = volume_pack.build_w4v(pack_filename, arm, out_path, quality=quality, method=method)
    if expected_depth and info["depth"] != expected_depth:
        raise ValueError(f"{pack_filename}: depth {info['depth']} != manifest {expected_depth}")
    return pack_filename, arm, "built", info["bytes"], time.perf_counter() - t0


def main() -> int:
    parser = argparse.ArgumentParser(description="Pre-pack arm-specific WebP .w4v volumes.")
    parser.add_argument("--manifest", required=True, help="Path to arm_manifest.csv")
    parser.add_argument("--packs-root", default="/dataset/RCTs/data_h5_v2_full_liver")
    parser.add_argument("--syn-root", default="/dataset/RCTs/data_h5_isb_v4")
    parser.add_argument("--output-dir", default="/dataset/RCTs/data_w4v_isb_v4")
    parser.add_argument("--workers", type=int, default=min(16, os.cpu_count() or 4))
    parser.add_argument("--quality", type=int, default=90)
    parser.add_argument("--method", type=int, default=4)
    parser.add_argument("--force", action="store_true", help="Rebuild even if valid .w4v exists")
    parser.add_argument("--verify-only", action="store_true", help="Only verify existing .w4v files")
    args = parser.parse_args()

    manifest_path = Path(args.manifest).resolve()
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = []
    with manifest_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            rows.append((
                row["pack_filename"].strip(),
                row["arm"].strip(),
                int(row["depth"]) if row.get("depth") else 0,
            ))

    if args.verify_only:
        from app import volume_pack
        arm_bytes: dict[str, list[int]] = collections.defaultdict(list)
        errors = []
        for fn, arm, depth in rows:
            p = out_dir / volume_pack.w4v_filename(fn)
            try:
                info = volume_pack.verify_w4v(p, expected_arm=arm, expected_depth=depth or None)
                arm_bytes[arm].append(info["bytes"])
            except Exception as exc:
                errors.append((fn, str(exc)))
        total_b = sum(sum(v) for v in arm_bytes.values())
        print(f"Verified {len(rows) - len(errors)}/{len(rows)} files, total={total_b/1024/1024/1024:.2f} GB, errors={len(errors)}")
        for arm in ("NCCT", "AI", "REAL"):
            vals = arm_bytes[arm]
            if vals:
                print(f"  {arm}: n={len(vals)}, total={sum(vals)/1024/1024/1024:.2f} GB, avg={sum(vals)/len(vals)/1024/1024:.2f} MB, max={max(vals)/1024/1024:.2f} MB")
        if errors:
            for e in errors[:10]:
                print("  ERROR:", e)
            return 1
        return 0

    t_start = time.perf_counter()
    print(f"Pre-packing {len(rows)} cases -> {out_dir} (WebP q={args.quality}, workers={args.workers})", flush=True)
    jobs = [(fn, arm, depth, str(out_dir), args.quality, args.method, args.force) for fn, arm, depth in rows]

    done = 0
    built = 0
    skipped = 0
    failures = []
    arm_bytes = collections.defaultdict(list)

    with ProcessPoolExecutor(max_workers=args.workers, initializer=_worker_init,
                             initargs=(args.packs_root, args.syn_root)) as pool:
        future_map = {pool.submit(_pack_one, job): job[0] for job in jobs}
        for fut in as_completed(future_map):
            fn = future_map[fut]
            try:
                _, arm, status, nbytes, _ = fut.result()
                done += 1
                if status == "built":
                    built += 1
                else:
                    skipped += 1
                arm_bytes[arm].append(nbytes)
                if done % 50 == 0 or done == len(rows):
                    elapsed = time.perf_counter() - t_start
                    rate = done / max(elapsed, 0.01)
                    eta = (len(rows) - done) / max(rate, 0.001)
                    total_gb = sum(sum(v) for v in arm_bytes.values()) / 1024 / 1024 / 1024
                    print(f"[{done}/{len(rows)}] built={built} skipped={skipped} total={total_gb:.2f}GB elapsed={elapsed:.0f}s eta={eta:.0f}s", flush=True)
            except Exception as exc:
                failures.append((fn, str(exc)))
                print(f"ERROR {fn}: {exc}", flush=True)

    elapsed = time.perf_counter() - t_start
    total_b = sum(sum(v) for v in arm_bytes.values())
    print(f"\nDone in {elapsed:.1f}s: built={built}, skipped={skipped}, failed={len(failures)}, total={total_b/1024/1024/1024:.2f} GB", flush=True)
    for arm in ("NCCT", "AI", "REAL"):
        vals = arm_bytes[arm]
        if vals:
            print(f"  {arm}: n={len(vals)}, total={sum(vals)/1024/1024/1024:.2f} GB, avg={sum(vals)/len(vals)/1024/1024:.2f} MB, max={max(vals)/1024/1024:.2f} MB", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
