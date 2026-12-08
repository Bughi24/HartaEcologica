#!/usr/bin/env python3
"""
Deduplicate the merged waste corpus and build fixed splits.

Steps
  1. Hash every image: MD5 (exact copies) + perceptual hashes (pHash, dHash).
  2. Link two images if they are byte-identical, or if they are near-duplicates
     (re-encoded / resized / watermarked copies of the same picture):
     64-bit pHash distance <= 8 (candidate) AND 256-bit pHash distance <= 32
     (verification; the coarse hash alone confuses different objects shot on a
     white background). Thresholds were calibrated by visual inspection and by
     the cross-class rate of candidate pairs (<0.3% at the chosen setting).
  3. Connected components = duplicate groups. Groups whose members carry
     different labels are "conflicts" and are excluded.
  4. One representative per group is kept (largest resolution) -> clean corpus.
  5. Splits (stratified by class, seed 42):
       split_clean : 70/15/15 over the deduplicated corpus
       split_leaky : 70/15/15 over ALL raw images, image-level random split
                     (the protocol commonly used in the literature) -> used only
                     to measure how much duplicates inflate the scores.

Outputs (in --out):
  manifest.csv     one row per raw image, with hashes, group, splits
  dedup_stats.json corpus-level numbers for the paper
  per_class.csv    per-class counts (raw / exact / near / conflicts / final / splits)

Usage
  python dedup.py --data-root training/garbage_classification --out data_splits
"""
import argparse
import collections
import hashlib
import json
import os
import re
from multiprocessing import Pool

import numpy as np
import pandas as pd
from PIL import Image, ImageFile
import imagehash
from sklearn.model_selection import train_test_split

ImageFile.LOAD_TRUNCATED_IMAGES = True
EXTS = (".jpg", ".jpeg", ".png", ".bmp", ".webp")
# TrashNet (garythung/trashnet, data/dataset-resized.zip) was added to the corpus under
# uuid file names, like the Recyclable and Household Waste images, so its files are
# recognised by their MD5 instead of their names.
TRASHNET_MD5 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_splits", "trashnet_md5.csv")


def source_of(fname: str) -> str:
    """Infer the source dataset from the file-naming scheme of each Kaggle set."""
    if re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-", fname):
        return "recyclable_household"      # alistairking, renamed with uuid4 (TrashNet files
                                           # were renamed the same way; see TRASHNET_MD5)
    if re.match(r"^[a-z-]+_\d", fname) or re.match(r"^\d{8}_\d{6}", fname):
        return "gd_kunwar"                 # sumn2u/garbage-classification-v2
    if re.match(r"^[a-z-]+\d+\.", fname):
        return "abla_12class"              # mostafaabla/garbage-classification
    return "other"


def features(args):
    root, rel = args
    path = os.path.join(root, rel)
    with open(path, "rb") as fh:
        raw = fh.read()
    md5 = hashlib.md5(raw).hexdigest()
    try:
        with Image.open(path) as im:
            w, h = im.size
            im = im.convert("RGB")
            ph = int(str(imagehash.phash(im)), 16)
            dh = str(imagehash.phash(im, hash_size=16))   # 256-bit pHash, hex
        ok = True
    except Exception:
        w = h = ph = 0
        dh = "0" * 64
        ok = False
    return rel, md5, ph, dh, w, h, ok


class DSU:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, a):
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def union(self, a, b):
        a, b = self.find(a), self.find(b)
        if a != b:
            self.p[max(a, b)] = min(a, b)


def near_pairs(ph64, ph256, t64, t256, chunk=2000):
    """Pairs i<j with popcount(ph64_i ^ ph64_j) <= t64 and popcount(ph256_i ^ ph256_j) <= t256."""
    ph64 = ph64.astype(np.uint64)
    out = []
    n = len(ph64)
    for s in range(0, n, chunk):
        e = min(n, s + chunk)
        d64 = np.bitwise_count(ph64[s:e, None] ^ ph64[None, :])
        cand = np.argwhere(d64 <= t64)
        cand = cand[cand[:, 1] > cand[:, 0] + s]          # keep j > i
        if len(cand) == 0:
            continue
        i = cand[:, 0] + s
        j = cand[:, 1]
        d256 = np.bitwise_count(ph256[i] ^ ph256[j]).sum(axis=1)
        keep = d256 <= t256
        out.append(np.stack([i[keep], j[keep], d64[cand[keep, 0], cand[keep, 1]].astype(np.int64), d256[keep].astype(np.int64)], 1).astype(np.int64))
    return np.concatenate(out) if out else np.zeros((0, 4), dtype=np.int64)


