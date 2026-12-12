#!/usr/bin/env python3
"""
Collect results/**/metrics.json and write paper-ready LaTeX tables + figures.

  python make_tables.py --results results --splits data_splits --out paper_tables

Outputs (in --out)
  summary.csv            one row per run (all metrics flattened)
  tab_dataset.tex        per-class deduplication and split counts
  tab_sources.tex        per-source overlap
  tab_main.tex           backbones x {frozen, proposed}, mean +- std over seeds
  tab_ablation.tex       MobileNetV2 augmentation x class weights x fine-tuning
  tab_tta.tex            plain vs TTA2 vs TTA3
  tab_leakage.tex        leaky (raw corpus, image-level split) vs clean protocol
  tab_efficiency.tex     parameters, TFLite size / latency / accuracy (+ Android if bench CSV given)
  tab_perclass.tex       per-class P/R/F1 of the selected model
  confusion_<run>.pdf    row-normalised confusion matrix of the selected model
  stats.txt              McNemar tests between selected models (same seed, clean test set)
Missing runs are simply left out, so the script can be re-run as results arrive.
"""
import argparse
import glob
import json
import os

import numpy as np
import pandas as pd

NAMES = {"cnn": "CNN (from scratch)", "mobilenetv2": "MobileNetV2", "mobilenetv3large": "MobileNetV3-Large",
         "efficientnetv2b0": "EfficientNetV2-B0", "inceptionv3": "InceptionV3", "resnet50": "ResNet50"}
ORDER = ["cnn", "mobilenetv2", "mobilenetv3large", "efficientnetv2b0", "inceptionv3", "resnet50"]


def load(results):
    rows, raw = [], {}
    for f in glob.glob(os.path.join(results, "*", "*", "metrics.json")):
        r = json.load(open(f))
        c = r["config"]
        key = (c["protocol"], c["backbone"], c["aug"], c["class_weights"], c["ft_layers"], c["seed"])
        raw[key] = (r, os.path.dirname(f))
        row = dict(protocol=c["protocol"], backbone=c["backbone"], aug=c["aug"], cw=c["class_weights"],
                   ft=c["ft_layers"], seed=c["seed"], params=r["params_total"], train_min=r["train_time_s"] / 60)
        for v in ("plain", "tta2", "tta3"):
            t = r["test"][v]
            for m in ("accuracy", "macro_precision", "macro_recall", "macro_f1", "weighted_f1"):
                row[f"{v}_{m}"] = t[m]
        t = r["test"]["plain"]
        row["worst_class_f1"] = min(x["f1"] for x in t["per_class"].values())
        row["coverage_055"] = t["threshold_0.55"]["coverage"]
        row["acc_covered_055"] = t["threshold_0.55"]["accuracy_on_covered"]
        for k, v in r.get("tflite", {}).items():
            row[f"tflite_{k}_mb"] = v["size_mb"]
            row[f"tflite_{k}_host_ms"] = v["host_cpu_latency_ms_median"]
            row[f"tflite_{k}_acc"] = v.get("test_accuracy")
        rows.append(row)
    return pd.DataFrame(rows), raw


def pm(series, pct=True):
    s = series.dropna()
    if len(s) == 0:
        return "--"
    k = 100 if pct else 1
    if len(s) == 1:
        return f"{k * s.iloc[0]:.2f}"
    return f"{k * s.mean():.2f} $\\pm$ {k * s.std(ddof=1):.2f}"


def table(path, caption, label, header, rows, colspec, wide=False, pre=""):
    env = "table*" if wide else "table"
    with open(path, "w") as fh:
        fh.write("\\begin{" + env + "}[" + ("!t" if wide else "H") + "]\n\\caption{" + caption + "}\n\\label{" + label + "}\n\\centering\n" + pre)
        fh.write("\\begin{tabular}{" + colspec + "}\n\\toprule\n" + " & ".join(header) + " \\\\\n\\midrule\n")
        for r in rows:
            fh.write(("\\midrule\n" if r == "MIDRULE" else " & ".join(map(str, r)) + " \\\\\n"))
        fh.write("\\bottomrule\n\\end{tabular}\n\\end{" + env + "}\n")


