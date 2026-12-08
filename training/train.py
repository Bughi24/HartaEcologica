#!/usr/bin/env python3
"""
Train and evaluate ONE configuration on a fixed split from manifest.csv.

Protocols
  clean : deduplicated corpus, column split_clean (70/15/15, stratified)
  leaky : all raw images, column split_leaky (image-level random 70/15/15) -
          reproduces the common protocol, used only to measure score inflation

Training
  phase 1  backbone frozen, head trained        (lr_head, <= epochs_head)
  phase 2  last --ft-layers backbone layers unfrozen, BatchNorm kept frozen
           (lr_ft, <= epochs_ft); skipped when --ft-layers 0
  The 'cnn' backbone is a small CNN trained from scratch in a single phase.
  Model selection (EarlyStopping / ReduceLROnPlateau / best weights) uses the
  validation split only. The test split is touched once, at the end.

Evaluation on test: accuracy, macro P/R/F1, weighted F1, per-class report,
confusion matrix, for plain inference and two TTA variants
  tta2 = mean(original, h-flip)         tta3 = mean(original, rot90, h-flip)
plus selective prediction at the app's 0.55 confidence threshold.

Optional: TFLite export (fp32 / fp16 / dynamic-range int8) with file size,
indicative host-CPU latency and test accuracy of each exported model.

The exported model takes raw RGB pixels in [0, 255], shape (1, 224, 224, 3);
backbone-specific preprocessing is inside the model.

The images are downloaded automatically on first use (see get_data.py).

Example
  python train.py --protocol clean --backbone mobilenetv2 --aug 1 --class-weights 1 --ft-layers 40 --seed 42 --export-tflite
"""
import argparse
import json
import os
import sys
import time

os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")

import warnings

import numpy as np
import pandas as pd
import tensorflow as tf
import keras
from keras import layers

warnings.filterwarnings("ignore", message=".*shuffle=True.*")
warnings.filterwarnings("ignore", message=".*tf.lite.Interpreter is deprecated.*")
from sklearn.metrics import (accuracy_score, confusion_matrix, f1_score,
                             precision_recall_fscore_support)
from sklearn.utils.class_weight import compute_class_weight

IMG = 224
APP_THRESHOLD = 0.55


# --------------------------------------------------------------------------- preprocessing
@keras.saving.register_keras_serializable(package="waste")
class CaffePreprocess(layers.Layer):
    """ResNet50 'caffe' preprocessing: RGB->BGR and ImageNet mean subtraction (input 0..255)."""

    def call(self, x):
        x = keras.ops.flip(x, axis=-1)
        return x - keras.ops.convert_to_tensor([103.939, 116.779, 123.68], dtype=x.dtype)


def preprocessing_layer(kind):
    if kind == "tf":        # [-1, 1]
        return layers.Rescaling(1.0 / 127.5, offset=-1.0, name="preprocess")
    if kind == "unit":      # [0, 1]
        return layers.Rescaling(1.0 / 255.0, name="preprocess")
    if kind == "caffe":
        return CaffePreprocess(name="preprocess")
    return layers.Identity(name="preprocess")   # model has built-in preprocessing (expects 0..255)


BACKBONES = {
    # name: (constructor, preprocessing kind)
    "mobilenetv2": (keras.applications.MobileNetV2, "tf"),
    "mobilenetv3large": (keras.applications.MobileNetV3Large, "none"),
    "efficientnetv2b0": (keras.applications.EfficientNetV2B0, "none"),
    "inceptionv3": (keras.applications.InceptionV3, "tf"),
    "resnet50": (keras.applications.ResNet50, "caffe"),
    "cnn": (None, "unit"),
}


# --------------------------------------------------------------------------- data
def _pil_load(path, resize_mode):
    """Decode with PIL (handles JPEG/MPO/PNG/WEBP/CMYK/palette), apply EXIF orientation
    (as bakeOrientation in the app), composite transparency on white, crop/resize."""
    from PIL import Image, ImageOps
    with Image.open(path.decode()) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            im = im.convert("RGBA")
            im = Image.alpha_composite(Image.new("RGBA", im.size, (255, 255, 255, 255)), im)
        im = im.convert("RGB")
        if resize_mode.decode() == "center_crop":       # same geometry as the mobile app
            w, h = im.size
            s = min(w, h)
            im = im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
        im = im.resize((IMG, IMG), Image.BILINEAR)
        return np.asarray(im, dtype=np.uint8)


def load_image(path, resize_mode):
    img = tf.numpy_function(_pil_load, [path, tf.constant(resize_mode)], tf.uint8)
    img.set_shape([IMG, IMG, 3])
    return img


