from __future__ import annotations

from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from valorant_ai_coach.temporal.map_canonical_pass import RegistrationModes
from valorant_ai_coach.temporal.map_direct_recorder import DensePortraitSearch
from valorant_ai_coach.visual.enemy_portraits import EnemyPortraitReader


def fixture():
    images = {}
    records = {}
    for i in range(2):
        gray = np.random.default_rng(i).integers(35, 215, (23, 23, 1), dtype=np.uint8)
        images[str(i)] = np.repeat(gray, 3, axis=2)
        records[str(i)] = SimpleNamespace(kind="agent", variant="displayicon",
                                          subject=f"Name {i}",
                                          asset_id=f"agent:{i}:displayicon")
    assets = SimpleNamespace(records=records, image=lambda key: images[key.split(":")[1]],
                             content_digest="a" * 64)
    reader = EnemyPortraitReader(assets)
    patch = DensePortraitSearch(list(images.items()), augment=True).anchor_templates()[0][1]
    roi = np.full((427, 455, 3), 115, np.uint8)
    roi[296:305, 296:305] = patch
    cv2.circle(roi, (300, 300), 8, (25, 25, 230), 2)
    modes = RegistrationModes("synthetic", "b" * 64, np.ones((427, 455), np.uint8))
    modes.modes.append(np.eye(3))
    modes.support.append(10)
    return reader, roi, modes


def test_registered_red_portrait_stays_a_candidate_without_an_enemy_fact():
    reader, roi, modes = fixture()
    result = reader.inspect(roi, modes)
    assert len(result["candidates"]) == 1
    assert result["candidates"][0]["agent_uuid"] == "0"
    assert result["formal_outputs"] == 0
    assert result["observed_enemy_count"] is None
    assert result["exhaustive"] is False
    assert result["status"] == "CANDIDATE"


def test_no_clear_registration_abstains_even_with_a_matching_portrait():
    reader, roi, modes = fixture()
    modes.modes.clear()
    assert reader.inspect(roi, modes)["reason"] == "map_registration_unverified"


def test_a_matching_portrait_outside_the_verified_floor_is_rejected():
    reader, roi, modes = fixture()
    modes.atlas_mask[275:325, 275:325] = 0
    result = reader.inspect(roi, modes)
    assert result["registration"]["floor_iou"] > .9
    assert not result["candidates"]
    assert result["observed_enemy_count"] is None


def test_a_centre_on_the_floor_cannot_admit_a_portrait_over_the_map_edge():
    reader, roi, modes = fixture()
    modes.atlas_mask[295:306, 302:307] = 0
    assert modes.atlas_mask[300, 300] == 1
    assert reader.inspect(roi, modes)["candidates"] == []


def test_an_ally_portrait_is_not_an_enemy_because_its_texture_matches():
    reader, roi, modes = fixture()
    cv2.circle(roi, (300, 300), 8, (190, 210, 25), 2)
    assert reader.inspect(roi, modes)["candidates"] == []


def test_red_symbols_need_a_matching_official_portrait():
    reader, roi, modes = fixture()
    roi[294:307, 294:307] = 115
    cv2.circle(roi, (300, 300), 8, (25, 25, 230), 2)
    cv2.putText(roi, "!", (298, 304), 0, .3, (255, 255, 255), 1)
    result = reader.inspect(roi, modes)
    assert not result["candidates"]
    assert result["observed_enemy_count"] is None


def test_repeated_equally_good_map_placements_are_unknown():
    reader, roi, modes = fixture()
    modes.modes.append(np.eye(3))
    modes.support.append(10)
    assert reader.inspect(roi, modes)["reason"] == "map_registration_unverified"


def test_changed_pixels_keep_separate_observation_fingerprints():
    reader, roi, modes = fixture()
    first = reader.inspect(roi, modes)
    roi[0, 0] = 0
    second = reader.inspect(roi, modes)
    assert first["roi_pixel_sha256"] != second["roi_pixel_sha256"]
    assert first["model_sha256"] == second["model_sha256"]


def test_only_native_roi_geometry_is_accepted():
    reader, _, modes = fixture()
    with pytest.raises(ValueError, match="canonical"):
        reader.inspect(np.zeros((100, 100, 3), np.uint8), modes)
