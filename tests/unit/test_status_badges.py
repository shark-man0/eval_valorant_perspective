from pathlib import Path

import numpy as np
import pytest

from valorant_ai_coach.hud.status_badges import LiteralStatusBadgeReader, badge_boxes


def frame() -> np.ndarray:
    image = np.zeros((1080, 1920, 3), np.uint8)
    image[946:977, 1196:1334] = (40, 40, 160)
    return image


def reader(tmp_path: Path) -> LiteralStatusBadgeReader:
    executable = tmp_path / "tesseract"
    executable.write_bytes(b"fixed-executable")
    paths = (tmp_path / "fast", tmp_path / "best")
    for i, path in enumerate(paths):
        path.mkdir()
        (path / "jpn.traineddata").write_bytes(str(i).encode())
    return LiteralStatusBadgeReader(tesseract=executable, model_directories=paths)


def test_badges_use_fixed_hud_region_and_red_geometry() -> None:
    image = frame()
    assert badge_boxes(image) == [(1196, 946, 138, 31)]
    image[946:977, 1196:1334] = (160, 160, 40)
    assert badge_boxes(image) == []
    assert badge_boxes(np.full((1080, 1920, 3), 255, np.uint8)) == []
    with pytest.raises(ValueError):
        badge_boxes(np.zeros((720, 1280, 3), np.uint8))


@pytest.mark.parametrize("words,expected", [
    (["衰弱", "衰弱"], 1), (["行動妨害", "行動妨害"], 1),
    (["衰弱", "抑制"], 0), (["マークした", "マークした"], 0),
    (["", ""], 0), (["unknown", "unknown"], 0),
])
def test_literal_agreement_never_asserts_owner_or_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, words: list[str], expected: int,
) -> None:
    model = reader(tmp_path)
    replies = iter(words)
    monkeypatch.setattr(model, "_read", lambda *_: {"text": next(replies),
                                                  "token_confidence": [0.]})
    result = model.inspect(frame())
    assert len(result["candidates"]) == expected
    assert result["disadvantageous_effect_active"] is None
    assert result["formal_outputs"] == 0
    if expected:
        assert result["candidates"][0]["affected_side"] == "UNKNOWN"
        assert result["candidates"][0]["duration_sec"] is None
        assert result["candidates"][0]["ocr"][0]["token_confidence"] == [0.]


def test_two_distinct_models_and_unchanged_pins_required(tmp_path: Path) -> None:
    model = reader(tmp_path)
    (model.models[1] / "jpn.traineddata").write_bytes(b"changed")
    with pytest.raises(ValueError, match="models changed"):
        model.inspect(frame())
    (model.models[1] / "jpn.traineddata").write_bytes(b"0")
    with pytest.raises(ValueError, match="Different fixed"):
        LiteralStatusBadgeReader(tesseract=model.executable, model_directories=model.models)
