#!/usr/bin/env python3
"""
Comparison runs against published results, separate from run_all.py.
Run it after tier 3 has finished:

    python run_comparisons.py                                  # 12-class comparison only
    python run_comparisons.py --gd-dir ~/waste-exp/data/gd     # + official Garbage Dataset (GD)
    python run_comparisons.py --dry-run                        # list the runs only

It evaluates our models and training strategy in the setting of two published
studies, on their own dataset:

  abla12  Garbage Classification (12 classes; brown/green/white glass kept
          separate), as used by Gurcan & Soylu. Taken from the corpus already
          downloaded. Image-level stratified 80/10/10 split.
  gd      the official Garbage Dataset v2 from Kaggle (sumn2u/garbage-classification-v2),
          as used by Kunwar, 10 classes, 80/10/10 split (Kunwar's ratio). Only if
          --gd-dir points to the unzipped download: the copy inside our corpus is
          an older version without the cardboard class, so it cannot be used.

For each, MobileNetV2, MobileNetV3-Large, EfficientNetV2-B0 and ResNet50 are
trained frozen (class weights) and with Aug + CW + FT, seed 42: 8 runs per
dataset. Runs that finished are skipped, so the script can be restarted.

train.py is used unchanged: this script writes one manifest per comparison
(data_splits/manifest_cmp_<name>.csv) whose split_clean column holds the
comparison split, and keeps outputs and caches apart from the main
experiments (results_cmp/, cache_cmp/). data_splits/comparison_stats.json
gets the split sizes, the share of test images that have an exact or
near-duplicate copy in the training split and, for GD, its overlap with the
corpus.
"""
import argparse
import json
import os
import subprocess
import sys
from multiprocessing import Pool

import numpy as np
import pandas as pd
from sklearn.model_selection import train_test_split

HERE = os.path.dirname(os.path.abspath(__file__))
SPLITS = os.path.join(HERE, "data_splits")
BACKBONES = ["mobilenetv2", "mobilenetv3large", "efficientnetv2b0", "resnet50"]
CONFIGS = [(0, 1, 0), (1, 1, 40)]          # (aug, class weights, fine-tuned layers): frozen, Aug + CW + FT
SEED = 42
GD_CLASSES = {"battery", "biological", "cardboard", "clothes", "glass", "metal", "paper", "plastic", "shoes", "trash"}


def split_801010(df, seed=SEED):
    tr, tmp = train_test_split(df, test_size=0.2, stratify=df["label"], random_state=seed)
    va, te = train_test_split(tmp, test_size=0.5, stratify=tmp["label"], random_state=seed)
    s = pd.Series("excluded", index=df.index)
    s.loc[tr.index], s.loc[va.index], s.loc[te.index] = "train", "val", "test"
    return s


def leak_stats(d):
    tr, te = d[d["split_clean"] == "train"], d[d["split_clean"] == "test"]
    return {
        "images": int(len(d)),
        "classes": d["label"].value_counts().to_dict(),
        "split_sizes": d["split_clean"].value_counts().to_dict(),
        "test_with_exact_copy_in_train": round(float(te["md5"].isin(set(tr["md5"])).mean()), 6),
        "test_with_exact_or_near_copy_in_train": round(float(te["group"].isin(set(tr["group"])).mean()), 6),
    }


def write(d, name):
    d = d.reset_index(drop=True)
    d["split_clean"] = split_801010(d)
    d["split_leaky"] = "excluded"
    path = os.path.join(SPLITS, f"manifest_cmp_{name}.csv")
    d[["path", "md5", "label", "source", "group", "split_clean", "split_leaky"]].to_csv(path, index=False)
    return path, leak_stats(d)


def find_class_root(top):
    """The folder that directly contains the ten GD class folders."""
    for root, dirs, _ in os.walk(top):
        if GD_CLASSES <= {x.lower() for x in dirs}:
            return root
    sys.exit(f"No folder with the ten GD class folders ({', '.join(sorted(GD_CLASSES))}) found under {top}")


