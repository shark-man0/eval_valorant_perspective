from __future__ import annotations

import hashlib
from copy import deepcopy
from fractions import Fraction

import cv2
import numpy as np
import pytest

from valorant_ai_coach.temporal.trajectory_pixel_review import (
    MarkerWitness,
    floor_mask_digest,
    review_trajectory_pixels,
)
from valorant_ai_coach.video.native import NativeSourceFrame

SOURCE, TIMELINE, REFERENCE, MODEL, ARTIFACT = (str(n) * 64 for n in range(1, 6))


def inputs(tmp_path):
    image = np.full((1080, 1920, 3), 150, np.uint8)
    image[130:166, 100:136] = (10, 90, 220)

    def frame(pixels, name):
        path = tmp_path / f"{name}.png"
        assert cv2.imwrite(str(path), pixels)
        return NativeSourceFrame(
            path, 15360, Fraction(1, 15360), "new-native-epoch", SOURCE,
            hashlib.sha256(path.read_bytes()).hexdigest(),
            hashlib.sha256(pixels.tobytes()).hexdigest(), 1920, 1080)

    native = frame(image, "native")
    roi = image[48:475, 20:475]
    witness = MarkerWitness((100, 100),
                            hashlib.sha256(roi[82:119, 82:119].tobytes()).hexdigest(),
                            floor_mask_digest(roi))
    index = {"source": {"source_sha256": SOURCE}, "input_sha256": TIMELINE,
             "seconds": [{"timestamp": sec,
                          "camera_state": {"value": "SELF", "status": "OBSERVED"},
                          "life_state": {"value": "ALIVE", "status": "OBSERVED"}}
                         for sec in range(4)],
             "native_frames": {"old": {"sample": {"native_pts_tick": 15360,
                                "native_time_base": "1/15360", "source_sha256": SOURCE,
                                "native_pixel_sha256": native.pixel_sha256}}}}
    trajectory = {"schema": "development_map_self_trajectory_v1", "qualified": False,
                  "formal_outputs": 0, "interpolated": False, "step_ticks": 3072,
                  "source_sha256": SOURCE, "timeline_sha256": TIMELINE,
                  "reference_sha256": REFERENCE, "model_sha256": MODEL,
                  "frames": [{"native_pts_tick": 15360, "measured": True,
                              "registration": "frame", "candidate_px": [100, 100]}]}
    return image, frame, native, witness, index, trajectory


def review(trajectory, index, native, witness):
    return review_trajectory_pixels(trajectory, index, [native], {15360: witness},
                                    reference_sha256=REFERENCE,
                                    trajectory_artifact_sha256=ARTIFACT)


def test_matching_local_and_full_pixels_do_not_become_motion_labels(tmp_path):
    _, _, native, witness, index, trajectory = inputs(tmp_path)
    result = review(trajectory, index, native, witness)
    row, = result["frames"]
    assert row["marker_patch_equal"] is row["floor_mask_equal"] is True
    assert row["canonical_full_pixel_equal"] is True
    assert row["motion_state"] == "UNKNOWN" and row["position_accuracy"] == "UNVERIFIED"
    assert result["formal_outputs"] == 0 and result["qualified"] is False


def test_patch_agreement_never_substitutes_for_full_pixel_agreement(tmp_path):
    image, frame, _, witness, index, trajectory = inputs(tmp_path)
    image[900, 1700] = (0, 0, 255)  # outside both marker and floor ROI
    row, = review(trajectory, index, frame(image, "different"), witness)["frames"]
    assert row["marker_patch_equal"] is row["floor_mask_equal"] is True
    assert row["canonical_full_pixel_equal"] is False
    assert row["binding_scope"] == "marker_patch_and_floor_mask"


def test_marker_mismatch_is_retained_as_a_mismatch(tmp_path):
    image, frame, _, witness, index, trajectory = inputs(tmp_path)
    image[148, 120] = (255, 255, 255)
    row, = review(trajectory, index, frame(image, "changed-marker"), witness)["frames"]
    assert row["marker_patch_equal"] is False


@pytest.mark.parametrize("reason", ["spectator", "inferred", "run_registration"])
def test_ownership_and_per_frame_registration_cannot_be_filled_in(tmp_path, reason):
    _, _, native, witness, index, trajectory = inputs(tmp_path)
    if reason == "spectator":
        index["seconds"][2]["camera_state"]["value"] = "SPECTATOR"
    elif reason == "inferred":
        index["seconds"][2]["life_state"]["status"] = "INFERRED"
    else:
        trajectory["frames"][0]["registration"] = "run"
    assert review(trajectory, index, native, witness)["frames"] == []


@pytest.mark.parametrize("key", ["source_sha256", "timeline_sha256", "reference_sha256"])
def test_stale_artifacts_are_rejected_before_comparison(tmp_path, key):
    _, _, native, witness, index, trajectory = inputs(tmp_path)
    trajectory[key] = "9" * 64
    with pytest.raises(ValueError, match="Exactly bound"):
        review(trajectory, index, native, witness)


def test_duplicate_ticks_do_not_count_as_additional_native_evidence(tmp_path):
    _, _, native, witness, index, trajectory = inputs(tmp_path)
    trajectory["frames"].append(deepcopy(trajectory["frames"][0]))
    with pytest.raises(ValueError, match="Unique integer ticks"):
        review(trajectory, index, native, witness)
