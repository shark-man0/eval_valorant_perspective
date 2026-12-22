"""Compare stored 5 Hz marker witnesses with newly verified native frames.

Matching a marker patch and a floor mask does not verify the whole frame or the
position's accuracy. These are development diagnostics, never motion labels or
formal Facts. The native frame's own full-pixel digest is retained separately.
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.video.native import NativeSourceFrame

from .evidence import is_sha

BASE = Fraction(1, 15360)
STEP = 3072
ROI = (20, 48, 475, 475)
RADIUS = 18


def floor_mask_digest(roi: NDArray[np.uint8]) -> str:
    """The quarter-resolution mask stored by the trajectory extractor v1."""
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    floor = ((hsv[:, :, 1] <= 40) & (hsv[:, :, 2] >= 110) & (hsv[:, :, 2] <= 215))
    small = cv2.resize(floor.astype(np.uint8), (113, 106), interpolation=cv2.INTER_AREA)
    return hashlib.sha256(np.packbits(small > 0).tobytes()).hexdigest()


@dataclass(frozen=True)
class MarkerWitness:
    centre_px: tuple[int, int]
    patch_sha256: str
    floor_sha256: str

    def __post_init__(self) -> None:
        if (len(self.centre_px) != 2 or any(type(v) is not int for v in self.centre_px)
                or not is_sha(self.patch_sha256) or not is_sha(self.floor_sha256)):
            raise ValueError("Integer marker centre and stored patch/floor hashes required")


def _own(row: Mapping[str, Any] | None) -> bool:
    return row is not None and all(
        (row.get(key) or {}).get("value") == value
        and (row.get(key) or {}).get("status") == "OBSERVED"
        for key, value in (("camera_state", "SELF"), ("life_state", "ALIVE")))


def review_trajectory_pixels(
    trajectory: Mapping[str, Any], index: Mapping[str, Any],
    frames: Sequence[NativeSourceFrame], witnesses: Mapping[int, MarkerWitness], *,
    reference_sha256: str, trajectory_artifact_sha256: str,
) -> dict[str, Any]:
    """Reject stale/foreign input; retain local and whole-frame proofs separately."""
    source = index.get("source") or {}
    if (trajectory.get("schema") != "development_map_self_trajectory_v1"
            or trajectory.get("qualified") is not False or trajectory.get("formal_outputs") != 0
            or trajectory.get("interpolated") is not False
            or type(trajectory.get("step_ticks")) is not int
            or trajectory.get("step_ticks") != STEP
            or not all(is_sha(v) for v in (
                source.get("source_sha256"), index.get("input_sha256"),
                reference_sha256, trajectory_artifact_sha256, trajectory.get("model_sha256")))
            or trajectory.get("source_sha256") != source.get("source_sha256")
            or trajectory.get("timeline_sha256") != index.get("input_sha256")
            or trajectory.get("reference_sha256") != reference_sha256):
        raise ValueError("Exactly bound unqualified 5 Hz trajectory and canonical index required")
    native: dict[int, NativeSourceFrame] = {}
    for frame in frames:
        if (frame.source_video_sha256 != source["source_sha256"] or frame.time_base != BASE
                or frame.pts_ticks in native):
            raise ValueError("Unique native PTS of the canonical source and timebase required")
        native[frame.pts_ticks] = frame
    seconds = {r["timestamp"]: r for r in index["seconds"]}
    canonical_pixels = {
        int(row["sample"]["native_pts_tick"]): row["sample"]["native_pixel_sha256"]
        for row in index["native_frames"].values()
        if row["sample"]["source_sha256"] == source["source_sha256"]
        and row["sample"]["native_time_base"] == str(BASE)
    }
    counts: Counter[str] = Counter()
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    for candidate in trajectory["frames"]:
        tick = candidate["native_pts_tick"]
        if type(tick) is not int or tick % STEP or tick in seen:
            raise ValueError("Unique integer ticks on the original 5 Hz grid required")
        seen.add(tick)
        if tick not in native:
            continue
        second = math.floor(tick * BASE)
        if not _own(seconds.get(second)) or not _own(seconds.get(second + 1)):
            counts["not_own_live_bracket"] += 1
            continue
        if candidate.get("measured") is not True or candidate.get("registration") != "frame":
            counts["not_measured_with_frame_registration"] += 1
            continue
        witness = witnesses.get(tick)
        if witness is None or list(witness.centre_px) != candidate.get("candidate_px"):
            counts["missing_or_different_candidate_witness"] += 1
            continue
        frame = native[tick]
        image = frame.read_image()
        if image.shape != (1080, 1920, 3):
            counts["unsupported_geometry"] += 1
            continue
        roi = np.ascontiguousarray(image[48:475, 20:475])
        x, y = witness.centre_px
        if not (RADIUS <= x < roi.shape[1] - RADIUS
                and RADIUS <= y < roi.shape[0] - RADIUS):
            counts["clipped_patch"] += 1
            continue
        patch = roi[y-RADIUS:y+RADIUS+1, x-RADIUS:x+RADIUS+1]
        patch_equal = hashlib.sha256(patch.tobytes()).hexdigest() == witness.patch_sha256
        floor_equal = floor_mask_digest(roi) == witness.floor_sha256
        counts["marker_patch_equal" if patch_equal else "marker_patch_differs"] += 1
        counts["floor_mask_equal" if floor_equal else "floor_mask_differs"] += 1
        original_pixel = canonical_pixels.get(tick)
        rows.append({
            "native_pts_tick": tick, "native_time_base": str(BASE),
            "native_epoch": frame.source_epoch, "native_pixel_sha256": frame.pixel_sha256,
            "roi_pixel_sha256": hashlib.sha256(roi.tobytes()).hexdigest(),
            "marker_patch_equal": patch_equal, "floor_mask_equal": floor_equal,
            "canonical_full_pixel_equal": (None if original_pixel is None else
                                           frame.pixel_sha256 == original_pixel),
            "binding_scope": "marker_patch_and_floor_mask",
            "position_accuracy": "UNVERIFIED", "motion_state": "UNKNOWN",
        })
    return {"schema": "development_trajectory_pixel_review_v1", "qualified": False,
            "formal_outputs": 0, "source_sha256": source["source_sha256"],
            "timeline_sha256": index["input_sha256"], "reference_sha256": reference_sha256,
            "trajectory_artifact_sha256": trajectory_artifact_sha256,
            "model_sha256": trajectory["model_sha256"], "counts": dict(counts), "frames": rows}
