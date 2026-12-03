from __future__ import annotations

import math
from pathlib import Path

import cv2
import numpy as np
import pytest

from valorant_ai_coach.temporal import map_self_marker as marker
from valorant_ai_coach.temporal.map_self_trajectory import (
    Frame,
    TrackRules,
    segments,
    summarize,
    track,
)

STEP = 3072


def _frames(points: list[list[tuple[float, float, float]]], *, start: int = 0,
            px_per_m: float = 3.0) -> list[Frame]:
    return [Frame((start + i) * STEP, list(c), px_per_m) for i, c in enumerate(points)]


def test_occluded_frames_join_an_anchored_run() -> None:
    rows = track(_frames([[(100, 100, 0.95)], [(101, 100, 0.55)], [(102, 100, 0.95)]]), STEP)
    assert [r["measured"] for r in rows] == [True, True, True]
    assert len({r["run"] for r in rows}) == 1


def test_weak_candidates_without_an_anchor_stay_unmeasured() -> None:
    rows = track(_frames([[(100, 100, 0.4)], [(101, 100, 0.4)], [(102, 100, 0.4)]]), STEP)
    assert not any(r["measured"] for r in rows)


def test_continuity_beats_a_slightly_stronger_far_candidate() -> None:
    frames = _frames([[(100, 100, 0.95)], [(101, 100, 0.6), (300, 300, 0.7)],
                      [(102, 100, 0.95)]])
    rows = track(frames, STEP)
    assert rows[1]["roi_px"] == [101, 100]


def test_isolated_far_reading_is_not_linked() -> None:
    frames = _frames([[(100, 100, 0.95)], [(100, 100, 0.95)], [(300, 300, 0.55)],
                      [(100, 100, 0.95)]])
    rows = track(frames, STEP)
    assert rows[2]["candidate"] is None or rows[2]["roi_px"] != [300, 300]


def test_runs_never_cross_a_gap_in_the_own_live_grid() -> None:
    frames = _frames([[(100, 100, 0.95)], [(100, 100, 0.95)]])
    frames += _frames([[(101, 100, 0.3)]], start=5)
    assert segments(frames, STEP) == [[0, 1], [2]]
    rows = track(frames, STEP)
    assert rows[2]["measured"] is False


def test_reach_follows_running_speed() -> None:
    rules = TrackRules()
    reach = (rules.max_speed_m_s * 0.2 + rules.tolerance_m) * 3.0
    near = _frames([[(100, 100, 0.95)], [(100 + reach - 0.5, 100, 0.95)]])
    far = _frames([[(100, 100, 0.95)], [(100 + reach + 5, 100, 0.95)]])
    assert track(near, STEP)[1]["link"] == "link"
    assert track(far, STEP)[1]["link"] in {"jump", "restart", "start"}


def test_summary_counts_measured_frames() -> None:
    rows = track(_frames([[(100, 100, 0.95)], []]), STEP)
    summary = summarize(rows)
    assert summary["frames"] == 2 and summary["measured"] == 1


def _marker_image() -> np.ndarray:
    roi = np.full((120, 160, 3), (110, 110, 110), np.uint8)
    cv2.circle(roi, (60, 60), 6, (40, 60, 160), -1)
    cv2.circle(roi, (60, 60), 8, (150, 215, 230), 2)  # pale gold ring (BGR)
    cv2.circle(roi, (120, 60), 8, (190, 200, 60), 2)  # teal teammate ring
    return roi


def test_candidates_find_the_pale_gold_ring_first() -> None:
    roi = _marker_image()
    maps = marker.channels(roi)
    centres = marker.candidate_centres(marker.ring_votes(maps[0]))
    assert centres and math.dist(centres[0][:2], (60, 60)) <= 2


