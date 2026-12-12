#!/usr/bin/env python3
"""
Download the image corpus automatically (only the training/garbage_classification
folder, ~1.5 GB) from the exact commit of the HartaEcologica repository that was
used for deduplication, then check every file against manifest.csv (MD5).

Called automatically by run_all.py and train.py when the data folder is missing.
Standalone:
  python get_data.py                       # -> data/HartaEcologica/training/garbage_classification
  python get_data.py --verify-only         # re-check an existing copy
Needs git >= 2.25 on PATH.
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys

REPO = "https://github.com/Bughi24/HartaEcologica"
COMMIT = "d6f0c20ab1a62640bb8ab3f66e5e088e7decafb3"      # snapshot used for dedup / manifest
SUBDIR = "training/garbage_classification"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.join(HERE, "data", "HartaEcologica", *SUBDIR.split("/"))
DEFAULT_MANIFEST = os.path.join(HERE, "data_splits", "manifest.csv")


def _git(*args, cwd=None):
    print("  git", " ".join(args))
    subprocess.run(["git", *args], cwd=cwd, check=True)


def download(data_root=DEFAULT_ROOT, sparse_path=SUBDIR):
    repo_dir = os.path.abspath(data_root)
    for _ in SUBDIR.split("/"):
        repo_dir = os.path.dirname(repo_dir)
    if shutil.which("git") is None:
        sys.exit("git was not found. Install git, or clone manually:\n"
                 f"  git clone {REPO}\n  and pass --data-root <clone>/{SUBDIR}")
    print(f"Downloading {SUBDIR} from {REPO} @ {COMMIT[:10]} into {repo_dir} (about 1.5 GB) ...")
    os.makedirs(repo_dir, exist_ok=True)
    if not os.path.isdir(os.path.join(repo_dir, ".git")):
        _git("init", "-q", cwd=repo_dir)
        _git("remote", "add", "origin", REPO, cwd=repo_dir)
    _git("config", "core.longpaths", "true", cwd=repo_dir)          # Windows
    _git("sparse-checkout", "set", "--no-cone", sparse_path, cwd=repo_dir)
    _git("fetch", "--depth", "1", "--filter=blob:none", "origin", COMMIT, cwd=repo_dir)
    _git("checkout", "-q", "FETCH_HEAD", cwd=repo_dir)


def verify(data_root=DEFAULT_ROOT, manifest=DEFAULT_MANIFEST, check_md5=True):
    import pandas as pd
    m = pd.read_csv(manifest, usecols=["path", "md5"])
    missing, changed = [], []
    for i, (p, h) in enumerate(zip(m["path"], m["md5"])):
        f = os.path.join(data_root, p)
        if not os.path.exists(f):
            missing.append(p)
        elif check_md5:
            with open(f, "rb") as fh:
                if hashlib.md5(fh.read()).hexdigest() != h:
                    changed.append(p)
        if (i + 1) % 10000 == 0:
            print(f"  checked {i + 1}/{len(m)}")
    if missing or changed:
        print(f"!! {len(missing)} files missing, {len(changed)} files differ from the manifest, e.g. {(missing + changed)[:5]}")
        return False
    print(f"OK: all {len(m)} images present{' and identical (MD5)' if check_md5 else ''}.")
    return True


def ensure_data(data_root=DEFAULT_ROOT, manifest=DEFAULT_MANIFEST):
    """Download if the folder is missing; verify on first download. Returns the data root."""
    marker = os.path.join(data_root, ".verified")
    if os.path.exists(marker):
        return data_root
    if not os.path.isdir(data_root) or not os.listdir(data_root):
        download(data_root)
    if not verify(data_root, manifest):
        sys.exit("The image folder does not match manifest.csv - stopping (results would not be comparable).")
    open(marker, "w").close()
    return data_root


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-root", default=DEFAULT_ROOT)
    ap.add_argument("--manifest", default=DEFAULT_MANIFEST)
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--sparse-path", default=SUBDIR, help=argparse.SUPPRESS)   # testing
    a = ap.parse_args()
    if a.verify_only:
        sys.exit(0 if verify(a.data_root, a.manifest) else 1)
    if a.sparse_path != SUBDIR:
        download(a.data_root, a.sparse_path)
    else:
        ensure_data(a.data_root, a.manifest)