def make_augmenter():
    return keras.Sequential([
        layers.RandomFlip("horizontal"),
        layers.RandomRotation(25 / 360, fill_mode="nearest"),
        layers.RandomTranslation(0.15, 0.15, fill_mode="nearest"),
        layers.RandomZoom(0.2, fill_mode="nearest"),
        layers.RandomShear(x_factor=0.1, y_factor=0.1, fill_mode="nearest"),
    ], name="augment")


def build_dataset(df, root, classes, batch, resize_mode, cache, shuffle, augment, seed):
    paths = [os.path.join(root, p) for p in df["path"]]
    y = df["label"].map({c: i for i, c in enumerate(classes)}).to_numpy()
    ds = tf.data.Dataset.from_tensor_slices((paths, y))
    ds = ds.map(lambda p, l: (load_image(p, resize_mode), l), num_parallel_calls=tf.data.AUTOTUNE)
    ds = ds.cache(cache) if cache is not None else ds
    if shuffle:
        ds = ds.shuffle(min(len(paths), 8192), seed=seed, reshuffle_each_iteration=True)
    ds = ds.batch(batch)
    ds = ds.map(lambda x, l: (tf.cast(x, tf.float32), tf.one_hot(l, len(classes))), num_parallel_calls=tf.data.AUTOTUNE)
    if augment:
        aug = make_augmenter()
        ds = ds.map(lambda x, l: (aug(x, training=True), l), num_parallel_calls=tf.data.AUTOTUNE)
    return ds.prefetch(tf.data.AUTOTUNE), y


# --------------------------------------------------------------------------- model
def build_model(backbone, n_classes, weights, dropout):
    ctor, prep = BACKBONES[backbone]
    inp = keras.Input((IMG, IMG, 3), name="image")       # raw RGB, 0..255
    x = preprocessing_layer(prep)(inp)
    if backbone == "cnn":
        for f in (32, 64, 128):
            x = layers.Conv2D(f, 3, activation="relu")(x)
            x = layers.MaxPooling2D()(x)
        x = layers.Flatten()(x)
        x = layers.Dense(128, activation="relu")(x)
        x = layers.Dense(64, activation="relu")(x)
        base = None
    else:
        kw = dict(include_top=False, weights=weights, input_shape=(IMG, IMG, 3))
        base = ctor(**kw)
        base.trainable = False
        x = base(x, training=False)                      # BatchNorm always in inference mode
        x = layers.GlobalAveragePooling2D()(x)
        x = layers.Dense(256, activation="relu")(x)
        x = layers.Dropout(dropout)(x)
    out = layers.Dense(n_classes, activation="softmax", dtype="float32", name="probs")(x)
    return keras.Model(inp, out, name=backbone), base


def unfreeze_last(base, n):
    base.trainable = True
    for layer in base.layers[:-n]:
        layer.trainable = False
    for layer in base.layers[-n:]:
        layer.trainable = not isinstance(layer, layers.BatchNormalization)


def callbacks(patience):
    return [
        keras.callbacks.EarlyStopping(monitor="val_loss", patience=patience, restore_best_weights=True),
        keras.callbacks.ReduceLROnPlateau(monitor="val_loss", factor=0.3, patience=2, min_lr=1e-7),
    ]


# --------------------------------------------------------------------------- evaluation
def predict_variants(model, ds):
    plain, flip, rot = [], [], []
    for x, _ in ds:
        plain.append(model(x, training=False).numpy())
        flip.append(model(tf.image.flip_left_right(x), training=False).numpy())
        rot.append(model(tf.image.rot90(x, k=1), training=False).numpy())
    plain, flip, rot = map(np.concatenate, (plain, flip, rot))
    return {"plain": plain, "tta2": (plain + flip) / 2, "tta3": (plain + rot + flip) / 3}


def metrics(y, prob, classes):
    pred = prob.argmax(1)
    p, r, f, s = precision_recall_fscore_support(y, pred, labels=range(len(classes)), zero_division=0)
    conf = prob.max(1)
    covered = conf >= APP_THRESHOLD
    return {
        "accuracy": float(accuracy_score(y, pred)),
        "macro_precision": float(p.mean()),
        "macro_recall": float(r.mean()),
        "macro_f1": float(f.mean()),
        "weighted_f1": float(f1_score(y, pred, average="weighted")),
        "per_class": {c: {"precision": float(p[i]), "recall": float(r[i]), "f1": float(f[i]), "support": int(s[i])}
                      for i, c in enumerate(classes)},
        "confusion": confusion_matrix(y, pred, labels=range(len(classes))).tolist(),
        "threshold_0.55": {"coverage": float(covered.mean()),
                           "accuracy_on_covered": float(accuracy_score(y[covered], pred[covered])) if covered.any() else None},
    }


