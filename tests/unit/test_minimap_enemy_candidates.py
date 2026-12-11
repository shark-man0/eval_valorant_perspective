from __future__ import annotations

import cv2
import numpy as np
import pytest

from valorant_ai_coach.visual.minimap_enemy_candidates import (
    RedPortraitParameters,
    inspect_red_portraits,
)


def canvas():
    return np.full((427, 455, 3), 115, np.uint8)


def portrait(image, center, color=(25, 25, 230)):
    x, y = center
    rng = np.random.default_rng(7)
    image[y-5:y+6, x-5:x+6] = rng.integers(35, 210, (11, 11, 1), dtype=np.uint8)
    cv2.circle(image, center, 8, color, 2)


def passing(result):
    return [p for p in result["proposals"] if p["passes_pixel_checks"]]


def test_red_ring_proposal_is_not_a_spotted_enemy_or_an_event():
    image = canvas()
    portrait(image, (100, 100))
    result = inspect_red_portraits(image)
    assert len(passing(result)) == 1
    assert passing(result)[0]["reason"] == "semantic_review_required"
    assert result["observed_enemy_count"] is None
    assert result["formal_outputs"] == 0
    assert result["qualification"] == "development_only"
    assert "events" not in result and "facts" not in result


@pytest.mark.parametrize("symbol", ["cross", "question", "filled", "empty_ring", "teal"])
def test_common_non_enemy_symbols_do_not_pass_the_pixel_checks(symbol):
    image = canvas()
    if symbol == "cross":
        cv2.line(image, (92, 92), (108, 108), (20, 20, 230), 2)
        cv2.line(image, (108, 92), (92, 108), (20, 20, 230), 2)
    elif symbol == "question":
        cv2.putText(image, "?", (94, 108), cv2.FONT_HERSHEY_SIMPLEX, .6, (20, 20, 230), 2)
    elif symbol == "filled":
        cv2.circle(image, (100, 100), 10, (20, 20, 230), -1)
    elif symbol == "empty_ring":
        cv2.circle(image, (100, 100), 8, (20, 20, 230), 2)
    else:
        portrait(image, (100, 100), (200, 220, 40))
    result = inspect_red_portraits(image)
    assert not passing(result)
    assert result["observed_enemy_count"] is None


def test_blank_or_clipped_map_does_not_establish_enemy_absence():
    image = canvas()
    assert inspect_red_portraits(image)["observed_enemy_count"] is None
    portrait(image, (5, 100))
    result = inspect_red_portraits(image)
    assert not passing(result)
    assert result["observed_enemy_count"] is None


def test_an_icon_with_a_textured_interior_still_needs_semantic_review():
    image = canvas()
    portrait(image, (100, 100))
    cv2.line(image, (97, 97), (103, 103), (255, 255, 255), 2)
    assert all(p["reason"] == "semantic_review_required"
               for p in passing(inspect_red_portraits(image)))
    assert inspect_red_portraits(image)["observed_enemy_count"] is None


def test_proposal_limit_is_explicit_and_never_a_zero_enemy_count():
    image = canvas()
    portrait(image, (100, 100))
    portrait(image, (200, 200))
    result = inspect_red_portraits(image, RedPortraitParameters(max_proposals=1))
    assert result["truncated"] is True
    assert len(passing(result)) == 1
    assert result["observed_enemy_count"] is None


def test_changed_parameters_and_pixels_have_different_fingerprints():
    image = canvas()
    original = inspect_red_portraits(image)
    assert original["parameters_sha256"] != RedPortraitParameters(min_directions=13).fingerprint()
    image[0, 0] = 0
    assert original["roi_pixel_sha256"] != inspect_red_portraits(image)["roi_pixel_sha256"]


@pytest.mark.parametrize("shape", [(1080, 1920, 3), (427, 455), (214, 228, 3)])
def test_unbound_roi_geometry_is_refused(shape):
    with pytest.raises(ValueError, match="canonical"):
        inspect_red_portraits(np.zeros(shape, np.uint8))
