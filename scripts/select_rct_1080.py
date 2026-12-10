#!/usr/bin/env python3
"""Deterministic stratified selection of 1,080 RCT cases (9 readers x 120 cases).

Preserves each patient's pre-packed arm in arm_manifest.csv and enforces exact
3-arm x 9-reader divisibility across every disease stratum while balancing
age, sex, and liver_postop across NCCT / AI / REAL arms.
"""
from __future__ import annotations

import argparse
import csv
import random
import statistics
from collections import Counter, defaultdict
from pathlib import Path

ARMS = ("NCCT", "AI", "REAL")
PER_ARM_QUOTA = {
    "HCC": 72,       # 216 total -> 24 / reader
    "转移瘤": 39,    # 117 total -> 13 / reader
    "ICC": 9,        #  27 total ->  3 / reader
    "肝囊肿": 69,    # 207 total -> 23 / reader
    "血管瘤": 39,    # 117 total -> 13 / reader
    "其他良性": 12,  #  36 total ->  4 / reader
    "正常": 120,     # 360 total -> 40 / reader
}


def _arm_imbalance_score(selected: list[dict]) -> float:
    """Lower is better: penalize arm differences in age mean, male rate, and postop rate."""
    by_arm = {a: [r for r in selected if r["arm"] == a] for a in ARMS}
    ages = []
    males = []
    postops = []
    for a in ARMS:
        rows = by_arm[a]
        valid_ages = [float(r["age"]) for r in rows if r.get("age")]
        ages.append(statistics.mean(valid_ages) if valid_ages else 0.0)
        males.append(sum(1 for r in rows if r.get("sex") == "M") / len(rows))
        postops.append(sum(1 for r in rows if r.get("liver_postop") in ("1", "是", "True", "true")) / len(rows))
    return (max(ages) - min(ages)) * 1.0 + (max(males) - min(males)) * 100.0 + (max(postops) - min(postops)) * 120.0


def select_1080(src_manifest: Path, out_manifest: Path, base_seed: int = 20261210, trials: int = 300) -> list[dict]:
    with src_manifest.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    buckets: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        buckets[(r["arm"], r["disease"])].append(r)

    for arm in ARMS:
        for disease, need in PER_ARM_QUOTA.items():
            avail = len(buckets[(arm, disease)])
            if avail < need:
                raise ValueError(f"Insufficient cases for ({arm}, {disease}): need {need}, have {avail}")

    best_rows: list[dict] | None = None
    best_score = float("inf")
    best_trial = -1
    for t in range(trials):
        rng = random.Random(base_seed + t)
        picked: list[dict] = []
        for arm in ARMS:
            for disease, need in PER_ARM_QUOTA.items():
                pool = list(buckets[(arm, disease)])
                rng.shuffle(pool)
                picked.extend(pool[:need])
        score = _arm_imbalance_score(picked)
        if score < best_score:
            best_score = score
            best_rows = picked
            best_trial = t

    assert best_rows is not None
    # Deterministic output order by pack_filename
    best_rows.sort(key=lambda r: r["pack_filename"])
    out_manifest.parent.mkdir(parents=True, exist_ok=True)
    with out_manifest.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(best_rows)

    print(f"Selected {len(best_rows)} cases -> {out_manifest} (trial={best_trial}, imbalance_score={best_score:.4f})")
    print("\nArm x Disease:")
    for disease in PER_ARM_QUOTA:
        counts = [sum(1 for r in best_rows if r["arm"] == a and r["disease"] == disease) for a in ARMS]
        print(f"  {disease:6s}: NCCT={counts[0]:3d}  AI={counts[1]:3d}  REAL={counts[2]:3d}  Total={sum(counts):3d}")

    print("\nBaseline Summary (Table 1 check):")
    for a in ARMS:
        sub = [r for r in best_rows if r["arm"] == a]
        ages = [float(r["age"]) for r in sub if r.get("age")]
        male_n = sum(1 for r in sub if r.get("sex") == "M")
        post_n = sum(1 for r in sub if r.get("liver_postop") in ("1", "是", "True", "true"))
        depths = [int(r["depth"]) for r in sub if r.get("depth")]
        print(
            f"  {a:4s} (n={len(sub)}): age={statistics.mean(ages):.2f}±{statistics.stdev(ages):.2f}, "
            f"male={male_n} ({male_n/len(sub)*100:.1f}%), "
            f"postop={post_n} ({post_n/len(sub)*100:.1f}%), "
            f"mean_depth={statistics.mean(depths):.1f}"
        )
    return best_rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", type=Path, default=Path("/dataset/RCTs/data_w4v_isb_v4/arm_manifest.csv"))
    ap.add_argument("--out", type=Path, default=Path("/tmp/web4syn/app/arm_manifest_1080.csv"))
    ap.add_argument("--seed", type=int, default=20261210)
    args = ap.parse_args()
    select_1080(args.src, args.out, base_seed=args.seed)


if __name__ == "__main__":
    main()
