"""Tests for pipeline.pio_dataset and Master Colab Trainer PIO integration."""

import json
import tempfile
import unittest
from pathlib import Path

import yaml

from pipeline.pio_dataset import (
    PIO_ZENODO_RECORD_ID,
    merge_yolo_datasets,
    remap_yolo_label_file,
)


def _make_dummy_image(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff\xe0dummyjpg")


class TestPioDataset(unittest.TestCase):
    def test_remap_yolo_label_file_forces_single_class_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "src.txt"
            dst = tmp_path / "dst.txt"
            src.write_text(
                "2 0.5 0.5 0.2 0.3\n"
                "1 0.25 0.75 0.1 0.15\n"
                "bad line\n",
                encoding="utf-8",
            )
            count = remap_yolo_label_file(src, dst, target_class_id=0)
            self.assertEqual(count, 2)
            lines = dst.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0].startswith("0 0.500000 0.500000 0.200000 0.300000"))
            self.assertTrue(lines[1].startswith("0 0.250000 0.750000 0.100000 0.150000"))

    def test_merge_yolo_datasets_unsplit_pio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary = root / "ChickenDet"
            pio = root / "PIO"
            out = root / "ChickenDet_Mixed"

            # Primary Train & Validation
            _make_dummy_image(primary / "images" / "Train" / "cage_01.jpg")
            (primary / "labels" / "Train").mkdir(parents=True, exist_ok=True)
            (primary / "labels" / "Train" / "cage_01.txt").write_text(
                "0 0.5 0.5 0.2 0.2\n", encoding="utf-8"
            )
            _make_dummy_image(primary / "images" / "Validation" / "cage_val_01.jpg")
            (primary / "labels" / "Validation").mkdir(parents=True, exist_ok=True)
            (primary / "labels" / "Validation" / "cage_val_01.txt").write_text(
                "0 0.3 0.4 0.1 0.1\n", encoding="utf-8"
            )

            # Flat PIO dataset with non-zero class IDs
            for i in range(5):
                stem = f"pio_img_{i}"
                _make_dummy_image(pio / "images" / f"{stem}.jpg")
                (pio / "labels").mkdir(parents=True, exist_ok=True)
                (pio / "labels" / f"{stem}.txt").write_text(
                    "1 0.4 0.4 0.15 0.2\n1 0.7 0.7 0.1 0.1\n", encoding="utf-8"
                )

            stats = merge_yolo_datasets(primary, pio, out, pio_train_ratio=0.8, seed=42)
            self.assertEqual(stats["primary_train_images"], 1)
            self.assertEqual(stats["primary_val_images"], 1)
            self.assertEqual(stats["pio_train_images"], 4)
            self.assertEqual(stats["pio_val_images"], 1)
            self.assertEqual(stats["total_boxes"], 12)

            cfg = yaml.safe_load(Path(stats["data_yaml"]).read_text(encoding="utf-8"))
            self.assertEqual(cfg["nc"], 1)
            self.assertEqual(cfg["names"], ["chicken"])

            # Verify remapped PIO label in Train starts with class 0
            pio_lbls = list((out / "labels" / "Train").glob("pio_*.txt"))
            self.assertEqual(len(pio_lbls), 4)
            for lbl in pio_lbls:
                for line in lbl.read_text(encoding="utf-8").splitlines():
                    self.assertTrue(line.startswith("0 "))

    def test_merge_yolo_datasets_presplit_pio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary = root / "ChickenDet"
            pio = root / "PIO"
            out = root / "ChickenDet_Mixed"

            _make_dummy_image(primary / "images" / "Train" / "c1.jpg")
            (primary / "labels" / "Train").mkdir(parents=True, exist_ok=True)
            (primary / "labels" / "Train" / "c1.txt").write_text("0 0.5 0.5 0.1 0.1\n", encoding="utf-8")

            _make_dummy_image(pio / "train" / "images" / "p_tr.jpg")
            (pio / "train" / "labels").mkdir(parents=True, exist_ok=True)
            (pio / "train" / "labels" / "p_tr.txt").write_text("3 0.2 0.2 0.1 0.1\n", encoding="utf-8")

            _make_dummy_image(pio / "val" / "images" / "p_va.jpg")
            (pio / "val" / "labels").mkdir(parents=True, exist_ok=True)
            (pio / "val" / "labels" / "p_va.txt").write_text("3 0.8 0.8 0.1 0.1\n", encoding="utf-8")

            stats = merge_yolo_datasets(primary, pio, out)
            self.assertEqual(stats["total_train_images"], 2)
            self.assertEqual(stats["total_val_images"], 1)
            self.assertEqual(stats["total_boxes"], 3)

    def test_master_colab_notebook_has_pio_mix_and_yolo26n_recipe(self) -> None:
        nb_path = Path(__file__).resolve().parents[1] / "PoultrySense_Master_Colab_Trainer.ipynb"
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        cell6 = "".join(nb["cells"][6]["source"])
        cell8 = "".join(nb["cells"][8]["source"])

        self.assertIn("USE_PIO_MIX = True", cell6)
        self.assertIn(PIO_ZENODO_RECORD_ID, cell6)
        self.assertIn("yolo26n.pt", cell8)
        self.assertIn("imgsz=640", cell8)
        self.assertIn("optimizer='AdamW'", cell8)
        self.assertIn("lr0=0.002", cell8)
        self.assertIn("patience=20", cell8)


if __name__ == "__main__":
    unittest.main()
