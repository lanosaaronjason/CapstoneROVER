"""
tools/test_model.py — Try the detection model without the rover
================================================================
OFFLINE TOOL. Runs a model on still images through the SAME pipeline the
server uses during a mission (server/yolo.py + server/part_grouping.py),
so the saved pictures look exactly like the operator's live view:

    model -> yolo._raw_detections -> part_grouping.group_detections
          -> yolo._draw_groups

Usage (from IronScout/)
-----------------------
    python tools/test_model.py --source photo.jpg
    python tools/test_model.py --source some_folder/ --conf 0.3
    python tools/test_model.py --source photo.jpg --model best_person_old.pt
    python tools/test_model.py --benchmark 100            # speed only
    python tools/test_model.py --source photo.jpg --benchmark 100

Annotated images go to runs/test_model/. --conf defaults to what the server
uses for that model (0.25 for the body-part model, 0.4 for the person model).
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import cv2
import numpy as np

# Paths resolve from this file, not the current directory (see CLAUDE.md).
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))

import part_grouping as pg  # noqa: E402
import yolo                 # noqa: E402  (loads IronScout/best.pt, starts nothing)

OUT_DIR = ROOT / "runs" / "test_model"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
ROVER_FRAME = (640, 480)    # rover camera size (width, height)


def use_model(path: Path) -> None:
    """Point yolo.py's pipeline at another weights file.

    _raw_detections reads yolo.MODEL_NAMES / MODEL_MODE / PERSON_IDS, so
    they are set exactly the way yolo.py sets them at import."""
    from ultralytics import YOLO
    yolo.model = YOLO(str(path))
    yolo.MODEL_NAMES = dict(yolo.model.names)
    yolo.MODEL_MODE, yolo.PERSON_IDS = pg.model_mode(yolo.MODEL_NAMES)
    yolo.YOLO_AVAILABLE = True


def infer_kwargs(conf: float | None) -> dict:
    """The same arguments yolo_run() passes to the model."""
    if conf is None:
        conf = yolo.YOLO_CONF_PARTS if yolo.MODEL_MODE == "parts" else yolo.YOLO_CONF
    kwargs = {"conf": conf, "verbose": False}
    if yolo.MODEL_MODE == "person":
        kwargs["classes"] = yolo.PERSON_IDS
    return kwargs


def detect(frame, kwargs):
    """One pass of the server pipeline. Returns (groups, inference_ms)."""
    t0 = time.perf_counter()
    results = yolo.model(frame, **kwargs)
    ms = (time.perf_counter() - t0) * 1000
    groups = pg.group_detections(yolo._raw_detections(results), yolo.MODEL_MODE)
    return groups, ms


def list_images(source: Path) -> list[Path]:
    if source.is_dir():
        return sorted(p for p in source.iterdir() if p.suffix.lower() in IMAGE_EXTS)
    return [source]


def run_images(images: list[Path], kwargs: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for path in images:
        frame = cv2.imread(str(path))
        if frame is None:
            print(f"{path.name}: could not read, skipped")
            continue
        groups, ms = detect(frame, kwargs)
        out = OUT_DIR / path.name
        cv2.imwrite(str(out), yolo._draw_groups(frame, groups))
        print(f"{path.name}  ({frame.shape[1]}x{frame.shape[0]})  {ms:.1f} ms  "
              f"-> {len(groups)} result(s)")
        for g in groups:
            parts = ""
            if g["parts"]:
                parts = "  from " + ", ".join(f"{n} {c:.2f}" for n, c, _ in g["parts"])
            print(f"    {g['label']:<8} {g['category']:<7} {g['conf']:.2f}{parts}")
    print(f"Annotated images saved to {OUT_DIR}")


def benchmark(n: int, frame, kwargs: dict) -> None:
    frame = cv2.resize(frame, ROVER_FRAME)
    detect(frame, kwargs)                       # warm-up, not counted
    infer, total = [], []
    for _ in range(n):
        t0 = time.perf_counter()
        groups, ms = detect(frame, kwargs)
        yolo._draw_groups(frame, groups)
        total.append((time.perf_counter() - t0) * 1000)
        infer.append(ms)
    avg_i, avg_t = sum(infer) / n, sum(total) / n
    print(f"Benchmark: {n} runs on one {ROVER_FRAME[0]}x{ROVER_FRAME[1]} frame")
    print(f"  inference      avg {avg_i:.1f} ms  (min {min(infer):.1f}, "
          f"max {max(infer):.1f})  -> {1000 / avg_i:.1f} FPS")
    print(f"  + group + draw avg {avg_t:.1f} ms  -> {1000 / avg_t:.1f} FPS")
    cycle = avg_t + yolo.YOLO_INTERVAL * 1000
    print(f"  server loop (pipeline + {yolo.YOLO_INTERVAL * 1000:.0f} ms sleep) "
          f"~{cycle:.0f} ms per detection -> {1000 / cycle:.1f} detections/s")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    p.add_argument("--source", type=Path, help="image file or folder of images")
    p.add_argument("--model", type=Path, default=Path(yolo.MODEL_PATH),
                   help="weights file (default: IronScout/best.pt)")
    p.add_argument("--conf", type=float, default=None,
                   help="confidence threshold (default: same as the server)")
    p.add_argument("--benchmark", type=int, metavar="N", default=0,
                   help="time N inferences on one 640x480 frame")
    args = p.parse_args(argv)

    if args.source is None and not args.benchmark:
        p.error("give --source, --benchmark N, or both")
    if args.source is not None and not args.source.exists():
        p.error(f"--source not found: {args.source}")

    model_path = args.model if args.model.is_absolute() else Path.cwd() / args.model
    if model_path.resolve() != Path(yolo.MODEL_PATH).resolve() or not yolo.YOLO_AVAILABLE:
        if not model_path.exists():
            p.error(f"--model not found: {model_path}")
        use_model(model_path)

    kwargs = infer_kwargs(args.conf)
    print(f"Model: {model_path.name}  mode: {yolo.MODEL_MODE}  conf: {kwargs['conf']}  "
          f"classes: {', '.join(map(str, yolo.MODEL_NAMES.values()))}")

    images = list_images(args.source) if args.source else []
    if args.source is not None and not images:
        p.error(f"no images in {args.source}")
    if images:
        run_images(images, kwargs)

    if args.benchmark:
        frame = cv2.imread(str(images[0])) if images else None
        if frame is None:
            frame = np.full((ROVER_FRAME[1], ROVER_FRAME[0], 3), 90, np.uint8)
        benchmark(args.benchmark, frame, kwargs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
