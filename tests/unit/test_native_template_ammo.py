"""Current TRAIN ancestry is required before a private template bank is decoded."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import numpy as np
import pytest

from valorant_ai_coach.hud.native_template_ammo import NativeTemplateAmmoReader
from valorant_ai_coach.knowledge.ammo_reader import MagazineReading
from valorant_ai_coach.visual.native_rule_readers import NativeRuleReaders, ReaderOptions


def fixture(tmp_path):
    folder = tmp_path / "hud_templates"
    folder.mkdir()
    rng = np.random.default_rng(41)
    np.savez(folder / "ammo_digits_v1.npz", digits=rng.normal(size=(10, 20, 14)),
             reserve=rng.normal(size=(10, 20, 14)))
    bank_sha = hashlib.sha256((folder / "ammo_digits_v1.npz").read_bytes()).hexdigest()
    meta = {"sha256": bank_sha, "lineage": {"split": "TRAIN", "sources": [{
        "catalog_recording_id": "recording", "source_video_sha256": "c" * 64,
        "source_id": "training_source", "physical_match_id": "physical"}]}}
    manifest = folder / "ammo_digits_v1.json"
    manifest.write_text(json.dumps(meta), encoding="utf-8")
    artifact = SimpleNamespace(kind="model", sha256=bank_sha, artifact_id="model",
                               producer={"name": "TRAIN_ammo_digit_templates_v1",
                                         "manifest_sha256": hashlib.sha256(
                                             manifest.read_bytes()).hexdigest()})
    recording = SimpleNamespace(split="DEVELOPMENT", source_sha256="c" * 64,
                                learning={"split": "TRAIN", "registry_source_id": "training_source",
                                          "registry_physical_match_id": "physical"})
    called = []
    catalog = SimpleNamespace(state=SimpleNamespace(artifacts={"model": artifact},
                              recordings={"recording": recording},
                              ancestry=lambda _: {"recording"}),
                              guard=lambda *args: called.append(args))
    return catalog, artifact, recording, called


def test_snapshot_exposes_measurements_without_claiming_shot_movement_or_owner(
    tmp_path, monkeypatch,
):
    catalog, _, _, called = fixture(tmp_path)
    model = NativeTemplateAmmoReader(tmp_path, catalog)
    monkeypatch.setattr(model.reader, "read", lambda _: MagazineReading(7, 1, .95))
    monkeypatch.setattr(model.reader, "read_reserve", lambda _: MagazineReading(None, 2, .6))
    result = model.inspect(np.zeros((1080, 1920, 3), np.uint8))
    assert called == [(["recording"], "development_analysis")]
    assert result["magazine"]["value"] == 7
    assert result["reserve"]["value"] is None
    assert result["magazine"]["confidence_is_probability"] is False
    assert result["weapon"] is None and result["shot_while_moving"] is None
    assert result["native_camera_qualification"] == "UNVERIFIED"
    assert result["physical_shot_time"] == "UNKNOWN" and result["formal_outputs"] == 0


@pytest.mark.parametrize("change", ["unregistered", "manifest", "protected", "validation",
                                     "ancestry", "bytes"])
def test_stale_unregistered_or_non_train_models_fail_closed(tmp_path, monkeypatch, change):
    catalog, artifact, recording, _ = fixture(tmp_path)
    if change == "unregistered":
        catalog.state.artifacts = {}
    elif change == "manifest":
        artifact.producer["manifest_sha256"] = "f" * 64
    elif change == "protected":
        recording.split = "QUALIFICATION"
    elif change == "validation":
        recording.learning["split"] = "VALIDATION"
    elif change == "ancestry":
        catalog.state.ancestry = lambda _: {"recording", "hidden_parent"}
    else:
        path = tmp_path / "hud_templates/ammo_digits_v1.npz"
        path.write_bytes(path.read_bytes() + b"changed")
    # Admission and hash verification happen before parsing model arrays.
    monkeypatch.setattr("valorant_ai_coach.hud.native_template_ammo.np.load",
                        lambda *args, **kwargs: pytest.fail("unadmitted arrays were decoded"))
    with pytest.raises(ValueError):
        NativeTemplateAmmoReader(tmp_path, catalog)


def test_option_needs_a_current_catalog_before_reading_templates(tmp_path):
    with pytest.raises(ValueError, match="current recording catalog"):
        NativeRuleReaders(ReaderOptions(ammo_templates=tmp_path / "must-not-be-read"),
                          source_sha256="a" * 64, timeline_sha256="b" * 64)


def test_optional_template_supplier_is_connected_and_never_combines_outputs(tmp_path):
    catalog, _, _, _ = fixture(tmp_path)
    readers = NativeRuleReaders(ReaderOptions(ammo_templates=tmp_path),
                                source_sha256="a" * 64, timeline_sha256="b" * 64, catalog=catalog)
    result = readers.inspect(np.zeros((1080, 1920, 3), np.uint8))
    assert set(result) == {"native_template_ammo"}
    assert result["native_template_ammo"]["formal_outputs"] == 0
    assert "ammo_templates" in readers.input_pins
