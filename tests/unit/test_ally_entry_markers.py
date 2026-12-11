"""Synthetic checks of the minimap ally marker reader and its detector wrapper."""

from __future__ import annotations

import cv2
import numpy as np

from valorant_ai_coach.ally_entry.detector import FrameInput
from valorant_ai_coach.ally_entry.minimap_markers import (
    MarkerParameters,
    accepted_markers,
    read_markers,
    static_teal_overlay,
)
from valorant_ai_coach.ally_entry.models import (
    ObservedTeam,
    RegistrationMethod,
    TriState,
    ZoneStatus,
)
from valorant_ai_coach.ally_entry.pixel_detector import (
    FrameRegistration,
    MinimapMarkerDetector,
    RecorderReference,
)

TEAL_BGR = tuple(int(v) for v in cv2.cvtColor(
    np.uint8([[[85, 200, 220]]]), cv2.COLOR_HSV2BGR)[0, 0])


def _floor() -> np.ndarray:
    return np.full((120, 160, 3), 128, dtype=np.uint8)


def _portrait(image: np.ndarray, centre: tuple[int, int], seed: int = 0) -> None:
    rng = np.random.default_rng(seed)
    x, y = centre
    patch = rng.integers(60, 240, size=(13, 13, 3), dtype=np.uint8)
    mask = np.zeros((13, 13), dtype=np.uint8)
    cv2.circle(mask, (6, 6), 6, 255, -1)
    region = image[y - 6:y + 7, x - 6:x + 7]
    region[mask > 0] = patch[mask > 0]


def _ally(image: np.ndarray, centre: tuple[int, int], seed: int = 0) -> None:
    _portrait(image, centre, seed)
    cv2.circle(image, centre, 9, TEAL_BGR, 2)


def test_teal_ring_around_textured_portrait_is_accepted() -> None:
    image = _floor()
    _ally(image, (50, 60))
    found = accepted_markers(read_markers(image))
    assert len(found) == 1
    assert abs(found[0].roi_center_px[0] - 50) <= 2
    assert abs(found[0].roi_center_px[1] - 60) <= 2


def test_filled_teal_disc_and_dark_icon_and_flat_ring_are_not_allies() -> None:
    image = _floor()
    cv2.circle(image, (30, 30), 10, TEAL_BGR, -1)  # filled ability circle
    cv2.circle(image, (80, 30), 7, (20, 20, 20), -1)  # dark ability icon
    cv2.circle(image, (80, 30), 9, TEAL_BGR, 2)
    cv2.circle(image, (125, 80), 9, TEAL_BGR, 2)  # ring around plain floor
    candidates = read_markers(image)
    assert accepted_markers(candidates) == []
    assert {c.reject_reason for c in candidates} <= {
        "not_a_ring", "not_a_thin_ring", "filled_teal_shape", "dark_icon_interior",
        "flat_interior_not_a_portrait"}


def test_parameters_hash_is_stable() -> None:
    assert MarkerParameters().sha256() == MarkerParameters().sha256()
    assert MarkerParameters().sha256() != MarkerParameters(min_ring_directions=10).sha256()


def _frame() -> FrameInput:
    return FrameInput(
        acquisition_id="acq", epoch=0, native_pts_tick=15360, native_time_base="1/15360",
        time_sec=1.0, round_no=1, decoded_full_pixel_sha256="f" * 64,
        minimap_roi_pixel_sha256="r" * 64, sample_sha256="s" * 64,
        timeline_pixel_match=True, roi_box_1080p=(20, 48, 455, 427), camera_state="SELF",
        life_state="ALIVE", state_observed=True)


def _detector(image: np.ndarray, recorder: RecorderReference,
              registration: FrameRegistration) -> MinimapMarkerDetector:
    return MinimapMarkerDetector(
        load_roi=lambda _frame: image,
        register=lambda _frame, _roi: registration,
        read_recorder=lambda _roi: recorder,
        zone=lambda _point: (ZoneStatus.INSIDE_SITE, "site_A"))