def stratified_split(df, seed, frac=(0.70, 0.15, 0.15)):
    tr, tmp = train_test_split(df, test_size=frac[1] + frac[2], stratify=df["label"], random_state=seed)
    va, te = train_test_split(tmp, test_size=frac[2] / (frac[1] + frac[2]), stratify=tmp["label"], random_state=seed)
    s = pd.Series("excluded", index=df.index)
    s.loc[tr.index] = "train"
    s.loc[va.index] = "val"
    s.loc[te.index] = "test"
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-root", required=True)
    ap.add_argument("--out", default="data_splits")
    ap.add_argument("--phash64-thr", type=int, default=8)
    ap.add_argument("--phash256-thr", type=int, default=32)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--workers", type=int, default=os.cpu_count())
    ap.add_argument("--features-cache", default=None, help="reuse a previously computed features CSV")
    ap.add_argument("--trashnet-md5", default=TRASHNET_MD5, help="MD5 list that identifies the TrashNet files")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    # 1. features ---------------------------------------------------------
    cache = args.features_cache or os.path.join(args.out, "features.csv")
    if os.path.exists(cache):
        df = pd.read_csv(cache, dtype={"md5": str})
        df["phash"] = df["phash"].apply(lambda x: int(x, 16))
    else:
        rels = []
        for c in sorted(os.listdir(args.data_root)):
            d = os.path.join(args.data_root, c)
            if os.path.isdir(d):
                rels += [f"{c}/{f}" for f in sorted(os.listdir(d)) if f.lower().endswith(EXTS)]
        with Pool(args.workers) as pool:
            rows = pool.map(features, [(args.data_root, r) for r in rels], chunksize=64)
        df = pd.DataFrame(rows, columns=["path", "md5", "phash", "phash256", "width", "height", "readable"])
        tmp = df.copy()
        tmp["phash"] = tmp["phash"].apply(lambda x: f"{x:016x}")
        tmp.to_csv(cache, index=False)
    df["label"] = df["path"].str.split("/").str[0]
    df["source"] = df["path"].str.split("/").str[1].map(source_of)
    if os.path.exists(args.trashnet_md5):
        tn_md5 = set(pd.read_csv(args.trashnet_md5, dtype=str)["md5"])
        df.loc[(df["source"] == "recyclable_household") & df["md5"].isin(tn_md5), "source"] = "trashnet"
    n = len(df)

    # 2. edges ------------------------------------------------------------
    dsu = DSU(n)
    first = {}
    n_exact_edges = 0
    for i, m in enumerate(df["md5"]):
        if m in first:
            dsu.union(first[m], i)
            n_exact_edges += 1
        else:
            first[m] = i
    ok = df["readable"].to_numpy()
    idx = np.flatnonzero(ok)
    ph256 = np.stack([np.frombuffer(bytes.fromhex(h), dtype=np.uint8) for h in df["phash256"]])
    pairs = near_pairs(df["phash"].to_numpy(dtype=np.uint64)[idx], ph256[idx], args.phash64_thr, args.phash256_thr)
    near_only = 0
    md5s = df["md5"].to_numpy()
    for a, b, _, _ in pairs:
        i, j = idx[a], idx[b]
        if md5s[i] != md5s[j]:
            near_only += 1
        dsu.union(i, j)
    pd.DataFrame({"i_path": df["path"].to_numpy()[idx[pairs[:, 0]]], "j_path": df["path"].to_numpy()[idx[pairs[:, 1]]],
                  "phash64_dist": pairs[:, 2], "phash256_dist": pairs[:, 3]}).to_csv(os.path.join(args.out, "near_pairs.csv"), index=False)

    # 3. groups -----------------------------------------------------------
    df["group"] = [dsu.find(i) for i in range(n)]
    g_labels = df.groupby("group")["label"].nunique()
    df["conflict"] = df["group"].map(g_labels) > 1
    df["group_size"] = df["group"].map(df["group"].value_counts())
    df["exact_copy"] = df.duplicated("md5", keep="first")
    df["area"] = df["width"] * df["height"]

    # 4. representatives ----------------------------------------------------
    src_rank = {"abla_12class": 0, "gd_kunwar": 1, "recyclable_household": 2, "trashnet": 3, "other": 4}
    order = df.assign(sr=df["source"].map(src_rank)).sort_values(["group", "area", "sr", "path"], ascending=[True, False, True, True])
    rep_idx = order.drop_duplicates("group", keep="first").index
    df["representative"] = False
    df.loc[rep_idx, "representative"] = True
    keep = df["representative"] & ~df["conflict"] & df["readable"]

    # 5. splits -------------------------------------------------------------
    df["split_clean"] = "excluded"
    df.loc[keep, "split_clean"] = stratified_split(df[keep], args.seed)
    df["split_leaky"] = stratified_split(df[df["readable"]], args.seed).reindex(df.index).fillna("excluded")

    # leakage of the leaky protocol: test images whose group also has a train member
    tr_groups = set(df.loc[df["split_leaky"] == "train", "group"])
    tr_md5 = set(df.loc[df["split_leaky"] == "train", "md5"])
    te = df[df["split_leaky"] == "test"]
    leak_exact = te["md5"].isin(tr_md5).mean()
    leak_any = te["group"].isin(tr_groups).mean()

    # 6. statistics -------------------------------------------------------
    groups = df.groupby("group")
    multi = groups.filter(lambda g: len(g) > 1)
    cross_source = df.groupby("group")["source"].nunique()
    stats = {
        "raw_images": int(n),
        "unreadable": int((~df["readable"]).sum()),
        "unique_md5": int(df["md5"].nunique()),
        "exact_redundant_copies": int(df["exact_copy"].sum()),
        "near_duplicate_pairs_not_exact": int(near_only),
        "thresholds": {"phash64": args.phash64_thr, "phash256": args.phash256_thr},
        "groups_total": int(df["group"].nunique()),
        "groups_with_duplicates": int((df["group_size"] > 1).groupby(df["group"]).first().sum()),
        "groups_spanning_sources": int((cross_source > 1).sum()),
        "conflict_groups": int(df.loc[df["conflict"], "group"].nunique()),
        "conflict_images": int(df["conflict"].sum()),
        "removed_as_duplicates": int((~df["representative"]).sum()),
        "final_clean_images": int(keep.sum()),
        "clean_split_sizes": df.loc[keep, "split_clean"].value_counts().to_dict(),
        "leaky_split_sizes": df["split_leaky"].value_counts().to_dict(),
        "leaky_test_with_exact_copy_in_train": round(float(leak_exact), 6),
        "leaky_test_with_exact_or_near_copy_in_train": round(float(leak_any), 6),
        "per_source_raw": df["source"].value_counts().to_dict(),
        "per_source_unique_within_source": {s: int(g["md5"].nunique()) for s, g in df.groupby("source")},
        "per_source_in_clean": df.loc[keep, "source"].value_counts().to_dict(),
    }
    # images of each source that also exist (exact) in another source
    md5_src = df.groupby("md5")["source"].apply(set)
    shared = collections.Counter()
    for srcs in md5_src:
        if len(srcs) > 1:
            for a in srcs:
                for b in srcs:
                    if a < b:
                        shared[f"{a}&{b}"] += 1
    stats["unique_images_shared_between_sources"] = dict(shared)
    stats["per_source_unique_also_in_other_source"] = {
        s: int(sum(1 for m_, srcs in md5_src.items() if s in srcs and len(srcs) > 1)) for s in df["source"].unique()}
    with open(os.path.join(args.out, "dedup_stats.json"), "w") as fh:
        json.dump(stats, fh, indent=2)

    rep_md5 = df.loc[df["representative"]].set_index("group")["md5"]
    same_as_rep = df["md5"].to_numpy() == df["group"].map(rep_md5).to_numpy()
    cat = np.where(df["conflict"], "conflict_excluded",
          np.where(df["representative"], "kept",
          np.where(same_as_rep, "exact_copy_removed", "near_duplicate_removed")))
    df["dedup_status"] = cat
    pc = pd.crosstab(df["label"], df["dedup_status"]).reindex(
        columns=["exact_copy_removed", "near_duplicate_removed", "conflict_excluded", "kept"], fill_value=0)
    df_out = df.drop(columns=["area"]).copy()
    df_out["phash"] = df_out["phash"].apply(lambda x: f"{x:016x}")
    df_out.to_csv(os.path.join(args.out, "manifest.csv"), index=False)

    pc.insert(0, "raw", df.groupby("label").size())
    for sp in ["train", "val", "test"]:
        pc[sp] = df[df["split_clean"] == sp].groupby("label").size()
    pc = pc.fillna(0).astype(int)
    pc.loc["total"] = pc.sum()
    pc.to_csv(os.path.join(args.out, "per_class.csv"))
    print(json.dumps(stats, indent=2))
    print(pc)


if __name__ == "__main__":
    main()
