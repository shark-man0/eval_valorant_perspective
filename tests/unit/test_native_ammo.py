from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from subprocess import CompletedProcess

import numpy as np
import pytest

from valorant_ai_coach.hud.native_ammo import (
    NativeAmmoReader,
    NativeAmmoSample,
    magazine_drop_intervals,
)


def samples() -> list[NativeAmmoSample]:
    return [NativeAmmoSample(i*256, Fraction(1, 15360), "a"*64, "b"*64,
                             25 if i < 2 else 24, 75, "rifle", 1, True) for i in range(5)]


def test_transition_keeps_interval_and_never_infers_movement() -> None:
    result = magazine_drop_intervals(samples(), native_step=256)
    assert len(result) == 1
    assert result[0]["interval_ticks"] == [256, 512]
    assert result[0]["witness_ticks"] == [0, 256, 512, 768, 1024]
    assert result[0]["shot_while_moving"] is None
    assert result[0]["physical_shot_time"] == "UNKNOWN"
    assert result[0]["formal_outputs"] == 0


@pytest.mark.parametrize("change", [
    {"tick": 769}, {"magazine": None}, {"reserve": None}, {"reserve": 74},
    {"weapon": None}, {"weapon": "sidearm"}, {"round_no": 2}, {"round_no": None},
    {"own_live_active_observed": False}, {"source_sha256": "c"*64},
    {"time_base": Fraction(1, 90000)}, {"pixel_sha256": ""}, {"magazine": 23},
])
def test_transition_refuses_gaps_unknowns_and_switches(change: dict) -> None:
    frames = samples()
    frames[3] = replace(frames[3], **change)
    assert magazine_drop_intervals(frames, native_step=256) == []


def test_transition_refuses_duplicate_pts_and_guessed_invalid_cadence() -> None:
    frames = samples()
    with pytest.raises(ValueError):
        magazine_drop_intervals(frames, native_step=0)
    frames[2] = replace(frames[2], tick=frames[1].tick)
    with pytest.raises(ValueError):
        magazine_drop_intervals(frames, native_step=256)


def reader(tmp_path: Path) -> NativeAmmoReader:
    executable = tmp_path / "tesseract"
    executable.write_bytes(b"fixed-executable")
    (tmp_path / "eng.traineddata").write_bytes(b"fixed-model")
    return NativeAmmoReader(tesseract=executable, model_directory=tmp_path)


def test_ocr_requires_agreement_and_retains_unknown(monkeypatch: pytest.MonkeyPatch,
                                                   tmp_path: Path) -> None:
    model = reader(tmp_path)
    replies = iter(["25", "25", "75", "15"])
    monkeypatch.setattr(model, "_read", lambda _im: next(replies))
    result = model.inspect(np.zeros((1080, 1920, 3), np.uint8))
    assert result["magazine"]["value"] == 25
    assert result["reserve"]["value"] is None
    assert result["reserve"]["ocr"] == ["75", "15"]
    assert result["formal_outputs"] == 0


def test_ocr_uses_stdin_with_no_shell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    model = reader(tmp_path)

    def run(command: list[str], **kwargs: object) -> CompletedProcess[bytes]:
        assert command[1:3] == ["stdin", "stdout"]
        assert "shell" not in kwargs
        assert kwargs["input"]
        return CompletedProcess(command, 0, b"25\n", b"")

    monkeypatch.setattr("valorant_ai_coach.hud.native_ammo.subprocess.run", run)
    result = model.inspect(np.zeros((1080, 1920, 3), np.uint8))
    assert result["magazine"]["value"] == 25


def test_changed_model_and_scaled_frame_are_rejected(tmp_path: Path) -> None:
    model = reader(tmp_path)
    with pytest.raises(ValueError):
        model.inspect(np.zeros((720, 1280, 3), np.uint8))
    (tmp_path / "eng.traineddata").write_bytes(b"changed")
    with pytest.raises(ValueError, match="model changed"):
        model.inspect(np.zeros((1080, 1920, 3), np.uint8))
