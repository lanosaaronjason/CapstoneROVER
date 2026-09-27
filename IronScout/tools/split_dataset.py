"""
tools/split_dataset.py — Split converted data into train/val folders
=====================================================================
OFFLINE TOOL. Run on your laptop.

coco_to_parts.py gives you one flat folder:

    parts/val/images/*.jpg
    parts/val/labels/*.txt

YOLO wants them split:

    dataset/images/train/  dataset/labels/train/
    dataset/images/val/    dataset/labels/val/

This does that split.

The split is deterministic — same seed gives the same result every
time, so you can re-run it without shuffling your results around.

Images and their label files always move together. An image in train
with its label in val would silently poison your accuracy number.

Usage
-----
    python tools/split_dataset.py \\
        --src ml-data/parts/val2 \\
        --dst ml-data/dataset \\
        --val-fraction 0.2
"""

from __future__ import annotations

import argparse
import random
import shutil
import sys
from pathlib import Path

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Split a converted dataset into YOLO train/val folders.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--src", required=True, type=Path,
                   help="Folder holding images/ and labels/ from the converter.")
    p.add_argument("--dst", required=True, type=Path,
                   help="Where the split dataset goes.")
    p.add_argument("--val-fraction", type=float, default=0.2,
                   help="Share of images held back for validation.")
    p.add_argument("--seed", type=int, default=42,
                   help="Change this only if you want a different split.")
    p.add_argument("--move", action="store_true",
                   help="Move instead of copy. Saves disk, but the source "
                        "folder is emptied. Copy is the safe default.")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    src_img = args.src / "images"
    src_lbl = args.src / "labels"
    if not src_img.is_dir() or not src_lbl.is_dir():
        sys.exit(f"Expected {src_img} and {src_lbl}. Run coco_to_parts.py first.")

    # Only keep images that actually have a label file. An image with no
    # label is treated by YOLO as "nothing here", which would teach the
    # model that people are not people.
    pairs = []
    orphans = 0
    for img in sorted(src_img.iterdir()):
        if img.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        lbl = src_lbl / f"{img.stem}.txt"
        if lbl.is_file():
            pairs.append((img, lbl))
        else:
            orphans += 1

    if not pairs:
        sys.exit("No image/label pairs found.")

    random.Random(args.seed).shuffle(pairs)
    n_val = max(1, int(len(pairs) * args.val_fraction))
    splits = {"val": pairs[:n_val], "train": pairs[n_val:]}

    move = shutil.move if args.move else shutil.copy2

    for split, items in splits.items():
        img_dir = args.dst / "images" / split
        lbl_dir = args.dst / "labels" / split
        img_dir.mkdir(parents=True, exist_ok=True)
        lbl_dir.mkdir(parents=True, exist_ok=True)

        for img, lbl in items:
            move(str(img), str(img_dir / img.name))
            move(str(lbl), str(lbl_dir / lbl.name))

        print(f"  {split:<5} {len(items):>6} images")

    if orphans:
        print(f"\n  {orphans} images had no label file and were skipped.")

    print(f"\nDone. Point parts.yaml's 'path' at: {args.dst.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())