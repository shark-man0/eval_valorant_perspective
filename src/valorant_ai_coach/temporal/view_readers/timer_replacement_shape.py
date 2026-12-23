"""Shape of the single red mark that replaces the Round timer, from one image."""

from __future__ import annotations

from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

FEATURE_SIZE = 4096  # a 64x64 mask


def _unit(vector: NDArray[np.float64]) -> NDArray[np.float64]:
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm > 1e-12 else np.zeros_like(vector)


def shape_feature(
    crop: NDArray[np.uint8], frame_size: tuple[int, int], crop_xywh: tuple[int, int, int, int]
) -> tuple[NDArray[np.float64], dict[str, Any]]:
    """Normalised mask of the one centred red shape, or zeros when there is not exactly one."""
    w, h = frame_size
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    mask = np.asarray(
        (
            ((hsv[:, :, 0] <= 10) | (hsv[:, :, 0] >= 170))
            & (hsv[:, :, 1] >= 120)
            & (hsv[:, :, 2] >= 80)
        )
        * 255,
        np.uint8,
    )
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for contour in contours:
        x, y, cw, ch = cv2.boundingRect(contour)
        cx = crop_xywh[0] + x + cw / 2
        if (
            0.02 * w <= cw <= 0.07 * w
            and 0.035 * h <= ch <= 0.12 * h
            and abs(cx - w / 2) <= 0.02 * w
            and cv2.contourArea(contour) >= 0.0002 * w * h
            and x > 0
            and y > 0
            and x + cw < crop.shape[1]
            and y + ch < crop.shape[0]
        ):
            boxes.append([x, y, cw, ch])
    if len(boxes) != 1:
        return np.zeros(FEATURE_SIZE), {
            "eligible_geometry": False,
            "boxes": boxes,
            "reason": "missing_or_competing_external_shapes",
        }
    x, y, cw, ch = boxes[0]
    resized = cv2.resize(mask[y : y + ch, x : x + cw], (64, 64), interpolation=cv2.INTER_AREA)
    vector = resized.astype(np.float64).ravel() / 255
    vector = _unit(vector - vector.mean())
    return vector, {
        "eligible_geometry": bool(np.linalg.norm(vector) > 0),
        "boxes": boxes,
        "reason": "one_current_centered_external_shape",
    }


def current_context_eligible(base: dict[str, Any]) -> bool:
    """The top bar is visible, but shows neither a clock nor a named Round phase."""
    component = base["raw"].get("round_component_measurement")
    return bool(
        component
        and component["top_structure_supported"]
        and base["context"].get("timer_seconds") is None
        and not (set(base["signals"]) & {"buy", "active", "result", "intermission"})
    )