# --------------------------------------------------------------------------- tflite
def make_interpreter(blob):
    try:                                    # LiteRT (successor of tf.lite.Interpreter)
        from ai_edge_litert.interpreter import Interpreter
    except ImportError:
        Interpreter = tf.lite.Interpreter
    return Interpreter(model_content=blob, num_threads=4)


def export_tflite(model, out_dir, test_ds, y_test, classes, eval_tflite):
    os.makedirs(out_dir, exist_ok=True)
    sm = os.path.join(out_dir, "saved_model")
    model.export(sm, format="tf_saved_model", verbose=False)
    variants = {"fp32": None, "fp16": "fp16", "int8_dynamic": "dynamic"}
    res = {}
    for name, q in variants.items():
        conv = tf.lite.TFLiteConverter.from_saved_model(sm)
        if q is not None:
            conv.optimizations = [tf.lite.Optimize.DEFAULT]
        if q == "fp16":
            conv.target_spec.supported_types = [tf.float16]
        blob = conv.convert()
        path = os.path.join(out_dir, f"model_{name}.tflite")
        with open(path, "wb") as fh:
            fh.write(blob)
        info = {"size_mb": round(len(blob) / 2 ** 20, 3)}
        interp = make_interpreter(blob)
        interp.allocate_tensors()
        inp = interp.get_input_details()[0]
        outd = interp.get_output_details()[0]
        dummy = np.random.default_rng(0).uniform(0, 255, (1, IMG, IMG, 3)).astype(np.float32)
        for _ in range(5):
            interp.set_tensor(inp["index"], dummy)
            interp.invoke()
        times = []
        for _ in range(30):
            t0 = time.perf_counter()
            interp.set_tensor(inp["index"], dummy)
            interp.invoke()
            times.append((time.perf_counter() - t0) * 1000)
        info["host_cpu_latency_ms_median"] = round(float(np.median(times)), 2)
        if eval_tflite:
            probs = []
            for x, _ in test_ds.unbatch().batch(1):
                interp.set_tensor(inp["index"], x.numpy())
                interp.invoke()
                probs.append(interp.get_tensor(outd["index"])[0])
            info["test_accuracy"] = float(accuracy_score(y_test, np.array(probs).argmax(1)))
        res[name] = info
    return res


