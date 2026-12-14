"""Development evidence of a normally visible minimap becoming dark/covered.

This does not name a flash, nearsight or deafen, assign the affected player, or
produce disadvantageous_effect_active. The caller must supply a verified normal
reference from the same source and minimap layout. Missing/different geometry
is not a negative observation.
"""

from __future__ import annotations

import hashlib
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

VERSION = "development_minimap_obscuration_v1"


def _floor(image: NDArray[np.uint8]) -> NDArray[np.bool_]:
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    return np.asarray((hsv[:, :, 1] <= 40) & (hsv[:, :, 2] >= 110)
                      & (hsv[:, :, 2] <= 215), dtype=np.bool_)


def inspect_minimap_obscuration(
    normal: NDArray[np.uint8], current: NDArray[np.uint8],
) -> dict[str, Any]:
    for image in (normal, current):
        if image.dtype != np.uint8 or image.shape != (1080, 1920, 3):
            raise ValueError("Native 1080p BGR images required")
    reference = normal[48:475, 20:475]
    roi = current[48:475, 20:475]
    support = _floor(reference)
    # Ignore the voice-name overlay, which is screen content over the map.
    support[:210, :240] = False
    result: dict[str, Any] = {
        "schema": VERSION, "qualification": "development_only", "formal_outputs": 0,
        "normal_native_pixel_sha256": hashlib.sha256(normal.tobytes()).hexdigest(),
        "current_native_pixel_sha256": hashlib.sha256(current.tobytes()).hexdigest(),
        "reference_floor_pixels": int(support.sum()),
        "status": "UNKNOWN", "effect_type": "UNKNOWN", "affected_side": "UNKNOWN",
        "duration_sec": None, "disadvantageous_effect_active": None,
        "position_authority": False,
    }
    if support.sum() < 10000:
        return {**result, "reason": "normal_map_reference_insufficient"}
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    remaining = float(_floor(roi)[support].mean())
    darkened = float((gray[support] <= 60).mean())
    # HUD detail is a contrast check, not a player/camera/life classification.
    hud = cv2.cvtColor(current[980:1060, 520:1250], cv2.COLOR_BGR2GRAY)
    bright = float((hud >= 210).mean())
    contrast = float(hud.std())
    result.update(remaining_reference_floor_fraction=remaining,
                  darkened_reference_floor_fraction=darkened,
                  hud_bright_fraction=bright, hud_contrast=contrast)
    if contrast < 20 or bright < .005:
        return {**result, "reason": "hud_detail_not_preserved"}
    if remaining > .10 or darkened < .80:
        return {**result, "reason": "obscuration_not_established"}
    return {**result, "status": "CANDIDATE", "proposed_effect": "minimap_obscured",
            "reason": "effect_type_and_ownership_require_review"}
