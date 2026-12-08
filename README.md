# Waste classification on a deduplicated multi-source corpus

Code, fixed data splits and per-run results for the paper

> B. Calafeteanu, P.-Ș. Popescu. *Transfer Learning Strategies for On-Device Waste Classification: A Systematic Evaluation on a Deduplicated Multi-Source Image Corpus.* Submitted to *Electronics* (MDPI), 2026.

The images themselves are not stored here. `get_data.py` downloads them from a fixed commit of this repository (`training/garbage_classification`) and checks every file against the manifest.

## Contents

| Path | Purpose |
|---|---|
| `get_data.py` | downloads the image folder (commit `d6f0c20`) and verifies every file's MD5 against `data_splits/manifest.csv` |
| `dedup.py` | MD5 and perceptual hashing, duplicate groups, deduplicated corpus, fixed splits |
| `train.py` | trains and evaluates **one** configuration (test metrics, TTA, optional TFLite export) |
| `run_all.py` | runs the experiment plan in three tiers; finished runs are skipped, so it can be restarted |
| `run_comparisons.py` | comparison runs on two single-source datasets, as used by published studies |
| `make_tables.py` | collects the results and writes the LaTeX tables, the confusion matrix and the McNemar tests |
| `bench_android.sh` | optional: on-device latency of the `.tflite` files with the official `benchmark_model` tool |
| `data_splits/manifest.csv` | one row per raw image (43,479): path, label, source, MD5, pHash (64/256-bit), size, duplicate group, `dedup_status`, `split_clean`, `split_leaky` |
| `data_splits/dedup_stats.json`, `per_class.csv` | corpus-level and per-class deduplication counts |
| `data_splits/near_pairs.csv` | every linked near-duplicate pair with its two Hamming distances |
| `data_splits/trashnet_md5.csv` | MD5 of every TrashNet image, used to attribute those files to TrashNet |
| `data_splits/comparison_stats.json` | split sizes and within-dataset duplicate rates of the comparison datasets |
| `results/{clean,leaky}/<run>/` | the 52 runs of the paper: `metrics.json`, `history.json`, `test_predictions.npz` |
| `results_cmp/{abla12,gd}/clean/<run>/` | the 16 comparison runs, same files |

Run folders are named `<backbone>_aug<0|1>_cw<0|1>_ft<0|40>_s<seed>`; `ft0` is a frozen backbone, `ft40` fine-tunes the last 40 layers.

## Deduplication in short

The corpus merges four public datasets (Garbage Classification, 12 classes: 15,515 files; the Garbage Dataset (GD): 17,937; Recyclable and Household Waste: 7,500 after class mapping; TrashNet: 2,527), mapped to ten classes: battery, biological, cardboard, clothes, glass, metal, paper, plastic, shoes, trash. TrashNet is almost entirely contained in the first two: 2,526 of its 2,527 files have a byte-identical copy in Garbage Classification or GD, and it adds a single picture to the deduplicated corpus. Its files were added under random (uuid) names, like the Recyclable and Household Waste images, so `dedup.py` recognises them by their MD5 (`data_splits/trashnet_md5.csv`, computed from `data/dataset-resized.zip` of github.com/garythung/trashnet).

- 43,479 raw images; 25,369 are byte-unique, so 18,110 (41.7%) are exact copies of another image.
- Two images are linked if they are byte-identical, or if their 64-bit pHash distance is ≤ 8 **and** their 256-bit pHash distance is ≤ 32. Linked images form groups, and one image per group is kept (the largest resolution).
- Removed: 17,535 exact copies, 2,516 near-duplicates, and 21 images in 5 groups whose members carry different labels.
- **23,407 unique images remain**: train 16,384 / validation 3,511 / test 3,512 (stratified 70/15/15, seed 42), column `split_clean`.
- `split_leaky` is a 70/15/15 image-level split of the raw corpus, the common practice in the literature. It is used only to measure score inflation: 56.9% of its test images have a byte-identical copy in its training set (62.5% including near-duplicates).

`dedup_status` takes the values `kept`, `exact_copy_removed`, `near_duplicate_removed` and `conflict_excluded`.

## Reproduce the paper's tables (no GPU needed)

The included results are enough to regenerate every results table:

```bash
pip install numpy pandas scipy scikit-learn matplotlib
python make_tables.py --results results --splits data_splits --out paper_tables \
       --selected mobilenetv3large --cmp-results results_cmp
```

`paper_tables/stats.txt` holds the McNemar tests of the deployed model (MobileNetV3-Large) against the other backbones.

## Re-run the experiments

### Installation

TensorFlow ≥ 2.16 with Keras 3. On Windows, use WSL2 (Ubuntu), since native Windows has no GPU support after TensorFlow 2.10.

