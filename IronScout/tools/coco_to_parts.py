"""
tools/coco_to_parts.py — COCO keypoints to IronScout body-part boxes
=====================================================================
OFFLINE TOOL. Run on your laptop. Not part of the rover or server.

What it does
------------
COCO marks 17 dots on every person: shoulders, elbows, wrists, hips,
knees, ankles, and the head. This script turns those dots into the 5
boxes IronScout needs:

    torso  <- shoulders + hips
    arm    <- shoulder, elbow, wrist  (one box per side)
    leg    <- hip, knee, ankle        (one box per side)
    hand   <- a box around the wrist
    foot   <- a box around the ankle

The dots were placed by real people, so the boxes come out accurate
without anyone labeling anything.

Visible only
------------
COCO marks each dot as: not labeled (0), hidden (1), or visible (2).
This script uses ONLY the visible ones. That matches LABELING_RULES.md:
box what you can see, never guess where a hidden part would be.

Box sizes
---------
Dots are points, not shapes. A line from shoulder to wrist has no
thickness. So each box is padded by an amount scaled to the person's
size — a big person in front gets a thick arm box, a small person in
the distance gets a thin one.

The padding numbers are rough human proportions. Check the preview
images before you trust them.

Usage
-----
    # Start small: val2017 is a 1 GB download, train2017 is 18 GB
    python tools/coco_to_parts.py \\
        --ann  ml-data/coco/annotations/person_keypoints_val2017.json \\
        --imgs ml-data/coco/val2017 \\
        --out  ml-data/parts/val \\
        --preview 20

    # Then the big one, capped
    python tools/coco_to_parts.py \\
        --ann  ml-data/coco/annotations/person_keypoints_train2017.json \\
        --imgs ml-data/coco/train2017 \\
        --out  ml-data/parts/train \\
        --limit 12000
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections import Counter
from pathlib import Path

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Classes — must match tools/parts.yaml and server/part_grouping.py
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

TORSO, ARM, LEG, HAND, FOOT = 0, 1, 2, 3, 4
CLASS_NAMES = ("torso", "arm", "leg", "hand", "foot")

# COCO keypoint positions in the flat list
L_SHOULDER, R_SHOULDER = 5, 6
L_ELBOW,    R_ELBOW    = 7, 8
L_WRIST,    R_WRIST    = 9, 10
L_HIP,      R_HIP      = 11, 12
L_KNEE,     R_KNEE     = 13, 14
L_ANKLE,    R_ANKLE    = 15, 16

VISIBLE = 2          # COCO: 0 = not labeled, 1 = hidden, 2 = visible

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Box padding, as a fraction of the person's height
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Rough human proportions. Tune these if the preview images look wrong.

PAD_ARM   = 0.040    # half the thickness of an arm
PAD_LEG   = 0.055    # half the thickness of a leg
PAD_TORSO = 0.030    # small — shoulders and hips already span the torso
SIZE_HAND = 0.055    # half the width of a hand box
SIZE_FOOT = 0.065    # half the width of a foot box

MIN_BOX_PX = 14      # boxes smaller than this are dropped as unlearnable

# Skip people shorter than this in the image. Background crowds produce
# 20-pixel people whose parts are all unlearnable noise. The rover will
# never need to find a hand on someone that far away.
MIN_PERSON_PX = 60

# Skip images with more than this many labeled people. Crowded street
# scenes bury the image in overlapping boxes and teach the model little
# that matters for a rover looking at rubble.
MAX_PEOPLE_PER_IMAGE = 8


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Helpers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _points(kps: list[float], idxs) -> list[tuple[float, float]]:
    """Return the (x, y) of every VISIBLE keypoint among idxs."""
    out = []
    for i in idxs:
        x, y, v = kps[i * 3], kps[i * 3 + 1], kps[i * 3 + 2]
        if int(v) == VISIBLE:
            out.append((float(x), float(y)))
    return out


def _box_around(pts, pad, img_w, img_h):
    """Box wrapping the points, padded, clamped to the image."""
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x1 = max(0.0, min(xs) - pad)
    y1 = max(0.0, min(ys) - pad)
    x2 = min(float(img_w), max(xs) + pad)
    y2 = min(float(img_h), max(ys) + pad)
    if x2 - x1 < MIN_BOX_PX or y2 - y1 < MIN_BOX_PX:
        return None
    return (x1, y1, x2, y2)


def person_height(ann, kps, img_h) -> float:
    """How tall this person is, used to scale every padding amount.

    Prefers COCO's own bounding box. Falls back to the spread of the
    visible keypoints when the bbox is missing or degenerate.
    """
    bbox = ann.get("bbox")
    if bbox and bbox[3] > 1:
        return float(bbox[3])

    ys = [kps[i * 3 + 1] for i in range(17) if int(kps[i * 3 + 2]) == VISIBLE]
    if len(ys) >= 2:
        return max(float(max(ys) - min(ys)), 1.0)
    return float(img_h) * 0.25      # last resort, deliberately conservative


def parts_for_person(ann, img_w, img_h,
                     min_person_px: int = MIN_PERSON_PX) -> list[tuple[int, tuple]]:
    """Build every part box we can for one annotated person."""
    kps = ann.get("keypoints") or []
    if len(kps) < 51 or ann.get("iscrowd"):
        return []
    if ann.get("num_keypoints", 0) < 2:
        return []

    h = person_height(ann, kps, img_h)
    if h < min_person_px:
        return []
    boxes: list[tuple[int, tuple]] = []

    def add(cls_id, idxs, pad_frac, need=2):
        pts = _points(kps, idxs)
        if len(pts) < need:
            return
        box = _box_around(pts, h * pad_frac, img_w, img_h)
        if box:
            boxes.append((cls_id, box))

    # Torso — needs 3 of the 4 corners so a lone shoulder can't make one.
    torso_pts = _points(kps, (L_SHOULDER, R_SHOULDER, L_HIP, R_HIP))
    if len(torso_pts) >= 3:
        box = _box_around(torso_pts, h * PAD_TORSO, img_w, img_h)
        if box:
            boxes.append((TORSO, box))

    # Arms and legs — one box per side, needs 2 joints to define a limb.
    add(ARM, (L_SHOULDER, L_ELBOW, L_WRIST), PAD_ARM)
    add(ARM, (R_SHOULDER, R_ELBOW, R_WRIST), PAD_ARM)
    add(LEG, (L_HIP, L_KNEE, L_ANKLE),       PAD_LEG)
    add(LEG, (R_HIP, R_KNEE, R_ANKLE),       PAD_LEG)

    # Hands and feet — a square around the single joint.
    add(HAND, (L_WRIST,), SIZE_HAND, need=1)
    add(HAND, (R_WRIST,), SIZE_HAND, need=1)
    add(FOOT, (L_ANKLE,), SIZE_FOOT, need=1)
    add(FOOT, (R_ANKLE,), SIZE_FOOT, need=1)

    return boxes


def to_yolo_line(cls_id: int, box, img_w: int, img_h: int) -> str:
    """YOLO format: class, centre x, centre y, width, height — all 0 to 1."""
    x1, y1, x2, y2 = box
    cx = (x1 + x2) / 2 / img_w
    cy = (y1 + y2) / 2 / img_h
    w  = (x2 - x1) / img_w
    h  = (y2 - y1) / img_h
    return f"{cls_id} {cx:.6f} {cy:.6f} {w:.6f} {h:.6f}"


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Preview
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

PREVIEW_COLORS = {
    TORSO: (0, 220, 0),
    ARM:   (255, 160, 0),
    LEG:   (0, 160, 255),
    HAND:  (255, 0, 200),
    FOOT:  (0, 255, 255),
}


def draw_preview(src_img: Path, boxes, dst: Path) -> bool:
    """Draw the generated boxes on a copy of the image, for eyeballing."""
    try:
        import cv2
    except ImportError:
        return False

    img = cv2.imread(str(src_img))
    if img is None:
        return False

    for cls_id, (x1, y1, x2, y2) in boxes:
        color = PREVIEW_COLORS.get(cls_id, (200, 200, 200))
        cv2.rectangle(img, (int(x1), int(y1)), (int(x2), int(y2)), color, 2)
        cv2.putText(img, CLASS_NAMES[cls_id], (int(x1), max(12, int(y1) - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1)

    dst.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(dst), img)
    return True


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Main
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Turn COCO keypoints into IronScout body-part labels.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--ann", required=True, type=Path,
                   help="person_keypoints_*.json from COCO.")
    p.add_argument("--imgs", required=True, type=Path,
                   help="Folder holding the matching COCO images.")
    p.add_argument("--out", required=True, type=Path,
                   help="Output folder. images/ and labels/ go inside it.")
    p.add_argument("--limit", type=int, default=0,
                   help="Stop after this many images. 0 means all of them.")
    p.add_argument("--mode", choices=("copy", "symlink", "none"),
                   default="copy",
                   help="copy is safest on Windows. none writes labels only.")
    p.add_argument("--preview", type=int, default=0,
                   help="Also save this many images with the boxes drawn on.")
    p.add_argument("--min-person-px", type=int, default=MIN_PERSON_PX,
                   help="Ignore people shorter than this. Filters out "
                        "background crowds whose parts are unlearnably small.")
    p.add_argument("--max-people", type=int, default=MAX_PEOPLE_PER_IMAGE,
                   help="Skip images with more labeled people than this.")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    if not args.ann.is_file():
        sys.exit(f"Annotation file not found: {args.ann}")
    if not args.imgs.is_dir():
        sys.exit(f"Image folder not found: {args.imgs}")

    print(f"[convert] Reading {args.ann.name} — this takes a minute.")
    with args.ann.open(encoding="utf-8") as fh:
        coco = json.load(fh)

    images = {img["id"]: img for img in coco["images"]}

    # Group annotations by image so each image is written once.
    by_image: dict[int, list] = {}
    for ann in coco["annotations"]:
        by_image.setdefault(ann["image_id"], []).append(ann)

    img_dir = args.out / "images"
    lbl_dir = args.out / "labels"
    img_dir.mkdir(parents=True, exist_ok=True)
    lbl_dir.mkdir(parents=True, exist_ok=True)
    preview_dir = args.out / "preview"

    counts: Counter = Counter()
    n_written = 0
    n_preview = 0
    n_missing = 0
    n_crowded = 0

    for image_id, anns in by_image.items():
        if args.limit and n_written >= args.limit:
            break

        meta = images.get(image_id)
        if not meta:
            continue
        img_w, img_h = int(meta["width"]), int(meta["height"])

        if len(anns) > args.max_people:
            n_crowded += 1
            continue

        all_boxes = []
        for ann in anns:
            all_boxes.extend(
                parts_for_person(ann, img_w, img_h, args.min_person_px)
            )

        if not all_boxes:
            continue                       # no visible parts, nothing to learn

        src = args.imgs / meta["file_name"]
        if not src.is_file():
            n_missing += 1
            continue

        lines = [to_yolo_line(c, b, img_w, img_h) for c, b in all_boxes]
        (lbl_dir / f"{src.stem}.txt").write_text("\n".join(lines) + "\n",
                                                 encoding="utf-8")

        dst = img_dir / src.name
        if args.mode == "copy" and not dst.exists():
            shutil.copy2(src, dst)
        elif args.mode == "symlink" and not dst.exists():
            try:
                dst.symlink_to(src.resolve())
            except OSError:
                sys.exit("Symlinks are not allowed here. Re-run with --mode copy")

        if n_preview < args.preview:
            if draw_preview(src, all_boxes, preview_dir / src.name):
                n_preview += 1

        for cls_id, _ in all_boxes:
            counts[CLASS_NAMES[cls_id]] += 1
        n_written += 1

        if n_written % 500 == 0:
            print(f"[convert] {n_written} images")

    print(f"\n[convert] Done. {n_written} images written to {args.out}")
    if n_crowded:
        print(f"[convert] {n_crowded} crowded images skipped "
              f"(more than {args.max_people} people).")
    if n_missing:
        print(f"[convert] {n_missing} images listed in the JSON were "
              f"not found on disk — check --imgs points at the right folder.")
    print("\nBoxes created:")
    for name in CLASS_NAMES:
        print(f"  {name:<6} {counts[name]:>7}")
    if args.preview:
        print(f"\nPreview images: {preview_dir}")
        print("OPEN THESE AND LOOK AT THEM before you train on anything.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())