def test_recorder_is_excluded_only_with_a_unique_self_ring_apart() -> None:
    image = _floor()
    _ally(image, (50, 60))
    verified = FrameRegistration(RegistrationMethod.PER_FRAME_VERIFIED, np.eye(3), 0.9, "ok")
    unique = RecorderReference("UNIQUE", (120.0, 60.0), "p")
    obs, _ = _detector(image, unique, verified).detect(_frame())
    assert len(obs) == 1
    assert obs[0].observed_team is ObservedTeam.ALLY
    assert obs[0].is_recorder is TriState.FALSE
    assert obs[0].zone_status is ZoneStatus.INSIDE_SITE

    ambiguous = RecorderReference("AMBIGUOUS", None, "p")
    obs, _ = _detector(image, ambiguous, verified).detect(_frame())
    assert obs[0].is_recorder is TriState.UNKNOWN


def test_unverified_registration_leaves_position_and_zone_unknown() -> None:
    image = _floor()
    _ally(image, (50, 60))
    unknown = FrameRegistration(RegistrationMethod.UNKNOWN, None, None, "no clear mode")
    obs, _ = _detector(image, RecorderReference("UNIQUE", (120.0, 60.0), "p"),
                       unknown).detect(_frame())
    assert obs[0].map_reference_px is None
    assert obs[0].zone_status is ZoneStatus.UNKNOWN
    assert obs[0].zone_id is None


def test_no_marker_means_an_abstention_not_an_observation() -> None:
    verified = FrameRegistration(RegistrationMethod.PER_FRAME_VERIFIED, np.eye(3), 0.9, "ok")
    obs, abstentions = _detector(_floor(), RecorderReference("ABSENT", None, "p"),
                                 verified).detect(_frame())
    assert obs == []
    assert abstentions[0].reason_code == "no_marker_read"


def _grey_icon(image: np.ndarray, centre: tuple[int, int], seed: int = 0) -> None:
    """A textured but colourless centre, like a dark glyph with white strokes."""
    rng = np.random.default_rng(seed)
    x, y = centre
    strokes = rng.random((13, 13)) < 0.5
    grey = np.where(strokes, rng.integers(220, 250, size=(13, 13)),
                    rng.integers(75, 105, size=(13, 13))).astype(np.uint8)
    mask = np.zeros((13, 13), dtype=np.uint8)
    cv2.circle(mask, (6, 6), 6, 255, -1)
    region = image[y - 6:y + 7, x - 6:x + 7]
    region[mask > 0] = np.repeat(grey[..., None], 3, axis=2)[mask > 0]
    cv2.circle(image, centre, 9, TEAL_BGR, 2)


def test_teal_ring_around_grey_textured_icon_is_rejected() -> None:
    image = _floor()
    _grey_icon(image, (50, 60))
    _ally(image, (120, 60), seed=3)
    candidates = read_markers(image)
    found = accepted_markers(candidates)
    assert len(found) == 1
    assert abs(found[0].roi_center_px[0] - 120) <= 2
    rejected = [c for c in candidates if abs(c.roi_center_px[0] - 50) <= 2]
    assert rejected and all(c.reject_reason is not None for c in rejected)
    assert "grey_icon_interior" in {c.reject_reason for c in rejected}


def test_teal_ring_drawn_at_the_same_place_in_every_frame_is_rejected() -> None:
    frames = []
    for i in range(10):
        image = _floor()
        _ally(image, (50, 60), seed=7)  # map-drawn teal shape that never moves
        _ally(image, (90 + 5 * i, 30 + 6 * i), seed=i)  # a moving ally
        frames.append(image)
    static = static_teal_overlay(frames)
    assert static is not None
    without = accepted_markers(read_markers(frames[4]))
    assert len(without) == 2
    candidates = read_markers(frames[4], static_teal=static)
    found = accepted_markers(candidates)
    assert len(found) == 1
    assert abs(found[0].roi_center_px[0] - 110) <= 2
    rejected = [c for c in candidates if abs(c.roi_center_px[0] - 50) <= 2]
    assert "static_teal_overlay" in {c.reject_reason for c in rejected}


def test_static_overlay_ignores_frames_of_another_size() -> None:
    assert static_teal_overlay([]) is None
    frames = [_floor(), np.zeros((10, 10, 3), dtype=np.uint8)]
    static = static_teal_overlay(frames)
    assert static is not None and static.shape == (120, 160)
