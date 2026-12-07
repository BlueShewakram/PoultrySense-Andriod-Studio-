"""Helpers for downloading and mixing the public PIO poultry dataset (Zenodo 16686320).

Reference dataset:
    PIO (1,487 images, 327,289 chicken instances, single class) on Zenodo record 16686320.
    Used alongside PoultrySense's local/cage dataset when retraining the lightweight
    YOLO26n detector in Colab.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import yaml

PIO_ZENODO_RECORD_ID = "16686320"
PIO_ZENODO_API_URL = f"https://zenodo.org/api/records/{PIO_ZENODO_RECORD_ID}"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def remap_yolo_label_file(
    src_label: Path,
    dst_label: Path,
    target_class_id: int = 0,
) -> int:
    """Copy a YOLO label file while remapping all valid class IDs to ``target_class_id``.

    Returns the number of bounding box lines written.
    """
    dst_label.parent.mkdir(parents=True, exist_ok=True)
    if not src_label.exists():
        dst_label.write_text("", encoding="utf-8")
        return 0

    remapped_lines: List[str] = []
    for raw_line in src_label.read_text(encoding="utf-8").splitlines():
        parts = raw_line.strip().split()
        if len(parts) < 5:
            continue
        coords = parts[1:5]
        try:
            vals = [float(v) for v in coords]
        except ValueError:
            continue
        if any(v < 0.0 or v > 1.0 for v in vals):
            vals = [max(0.0, min(1.0, v)) for v in vals]
        remapped_lines.append(
            f"{target_class_id} {vals[0]:.6f} {vals[1]:.6f} {vals[2]:.6f} {vals[3]:.6f}"
        )

    dst_label.write_text(
        "\n".join(remapped_lines) + ("\n" if remapped_lines else ""),
        encoding="utf-8",
    )
    return len(remapped_lines)


def _iter_images(images_dir: Path) -> List[Path]:
    if not images_dir.exists():
        return []
    return sorted(
        p
        for p in images_dir.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    )


def _copy_split_pairs(
    image_paths: Iterable[Path],
    labels_dir: Path,
    dst_images_dir: Path,
    dst_labels_dir: Path,
    prefix: str = "",
) -> Tuple[int, int]:
    dst_images_dir.mkdir(parents=True, exist_ok=True)
    dst_labels_dir.mkdir(parents=True, exist_ok=True)

    image_count = 0
    box_count = 0
    for img_path in image_paths:
        out_stem = f"{prefix}{img_path.stem}" if prefix else img_path.stem
        dst_img = dst_images_dir / f"{out_stem}{img_path.suffix.lower()}"
        dst_lbl = dst_labels_dir / f"{out_stem}.txt"
        shutil.copy2(img_path, dst_img)
        src_lbl = labels_dir / f"{img_path.stem}.txt"
        box_count += remap_yolo_label_file(src_lbl, dst_lbl, target_class_id=0)
        image_count += 1
    return image_count, box_count


def _discover_pio_splits(
    pio_root: Path,
    pio_train_ratio: float = 0.8,
    seed: int = 42,
) -> Tuple[List[Tuple[Path, Path]], List[Tuple[Path, Path]]]:
    """Locate train and val (image, label_dir) pairs inside an extracted PIO directory."""
    # Layout A: pio_root/images/{train,val} + pio_root/labels/{train,val}
    for train_name, val_name in [("train", "val"), ("Train", "Validation")]:
        tr_img = pio_root / "images" / train_name
        va_img = pio_root / "images" / val_name
        if tr_img.exists():
            tr_lbl = pio_root / "labels" / train_name
            va_lbl = pio_root / "labels" / val_name
            return (
                [(p, tr_lbl) for p in _iter_images(tr_img)],
                [(p, va_lbl) for p in _iter_images(va_img)],
            )

    # Layout B: pio_root/{train,val}/{images,labels}
    for train_name, val_name in [("train", "val"), ("train", "valid")]:
        tr_img = pio_root / train_name / "images"
        va_img = pio_root / val_name / "images"
        if tr_img.exists():
            tr_lbl = pio_root / train_name / "labels"
            va_lbl = pio_root / val_name / "labels"
            return (
                [(p, tr_lbl) for p in _iter_images(tr_img)],
                [(p, va_lbl) for p in _iter_images(va_img)],
            )

    # Layout C: flat pio_root/images + pio_root/labels (or files directly in pio_root)
    flat_img_dir = pio_root / "images" if (pio_root / "images").exists() else pio_root
    flat_lbl_dir = pio_root / "labels" if (pio_root / "labels").exists() else pio_root
    all_imgs = _iter_images(flat_img_dir)
    if not all_imgs:
        # Check one level deeper in case zip extracted into a single subfolder
        for child in sorted(pio_root.iterdir()):
            if child.is_dir():
                tr, va = _discover_pio_splits(child, pio_train_ratio=pio_train_ratio, seed=seed)
                if tr or va:
                    return tr, va
        return [], []

    rng = random.Random(seed)
    shuffled = list(all_imgs)
    rng.shuffle(shuffled)
    split_idx = max(1, int(len(shuffled) * pio_train_ratio)) if len(shuffled) > 1 else len(shuffled)
    return (
        [(p, flat_lbl_dir) for p in shuffled[:split_idx]],
        [(p, flat_lbl_dir) for p in shuffled[split_idx:]],
    )


def merge_yolo_datasets(
    primary_dir: str | os.PathLike,
    pio_dir: str | os.PathLike,
    output_dir: str | os.PathLike,
    pio_train_ratio: float = 0.8,
    seed: int = 42,
) -> Dict[str, object]:
    """Merge primary ChickenDet YOLO dataset with PIO into a single-class ``chicken`` dataset.

    Writes ``output_dir/data.yaml`` with ``nc: 1`` and ``names: ['chicken']``.
    """
    primary_root = Path(primary_dir)
    pio_root = Path(pio_dir)
    out_root = Path(output_dir)

    out_train_img = out_root / "images" / "Train"
    out_train_lbl = out_root / "labels" / "Train"
    out_val_img = out_root / "images" / "Validation"
    out_val_lbl = out_root / "labels" / "Validation"

    p_tr_count, p_tr_boxes = _copy_split_pairs(
        _iter_images(primary_root / "images" / "Train"),
        primary_root / "labels" / "Train",
        out_train_img,
        out_train_lbl,
    )
    p_va_count, p_va_boxes = _copy_split_pairs(
        _iter_images(primary_root / "images" / "Validation"),
        primary_root / "labels" / "Validation",
        out_val_img,
        out_val_lbl,
    )

    pio_tr_pairs, pio_va_pairs = _discover_pio_splits(
        pio_root, pio_train_ratio=pio_train_ratio, seed=seed
    )

    pio_tr_count = 0
    pio_tr_boxes = 0
    for img_path, lbl_dir in pio_tr_pairs:
        c, b = _copy_split_pairs(
            [img_path], lbl_dir, out_train_img, out_train_lbl, prefix="pio_"
        )
        pio_tr_count += c
        pio_tr_boxes += b

    pio_va_count = 0
    pio_va_boxes = 0
    for img_path, lbl_dir in pio_va_pairs:
        c, b = _copy_split_pairs(
            [img_path], lbl_dir, out_val_img, out_val_lbl, prefix="pio_"
        )
        pio_va_count += c
        pio_va_boxes += b

    data_yaml = out_root / "data.yaml"
    data_config = {
        "path": str(out_root),
        "train": "images/Train",
        "val": "images/Validation",
        "nc": 1,
        "names": ["chicken"],
    }
    test_dir = primary_root / "images" / "Test"
    if test_dir.exists() and _iter_images(test_dir):
        _copy_split_pairs(
            _iter_images(test_dir),
            primary_root / "labels" / "Test",
            out_root / "images" / "Test",
            out_root / "labels" / "Test",
        )
        data_config["test"] = "images/Test"

    data_yaml.write_text(yaml.safe_dump(data_config, sort_keys=False), encoding="utf-8")

    return {
        "data_yaml": str(data_yaml),
        "primary_train_images": p_tr_count,
        "primary_val_images": p_va_count,
        "pio_train_images": pio_tr_count,
        "pio_val_images": pio_va_count,
        "total_train_images": p_tr_count + pio_tr_count,
        "total_val_images": p_va_count + pio_va_count,
        "total_boxes": p_tr_boxes + p_va_boxes + pio_tr_boxes + pio_va_boxes,
    }


def download_and_extract_pio(
    dest_dir: str | os.PathLike,
    record_id: str = PIO_ZENODO_RECORD_ID,
    timeout: int = 60,
) -> Optional[Path]:
    """Download and extract the PIO dataset from Zenodo into ``dest_dir``.

    Returns the extracted directory path, or ``None`` if no zip archive was found.
    """
    dest_path = Path(dest_dir)
    dest_path.mkdir(parents=True, exist_ok=True)

    api_url = f"https://zenodo.org/api/records/{record_id}"
    req = urllib.request.Request(api_url, headers={"User-Agent": "PoultrySense-Trainer/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        record = json.loads(resp.read().decode("utf-8"))

    files = record.get("files", [])
    zip_files = [f for f in files if str(f.get("key", "")).lower().endswith(".zip")]
    if not zip_files:
        return None

    for fmeta in zip_files:
        key = fmeta["key"]
        url = fmeta["links"]["self"]
        archive_path = dest_path / key
        if not archive_path.exists():
            urllib.request.urlretrieve(url, archive_path)
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(dest_path)

    return dest_path
