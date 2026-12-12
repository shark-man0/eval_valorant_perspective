import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from valorant_ai_coach.visual.native_rule_readers import NativeRuleReaders, ReaderOptions


def test_optional_readers_are_off_by_default() -> None:
    readers = NativeRuleReaders(ReaderOptions(), source_sha256="a"*64, timeline_sha256="b"*64)
    assert readers.input_pins == {}
    assert readers.inspect(np.zeros((1080, 1920, 3), np.uint8)) == {}


@pytest.mark.parametrize("options", [
    ReaderOptions(enemy_assets=Path("unused")), ReaderOptions(status_fast=Path("unused")),
    ReaderOptions(ammo_model=Path("unused")),
])
def test_partial_optional_inputs_fail_before_any_models_are_read(options: ReaderOptions) -> None:
    with pytest.raises(ValueError):
        NativeRuleReaders(options, source_sha256="a"*64, timeline_sha256="b"*64)


@pytest.mark.parametrize("mismatch", ["source", "timeline", "atlas"])
def test_enemy_registration_must_belong_to_this_source_and_timeline(
    tmp_path: Path, mismatch: str,
) -> None:
    atlas = tmp_path / "atlas.png"
    cv2.imwrite(str(atlas), np.zeros((50, 50, 4), np.uint8))
    report = {"timeline_sha256": "b"*64, "canonical_pass": {
        "source_sha256": "a"*64,
        "atlas_sha256": hashlib.sha256(atlas.read_bytes()).hexdigest(),
        "registration_modes": [],
    }}
    if mismatch == "timeline":
        report["timeline_sha256"] = "c"*64
    else:
        report["canonical_pass"][f"{mismatch}_sha256"] = "c"*64
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    options = ReaderOptions(enemy_assets=tmp_path / "must-not-be-read", enemy_report=path,
                            enemy_atlas=atlas)
    with pytest.raises(ValueError, match="differs"):
        NativeRuleReaders(options, source_sha256="a"*64, timeline_sha256="b"*64)
