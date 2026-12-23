"""Pixel admission, raw quality, owner uncertainty and the real DEC-03 path."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, replace
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from tests.unit.test_second_feature_promotion import observation
from tests.unit.test_timeline_formal_promotion import SOURCE_VIDEO, two_rounds
from valorant_ai_coach.application.timeline_evaluation import (
    check_consistency,
    evaluate_timeline,
    persist_evaluation,
    run,
    scorability,
)
from valorant_ai_coach.facts import FactBuilder
from valorant_ai_coach.facts import status_review as review
from valorant_ai_coach.facts.reviewed_status import ReviewedStatusPromoter
from valorant_ai_coach.facts.timeline_promotion import TimelinePromoter
from valorant_ai_coach.storage import SQLiteRepository
from valorant_ai_coach.temporal.evidence import freeze_native_sample

BOX = [1196, 946, 116, 32]


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def prediction(positive=True):
    row = {"box_1080p": BOX}
    return {"measurements": [row], "candidates": [row] if positive else []}


def annotation(negative=True, unknown=False):
    word = None if unknown else "衰弱" if negative else "マークした"
    return {"frame_unknown": unknown,
            "visible_words_top_to_bottom": [word],
            "proposals": [{"box_1080p": BOX,
                           "negative_family": None if unknown else negative,
                           "label_source": "ai_visual"}]}


def fixture(tmp_path, monkeypatch, *, positives=40, incorrect=0, unresolved=False, fresh=False):
    bundle = two_rounds()
    native, cohort, rounds, annotations = {}, [], [], {}
    for i in range(positives + 1):
        sec = 30 + i * 100
        image = np.full((1080, 1920, 3), i, np.uint8)
        ok, encoded = cv2.imencode(".png", image)
        assert ok
        original = freeze_native_sample({
            "source_id": "synthetic", "source_sha256": "a" * 64,
            "acquisition_id": "epoch", "native_epoch": "epoch",
            "native_pts_tick": sec, "native_time_base": "1",
            "acquired_frame_sha256": hashlib.sha256(encoded.tobytes()).hexdigest(),
            "native_pixel_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
            "frame_size_px": [1920, 1080],
        })
        sample = original
        if fresh and i == 0:
            image[-1, -1, 0] = 1
            ok, encoded = cv2.imencode(".png", image)
            assert ok
            sample = freeze_native_sample({
                **{k: v for k, v in original.items() if k != "sample_sha256"},
                "acquisition_id": "new", "native_epoch": "new",
                "acquired_frame_sha256": hashlib.sha256(encoded.tobytes()).hexdigest(),
                "native_pixel_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
            })
        path = tmp_path / f"frame-{i:03d}.png"
        path.write_bytes(encoded.tobytes())

        def claim(value):
            return {"value": value, "hypotheses": [value], "reason": "current_observation",
                    "origin": "observation_projection", "evidence_ids": ["obs"]}

        native[original["sample_sha256"]] = {
            "sample": original, "camera": claim("SELF"), "life": claim("ALIVE")}
        cohort.append({"index": i, "recording_id": "synthetic", "sample": sample,
                       "canonical_sample": original, "native_path": str(path), "sec": sec,
                       "round_no": i + 1, "timeline_sha256": "b" * 64,
                       "selection_output_PRIVATE": prediction(i < positives)})
        rounds.append({"round_no": i + 1, "start": {"time_sec": sec - 10},
                       "end": {"time_sec": sec + 30}})
        annotations[str(i)] = annotation(i >= incorrect, unresolved and i == 0)
    bundle["native_frames"] = deepcopy(native)
    bundle["seconds"][30]["sample_refs"] = [cohort[0]["canonical_sample"]["sample_sha256"]]
    index = write(tmp_path / "index.json", {"source": {"source_sha256": "a" * 64},
                  "input_sha256": "b" * 64, "native_frames": native})
    for row in cohort:
        row["index_sha256"] = index["sha256"]
    round_ref = write(tmp_path / "rounds.json", {"formal_promotion": {"rounds": rounds}})

    class Reader:
        fingerprint = "c" * 64

        def __init__(self, bank):
            pass

        def inspect(self, image):
            return prediction(int(image[0, 0, 0]) < positives)

    monkeypatch.setattr(review, "SyntheticStatusBadgeReader", Reader)
    frozen = write(tmp_path / "frozen.json", {
        "model_sha256": Reader.fingerprint, "parameters": asdict(review.ShapeParameters()),
        "precision_wilson95_lower_target": .90,
        "all_correct_positive_frame_wilson95_lower_target": .90})
    cohort_ref = write(tmp_path / "cohort.json", cohort)
    scoring = write(tmp_path / "scoring.json", {
        "fixed_all_cases": len(cohort), "model_protocol_sha256": frozen["sha256"],
        "cohort_sha256": cohort_ref["sha256"], "precision_wilson95_lower_target": .90,
        "all_correct_positive_frame_wilson95_lower_target": .90})
    labels = write(tmp_path / "labels.json", {
        "annotations": annotations, "cohort_sha256": cohort_ref["sha256"],
        "scoring_protocol_sha256": scoring["sha256"], "model_outputs_inspected": False,
        "label_source": "ai_visual", "status": "provisional"})
    pin = write(tmp_path / "pin.json", {
        "labels_sha256": labels["sha256"], "cohort_sha256": cohort_ref["sha256"],
        "scoring_protocol_sha256": scoring["sha256"],
        "model_protocol_sha256": frozen["sha256"], "model_outputs_inspected_before_pin": False})
    manifest = {"schema": "reviewed_negative_status_v1", "label_source": "ai_visual",
                "status": "provisional", "independently_qualified": 0,
                "development_recordings": {"synthetic": "a" * 64}, "batches": [{
                    "frozen_protocol": frozen, "cohort": cohort_ref, "scoring_protocol": scoring,
                    "labels": labels, "label_pin": pin}], "bindings": [{
                        "recording_id": "synthetic", "source_sha256": "a" * 64,
                        "index": index, "rounds": round_ref}]}
    path = tmp_path / "manifest.json"
    write(path, manifest)
    catalog = SimpleNamespace(guard=lambda *args: None, state=SimpleNamespace(recordings={
        "synthetic": SimpleNamespace(development_authorised=True, source_sha256="a" * 64,
                                     learning={})}))
    return bundle, path, catalog


def test_wrong_box_is_not_rescued_by_a_negative_word_elsewhere():
    other = [1196, 910, 116, 32]
    out = {"measurements": [{"box_1080p": BOX}, {"box_1080p": other}],
           "candidates": [{"box_1080p": BOX}]}
    label = annotation(False)
    label["visible_words_top_to_bottom"].append("衰弱")
    label["proposals"].append({"box_1080p": other, "negative_family": True})
    assert asdict(review.status_agreement(out, label)) == {
        "correct": 0, "incorrect": 1, "missed": 1, "unknown": 0}


def test_status_reaches_fact_selector_and_sqlite_without_inventing_a_trigger(tmp_path, monkeypatch):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    q = review.ReviewedStatusQuality.load(path, catalog, tmp_path)
    assert q.lower > .90 and q.metrics["correct"] == 40 and q.metrics["missed"] == 1
    features = [observation(s, charges=(1., 1., 0., 0.) if s < 30 else (0., 1., 0., 0.))
                for s in range(len(bundle["seconds"]))]
    args = {"source_video": SOURCE_VIDEO, "promoter": TimelinePromoter()}
    baseline = evaluate_timeline(bundle, match_id="DEV-base", **args)
    assert baseline.status_effects is None
    only_status = evaluate_timeline(bundle, match_id="DEV-only", **args,
                                   status_effect_promoter=ReviewedStatusPromoter(q, "b" * 64))
    assert scorability(only_status)["per_rule"].get("DEC-03", {}).get("ready_for_api", 0) == 0
    result = evaluate_timeline(bundle, match_id="DEV-status", **args,
                               second_features=(features, "a" * 64),
                               status_effect_promoter=ReviewedStatusPromoter(q, "b" * 64))
    assert result.status_effects["counts"]["status_effect"] == 1
    event = next(e for e in result.packages[0]["events"] if e["type"] == "status_effect")
    assert event["event_id"].startswith("tl-") and event["attributes"]["affected_side"] == "player"
    assert event["attributes"]["literal_subtype"] is None
    assert event["attributes"]["reviewed_words_ja"] == ["衰弱"]
    assert event["attributes"]["duration_sec"] is None
    assert event["attributes"]["independently_qualified"] == 0
    enriched = FactBuilder().enrich(result.packages[0])
    assert any(f["key"] == "disadvantageous_effect_active" and f["value"] is True
               for f in enriched["deterministic_facts"])
    assert scorability(result)["per_rule"]["DEC-03"]["ready_for_api"] == 1
    stored = persist_evaluation(SQLiteRepository(tmp_path / "app.db"), result,
                                source_video_path=tmp_path / "video.mp4", source=bundle["source"])
    assert check_consistency(result, stored) == []


def test_adding_a_status_keeps_an_own_kill_before_the_death_in_the_same_second(
    tmp_path, monkeypatch,
):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    q = review.ReviewedStatusQuality.load(path, catalog, tmp_path)
    round_ = SimpleNamespace(round_no=1, confirmed=True, start=SimpleNamespace(time_sec=20.),
                             end=SimpleNamespace(time_sec=60.))
    promotion = SimpleNamespace(rounds=[round_], policy=TimelinePromoter().policy)
    # The ids sort the other way round, so sorting by id would put the death first.
    kill = {"event_id": "tl-z-kill", "type": "kill", "time_sec": 40., "actor": "player",
            "attributes": {"feed_sec": 41, "feed_row": 0}}
    death = {"event_id": "tl-a-death", "type": "player_death", "time_sec": 40.,
             "actor": "player", "attributes": {"evidence_provenance": {
                 "elimination_sec": 40, "ordered_after": {"feed_sec": 41, "feed_row": 0}}}}
    round_.events = [kill, death]
    ReviewedStatusPromoter(q, "b" * 64).augment(bundle, promotion)
    assert [e["type"] for e in round_.events] == ["status_effect", "kill", "player_death"]


@pytest.mark.parametrize("change", ["pixels", "labels", "index", "model", "protected"])
def test_changed_inputs_and_protected_sources_fail_closed(tmp_path, monkeypatch, change):
    _, path, catalog = fixture(tmp_path, monkeypatch)
    if change in {"labels", "index"}:
        p = tmp_path / f"{change}.json"
        p.write_bytes(p.read_bytes() + b" ")
    elif change == "pixels":
        (tmp_path / "frame-000.png").write_bytes(b"invalid")
    elif change == "model":
        review.SyntheticStatusBadgeReader.fingerprint = "d" * 64
    else:
        catalog.state.recordings["synthetic"].development_authorised = False
        monkeypatch.setattr(review, "SyntheticStatusBadgeReader",
                            lambda *a: pytest.fail("protected-source bank was opened"))
    with pytest.raises(ValueError):
        review.ReviewedStatusQuality.load(path, catalog, tmp_path)


@pytest.mark.parametrize("kwargs", [{"incorrect": 5}, {"positives": 24}])
def test_quality_cannot_pass_by_filtering_errors_or_using_too_few_positives(
    tmp_path, monkeypatch, kwargs,
):
    _, path, catalog = fixture(tmp_path, monkeypatch, **kwargs)
    with pytest.raises(ValueError, match="Raw status review fails"):
        review.ReviewedStatusQuality.load(path, catalog, tmp_path)


@pytest.mark.parametrize("kwargs,metric", [({"unresolved": True}, "unknown"),
                                        ({"fresh": True}, "new_acquisition_not_original")])
def test_unknown_and_fresh_pixels_cannot_inherit_original_ownership(
    tmp_path, monkeypatch, kwargs, metric,
):
    bundle, path, catalog = fixture(tmp_path, monkeypatch, **kwargs)
    q = review.ReviewedStatusQuality.load(path, catalog, tmp_path)
    assert q.metrics[metric] == 1 and len(q.points) == 39
    result = evaluate_timeline(bundle, match_id="DEV-reject", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(),
                               status_effect_promoter=ReviewedStatusPromoter(q, "b" * 64))
    assert result.status_effects["counts"].get("status_effect", 0) == 0


@pytest.mark.parametrize("change", ["inferred", "spectator", "reference", "native", "hypotheses"])
def test_changed_shared_or_native_claims_withhold_status(tmp_path, monkeypatch, change):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    q = review.ReviewedStatusQuality.load(path, catalog, tmp_path)
    if change == "inferred":
        bundle["seconds"][30]["round_state"]["status"] = "INFERRED"
    elif change == "spectator":
        bundle["seconds"][30]["camera_state"]["value"] = "SPECTATOR"
    elif change == "reference":
        bundle["seconds"][30]["sample_refs"] = []
    elif change == "native":
        frame = bundle["native_frames"][q.points[0].sample["sample_sha256"]]
        frame["camera"]["reason"] = "inferred"
    else:
        bundle["native_frames"][q.points[0].sample["sample_sha256"]]["camera"]["hypotheses"].append(
            "REMOTE")
    result = evaluate_timeline(bundle, match_id="DEV-reject", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(),
                               status_effect_promoter=ReviewedStatusPromoter(q, "b" * 64))
    assert result.status_effects["counts"].get("status_effect", 0) == 0


def test_cli_is_off_by_default_and_requires_complete_inputs_before_reading(tmp_path):
    args = {"timeline_path": tmp_path / "absent.json", "output": tmp_path / "out",
            "match_id": "DEV-optin"}
    with pytest.raises(ValueError, match="formal-status-effects"):
        run(**args, formal_status_review_path=tmp_path / "review.json")
    with pytest.raises(ValueError, match="正式状態異常には"):
        run(**args, formal_status_effects=True)


def test_cli_uses_the_original_digest_and_persists_reviewed_status(tmp_path, monkeypatch):
    from valorant_ai_coach.recordings.catalog import RecordingCatalog

    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    q = review.ReviewedStatusQuality.load(path, catalog, tmp_path)
    timeline = tmp_path / "timeline.json"
    reference = write(timeline, bundle)
    bindings = deepcopy(q.bindings)
    bindings["a" * 64]["timeline_sha256"] = reference["sha256"]
    q = replace(q, bindings=bindings, points=tuple(
        replace(p, timeline_sha256=reference["sha256"]) for p in q.points))
    monkeypatch.setattr(RecordingCatalog, "__init__", lambda *a: None)
    monkeypatch.setattr(review.ReviewedStatusQuality, "load", lambda *a: q)
    report = run(timeline_path=timeline, output=tmp_path / "evaluated", match_id="DEV-cli",
                 database=tmp_path / "cli.db", formal_status_effects=True,
                 formal_status_review_path=path, formal_status_catalog_path=tmp_path / "catalog",
                 formal_status_bank_path=tmp_path / "bank")
    assert report["status_effect_promotion"]["counts"]["status_effect"] == 1


def repin(tmp_path, path):
    """Keep intentional semantic fixture changes bound to their public inputs."""
    manifest = json.loads(path.read_bytes())
    batch = manifest["batches"][0]
    for name in ("cohort", "labels"):
        ref = batch[name]
        ref["sha256"] = hashlib.sha256((tmp_path / ref["path"]).read_bytes()).hexdigest()
    scoring_path = tmp_path / batch["scoring_protocol"]["path"]
    scoring = json.loads(scoring_path.read_bytes())
    scoring["cohort_sha256"] = batch["cohort"]["sha256"]
    batch["scoring_protocol"] = write(scoring_path, scoring)
    labels_path = tmp_path / batch["labels"]["path"]
    labels = json.loads(labels_path.read_bytes())
    labels["cohort_sha256"] = batch["cohort"]["sha256"]
    labels["scoring_protocol_sha256"] = batch["scoring_protocol"]["sha256"]
    batch["labels"] = write(labels_path, labels)
    batch["label_pin"] = write(tmp_path / "pin.json", {
        "labels_sha256": batch["labels"]["sha256"],
        "cohort_sha256": batch["cohort"]["sha256"],
        "scoring_protocol_sha256": batch["scoring_protocol"]["sha256"],
        "model_protocol_sha256": batch["frozen_protocol"]["sha256"],
        "model_outputs_inspected_before_pin": False})
    write(path, manifest)


def test_missing_a_second_visible_word_is_reported_and_never_promoted(tmp_path, monkeypatch):
    _, path, catalog = fixture(tmp_path, monkeypatch, positives=35)
    labels = json.loads((tmp_path / "labels.json").read_bytes())
    labels["annotations"]["0"]["visible_words_top_to_bottom"].append("スロウ")
    write(tmp_path / "labels.json", labels)
    repin(tmp_path, path)
    # "A negative effect is active" holds in 35/35 frames; one frame is not fully read.
    q = review.ReviewedStatusQuality.load(path, catalog, tmp_path)
    assert q.metrics["all_correct_frames"] == 35 and q.lower >= .90
    assert q.metrics["fully_read_frames"] == 34 and q.fully_read_lower < .90
    assert q.metrics["missed"] == 2  # the added word and the control frame's word
    assert len(q.points) == 34 and all(p.sec != 30 for p in q.points)


def test_a_wrong_proposal_still_fails_the_same_size_of_sample(tmp_path, monkeypatch):
    _, path, catalog = fixture(tmp_path, monkeypatch, positives=35, incorrect=1)
    with pytest.raises(ValueError, match="Raw status review fails"):
        review.ReviewedStatusQuality.load(path, catalog, tmp_path)


def test_duplicate_positive_rounds_cannot_inflate_the_quality_sample(tmp_path, monkeypatch):
    _, path, catalog = fixture(tmp_path, monkeypatch)
    cohort = json.loads((tmp_path / "cohort.json").read_bytes())
    cohort[1]["round_no"] = cohort[0]["round_no"]
    write(tmp_path / "cohort.json", cohort)
    manifest = json.loads(path.read_bytes())
    rounds_path = tmp_path / "rounds.json"
    rounds = json.loads(rounds_path.read_bytes())
    rounds["formal_promotion"]["rounds"][1]["round_no"] = 1
    manifest["bindings"][0]["rounds"] = write(rounds_path, rounds)
    write(path, manifest)
    repin(tmp_path, path)
    with pytest.raises(ValueError, match="At most one status-positive frame"):
        review.ReviewedStatusQuality.load(path, catalog, tmp_path)


def test_a_case_cannot_be_dropped_without_updating_the_fixed_denominator(tmp_path, monkeypatch):
    _, path, catalog = fixture(tmp_path, monkeypatch)
    cohort = json.loads((tmp_path / "cohort.json").read_bytes())[:-1]
    write(tmp_path / "cohort.json", cohort)
    repin(tmp_path, path)
    with pytest.raises(ValueError, match="Every fixed status review case"):
        review.ReviewedStatusQuality.load(path, catalog, tmp_path)


def test_known_negative_family_can_keep_the_literal_subtype_unknown():
    label = annotation(True)
    label["visible_words_top_to_bottom"] = [None]
    label["visible_negative_family_top_to_bottom"] = [True]
    assert asdict(review.status_agreement(prediction(), label)) == {
        "correct": 1, "incorrect": 0, "missed": 0, "unknown": 0}
    label["visible_words_top_to_bottom"] = ["マークした"]
    with pytest.raises(ValueError, match="preserve literal uncertainty"):
        review.status_agreement(prediction(), label)


def test_unassigned_recordings_of_the_same_catalog_match_cannot_double_count(
    tmp_path, monkeypatch,
):
    _, path, catalog = fixture(tmp_path, monkeypatch)
    catalog.state.recordings["synthetic"].physical_match_id = "same-match"
    catalog.state.recordings["second"] = SimpleNamespace(
        development_authorised=True, source_sha256="d" * 64, learning={},
        physical_match_id="same-match")
    manifest = json.loads(path.read_bytes())
    cohort = json.loads((tmp_path / "cohort.json").read_bytes())
    case = cohort[1]
    original = freeze_native_sample({
        **{k: v for k, v in case["canonical_sample"].items() if k != "sample_sha256"},
        "source_id": "second", "source_sha256": "d" * 64})
    native = json.loads((tmp_path / "index.json").read_bytes())["native_frames"][
        case["canonical_sample"]["sample_sha256"]]
    native["sample"] = original
    index = write(tmp_path / "second-index.json", {
        "source": {"source_sha256": "d" * 64}, "input_sha256": "b" * 64,
        "native_frames": {original["sample_sha256"]: native}})
    second_round = {"round_no": 1, "start": {"time_sec": 120}, "end": {"time_sec": 160}}
    rounds = write(tmp_path / "second-rounds.json", {
        "formal_promotion": {"rounds": [second_round]}})
    case.update(recording_id="second", sample=original, canonical_sample=original,
                round_no=1, index_sha256=index["sha256"])
    write(tmp_path / "cohort.json", cohort)
    manifest["development_recordings"]["second"] = "d" * 64
    manifest["bindings"].append({"recording_id": "second", "source_sha256": "d" * 64,
                                 "index": index, "rounds": rounds})
    write(path, manifest)
    repin(tmp_path, path)
    with pytest.raises(ValueError, match="At most one status-positive frame"):
        review.ReviewedStatusQuality.load(path, catalog, tmp_path)


def test_further_fixed_batches_keep_all_previous_cases_and_quality_requirements(
    tmp_path, monkeypatch,
):
    _, path, catalog = fixture(tmp_path, monkeypatch)
    manifest = json.loads(path.read_bytes())
    original = manifest["batches"][0]
    cases = json.loads((tmp_path / "cohort.json").read_bytes())
    old_labels = json.loads((tmp_path / "labels.json").read_bytes())
    batches = []
    for start, end in ((0, 14), (14, 27), (27, 41)):
        subset = deepcopy(cases[start:end])
        annotations = {str(i): old_labels["annotations"][str(c["index"])]
                       for i, c in enumerate(subset)}
        for i, case in enumerate(subset):
            case["index"] = i
        batch = {"frozen_protocol": original["frozen_protocol"]}
        batch["cohort"] = write(tmp_path / f"cohort-{start}.json", subset)
        batch["scoring_protocol"] = write(tmp_path / f"scoring-{start}.json", {
            "fixed_all_cases": len(subset), "cohort_sha256": batch["cohort"]["sha256"],
            "model_protocol_sha256": batch["frozen_protocol"]["sha256"],
            "precision_wilson95_lower_target": .90,
            "all_correct_positive_frame_wilson95_lower_target": .90})
        batch["labels"] = write(tmp_path / f"labels-{start}.json", {
            **old_labels, "annotations": annotations,
            "cohort_sha256": batch["cohort"]["sha256"],
            "scoring_protocol_sha256": batch["scoring_protocol"]["sha256"]})
        batch["label_pin"] = write(tmp_path / f"pin-{start}.json", {
            "labels_sha256": batch["labels"]["sha256"],
            "cohort_sha256": batch["cohort"]["sha256"],
            "scoring_protocol_sha256": batch["scoring_protocol"]["sha256"],
            "model_protocol_sha256": batch["frozen_protocol"]["sha256"],
            "model_outputs_inspected_before_pin": False})
        batches.append(batch)
    manifest["batches"] = batches
    write(path, manifest)
    q = review.ReviewedStatusQuality.load(path, catalog, tmp_path)
    assert q.metrics["frames"] == 41 and q.metrics["correct"] == 40
    assert q.metrics["missed"] == 1 and len(q.points) == 40 and q.lower > .90


def test_marked_scope_needs_new_model_protocol_scoring_and_labels(tmp_path, monkeypatch):
    from valorant_ai_coach.hud.marked_status_shapes import WORD_SCOPE

    _, path, catalog = fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(review, "MarkedStatusBadgeReader", review.SyntheticStatusBadgeReader)
    manifest = json.loads(path.read_bytes())
    manifest["word_scope"] = WORD_SCOPE
    write(path, manifest)
    with pytest.raises(ValueError, match="Frozen status reader"):
        review.ReviewedStatusQuality.load(path, catalog, tmp_path)
    batch = manifest["batches"][0]
    for key in ("frozen_protocol", "scoring_protocol", "labels"):
        p = tmp_path / batch[key]["path"]
        value = json.loads(p.read_bytes())
        value["word_scope"] = WORD_SCOPE
        if key == "labels":
            value["annotations"]["0"]["visible_words_top_to_bottom"] = ["マークした"]
        batch[key] = write(p, value)
    # Frozen protocol is also bound into the scoring procedure and label pin.
    scoring_path = tmp_path / batch["scoring_protocol"]["path"]
    scoring = json.loads(scoring_path.read_bytes())
    scoring["model_protocol_sha256"] = batch["frozen_protocol"]["sha256"]
    batch["scoring_protocol"] = write(scoring_path, scoring)
    write(path, manifest)
    repin(tmp_path, path)
    q = review.ReviewedStatusQuality.load(path, catalog, tmp_path)
    assert q.word_scope == WORD_SCOPE and q.metrics["correct"] == 40
    assert len(q.points) == 40 and q.lower > .90
