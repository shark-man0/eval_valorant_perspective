"""Pixel features of the two lower-left HUD regions that differ between camera roles."""

from __future__ import annotations

import cv2
import numpy as np
from numpy.typing import NDArray

# Normalised (x1, y1, x2, y2) on a 1920x1080 frame.
REGIONS = (
    (32 / 1920, 794 / 1080, 107 / 1920, 877 / 1080),
    (108 / 1920, 821 / 1080, 300 / 1920, 888 / 1080),
)
FEATURE_SIZE = 1280  # two regions of 16x32 pixels and 4x4 cells of 8 orientation bins


def camera_features(image: NDArray[np.uint8]) -> NDArray[np.float64]:
    """Contrast-normalised thumbnails and gradient histograms, from this image alone."""
    result: list[float] = []
    height, width = image.shape[:2]
    for region in REGIONS:
        left, top = round(region[0] * width), round(region[1] * height)
        right, bottom = round(region[2] * width), round(region[3] * height)
        gray = cv2.cvtColor(image[top:bottom, left:right], cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, (32, 16), interpolation=cv2.INTER_AREA).astype(np.float64)
        normalized = np.clip((small - small.mean()) / max(float(small.std()), 8), -3, 3)
        result.extend((normalized.reshape(-1) / np.sqrt(512)).tolist())
        gx = cv2.Sobel(normalized, cv2.CV_64F, 1, 0)
        gy = cv2.Sobel(normalized, cv2.CV_64F, 0, 1)
        angle = np.mod(np.arctan2(gy, gx), 2 * np.pi)
        magnitude = np.hypot(gx, gy)
        for y in range(0, 16, 4):
            for x in range(0, 32, 8):
                histogram = np.histogram(
                    angle[y : y + 4, x : x + 8],
                    bins=np.linspace(0, 2 * np.pi, 9),
                    weights=magnitude[y : y + 4, x : x + 8],
                )[0]
                result.extend((histogram / max(float(np.linalg.norm(histogram)), 1)).tolist())
    return np.asarray(result, dtype=np.float64)