def sel(df, protocol, backbone, aug, cw, ft):
    return df[(df.protocol == protocol) & (df.backbone == backbone) & (df.aug == aug) & (df.cw == cw) & (df.ft == ft)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default="results")
    ap.add_argument("--splits", default="data_splits")
    ap.add_argument("--out", default="paper_tables")
    ap.add_argument("--selected", default="mobilenetv2", help="backbone of the deployed model (proposed config, seed 42)")
    ap.add_argument("--android-csv", default=None, help="CSV: backbone,variant,latency_ms (from bench_android.sh)")
    ap.add_argument("--cmp-results", default=None, help="results_cmp folder from run_comparisons.py")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    df, raw = load(a.results)
    if len(df):
        df.sort_values(["protocol", "backbone", "aug", "cw", "ft", "seed"]).to_csv(os.path.join(a.out, "summary.csv"), index=False)
    print(f"{len(df)} runs found")

    # ---------------------------------------------------------------- dataset tables
    pc_path = os.path.join(a.splits, "per_class.csv")
    st_path = os.path.join(a.splits, "dedup_stats.json")
    if os.path.exists(pc_path):
        pc = pd.read_csv(pc_path, index_col=0)
        rows = []
        for cls, r in pc.iterrows():
            if cls == "total":
                rows.append("MIDRULE")
            rows.append([cls.capitalize() if cls != "total" else "\\textbf{Total}", f"{r.raw:,}", f"{r.exact_copy_removed:,}",
                         f"{r.near_duplicate_removed:,}", f"{r.conflict_excluded:,}", f"{r.kept:,}",
                         f"{r.train:,}", f"{r.val:,}", f"{r.test:,}"])
        table(os.path.join(a.out, "tab_dataset.tex"),
              "Per-class composition of the merged corpus before and after deduplication, and the stratified 70/15/15 split of the deduplicated corpus.",
              "tab:dataset", ["Class", "Raw", "Exact copies", "Near-dup.", "Label conflicts", "Kept", "Train", "Val", "Test"],
              rows, "lrrrrrrrr", wide=True)
    if os.path.exists(st_path):
        st = json.load(open(st_path))
        pretty = {"abla_12class": "Garbage Classif. (12 cl.)", "gd_kunwar": "GD (Kaggle v2)",
                  "recyclable_household": "Recyclable \\& Household", "trashnet": "TrashNet"}
        rows = []
        for s, nm in pretty.items():
            shared = st["per_source_unique_also_in_other_source"].get(s, 0)
            rows.append([nm, f"{st['per_source_raw'].get(s, 0):,}", f"{st['per_source_unique_within_source'].get(s, 0):,}",
                         f"{shared:,}", f"{st['per_source_in_clean'].get(s, 0):,}"])
        table(os.path.join(a.out, "tab_sources.tex"),
              "Overlap between the source datasets (exact copies, MD5). Unique: distinct images within the source; Shared: distinct images that also occur in another source; Kept: images in the deduplicated corpus.",
              "tab:sources", ["Source", "Files", "Unique", "Shared", "Kept"], rows, "lrrrr")

    if not len(df):
        return
    clean = df[df.protocol == "clean"]

    # ---------------------------------------------------------------- main comparison
    rows = []
    for b in ORDER:
        for lab, (aug, cw, ft) in [("Frozen backbone", (0, 1, 0)), ("Aug + CW + FT", (1, 1, 40))] if b != "cnn" else \
                [("No augmentation", (0, 1, 0)), ("Augmentation", (1, 1, 0))]:
            d = sel(clean, "clean", b, aug, cw, ft)
            if len(d):
                rows.append([NAMES[b], lab, len(d), pm(d.plain_accuracy), pm(d.plain_macro_precision),
                             pm(d.plain_macro_recall), pm(d.plain_macro_f1)])
    table(os.path.join(a.out, "tab_main.tex"),
          "Test-set results on the deduplicated corpus (\\%, mean $\\pm$ std over $n$ seeds). CW: class weighting; FT: fine-tuning of the last 40 backbone layers.",
          "tab:main", ["Architecture", "Training", "$n$", "Accuracy", "Macro-P", "Macro-R", "Macro-F1"], rows, "llcrrrr", wide=True)

    # ---------------------------------------------------------------- ablation
    rows = []
    for aug in (0, 1):
        for cw in (0, 1):
            for ft in (0, 40):
                d = sel(clean, "clean", "mobilenetv2", aug, cw, ft)
                if len(d):
                    rows.append(["\\checkmark" if aug else "", "\\checkmark" if cw else "", "\\checkmark" if ft else "",
                                 len(d), pm(d.plain_accuracy), pm(d.plain_macro_f1), pm(d.worst_class_f1)])
    table(os.path.join(a.out, "tab_ablation.tex"),
          "Ablation of the training strategy for MobileNetV2 on the deduplicated test set (\\%, mean $\\pm$ std over $n$ seeds). Worst F1: lowest per-class F1-score.",
          "tab:ablation", ["Aug.", "CW", "FT", "$n$", "Accuracy", "Macro-F1", "Worst F1"], rows, "ccccrrr",
          pre="\\setlength{\\tabcolsep}{3.5pt}\n")

    # ---------------------------------------------------------------- TTA
    rows = []
    for b in ORDER[1:]:
        d = sel(clean, "clean", b, 1, 1, 40)
        if len(d):
            rows.append([NAMES[b], len(d), pm(d.plain_accuracy), pm(d.tta2_accuracy), pm(d.tta3_accuracy),
                         pm(d.plain_macro_f1), pm(d.tta3_macro_f1)])
    table(os.path.join(a.out, "tab_tta.tex"),
          "Effect of test-time augmentation (\\%). TTA2: original + horizontal flip; TTA3: original + 90$^\\circ$ rotation + horizontal flip (as in the application).",
          "tab:tta", ["Architecture", "$n$", "Acc.", "Acc. TTA2", "Acc. TTA3", "Macro-F1", "Macro-F1 TTA3"], rows, "lcrrrrr", wide=True)

    # ---------------------------------------------------------------- leakage
    rows = []
    for b, cfg, lab in [("mobilenetv2", (0, 1, 0), "Frozen"), ("mobilenetv2", (1, 1, 40), "Aug + CW + FT"),
                        ("efficientnetv2b0", (1, 1, 40), "Aug + CW + FT"), ("resnet50", (1, 1, 40), "Aug + CW + FT")]:
        lk = sel(df, "leaky", b, *cfg)
        cl = sel(df, "clean", b, *cfg)
        common = sorted(set(lk.seed) & set(cl.seed))
        if not common:
            continue
        lk, cl = lk[lk.seed.isin(common)], cl[cl.seed.isin(common)]
        dacc = (lk.set_index("seed").plain_accuracy - cl.set_index("seed").plain_accuracy)
        df1 = (lk.set_index("seed").plain_macro_f1 - cl.set_index("seed").plain_macro_f1)
        rows.append([NAMES[b], lab, len(common), pm(lk.plain_accuracy), pm(cl.plain_accuracy), pm(dacc),
                     pm(lk.plain_macro_f1), pm(cl.plain_macro_f1), pm(df1)])
    cap = "Score inflation caused by duplicates (\\%). Leaky: raw merged corpus with an image-level random split; clean: deduplicated corpus. $\\Delta$ in percentage points."
    if os.path.exists(st_path):
        st = json.load(open(st_path))
        cap += (f" Under the leaky protocol, {100 * st['leaky_test_with_exact_copy_in_train']:.1f}\\% of the test images have a byte-identical copy"
                f" in the training set ({100 * st['leaky_test_with_exact_or_near_copy_in_train']:.1f}\\% including near-duplicates).")
    table(os.path.join(a.out, "tab_leakage.tex"), cap, "tab:leakage",
          ["Architecture", "Training", "$n$", "Acc. leaky", "Acc. clean", "$\\Delta$", "F1 leaky", "F1 clean", "$\\Delta$"],
          rows, "llcrrrrrr", wide=True)

    # ---------------------------------------------------------------- efficiency
    android = pd.read_csv(a.android_csv) if a.android_csv and os.path.exists(a.android_csv) else None
    rows = []
    for b in ORDER[1:]:
        d = sel(clean, "clean", b, 1, 1, 40)
        d = d[d.seed == 42]
        if not len(d) or "tflite_fp32_mb" not in d or pd.isna(d.iloc[0].get("tflite_fp32_mb")):
            continue
        r = d.iloc[0]
        row = [NAMES[b], f"{r.params / 1e6:.2f}"]
        for v in ("fp32", "fp16", "int8_dynamic"):
            row.append(f"{r[f'tflite_{v}_mb']:.1f}")
        for v in ("fp32", "fp16", "int8_dynamic"):
            acc = r.get(f"tflite_{v}_acc")
            row.append(f"{100 * acc:.2f}" if acc is not None and not pd.isna(acc) else "--")
        for v in ("fp32", "fp16", "int8_dynamic"):
            if android is not None:
                q = android[(android.backbone == b) & (android.variant == v)]
                row.append(f"{q.latency_ms.iloc[0]:.1f}" if len(q) else "--")
            else:
                row.append(f"{r[f'tflite_{v}_host_ms']:.1f}")
        rows.append(row)
    hdr = ["Architecture", "Params (M)", "MB fp32", "MB fp16", "MB int8", "Acc. fp32", "Acc. fp16", "Acc. int8",
           "ms fp32", "ms fp16", "ms int8"]
    where = "on the Android test device" if android is not None else "on a laptop CPU (TFLite interpreter, 4 threads), indicative only"
    table(os.path.join(a.out, "tab_efficiency.tex"),
          "Deployment cost of the exported TensorFlow Lite models (Aug + CW + FT, seed 42): parameters, file size, test accuracy after conversion (\\%) and median single-image latency " + where + ". int8: dynamic-range quantisation.",
          "tab:efficiency", hdr, rows, "l" + "r" * (len(hdr) - 1), wide=True)

    # ---------------------------------------------------------------- per-class + confusion
    key = ("clean", a.selected, 1, 1, 40, 42)
    if key in raw:
        r, folder = raw[key]
        pcl = r["test"]["plain"]["per_class"]
        rows = [[c.capitalize(), f"{100 * v['precision']:.2f}", f"{100 * v['recall']:.2f}", f"{100 * v['f1']:.2f}", v["support"]]
                for c, v in pcl.items()]
        t = r["test"]["plain"]
        rows += ["MIDRULE", ["\\textbf{Macro avg.}", f"{100 * t['macro_precision']:.2f}", f"{100 * t['macro_recall']:.2f}",
                             f"{100 * t['macro_f1']:.2f}", sum(v["support"] for v in pcl.values())]]
        table(os.path.join(a.out, "tab_perclass.tex"),
              f"Per-class test results of the deployed model ({NAMES[a.selected]}, Aug + CW + FT), in \\%.",
              "tab:perclass", ["Class", "Precision", "Recall", "F1", "Support"], rows, "lrrrr")
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            cm = np.array(t["confusion"], dtype=float)
            cmn = cm / cm.sum(1, keepdims=True)
            cls = [c.capitalize() for c in r["classes"]]
            fig, ax = plt.subplots(figsize=(6.2, 5.4))
            im = ax.imshow(cmn, cmap="Blues", vmin=0, vmax=1)
            for i in range(len(cls)):
                for j in range(len(cls)):
                    if cm[i, j] > 0:
                        ax.text(j, i, f"{cmn[i, j]:.2f}" if i == j else f"{int(cm[i, j])}", ha="center", va="center",
                                fontsize=7, color="white" if cmn[i, j] > 0.5 else "black")
            ax.set_xticks(range(len(cls)), cls, rotation=45, ha="right", fontsize=8)
            ax.set_yticks(range(len(cls)), cls, fontsize=8)
            ax.set_xlabel("Predicted class")
            ax.set_ylabel("True class")
            fig.colorbar(im, fraction=0.046, pad=0.04)
            fig.tight_layout()
            fig.savefig(os.path.join(a.out, f"confusion_{a.selected}.pdf"))
            fig.savefig(os.path.join(a.out, f"confusion_{a.selected}.png"), dpi=200)
        except ImportError:
            pass

    # ---------------------------------------------------------------- comparison with published results
    if a.cmp_results and os.path.isdir(a.cmp_results):
        # published test accuracies (%), as reported:
        #   Gurcan & Soylu (Environ. Technol. Innov. 41, 2026): 12-class dataset, frozen backbones
        #   Kunwar (arXiv:2602.10500, Table 1): GD, Standardized_256 version, 80/10/10 split
        LIT = {
            "abla12": [("ConvNeXt (best of 14)", "gurcan2026", 96.95, None), ("MobileNetV2", "gurcan2026", 93.90, "mobilenetv2"),
                       ("MobileNetV3-Large", "gurcan2026", 93.69, "mobilenetv3large")],
            "gd": [("EfficientNetV2-S", "kunwar2026arxiv", 93.77, None), ("EfficientNetV2-M", "kunwar2026arxiv", 93.61, None),
                   ("ResNet101", "kunwar2026arxiv", 92.31, None), ("ResNet50", "kunwar2026arxiv", 91.91, "resnet50"),
                   ("MobileNet (V1)", "kunwar2026arxiv", 67.88, None)],
        }
        TITLE = {"abla12": "Garbage Classification, 12 classes~\\cite{abla}",
                 "gd": "Garbage Dataset, Standardized\\_256~\\cite{kunwar2026arxiv}"}
        cm = {}
        for f in glob.glob(os.path.join(a.cmp_results, "*", "clean", "*", "metrics.json")):
            r = json.load(open(f)); c = r["config"]
            cm[(f.split(os.sep)[-4], c["backbone"], c["ft_layers"])] = r["test"]["plain"]["accuracy"]
        rows = []
        for prot in ("abla12", "gd"):
            if not any(k[0] == prot for k in cm):
                continue
            rows.append(["\\multicolumn{4}{l}{\\textit{" + TITLE[prot] + "}}"])
            for name, key, val, _ in LIT[prot]:
                rows.append([f"{name}~\\cite{{{key}}}", f"{val:.2f}", "--", "--"])
            for b in ("mobilenetv2", "mobilenetv3large", "efficientnetv2b0", "resnet50"):
                fr, fu = cm.get((prot, b, 0)), cm.get((prot, b, 40))
                rows.append([f"{NAMES[b]} (ours)", "--", f"{100 * fr:.2f}" if fr is not None else "--",
                             f"{100 * fu:.2f}" if fu is not None else "--"])
            rows.append("MIDRULE")
        if rows and rows[-1] == "MIDRULE":
            rows.pop()
        with open(os.path.join(a.out, "tab_comparison.tex"), "w") as fh:
            fh.write("\\begin{table}[!t]\n\\caption{Comparison with published results on the same datasets (test accuracy, \\%). "
                     "Ours: one training run (seed 42), stratified 80/10/10 split; Frozen: frozen backbone with class weights; "
                     "Aug + CW + FT: augmentation, class weights and fine-tuning of the last 40 layers.}\n"
                     "\\label{tab:comparison}\n\\centering\n\\setlength{\\tabcolsep}{4pt}\n"
                     "\\begin{tabular}{lrrr}\n\\toprule\nModel & Published & Frozen & Aug + CW + FT \\\\\n\\midrule\n")
            for r_ in rows:
                if r_ == "MIDRULE":
                    fh.write("\\midrule\n")
                elif len(r_) == 1:
                    fh.write(r_[0] + " \\\\\n")
                else:
                    fh.write(" & ".join(r_) + " \\\\\n")
            fh.write("\\bottomrule\n\\end{tabular}\n\\end{table}\n")

    # ---------------------------------------------------------------- McNemar
    from scipy.stats import binomtest
    lines = []
    ref = ("clean", a.selected, 1, 1, 40, 42)
    if ref in raw:
        y = np.load(os.path.join(raw[ref][1], "test_predictions.npz"))
        p_ref = y["prob_plain"].argmax(1)
        for b in ORDER:
            k = ("clean", b, 1, 1, 40, 42) if b != "cnn" else ("clean", b, 1, 1, 0, 42)
            if k == ref or k not in raw:
                continue
            z = np.load(os.path.join(raw[k][1], "test_predictions.npz"))
            p = z["prob_plain"].argmax(1)
            yt = y["y_true"]
            if len(z["y_true"]) != len(yt) or not np.array_equal(z["y_true"], yt):
                lines.append(f"{NAMES[b]}: skipped (different test set)")
                continue
            b01 = int(((p_ref == yt) & (p != yt)).sum())
            b10 = int(((p_ref != yt) & (p == yt)).sum())
            pval = binomtest(b01, b01 + b10, 0.5).pvalue if b01 + b10 else 1.0
            lines.append(f"{NAMES[a.selected]} vs {NAMES[b]}: only-ref-correct={b01}, only-other-correct={b10}, exact McNemar p={pval:.4g}")
    with open(os.path.join(a.out, "stats.txt"), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
