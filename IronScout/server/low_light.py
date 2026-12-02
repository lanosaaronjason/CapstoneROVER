"""
low_light.py — brighten dark frames before YOLO and the live view
=================================================================
Same method as tools/brighten_for_labeling.py (the labeling helper used
offline): a gamma curve that lifts dark areas towards a target brightness,
then CLAHE for local contrast, both on the L (lightness) channel of LAB so
colours stay natural. Only frames whose average lightness is below
DARK_BELOW are changed; a bright frame is returned as the same object.

The recorder never calls this: recordings stay the raw camera picture.

Pure functions on numpy images, safe to call from several threads at once
(nothing is shared between calls).
"""

import math

import cv2
import numpy as np

DARK_BELOW = 90        # average lightness (0-255) below which a frame is brightened
TARGET     = 0.45      # lightness the gamma step aims for (0-1)
CLAHE_CLIP = 2.0
CLAHE_GRID = (8, 8)

# The darkness check runs on every live frame, enhancement on or not.
# The average of a 1/4-size copy is within a fraction of a level of the
# full-size one and costs ~1/16 of the work.
_CHECK_SCALE = 0.25

_IDS = np.arange(256, dtype=np.float32) / 255.0


def brightness(img):
    """Average lightness (LAB L), 0-255, measured on a small copy."""
    small = cv2.resize(img, None, fx=_CHECK_SCALE, fy=_CHECK_SCALE,
                       interpolation=cv2.INTER_AREA)
    return float(cv2.cvtColor(small, cv2.COLOR_BGR2LAB)[:, :, 0].mean())


def is_dark(img):
    return brightness(img) < DARK_BELOW


def brighten(img):
    """Lift dark areas (gamma), then boost local contrast (CLAHE).
    Returns a new image of the same size and type."""
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)

    # Gamma chosen so the frame's mean lands near TARGET. Clamped to
    # [0.25, 1]: never darkens, and a near-black frame is not stretched
    # into pure noise.
    mean = max(float(l.mean()) / 255.0, 1e-3)
    gamma = min(1.0, max(0.25, math.log(TARGET) / math.log(mean)))
    lut = np.clip(np.power(_IDS, gamma) * 255.0, 0, 255).astype(np.uint8)
    l = cv2.LUT(l, lut)

    # A CLAHE object per call: OpenCV does not promise that one object can
    # be applied from two threads at once (YOLO and the feed both call this).
    l = cv2.createCLAHE(clipLimit=CLAHE_CLIP, tileGridSize=CLAHE_GRID).apply(l)
    return cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)


def maybe_enhance(img):
    """(image, enhanced). A bright frame comes back unchanged (same object)."""
    if img is None or not is_dark(img):
        return img, False
    return brighten(img), True
