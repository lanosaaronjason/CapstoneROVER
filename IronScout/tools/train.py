"""
tools/train.py — Phase 4 training run
======================================
OFFLINE TOOL. Run on your laptop (or Colab).

This is the SMOKE TEST, not the final model. The point is to find out
whether the 5-class approach works at all, before anyone spends a
weekend recording footage.

It picks settings based on whether you have a GPU, because CPU training
needs smaller images and fewer epochs to finish in a sane amount of time.

Usage
-----
    python tools/train.py                      # auto-detect
    python tools/train.py --epochs 50          # override
    python tools/train.py --device cpu         # force CPU
"""

from __future__ import annotations

import argparse
from pathlib import Path


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Train the IronScout 5-class body-part model.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--data", type=Path, default=Path("tools/parts.yaml"))
    p.add_argument("--model", default="yolo11n.pt",
                   help="Always start from the COCO-pretrained nano model. "
                        "It already knows what people look like.")
    p.add_argument("--epochs", type=int, default=0,
                   help="0 means pick automatically based on hardware.")
    p.add_argument("--imgsz", type=int, default=0,
                   help="0 means pick automatically. 640 on GPU, 416 on CPU.")
    p.add_argument("--batch", type=int, default=0, help="0 means automatic.")
    p.add_argument("--device", default=None,
                   help="'cpu', '0' for first GPU, or leave blank to detect.")
    p.add_argument("--name", default="phase4",
                   help="Run name. Output lands in runs/detect/<name>/")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    try:
        import torch
        from ultralytics import YOLO
    except ImportError:
        raise SystemExit("Run: python -m pip install ultralytics")

    has_gpu = torch.cuda.is_available()
    device = args.device or ("0" if has_gpu else "cpu")
    on_cpu = str(device) == "cpu"

    # CPU training is roughly 30x slower, so it gets smaller images and
    # fewer epochs. A smoke test that takes 20 hours is not a smoke test.
    epochs = args.epochs or (100 if not on_cpu else 30)
    imgsz  = args.imgsz  or (640 if not on_cpu else 416)
    batch  = args.batch  or (16  if not on_cpu else 4)

    print("=" * 58)
    print(f"  Device     : {device}" + ("  (no GPU found)" if on_cpu else ""))
    print(f"  Epochs     : {epochs}")
    print(f"  Image size : {imgsz}")
    print(f"  Batch      : {batch}")
    print("=" * 58)
    if on_cpu:
        print("  CPU training is slow. Expect several hours.")
        print("  Google Colab gives you a free GPU and finishes in ~20 min.")
        print("=" * 58)

    if not args.data.is_file():
        raise SystemExit(f"Config not found: {args.data}")

    model = YOLO(args.model)
    model.train(
        data=str(args.data),
        epochs=epochs,
        imgsz=imgsz,
        batch=batch,
        device=device,
        name=args.name,

        # Stop early if it plateaus — saves hours on a CPU run.
        patience=15,

        # Keep only the best and last weights. Saving every epoch fills
        # the disk fast and you never look at the middle ones.
        save_period=-1,

        # 2 workers is right for an 8 GB machine. More causes RAM
        # pressure and the whole run dies partway through.
        workers=2,

        # Mosaic glues 4 images together, which invents body parts in
        # impossible positions. Turned down for part detection.
        mosaic=0.5,

        # People are not mirror-symmetric in useful ways here, but left
        # and right share a class, so flipping is safe and free.
        fliplr=0.5,
        flipud=0.0,
    )

    best = Path("runs/detect") / args.name / "weights" / "best.pt"
    print(f"\nDone. Model: {best}")
    print("Check runs/detect/%s/results.png for the training curves." % args.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())