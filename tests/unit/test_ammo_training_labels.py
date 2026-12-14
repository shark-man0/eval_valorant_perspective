"""Training annotation integrity, using synthetic contracts rather than digit GT."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import numpy as np
import pytest

from valorant_ai_coach.knowledge.ammo_training_labels import ReviewedAmmoLabels
from valorant_ai_coach.knowledge.template_lineage import SourceLineage


def fixture(tmp_path, *, value=7, status="known"):
    crop = np.zeros((72, 165, 3), np.uint8)
    source = SourceLineage(source_id="synthetic", split="TRAIN", physical_match_id="physical",
                           source_video_sha256="c" * 64, archive="synthetic.zip",
                           archive_sha256="a" * 64, catalog_recording_id="recording",
                           catalog_learning_origin="synthetic_only", original_file_name="video.mp4",
                           original_size_bytes=123, video_identity="synthetic_only")
    data = {"schema": "TRAIN_ammo_crop_labels_v1", "label_source": "ai_visual",
            "status": "provisional", "pixel_layout": "72x165x3_BGR_uint8", "annotations": [{
                "source_id": source.source_id, "source_video_sha256": source.source_video_sha256,
                "archive_sha256": source.archive_sha256, "sec": 30., "region": "magazine",
                "crop_pixel_sha256": hashlib.sha256(crop.tobytes()).hexdigest(),
                "value": value, "status": status}]}
    path = tmp_path / "labels.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path, source, crop, data


def test_label_must_bind_to_the_actual_train_archive_and_pixels(tmp_path):
    path, source, crop, _ = fixture(tmp_path)
    labels = ReviewedAmmoLabels(path, [source])
    assert labels.text(source.archive_sha256, 29., "magazine", crop) == (False, None)
    assert labels.text(source.archive_sha256, 30., "magazine", crop) == (True, "7")
    assert labels.finish()["label_source"] == "ai_visual"
    assert labels.parents == ["recording"]
    with pytest.raises(ValueError, match="twice"):
        labels.text(source.archive_sha256, 30., "magazine", crop)


def test_unknown_is_an_explicit_training_exclusion_not_a_zero_label(tmp_path):
    path, source, crop, _ = fixture(tmp_path, value=None, status="UNKNOWN")
    labels = ReviewedAmmoLabels(path, [source])
    assert labels.text(source.archive_sha256, 30., "magazine", crop) == (True, None)
    assert labels.finish()["unknown_regions"] == 1


@pytest.mark.parametrize("change", ["source", "archive", "pixels", "split", "missing", "duplicate"])
def test_unbound_changed_or_non_train_labels_are_refused(tmp_path, change):
    path, source, crop, data = fixture(tmp_path)
    row = data["annotations"][0]
    if change == "source":
        row["source_video_sha256"] = "d" * 64
    elif change == "archive":
        row["archive_sha256"] = "d" * 64
    elif change == "split":
        source = replace(source, split="VALIDATION")
    elif change == "missing":
        row.pop("value")
    elif change == "duplicate":
        data["annotations"].append(dict(row))
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        labels = ReviewedAmmoLabels(path, [source])
        if change == "pixels":
            crop[0, 0] = 1
            labels.text(source.archive_sha256, 30., "magazine", crop)


@pytest.mark.parametrize("value,status", [(True, "known"), (101, "known"), (None, "known"),
                                         (7, "UNKNOWN")])
def test_invented_or_ambiguous_numeric_labels_are_rejected(tmp_path, value, status):
    path, source, _, _ = fixture(tmp_path, value=value, status=status)
    with pytest.raises(ValueError, match="numeric label"):
        ReviewedAmmoLabels(path, [source])


def test_unused_and_changed_annotations_cannot_silently_enter_the_model(tmp_path):
    path, source, crop, _ = fixture(tmp_path)
    labels = ReviewedAmmoLabels(path, [source])
    with pytest.raises(ValueError, match="present and consumed"):
        labels.finish()
    labels.text(source.archive_sha256, 30., "magazine", crop)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="changed"):
        labels.finish()