def gd_manifest(gd_dir, corpus):
    """Hash the official GD release, group exact/near duplicates as dedup.py does."""
    sys.path.insert(0, HERE)
    import dedup
    root = find_class_root(os.path.expanduser(gd_dir))
    rels = []
    for c in sorted(os.listdir(root)):
        if c.lower() in GD_CLASSES and os.path.isdir(os.path.join(root, c)):
            rels += [f"{c}/{f}" for f in sorted(os.listdir(os.path.join(root, c))) if f.lower().endswith(dedup.EXTS)]
    print(f"GD: hashing {len(rels)} images in {root} ...")
    with Pool(os.cpu_count()) as pool:
        rows = pool.map(dedup.features, [(root, r) for r in rels], chunksize=64)
    d = pd.DataFrame(rows, columns=["path", "md5", "phash", "phash256", "width", "height", "readable"])
    d = d[d["readable"]].reset_index(drop=True)
    d["label"] = d["path"].str.split("/").str[0].str.lower()
    d["source"] = "gd_official"
    dsu = dedup.DSU(len(d))
    first = {}
    for i, h in enumerate(d["md5"]):
        if h in first:
            dsu.union(first[h], i)
        else:
            first[h] = i
    ph256 = np.stack([np.frombuffer(bytes.fromhex(h), dtype=np.uint8) for h in d["phash256"]])
    for a, b, _, _ in dedup.near_pairs(d["phash"].to_numpy(dtype=np.uint64), ph256, 8, 32):
        dsu.union(int(a), int(b))
    d["group"] = [dsu.find(i) for i in range(len(d))]
    extra = {"class_root": root, "unique_md5": int(d["md5"].nunique())}
    m = pd.read_csv(corpus, usecols=["md5", "source"])
    for s in sorted(m["source"].unique()):
        extra[f"unique_images_also_in_corpus_{s}"] = int(d["md5"].drop_duplicates().isin(set(m.loc[m["source"] == s, "md5"])).sum())
    return root, d, extra


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", default=os.path.join(SPLITS, "manifest.csv"))
    ap.add_argument("--data-root", default=None, help="corpus image folder (default: the downloaded one)")
    ap.add_argument("--gd-dir", default=None, help="unzipped official GD download (Kaggle sumn2u/garbage-classification-v2)")
    ap.add_argument("--out", default="results_cmp")
    ap.add_argument("--cache-dir", default="cache_cmp")
    ap.add_argument("--backbones", default=",".join(BACKBONES))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--extra", default="", help="extra args for train.py (smoke tests only)")
    a = ap.parse_args()

    sys.path.insert(0, HERE)
    from get_data import DEFAULT_ROOT, ensure_data
    a.data_root = a.data_root or DEFAULT_ROOT
    if not a.dry_run:
        ensure_data(a.data_root, a.manifest)

    stats_path = os.path.join(SPLITS, "comparison_stats.json")
    stats = json.load(open(stats_path)) if os.path.exists(stats_path) else {}
    jobs = {}
    # 12-class dataset, from the corpus
    m = pd.read_csv(a.manifest)
    ab = m[(m["source"] == "abla_12class") & m["readable"]].copy()
    ab["label"] = ab["path"].str.split("/").str[1].str.extract(r"^([a-z-]+?)\d", expand=False)
    path, stats["abla12"] = write(ab, "abla12")
    jobs["abla12"] = (path, a.data_root)
    # official GD, if given
    if a.gd_dir:
        root, gd, extra = gd_manifest(a.gd_dir, a.manifest)
        path, stats["gd"] = write(gd, "gd")
        stats["gd"].update(extra)
        jobs["gd"] = (path, root)
    else:
        print("note: --gd-dir not given, so the GD comparison is skipped (see the README)")
    with open(stats_path, "w") as fh:
        json.dump(stats, fh, indent=2)
    for name in jobs:
        s = stats[name]
        print(f"{name}: {s['images']} images, {len(s['classes'])} classes, split {s['split_sizes']}, "
              f"test with an exact copy in train {100 * s['test_with_exact_copy_in_train']:.1f}%, "
              f"exact or near {100 * s['test_with_exact_or_near_copy_in_train']:.1f}%")

    runs = [(p, b, *c) for p in jobs for b in a.backbones.split(",") for c in CONFIGS]
    print(f"comparison runs: {len(runs)}")
    for i, (prot, b, aug, cw, ft) in enumerate(runs, 1):
        name = f"{b}_aug{aug}_cw{cw}_ft{ft}_s{SEED}"
        out = os.path.join(a.out, prot)
        done = os.path.exists(os.path.join(out, "clean", name, "metrics.json"))
        print(f"[{i}/{len(runs)}] {'DONE ' if done else ''}{prot} {name}")
        if done or a.dry_run:
            continue
        man, root = jobs[prot]
        cmd = [sys.executable, os.path.join(HERE, "train.py"), "--manifest", man, "--data-root", root,
               "--protocol", "clean", "--backbone", b, "--aug", str(aug), "--class-weights", str(cw),
               "--ft-layers", str(ft), "--seed", str(SEED), "--out", out,
               "--cache-dir", os.path.join(a.cache_dir, prot)] + a.extra.split()
        r = subprocess.run(cmd)
        if r.returncode != 0:
            print(f"!! run failed ({r.returncode}): {' '.join(cmd)}")


if __name__ == "__main__":
    main()
