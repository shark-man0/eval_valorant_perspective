"""Separate ontology, fixed reader thresholds and no ownership inference."""
from copy import deepcopy

import numpy as np
import pytest

from tests.unit.test_status_shapes import bank
from valorant_ai_coach.hud.marked_status_shapes import (
    MARKED_WORD,
    WORD_SCOPE,
    MarkedStatusBadgeReader,
)
from valorant_ai_coach.hud.status_shapes import BANK_NAME, SyntheticStatusBadgeReader


def test_marked_uses_a_new_fingerprint_without_changing_the_frozen_seven_word_reader(tmp_path):
    directory = tmp_path / "bank"
    meta = bank(directory)
    old = SyntheticStatusBadgeReader(directory)
    new = MarkedStatusBadgeReader(directory)
    with np.load(directory / BANK_NAME) as archive:
        mask = archive[next(e["key"] for e in meta["templates"] if e["word"] == MARKED_WORD)]
    before = old.classify(mask)
    assert before["negative_family_candidate"] is False
    assert new.fingerprint != old.fingerprint and new.params == old.params
    assert old.classify(mask) == before


@pytest.mark.parametrize("scores,expected", [
    ({MARKED_WORD: .97, "回復": .80, "衰弱": .70}, True),
    ({MARKED_WORD: .89, "回復": .30}, False),
    ({MARKED_WORD: .97, "回復": .96}, False),
    ({MARKED_WORD: .97, "衰弱": .96}, False),
    ({"回復": .99, MARKED_WORD: .70}, False),
])
def test_exact_marked_word_must_clear_the_unchanged_floor_and_all_word_margin(
    tmp_path, monkeypatch, scores, expected,
):
    directory = tmp_path / "bank"
    bank(directory)
    model = MarkedStatusBadgeReader(directory)
    measured = {"box_1080p": [1196, 948, 160, 30], "negative_family_candidate": False,
                "literal_label_ja": None, "word_scores": scores}
    result = {"measurements": [measured], "candidates": [], "formal_outputs": 0,
              "disadvantageous_effect_active": None, "qualification": "development_only",
              "independently_qualified": 0, "confidence_is_probability": False}
    monkeypatch.setattr(model.base, "inspect_status_roi", lambda _: deepcopy(result))
    out = model.inspect(np.zeros((1080, 1920, 3), np.uint8))
    assert bool(out["candidates"]) is expected
    assert out["word_scope"] == WORD_SCOPE and out["model_sha256"] == model.fingerprint
    assert out["formal_outputs"] == 0 and out["disadvantageous_effect_active"] is None
    if expected:
        candidate = out["candidates"][0]
        assert candidate["literal_label_ja"] == MARKED_WORD
        assert candidate["affected_side"] == "UNKNOWN" and candidate["duration_sec"] is None
    assert "native_pixel_sha256" in out
    with pytest.raises(ValueError, match="Native"):
        model.inspect(np.zeros((190, 215, 3), np.uint8))
