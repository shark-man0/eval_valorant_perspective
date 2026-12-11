from __future__ import annotations

import cv2
import numpy as np
import pytest

from valorant_ai_coach.temporal.relative_minimap_motion import relative_minimap_displacement


def floor_map():
    rng = np.random.default_rng(42)
    image = np.full((427, 455, 3), 30, np.uint8)
    for _ in range(90):
        x, y = rng.integers([25, 25], [400, 370])
        w, h = rng.integers(15, 45, 2)
        value = int(rng.integers(120, 200))
        cv2.rectangle(image, (x, y), (x + w, y + h), (value,) * 3, -1)
        cv2.rectangle(image, (x, y), (x + w, y + h), (240,) * 3, 1)
    return image


def add_marker(image, center=(320, 300)):
    x, y = center
    cv2.circle(image, center, 17, (150,) * 3, -1)
    texture = np.random.default_rng(4).integers(40, 190, (11, 11, 1), dtype=np.uint8)
    image[y-5:y+6, x-5:x+6] = texture
    cv2.circle(image, center, 8, (180, 233, 245), 2)


def test_map_translation_with_the_marker_is_not_player_displacement():
    before = floor_map()
    add_marker(before)
    after = cv2.warpAffine(before, np.float32([[1, 0, 4], [0, 1, -3]]), (455, 427))
    result = relative_minimap_displacement(before, after)
    assert result["status"] == "MEASURED"
    assert result["distance_roi_px"] < 1.5
    assert result["motion_state"] == "UNKNOWN"
    assert result["formal_outputs"] == 0


def test_marker_translation_against_a_static_map_is_measured_without_a_motion_label():
    before, after = floor_map(), floor_map()
    add_marker(before, (320, 300))
    add_marker(after, (328, 300))
    result = relative_minimap_displacement(before, after)
    assert result["status"] == "MEASURED"
    assert 6.5 < result["distance_roi_px"] < 9.5
    assert result["position_accuracy"] == "UNVERIFIED"
    assert result["motion_state"] == "UNKNOWN"
    assert result["instantaneous_speed_inferred"] is False


def test_rotating_the_map_and_marker_together_is_not_player_displacement():
    before = floor_map()
    add_marker(before)
    rotation = cv2.getRotationMatrix2D((227, 213), 3, 1.)
    after = cv2.warpAffine(before, rotation, (455, 427))
    result = relative_minimap_displacement(before, after)
    assert result["status"] == "MEASURED"
    assert result["distance_roi_px"] < 1.5


@pytest.mark.parametrize("value", [0, 240])
def test_screen_effect_or_missing_map_abstains_instead_of_calling_it_motion(value):
    before = floor_map()
    add_marker(before)
    result = relative_minimap_displacement(before, np.full_like(before, value))
    assert result["status"] == "ABSTAIN"
    assert result["distance_roi_px"] is None
    assert result["motion_state"] == "UNKNOWN"


def test_two_viewed_markers_are_ambiguous():
    image = floor_map()
    add_marker(image, (320, 300))
    add_marker(image, (350, 350))
    result = relative_minimap_displacement(image, image.copy())
    assert result["status"] == "ABSTAIN"
    assert result["reason"] == "viewed_marker_not_unique"


def test_wrong_roi_geometry_is_refused():
    with pytest.raises(ValueError, match="canonical"):
        relative_minimap_displacement(np.zeros((100, 100, 3), np.uint8), floor_map())
