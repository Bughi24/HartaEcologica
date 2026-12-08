#!/usr/bin/env python3
"""
Run the experiment plan, tier by tier. Resumable: finished runs (metrics.json
present) are skipped, so the script can be stopped and restarted.

  python run_all.py --tier 1        # downloads the images on first use
  python run_all.py --tier 2
  python run_all.py --tier 1 --dry-run          # just list the commands

Tier 1 (single seed)  -> every table of the paper can be filled
Tier 2                -> 2 extra seeds for the main comparison (mean +- std)
Tier 3                -> 2 extra seeds for the MobileNetV2 ablation and the CNN
"""
import argparse
import itertools
import os
import subprocess
import sys

BACKBONES_TL = ["mobilenetv2", "mobilenetv3large", "efficientnetv2b0", "inceptionv3", "resnet50"]
FULL = dict(aug=1, cw=1, ft=40)        # proposed training strategy
FROZEN = dict(aug=0, cw=1, ft=0)       # plain transfer learning baseline


def plan(tier):
    runs = []   # (protocol, backbone, aug, cw, ft, seed, export_tflite)
    if tier == 1:
        s = 42
        runs += [("clean", "cnn", a, 1, 0, s, False) for a in (0, 1)]
        for a, c, f in itertools.product((0, 1), (0, 1), (0, 40)):            # MobileNetV2 factorial ablation
            runs.append(("clean", "mobilenetv2", a, c, f, s, (a, c, f) == (1, 1, 40)))
        for b in BACKBONES_TL[1:]:
            runs.append(("clean", b, FROZEN["aug"], FROZEN["cw"], FROZEN["ft"], s, False))
            runs.append(("clean", b, FULL["aug"], FULL["cw"], FULL["ft"], s, True))
        for b, cfg in [("mobilenetv2", FROZEN), ("mobilenetv2", FULL), ("efficientnetv2b0", FULL), ("resnet50", FULL)]:
            runs.append(("leaky", b, cfg["aug"], cfg["cw"], cfg["ft"], s, False))   # inflation measurement
    elif tier == 2:
        for s in (1, 2):
            runs.append(("clean", "mobilenetv2", FROZEN["aug"], FROZEN["cw"], FROZEN["ft"], s, False))
            for b in BACKBONES_TL:
                runs.append(("clean", b, FULL["aug"], FULL["cw"], FULL["ft"], s, False))
            runs.append(("leaky", "mobilenetv2", FULL["aug"], FULL["cw"], FULL["ft"], s, False))
    elif tier == 3:
        for s in (1, 2):
            runs += [("clean", "cnn", a, 1, 0, s, False) for a in (0, 1)]
            for a, c, f in itertools.product((0, 1), (0, 1), (0, 40)):
                if (a, c, f) not in [(1, 1, 40), (0, 1, 0)]:
                    runs.append(("clean", "mobilenetv2", a, c, f, s, False))
    return runs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier", type=int, choices=[1, 2, 3], required=True)
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--manifest", default=os.path.join(here, "data_splits", "manifest.csv"))
    ap.add_argument("--data-root", default=None, help="default: data/HartaEcologica/training/garbage_classification")
    ap.add_argument("--out", default="results")
    ap.add_argument("--cache-dir", default="cache")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--extra", default="", help="extra args passed to train.py, e.g. '--mixed-precision'")
    a = ap.parse_args()
    sys.path.insert(0, here)
    from get_data import DEFAULT_ROOT, ensure_data
    a.data_root = a.data_root or DEFAULT_ROOT
    if not a.dry_run:
        ensure_data(a.data_root, a.manifest)          # download + MD5 check, once
    runs = plan(a.tier)
    print(f"tier {a.tier}: {len(runs)} runs")
    for i, (prot, b, aug, cw, ft, s, tfl) in enumerate(runs, 1):
        name = f"{b}_aug{aug}_cw{cw}_ft{ft}_s{s}"
        done = os.path.exists(os.path.join(a.out, prot, name, "metrics.json"))
        cmd = [sys.executable, os.path.join(here, "train.py"), "--manifest", a.manifest, "--data-root", a.data_root,
               "--protocol", prot, "--backbone", b, "--aug", str(aug), "--class-weights", str(cw),
               "--ft-layers", str(ft), "--seed", str(s), "--out", a.out, "--cache-dir", a.cache_dir]
        if tfl:
            cmd += ["--export-tflite", "--tflite-eval", "--save-model"]
        cmd += a.extra.split()
        print(f"[{i}/{len(runs)}] {'DONE ' if done else ''}{prot} {name}")
        if done or a.dry_run:
            continue
        r = subprocess.run(cmd)
        if r.returncode != 0:
            print(f"!! run failed ({r.returncode}): {' '.join(cmd)}")


if __name__ == "__main__":
    main()
