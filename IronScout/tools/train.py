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
import tempfile
from pathlib import Path

# Defaults resolve from this file, not the current directory: the old
# Path("tools/parts.yaml") only worked when run from inside IronScout/.
TOOLS_DIR = Path(__file__).resolve().parent


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Train the IronScout 5-class body-part model.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--data", type=Path, default=TOOLS_DIR / "parts.yaml")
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
    data_yaml = resolve_dataset_yaml(args.data)

    model = YOLO(args.model)
    model.train(
        data=str(data_yaml),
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

    # Ask the trainer where it actually saved, rather than assuming
    # runs/detect/<name>: Ultralytics adds a suffix (phase42, phase43 …)
    # when the name is taken, and the folder is relative to wherever this
    # was launched from.
    save_dir = Path(model.trainer.save_dir)
    print(f"\nDone. Model: {save_dir / 'weights' / 'best.pt'}")
    print(f"Check {save_dir / 'results.png'} for the training curves.")
    return 0


def resolve_dataset_yaml(yaml_path: Path) -> Path:
    """Return a dataset yaml whose `path` is absolute.

    parts.yaml keeps `path` relative to itself so the project works on any
    machine. Ultralytics would resolve that against the CURRENT directory
    (or its own datasets folder), not the yaml's, so a relative path is
    rewritten here into a temporary copy. An absolute path is used as is.
    """
    import yaml   # PyYAML — always installed with ultralytics

    yaml_path = yaml_path.resolve()
    cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    dataset = Path(str(cfg.get("path", "")))
    if not dataset.is_absolute():
        dataset = (yaml_path.parent / dataset).resolve()
    if not dataset.is_dir():
        raise SystemExit(f"Dataset folder not found: {dataset}\n"
                         f"(from 'path' in {yaml_path})")
    if str(dataset) == str(cfg.get("path")):
        return yaml_path
    cfg["path"] = dataset.as_posix()
    tmp = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8")
    with tmp:
        yaml.safe_dump(cfg, tmp, sort_keys=False)
    print(f"  Dataset    : {dataset}")
    return Path(tmp.name)


if __name__ == "__main__":
    raise SystemExit(main())