```bash
python3 -m venv ~/tf && source ~/tf/bin/activate
pip install --upgrade pip
pip install "tensorflow[and-cuda]"          # Linux / WSL2 with an NVIDIA GPU
pip install -r requirements.txt
python -c "import tensorflow as tf; print(tf.__version__, tf.config.list_physical_devices('GPU'))"
```

Under WSL2, work inside the Linux file system (`~`), not under `/mnt/c/...`: reading tens of thousands of images from the Windows disk is very slow.

### Data

The images are downloaded on the first run of `run_all.py` or `train.py` (sparse git checkout of the fixed commit, about 1.5 GB, into `data/HartaEcologica/training/garbage_classification`) and verified against the manifest. To download them separately: `python get_data.py`. If you already have the folder, pass `--data-root <folder>`; it is verified the same way, so do not rename or move files. ImageNet weights are downloaded by Keras on first use. Plan for about 10 GB more for the decoded-image cache (`cache/`).

To recompute the deduplication from scratch and compare it with the published manifest:

```bash
python dedup.py --data-root data/HartaEcologica/training/garbage_classification --out data_check
```

### Experiment plan

```bash
python run_all.py --tier 1 --dry-run    # list the runs without starting them
python run_all.py --tier 1              # 22 runs, all configurations with seed 42
python run_all.py --tier 2              # 14 runs, seeds 1 and 2 for the main comparison and the leakage runs
python run_all.py --tier 3              # 16 runs, seeds 1 and 2 for the MobileNetV2 ablation and the CNN
```

On an NVIDIA RTX 4060 Laptop GPU, one run took between 2.6 and 51.3 minutes under the clean protocol. If the GPU runs out of memory, add `--extra "--mixed-precision"` to **all** runs. If a run is interrupted during its first epoch, delete `cache/` before restarting.

A single configuration can also be trained directly, for example:

```bash
python train.py --backbone mobilenetv3large --aug 1 --class-weights 1 --ft-layers 40 --seed 42 \
                --export-tflite --tflite-eval
```

### Comparison runs

```bash
python run_comparisons.py                              # Garbage Classification, 12 classes (from the corpus above)
python run_comparisons.py --gd-dir <unzipped GD>       # + the official Garbage Dataset release
```

The twelve-class dataset is taken from the downloaded corpus. For GD, download the official release from Kaggle (`sumn2u/garbage-classification-v2`), unzip it and point `--gd-dir` at its `Standardized_256` folder, the version used in the paper (the script takes the first folder it finds that holds the ten class folders). Both use a stratified 80/10/10 split (seed 42). The script writes `data_splits/manifest_cmp_<name>.csv` and keeps its outputs in `results_cmp/` and `cache_cmp/`, apart from the main experiments.

## Training protocol

- Input: EXIF orientation applied, transparency composited on white, square centre crop, resized to 224 × 224. The backbone's own preprocessing is part of the model, which therefore takes **RGB pixel values in [0, 255]**.
- Head: global average pooling, Dense(256, ReLU), Dropout(0.4), Dense(10, softmax).
- Phase 1: frozen backbone, Adam 1e-3, ≤ 15 epochs. Phase 2 (fine-tuning): last 40 layers unfrozen, batch normalisation kept frozen, Adam 1e-4, ≤ 25 epochs. Early stopping on validation loss (patience 5, best weights restored); learning rate × 0.3 after 2 epochs without improvement.
- Augmentation (training images only): horizontal flip, rotation ±25°, translation 15%, zoom 20%, shear 0.1. Class weights: scikit-learn `balanced`.
- From-scratch baseline: three convolution and pooling blocks, Dense 128 and 64, ≤ 40 epochs (defined in `train.py`).
- The validation split is used only for early stopping, learning-rate scheduling and choosing the weights; the test split is evaluated once.
- Test metrics: accuracy, macro precision, recall and F1, per-class scores and the confusion matrix, each without TTA, with TTA2 (original + flip) and with TTA3 (original + 90° rotation + flip). Coverage and accuracy at the application's 0.55 confidence threshold are also reported.
- TensorFlow Lite export in float32, float16 and dynamic-range int8, with file size, test accuracy after conversion and host-CPU latency.

## Using the exported model

The deployed model is MobileNetV3-Large (augmentation, class weights, fine-tuning, seed 42), exported as float16 TensorFlow Lite (6.3 MB). It expects a 224 × 224 RGB image with values in [0, 255]: centre-crop and resize as above, and do **not** divide by 255. Class order: battery, biological, cardboard, clothes, glass, metal, paper, plastic, shoes, trash.

## Citation

If you use the manifest or the code, please cite the paper above (the reference will be updated after publication).