# --------------------------------------------------------------------------- main
def run_name(a):
    return f"{a.backbone}_aug{a.aug}_cw{a.class_weights}_ft{a.ft_layers}_s{a.seed}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--manifest", default=os.path.join(here, "data_splits", "manifest.csv"))
    ap.add_argument("--data-root", default=None,
                    help="image folder; default: data/HartaEcologica/training/garbage_classification (downloaded automatically)")
    ap.add_argument("--protocol", choices=["clean", "leaky"], default="clean")
    ap.add_argument("--backbone", choices=list(BACKBONES), required=True)
    ap.add_argument("--aug", type=int, choices=[0, 1], default=1)
    ap.add_argument("--class-weights", type=int, choices=[0, 1], default=1)
    ap.add_argument("--ft-layers", type=int, default=40, help="0 = frozen backbone (no fine-tuning)")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--batch", type=int, default=32)
    ap.add_argument("--epochs-head", type=int, default=15)
    ap.add_argument("--epochs-ft", type=int, default=25)
    ap.add_argument("--epochs-scratch", type=int, default=40)
    ap.add_argument("--lr-head", type=float, default=1e-3)
    ap.add_argument("--lr-ft", type=float, default=1e-4)
    ap.add_argument("--lr-scratch", type=float, default=1e-3)
    ap.add_argument("--patience", type=int, default=5)
    ap.add_argument("--dropout", type=float, default=0.4)
    ap.add_argument("--resize", choices=["center_crop", "squash"], default="center_crop")
    ap.add_argument("--weights", default="imagenet", help="'imagenet' or 'none' (smoke tests only)")
    ap.add_argument("--cache-dir", default="cache", help="disk cache for decoded images; '' = keep in RAM")
    ap.add_argument("--out", default="results")
    ap.add_argument("--export-tflite", action="store_true")
    ap.add_argument("--tflite-eval", action="store_true", help="also measure test accuracy of each .tflite")
    ap.add_argument("--save-model", action="store_true")
    ap.add_argument("--limit-per-class", type=int, default=0, help="smoke tests only")
    ap.add_argument("--mixed-precision", action="store_true")
    a = ap.parse_args()

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from get_data import DEFAULT_ROOT, ensure_data
    a.data_root = ensure_data(a.data_root or DEFAULT_ROOT, a.manifest)
    for gpu in tf.config.list_physical_devices("GPU"):
        tf.config.experimental.set_memory_growth(gpu, True)
    keras.utils.set_random_seed(a.seed)
    if a.mixed_precision:
        keras.mixed_precision.set_global_policy("mixed_float16")
    out = os.path.join(a.out, a.protocol, run_name(a))
    if os.path.exists(os.path.join(out, "metrics.json")):
        print("already done:", out)
        return
    os.makedirs(out, exist_ok=True)

    m = pd.read_csv(a.manifest)
    col = "split_clean" if a.protocol == "clean" else "split_leaky"
    classes = sorted(m["label"].unique())
    parts = {}
    for sp in ("train", "val", "test"):
        d = m[m[col] == sp]
        if a.limit_per_class:
            d = d.groupby("label", group_keys=False).head(a.limit_per_class)
        parts[sp] = d.reset_index(drop=True)

    def cache_for(sp):
        if a.cache_dir == "":
            return ""
        tag = f"{a.protocol}_{sp}_{a.resize}" + (f"_lim{a.limit_per_class}" if a.limit_per_class else "")
        os.makedirs(a.cache_dir, exist_ok=True)
        return os.path.join(a.cache_dir, tag)

    train_ds, y_train = build_dataset(parts["train"], a.data_root, classes, a.batch, a.resize, cache_for("train"),
                                      shuffle=True, augment=bool(a.aug), seed=a.seed)
    val_ds, y_val = build_dataset(parts["val"], a.data_root, classes, a.batch, a.resize, cache_for("val"),
                                  shuffle=False, augment=False, seed=a.seed)
    test_ds, y_test = build_dataset(parts["test"], a.data_root, classes, a.batch, a.resize, cache_for("test"),
                                    shuffle=False, augment=False, seed=a.seed)

    cw = None
    if a.class_weights:
        w = compute_class_weight("balanced", classes=np.arange(len(classes)), y=y_train)
        cw = {i: float(v) for i, v in enumerate(w)}

    weights = None if a.weights == "none" else a.weights
    model, base = build_model(a.backbone, len(classes), weights, a.dropout)
    loss = keras.losses.CategoricalCrossentropy()
    history = {}
    t0 = time.time()

    if base is None:   # from-scratch CNN
        model.compile(keras.optimizers.Adam(a.lr_scratch), loss, metrics=["accuracy"])
        h = model.fit(train_ds, validation_data=val_ds, epochs=a.epochs_scratch, class_weight=cw,
                      callbacks=callbacks(a.patience), verbose=2)
        history["scratch"] = h.history
    else:
        model.compile(keras.optimizers.Adam(a.lr_head), loss, metrics=["accuracy"])
        h = model.fit(train_ds, validation_data=val_ds, epochs=a.epochs_head, class_weight=cw,
                      callbacks=callbacks(a.patience), verbose=2)
        history["phase1_head"] = h.history
        if a.ft_layers > 0:
            unfreeze_last(base, a.ft_layers)
            model.compile(keras.optimizers.Adam(a.lr_ft), loss, metrics=["accuracy"])
            h = model.fit(train_ds, validation_data=val_ds, epochs=a.epochs_ft, class_weight=cw,
                          callbacks=callbacks(a.patience), verbose=2)
            history["phase2_finetune"] = h.history
    train_time = time.time() - t0

    res = {
        "config": {k: v for k, v in vars(a).items()},
        "classes": classes,
        "split_sizes": {k: int(len(v)) for k, v in parts.items()},
        "train_time_s": round(train_time, 1),
        "epochs_run": {k: len(v.get("loss", [])) for k, v in history.items()},
        "params_total": int(model.count_params()),
        "params_trainable_final": int(sum(np.prod(w.shape) for w in model.trainable_weights)),
    }
    pv = predict_variants(model, val_ds)
    pt = predict_variants(model, test_ds)
    res["val"] = {k: metrics(y_val, v, classes) for k, v in pv.items()}
    res["test"] = {k: metrics(y_test, v, classes) for k, v in pt.items()}
    np.savez_compressed(os.path.join(out, "test_predictions.npz"), y_true=y_test,
                        **{f"prob_{k}": v.astype(np.float16) for k, v in pt.items()})

    if a.export_tflite and a.backbone != "cnn":
        res["tflite"] = export_tflite(model, os.path.join(out, "tflite"), test_ds, y_test, classes, a.tflite_eval)
    if a.save_model:
        model.save(os.path.join(out, "model.keras"))
    with open(os.path.join(out, "history.json"), "w") as fh:
        json.dump(history, fh, default=float)
    with open(os.path.join(out, "metrics.json"), "w") as fh:
        json.dump(res, fh, indent=1)
    t = res["test"]
    print(f"[{a.protocol}] {run_name(a)}  test acc={t['plain']['accuracy']:.4f}  macroF1={t['plain']['macro_f1']:.4f}"
          f"  tta3 acc={t['tta3']['accuracy']:.4f}  ({train_time / 60:.1f} min)")


if __name__ == "__main__":
    main()