def test_patch_features_equal_full_image_features() -> None:
    roi = _marker_image()
    maps = marker.channels(roi)
    votes = marker.ring_votes(maps[0])
    x, y, vote = marker.candidate_centres(votes)[0]
    whole = np.concatenate([marker.features(maps, x, y), [vote]])
    patch = marker.patch_features(marker.patch_at(roi, x, y), vote)
    assert np.allclose(whole, patch, atol=1e-5)


def test_model_round_trip_and_decision(tmp_path: Path) -> None:
    width = marker.features(marker.channels(_marker_image()), 60, 60).size + 1
    weight = np.zeros((width, 1), np.float32)
    weight[-1, 0] = 50.0  # the ring vote alone decides
    path = tmp_path / "model.npz"
    marker.save_model(path, mean=np.zeros(width, np.float32), scale=np.ones(width, np.float32),
                      weights=[weight], biases=[np.array([-20.0], np.float32)])
    model = marker.MarkerModel.load(path)
    read = marker.read_frame(_marker_image(), model)
    decision = marker.decide(read["centres"], read["scores"])
    assert decision["status"] == "UNIQUE"
    assert math.dist(decision["center_roi_px"], (60, 60)) <= 2
    assert len(model.sha256) == 64


def test_model_rejects_other_feature_versions(tmp_path: Path) -> None:
    path = tmp_path / "model.npz"
    with path.open("wb") as handle:
        np.savez(handle, feature_version="other", layers=0, mean=np.zeros(1), scale=np.ones(1))
    with pytest.raises(ValueError):
        marker.MarkerModel.load(path)


def test_refine_centre_moves_toward_the_ring_by_less_than_a_pixel() -> None:
    roi = np.full((80, 80, 3), (110, 110, 110), np.uint8)
    # Ring centred at (40.5, 40) drawn with sub-pixel precision (shift=2: quarter pixels).
    cv2.circle(roi, (162, 160), 34, (150, 215, 230), 2, lineType=cv2.LINE_AA, shift=2)
    dx, dy = marker.refine_centre(marker.patch_at(roi, 40, 40))
    assert 0.2 <= dx <= 0.8 and dy == 0.0
    centred = np.full((80, 80, 3), (110, 110, 110), np.uint8)
    cv2.circle(centred, (160, 160), 34, (150, 215, 230), 2, lineType=cv2.LINE_AA, shift=2)
    assert marker.refine_centre(marker.patch_at(centred, 40, 40)) == (0.0, 0.0)


def test_refine_centre_is_not_pulled_by_the_view_pointer() -> None:
    roi = np.full((80, 80, 3), (110, 110, 110), np.uint8)
    cv2.circle(roi, (160, 160), 34, (150, 215, 230), 2, lineType=cv2.LINE_AA, shift=2)
    pointer = np.array([[48, 36], [48, 44], [56, 40]], np.int32)  # view direction: +x
    cv2.fillPoly(roi, [pointer], (150, 215, 230))
    x, y, _ = marker.candidate_centres(marker.ring_votes(marker.channels(roi)[0]))[0]
    dx, dy = marker.refine_centre(marker.patch_at(roi, x, y))
    assert abs(x + dx - 40) < abs(x - 40) or x == 40
    assert abs(x + dx - 40) <= 0.5 and abs(y + dy - 40) <= 0.5


def test_refine_centre_returns_to_the_portrait_from_a_neighbouring_gold_disc() -> None:
    roi = np.full((80, 80, 3), (110, 110, 110), np.uint8)
    cv2.circle(roi, (40, 40), 6, (60, 80, 150), -1)  # portrait
    cv2.circle(roi, (160, 160), 34, (150, 215, 230), 2, lineType=cv2.LINE_AA, shift=2)
    cv2.circle(roi, (40, 27), 5, (150, 215, 230), -1)  # pale gold disc above the ring
    dx, dy = marker.refine_centre(marker.patch_at(roi, 40, 34))  # centre pulled 6 px up
    assert abs(dx) <= 0.5 and abs(34 + dy - 40) <= 0.6
