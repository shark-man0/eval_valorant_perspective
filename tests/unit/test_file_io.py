"""Shared file helpers: a saved file is the old one or the new one, never half of one."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from valorant_ai_coach import file_io
from valorant_ai_coach.application.hud_video_processor import HudVideoProcessingError
from valorant_ai_coach.application.timeline_video_processor import TimelineVideoProcessor
from valorant_ai_coach.learning.model_registry import ModelRegistry


def test_hash_is_the_same_for_a_file_longer_than_one_block(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(file_io, "_CHUNK", 7)
    path = tmp_path / "a.bin"
    path.write_bytes(bytes(range(100)))
    assert file_io.sha256_file(path) == hashlib.sha256(bytes(range(100))).hexdigest()


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_a_failed_write_keeps_the_old_file(tmp_path: Path, monkeypatch, step: str) -> None:
    path = tmp_path / "state.json"
    file_io.write_json_atomic(path, {"メモ": 1})

    def fail(*args: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, step, fail)
    with pytest.raises(OSError, match="No space"):
        file_io.write_json_atomic(path, {"メモ": 2})
    assert json.loads(path.read_text(encoding="utf-8")) == {"メモ": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_an_interrupted_binding_does_not_block_the_next_start(tmp_path: Path,
                                                              monkeypatch) -> None:
    binding = {"source_sha256": "a" * 64}
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lambda *args: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            TimelineVideoProcessor._bind(tmp_path, binding)
    assert not (tmp_path / "binding.json").exists()
    TimelineVideoProcessor._bind(tmp_path, binding)
    TimelineVideoProcessor._bind(tmp_path, binding)
    with pytest.raises(HudVideoProcessingError, match="再開できません"):
        TimelineVideoProcessor._bind(tmp_path, {"source_sha256": "b" * 64})


def test_model_history_keeps_unicode_line_separators_in_one_entry(tmp_path: Path) -> None:
    registry = ModelRegistry(tmp_path)
    registry._log("retire", reason="一行目\u2028二行目\u0085三行目")
    registry._log("activate", reason="x")
    assert [entry["event"] for entry in registry.history()] == ["retire", "activate"]
