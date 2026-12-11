from __future__ import annotations

import numpy as np
import pytest

from valorant_ai_coach.hud.minimap_obscuration import inspect_minimap_obscuration


def normal_frame():
    image = np.full((1080, 1920, 3), 80, np.uint8)
    image[48:475, 20:475] = 150
    image[990:1030, 600:900] = 245
    return image


def test_dark_map_with_preserved_hud_is_a_candidate_without_effect_attribution():
    normal = normal_frame()
    current = normal.copy()
    current[48:475, 20:475] = 20
    result = inspect_minimap_obscuration(normal, current)
    assert result["status"] == "CANDIDATE"
    assert result["effect_type"] == result["affected_side"] == "UNKNOWN"
    assert result["disadvantageous_effect_active"] is None
    assert result["duration_sec"] is None
    assert result["formal_outputs"] == 0


@pytest.mark.parametrize("value", [0, 240])
def test_black_screen_or_whiteout_is_not_a_typed_minimap_effect(value):
    result = inspect_minimap_obscuration(normal_frame(),
                                         np.full((1080, 1920, 3), value, np.uint8))
    assert result["status"] == "UNKNOWN"
    assert result["reason"] == "hud_detail_not_preserved"


def test_unchanged_map_is_not_an_assertion_that_no_status_effect_is_active():
    image = normal_frame()
    result = inspect_minimap_obscuration(image, image.copy())
    assert result["status"] == "UNKNOWN"
    assert result["disadvantageous_effect_active"] is None


def test_missing_normal_reference_is_not_filled_by_a_guess():
    result = inspect_minimap_obscuration(np.zeros((1080, 1920, 3), np.uint8), normal_frame())
    assert result["status"] == "UNKNOWN"
    assert result["reason"] == "normal_map_reference_insufficient"


def test_resized_or_float_images_are_refused():
    with pytest.raises(ValueError, match="Native"):
        inspect_minimap_obscuration(normal_frame().astype(float), normal_frame())
    with pytest.raises(ValueError, match="Native"):
        inspect_minimap_obscuration(normal_frame()[::2, ::2], normal_frame())
