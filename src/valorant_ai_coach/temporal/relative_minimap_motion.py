"""Measure marker displacement against the map, without assigning motion labels.

Map translation/rotation must be removed before comparing the viewed-player
marker. ORB/RANSAC and floor-mask ECC must agree at that marker. Agreement is
development evidence, not position accuracy, recorder ownership or movement at
a shot. The native caller owns source/PTS/pixel and shared-state admission.
"""

from __future__ import annotations

import hashlib
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from .map_self_ring import read_self_ring

VERSION = "development_relative_minimap_displacement_v1"


def _floor(image: NDArray[np.uint8]) -> NDArray[np.uint8]:
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    floor = np.asarray((hsv[:, :, 1] <= 40) & (hsv[:, :, 2] >= 110)
                       & (hsv[:, :, 2] <= 215), dtype=np.uint8)
    # Voice-name overlays are fixed on screen; they are not map landmarks.
    floor[:210, :240] = 0
    return floor


def _point(matrix: NDArray[np.float64], point: list[int]) -> NDArray[np.float64]:
    value = matrix @ np.asarray([*point, 1.], dtype=np.float64)
    if not np.isfinite(value).all() or abs(value[2]) < 1e-9:
        raise ValueError("Invalid map projection")
    return np.asarray(value[:2] / value[2], dtype=np.float64)


def relative_minimap_displacement(
    before: NDArray[np.uint8], after: NDArray[np.uint8],
) -> dict[str, Any]:
    for image in (before, after):
        if image.dtype != np.uint8 or image.shape != (427, 455, 3):
            raise ValueError("Exact canonical 1080p minimap ROIs required")
    result: dict[str, Any] = {
        "schema": VERSION, "opencv_version": cv2.__version__,
        "before_roi_pixel_sha256": hashlib.sha256(before.tobytes()).hexdigest(),
        "after_roi_pixel_sha256": hashlib.sha256(after.tobytes()).hexdigest(),
        "qualification": "development_only", "formal_outputs": 0,
        "position_accuracy": "UNVERIFIED", "motion_state": "UNKNOWN",
        "continuous_path_inferred": False, "instantaneous_speed_inferred": False,
        "displacement_roi_px": None, "distance_roi_px": None,
    }

    def abstain(reason: str) -> dict[str, Any]:
        return {**result, "status": "ABSTAIN", "reason": reason}

    first, last = read_self_ring(before), read_self_ring(after)
    result["before_ring"], result["after_ring"] = first, last
    if first["status"] != "UNIQUE" or last["status"] != "UNIQUE":
        return abstain("viewed_marker_not_unique")
    masks = [_floor(image) for image in (before, after)]
    if any(np.count_nonzero(mask) < 2500 for mask in masks):
        return abstain("insufficient_map_floor")
    orb = cv2.ORB.create(nfeatures=1600, edgeThreshold=15, fastThreshold=10)
    keypoints, descriptors = [], []
    for image, mask in zip((before, after), masks, strict=True):
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        support = cv2.dilate(mask, np.ones((5, 5), np.uint8)) * 255
        support[:210, :240] = 0
        points, desc = orb.detectAndCompute(gray, support)
        keypoints.append(points)
        descriptors.append(desc)
    if any(desc is None for desc in descriptors):
        return abstain("map_features_missing")
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    pairs = matcher.knnMatch(descriptors[0], descriptors[1], k=2)
    good = [pair[0] for pair in pairs if len(pair) == 2
            and pair[0].distance < .70 * pair[1].distance]
    if len(good) < 12:
        return abstain("insufficient_map_matches")
    source = np.asarray([keypoints[0][m.queryIdx].pt for m in good], dtype=np.float32)
    target = np.asarray([keypoints[1][m.trainIdx].pt for m in good], dtype=np.float32)
    homography, inliers = cv2.findHomography(source, target, cv2.RANSAC, 1.5)
    if homography is None or inliers is None or not np.isfinite(homography).all():
        return abstain("map_registration_failed")
    keep = inliers.ravel().astype(bool)
    result.update(matches=len(good), inliers=int(keep.sum()))
    if keep.sum() < 12 or keep.mean() < .70:
        return abstain("inconsistent_map_matches")
    projected = cv2.perspectiveTransform(source.reshape(-1, 1, 2), homography)[:, 0]
    residual = np.linalg.norm(projected - target, axis=1)[keep]
    result["median_fit_residual_px"] = float(np.median(residual))
    if np.median(residual) > .75:
        return abstain("map_registration_residual")
    # ECC is a second image measurement; it is not an independent accuracy label.
    warp = np.asarray(homography[:2] / homography[2, 2], dtype=np.float32)
    try:
        score, warp = cv2.findTransformECC(
            masks[0].astype(np.float32), masks[1].astype(np.float32), warp,
            cv2.MOTION_AFFINE, (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 100, 1e-5),
        )
    except cv2.error:
        return abstain("floor_alignment_failed")
    ecc = np.vstack([warp, [0., 0., 1.]]).astype(np.float64)
    try:
        orb_at_marker = _point(np.asarray(homography, dtype=np.float64), first["center_roi_px"])
        ecc_at_marker = _point(ecc, first["center_roi_px"])
    except ValueError:
        return abstain("invalid_marker_projection")
    result.update(floor_alignment_score=float(score),
                  methods_disagreement_px=float(np.linalg.norm(orb_at_marker - ecc_at_marker)))
    if not np.isfinite(score) or score < .90 or result["methods_disagreement_px"] > 1.5:
        return abstain("registration_methods_disagree")
    displacement = np.asarray(last["center_roi_px"], dtype=float) - orb_at_marker
    result.update(status="MEASURED", reason="motion_label_requires_validation",
                  reference_to_current_roi=homography.tolist(),
                  displacement_roi_px=displacement.tolist(),
                  distance_roi_px=float(np.linalg.norm(displacement)))
    return result
