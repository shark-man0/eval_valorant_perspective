"""Shape-bank contracts; synthetic masks are not evidence of semantic accuracy."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from scripts.knowledge.build_status_shape_bank import build
from valorant_ai_coach.hud.status_badges import LABELS
from valorant_ai_coach.hud.status_shapes import (
    ALL_WORDS,
    BANK_NAME,
    MANIFEST_NAME,
    ShapeParameters,
    SyntheticStatusBadgeReader,
    normalized_mask,
    word_mask,
)
from valorant_ai_coach.visual.native_rule_readers import NativeRuleReaders, ReaderOptions


def bank(path: Path, *, ambiguous: bool = False) -> dict:
    path.mkdir()
    arrays, entries = {}, []
    for i, word in enumerate(sorted(ALL_WORDS)):
        mask = np.zeros((28, 60), np.uint8)
        rng = np.random.default_rng(100 + (0 if ambiguous and word in LABELS else i + 1))
        mask.reshape(-1)[rng.choice(mask.size, 100, replace=False)] = 1
        arrays[f"template_{i:04d}"] = mask
        entries.append({"key": f"template_{i:04d}", "word": word,
                        "font_sha256": "a" * 64, "size": 20})
    np.savez_compressed(path / BANK_NAME, **arrays)
    meta = {"schema": "synthetic_status_shape_bank_v2",
            "template_origin": "fixed_external_fonts", "recording_pixel_templates": 0,
            "fonts": [{"sha256": "a" * 64}], "renderer": {"name": "synthetic_test_only"},
            "sha256": hashlib.sha256((path / BANK_NAME).read_bytes()).hexdigest(),
            "templates": entries}
    (path / MANIFEST_NAME).write_text(json.dumps(meta), encoding="utf-8")
    return meta


def test_identical_distinct_word_mask_is_only_a_candidate_measurement(tmp_path):
    path = tmp_path / "bank"
    meta = bank(path)
    model = SyntheticStatusBadgeReader(path)
    with np.load(path / BANK_NAME) as archive:
        key = next(e["key"] for e in meta["templates"] if e["word"] in LABELS)
        result = model.classify(archive[key])
    assert result["literal_label_ja"] in LABELS
    assert result["negative_family_candidate"] is True
    assert result["glyph_agreement"] == 1.
    assert result["confidence_is_probability"] is False


def test_indistinguishable_words_remain_unknown(tmp_path):
    path = tmp_path / "bank"
    meta = bank(path, ambiguous=True)
    model = SyntheticStatusBadgeReader(path)
    with np.load(path / BANK_NAME) as archive:
        key = next(e["key"] for e in meta["templates"] if e["word"] in LABELS)
        result = model.classify(archive[key])
    assert result["glyph_agreement"] == 1. and result["word_margin"] == 0.
    assert result["literal_label_ja"] is None
    assert result["negative_family_candidate"] is True


@pytest.mark.parametrize("change", ["bytes", "origin", "recording", "font", "word", "missing"])
def test_changed_or_incomplete_bank_fails_closed(tmp_path, change):
    path = tmp_path / "bank"
    meta = bank(path)
    if change == "bytes":
        (path / BANK_NAME).write_bytes((path / BANK_NAME).read_bytes() + b"changed")
    else:
        if change == "origin":
            meta["template_origin"] = "recording_pixels"
        elif change == "recording":
            meta["recording_pixel_templates"] = 1
        elif change == "font":
            meta["fonts"][0]["sha256"] = "not-a-pin"
        elif change == "word":
            meta["templates"][0]["word"] = "unrelated HUD text"
        else:
            meta["templates"].pop()
        (path / MANIFEST_NAME).write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(ValueError):
        SyntheticStatusBadgeReader(path)


def test_partial_lower_duration_bar_is_removed_without_removing_word_pixels():
    image = np.full((24, 87, 3), (20, 20, 180), np.uint8)
    image[1:17, 20:60] = (230, 230, 230)
    expected = word_mask(image, ShapeParameters())
    image[22:24, :47] = (230, 230, 230)
    assert np.array_equal(word_mask(image, ShapeParameters()), expected)
    assert normalized_mask(np.zeros((20, 50), np.uint8)) is None


def test_roi_output_does_not_claim_a_full_frame_or_effect_owner(tmp_path, monkeypatch):
    path = tmp_path / "bank"
    bank(path)
    model = SyntheticStatusBadgeReader(path)
    image = np.zeros((1080, 1920, 3), np.uint8)
    cv2.rectangle(image, (1196, 948), (1317, 975), (20, 20, 180), -1)
    image[953:968, 1238:1258] = (230, 230, 230)
    monkeypatch.setattr(model, "classify", lambda _: {"literal_label_ja": "衰弱",
                                                    "negative_family_candidate": True,
                                                    "glyph_agreement": .95, "word_margin": .4})
    roi_result = model.inspect_status_roi(image[800:990, 1180:1395])
    assert "native_pixel_sha256" not in roi_result
    assert roi_result["formal_outputs"] == 0
    assert roi_result["disadvantageous_effect_active"] is None
    assert roi_result["candidates"][0]["affected_side"] == "UNKNOWN"
    result = model.inspect(image)
    assert result["native_pixel_sha256"] == hashlib.sha256(image.tobytes()).hexdigest()
    with pytest.raises(ValueError, match="Native"):
        model.inspect(image[800:990, 1180:1395])


def test_shape_option_reaches_probe_supplier_and_is_off_by_default(tmp_path):
    path = tmp_path / "bank"
    bank(path)
    image = np.zeros((1080, 1920, 3), np.uint8)
    default = NativeRuleReaders(ReaderOptions(), source_sha256="b" * 64,
                                timeline_sha256="c" * 64)
    assert default.inspect(image) == {}
    enabled = NativeRuleReaders(ReaderOptions(status_shapes=path), source_sha256="b" * 64,
                                timeline_sha256="c" * 64)
    result = enabled.inspect(image)["synthetic_status_badges"]
    assert result["status"] == "UNKNOWN" and result["formal_outputs"] == 0
    assert enabled.input_pins["status_shapes"] == result["model_sha256"]


@pytest.mark.parametrize("params", [{"score_min": float("nan")}, {"margin_min": -1.},
                                     {"white_value_min": 256}])
def test_invalid_parameters_are_refused(params):
    with pytest.raises(ValueError):
        ShapeParameters(**params)


def test_builder_refuses_git_existing_output_and_duplicate_fonts_before_rendering(tmp_path):
    (tmp_path / ".git").mkdir()
    with pytest.raises(ValueError, match="outside Git"):
        build([tmp_path / "not-read.ttf"], tmp_path / "output")
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    with pytest.raises(ValueError, match="Distinct"):
        build([tmp_path / "same.ttf"] * 2, outside)


def test_a_matching_contrast_word_does_not_establish_a_negative_effect(tmp_path):
    path = tmp_path / "bank"
    meta = bank(path)
    model = SyntheticStatusBadgeReader(path)
    with np.load(path / BANK_NAME) as archive:
        key = next(e["key"] for e in meta["templates"] if e["word"] not in LABELS)
        result = model.classify(archive[key])
    assert result["negative_family_candidate"] is False
    assert result["literal_label_ja"] is None


def test_ambiguity_between_a_negative_and_contrast_word_stays_unknown(tmp_path):
    path = tmp_path / "bank"
    meta = bank(path)
    with np.load(path / BANK_NAME) as archive:
        arrays = {k: archive[k] for k in archive.files}
    positive = next(e["key"] for e in meta["templates"] if e["word"] in LABELS)
    contrast = next(e["key"] for e in meta["templates"] if e["word"] not in LABELS)
    arrays[contrast] = arrays[positive].copy()
    np.savez_compressed(path / BANK_NAME, **arrays)
    meta["sha256"] = hashlib.sha256((path / BANK_NAME).read_bytes()).hexdigest()
    (path / MANIFEST_NAME).write_text(json.dumps(meta), encoding="utf-8")
    result = SyntheticStatusBadgeReader(path).classify(arrays[positive])
    assert result["negative_family_margin"] == 0.
    assert result["negative_family_candidate"] is False
    assert result["literal_label_ja"] is None
