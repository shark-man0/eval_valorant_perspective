"""Recompute pixel-bound negative HUD words before admitting reviewed points.

The fixed development cohort may contain a preserved, previously exposed batch
and a newly labelled batch. Neither is independent certification. Quality is
computed over every case before filtering ownership or incorrect proposals.
Passing never admits an unseen frame, an inferred effect subtype, or a duration.

Frame quality follows the reviewed enemy option: a frame is all-correct when every
proposal in it is a visible negative word. A second visible word that was not
proposed does not make the claim "a negative effect is active" wrong, so it stays
in ``missed`` and in ``fully_read_frames`` and is reported, but does not fail the
gate. Such a frame is never promoted: a point needs every visible word read.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from valorant_ai_coach.hud.marked_status_shapes import (
    NEGATIVE_WORDS,
    WORD_SCOPE,
    MarkedStatusBadgeReader,
)
from valorant_ai_coach.hud.status_badges import LABELS
from valorant_ai_coach.hud.status_shapes import ShapeParameters, SyntheticStatusBadgeReader
from valorant_ai_coach.recordings.catalog import RecordingCatalog
from valorant_ai_coach.temporal.evidence import freeze_native_sample, is_sha
from valorant_ai_coach.temporal.map_coordinate_review import wilson_lower

QUALITY_TARGET = .90
SEVEN_WORD_SCOPE = "seven_literal_words_v1"


def _json(base: Path, reference: dict[str, str]) -> Any:
    if not is_sha(reference.get("sha256")):
        raise ValueError("Pinned status review input required")
    raw = (base / reference["path"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise ValueError("Status review input changed")
    return json.loads(raw)


@dataclass(frozen=True)
class StatusAgreement:
    correct: int
    incorrect: int
    missed: int
    unknown: int


def status_agreement(result: dict[str, Any], label: dict[str, Any], *,
                     negative_words: frozenset[str] = LABELS) -> StatusAgreement:
    """A negative word elsewhere cannot rescue a false proposal in this box."""
    if type(label.get("frame_unknown")) is not bool:
        raise ValueError("Explicit status frame uncertainty required")
    visible = label["visible_words_top_to_bottom"]
    if not isinstance(visible, list) or any(w is not None and not isinstance(w, str)
                                            for w in visible):
        raise ValueError("Visible status words or explicit UNKNOWN required")
    families = label.get("visible_negative_family_top_to_bottom")
    if families is None:
        families = [None if word is None else word in negative_words for word in visible]
    if (not isinstance(families, list) or len(families) != len(visible)
            or any(value is not None and type(value) is not bool for value in families)
            or any(word is not None and family is not (word in negative_words)
                   for word, family in zip(visible, families, strict=True))):
        raise ValueError("Visible family labels must preserve literal uncertainty")
    proposals = label["proposals"]
    by_box = {}
    for row in proposals:
        box = row["box_1080p"]
        if (len(box) != 4 or any(type(v) is not int for v in box)
                or box[0] < 0 or box[1] < 0 or min(box[2:]) <= 0
                or box[0] + box[2] > 1920 or box[1] + box[3] > 1080
                or (row.get("negative_family") is not None
                    and type(row["negative_family"]) is not bool)):
            raise ValueError("Original status geometry and explicit family uncertainty required")
        key = tuple(box)
        if key in by_box:
            raise ValueError("Duplicate status annotation box")
        by_box[key] = row
    measured = [tuple(p["box_1080p"]) for p in result["measurements"]]
    if len(set(measured)) != len(measured) or set(measured) != set(by_box):
        raise ValueError("Every measured status box must remain in the review")
    correct = incorrect = unknown = 0
    used = set()
    for pred in result["candidates"]:
        box = tuple(pred["box_1080p"])
        if box not in by_box or box in used:
            raise ValueError("Distinct measured status candidates required")
        used.add(box)
        expected = by_box[box]["negative_family"]
        if label["frame_unknown"] or expected is None:
            unknown += 1
        elif expected:
            correct += 1
        else:
            incorrect += 1
    missed = sum(family is True for family in families) - correct
    if missed < 0:
        raise ValueError("Status candidates exceed the visible negative-word annotations")
    return StatusAgreement(correct, incorrect, missed, unknown)


@dataclass(frozen=True)
class ReviewedStatusPoint:
    source_sha256: str
    timeline_sha256: str
    index_sha256: str
    sec: int
    round_no: int
    sample: dict[str, Any]
    native_claims: dict[str, Any]
    boxes: tuple[tuple[int, ...], ...]
    literal_words: tuple[str | None, ...] = ()


@dataclass(frozen=True)
class ReviewedStatusQuality:
    receipt_sha256: str
    model_sha256: str
    label_source: str
    bindings: dict[str, dict[str, Any]]
    points: tuple[ReviewedStatusPoint, ...]
    metrics: dict[str, int]
    word_scope: str = SEVEN_WORD_SCOPE

    @property
    def lower(self) -> float:
        proposal = wilson_lower(self.metrics["correct"],
                               self.metrics["correct"] + self.metrics["incorrect"]) or 0.
        frame = wilson_lower(self.metrics["all_correct_frames"],
                             self.metrics["resolved_positive_frames"]) or 0.
        return min(proposal, frame)

    @property
    def fully_read_lower(self) -> float:
        """Reported only: frames in which no visible negative word was missed either."""
        return wilson_lower(self.metrics["fully_read_frames"],
                            self.metrics["resolved_positive_frames"]) or 0.

    @classmethod
    def load(cls, path: Path, catalog: RecordingCatalog,
             bank: Path) -> ReviewedStatusQuality:
        raw = path.read_bytes()
        manifest = json.loads(raw)
        if (manifest.get("schema") != "reviewed_negative_status_v1"
                or manifest.get("label_source") not in {"ai_visual", "human"}
                or manifest.get("status") != "provisional"
                or manifest.get("independently_qualified") != 0):
            raise ValueError("Explicit provisional status development review required")
        declared = manifest["development_recordings"]
        if not declared:
            raise ValueError("Current DEVELOPMENT status sources required")
        # Protected splits are refused unless the user authorised development use of
        # that recording; the catalog keeps that decision, not the manifest.
        catalog.guard(list(declared), "development_analysis")
        for rid, sha in declared.items():
            rec = catalog.state.recordings[rid]
            if not rec.development_authorised or rec.source_sha256 != sha:
                raise ValueError("Status review sources must remain authorised for development")
        base = path.parent
        scope = manifest.get("word_scope", SEVEN_WORD_SCOPE)
        if scope not in {SEVEN_WORD_SCOPE, WORD_SCOPE}:
            raise ValueError("Unknown negative status word scope")
        reader: SyntheticStatusBadgeReader | MarkedStatusBadgeReader
        reader = (MarkedStatusBadgeReader(bank) if scope == WORD_SCOPE
                  else SyntheticStatusBadgeReader(bank))
        negative_words = NEGATIVE_WORDS if scope == WORD_SCOPE else LABELS
        bindings: dict[str, dict[str, Any]] = {}
        physical_groups = {}
        inputs = {}
        for binding in manifest["bindings"]:
            rid, sha = binding["recording_id"], binding["source_sha256"]
            if declared.get(rid) != sha or sha in bindings:
                raise ValueError("Unique status source bindings required")
            index = _json(base, binding["index"])
            rounds = _json(base, binding["rounds"])["formal_promotion"]["rounds"]
            if index["source"]["source_sha256"] != sha or not is_sha(index["input_sha256"]):
                raise ValueError("Status native index belongs to another source")
            bindings[sha] = {"recording_id": rid, "timeline_sha256": index["input_sha256"],
                             "index_sha256": binding["index"]["sha256"]}
            rec = catalog.state.recordings[rid]
            physical_groups[sha] = ((rec.learning or {}).get("registry_physical_match_id")
                                    or getattr(rec, "physical_match_id", None) or sha)
            inputs[sha] = (index, rounds)
        if set(bindings) != set(declared.values()):
            raise ValueError("Every status source needs an exact native index")
        batches = manifest["batches"]
        if not isinstance(batches, list) or not batches:
            raise ValueError("Explicit fixed status review batches required")
        metrics: Counter[str] = Counter(correct=0, incorrect=0, missed=0, unknown=0,
                                        frames=0, positive_frames=0,
                                        resolved_positive_frames=0, all_correct_frames=0,
                                        fully_read_frames=0,
                                        new_acquisition_not_original=0)
        points = []
        samples: set[str] = set()
        positive_rounds: set[tuple[str, int]] = set()
        used_sources = set()
        for batch in batches:
            frozen = _json(base, batch["frozen_protocol"])
            scoring = _json(base, batch["scoring_protocol"])
            cohort = _json(base, batch["cohort"])
            labels = _json(base, batch["labels"])
            pin = _json(base, batch["label_pin"])
            if (frozen["model_sha256"] != reader.fingerprint
                    or frozen.get("word_scope", SEVEN_WORD_SCOPE) != scope
                    or scoring.get("word_scope", SEVEN_WORD_SCOPE) != scope
                    or labels.get("word_scope", SEVEN_WORD_SCOPE) != scope
                    or frozen["parameters"] != asdict(ShapeParameters())
                    or frozen["precision_wilson95_lower_target"] != QUALITY_TARGET
                    or frozen["all_correct_positive_frame_wilson95_lower_target"] != QUALITY_TARGET
                    or scoring["precision_wilson95_lower_target"] != QUALITY_TARGET
                    or scoring["all_correct_positive_frame_wilson95_lower_target"]
                    != QUALITY_TARGET):
                raise ValueError("Frozen status reader, parameters or quality target changed")
            if (pin["labels_sha256"] != batch["labels"]["sha256"]
                    or pin["cohort_sha256"] != batch["cohort"]["sha256"]
                    or pin["model_protocol_sha256"] != batch["frozen_protocol"]["sha256"]
                    or pin["scoring_protocol_sha256"] != batch["scoring_protocol"]["sha256"]
                    or pin.get("model_outputs_inspected_before_pin") is not False
                    or labels.get("model_outputs_inspected") is not False
                    or labels.get("label_source") != manifest["label_source"]
                    or labels.get("status") != "provisional"
                    or labels["cohort_sha256"] != batch["cohort"]["sha256"]
                    or labels["scoring_protocol_sha256"] != batch["scoring_protocol"]["sha256"]
                    or scoring["model_protocol_sha256"] != batch["frozen_protocol"]["sha256"]
                    or scoring["cohort_sha256"] != batch["cohort"]["sha256"]):
                raise ValueError("Status blind labels and fixed input pin differ")
            if (not cohort or [r["index"] for r in cohort] != list(range(len(cohort)))
                    or set(labels["annotations"]) != set(map(str, range(len(cohort))))
                    or scoring.get("fixed_all_cases") != len(cohort)):
                raise ValueError("Every fixed status review case must stay in the denominator")
            for case in cohort:
                sample = freeze_native_sample(case["sample"])
                original = freeze_native_sample(case["canonical_sample"])
                sha, sec, number = sample["source_sha256"], case["sec"], case["round_no"]
                if (declared.get(case["recording_id"]) != sha or sha != original["source_sha256"]
                        or sample["sample_sha256"] in samples
                        or type(sec) is not int or sec < 0 or type(number) is not int
                        or sample["native_pts_tick"] * Fraction(sample["native_time_base"]) != sec
                        or original["native_pts_tick"] != sample["native_pts_tick"]
                        or original["native_time_base"] != sample["native_time_base"]):
                    raise ValueError("Distinct, source-bound integer status samples required")
                samples.add(sample["sample_sha256"])
                used_sources.add(sha)
                index, rounds = inputs[sha]
                native = index["native_frames"].get(original["sample_sha256"], {})
                windows = [r for r in rounds if r.get("start") and r.get("end")
                           and r["start"]["time_sec"] <= sec < r["end"]["time_sec"]]
                if (native.get("sample") != original or len(windows) != 1
                        or windows[0]["round_no"] != number
                        or case["timeline_sha256"] != bindings[sha]["timeline_sha256"]
                        or case["index_sha256"] != bindings[sha]["index_sha256"]):
                    raise ValueError("Status original sample, timeline or Round binding changed")
                encoded = Path(case["native_path"]).read_bytes()
                if hashlib.sha256(encoded).hexdigest() != sample["acquired_frame_sha256"]:
                    raise ValueError("Reviewed native status image encoding changed")
                image = cv2.imdecode(np.frombuffer(encoded, np.uint8), cv2.IMREAD_COLOR)
                if (image is None or image.dtype != np.uint8 or image.shape != (1080, 1920, 3)
                        or hashlib.sha256(image.tobytes()).hexdigest()
                        != sample["native_pixel_sha256"]):
                    raise ValueError("Reviewed full native status pixels required")
                result = reader.inspect(np.asarray(image, dtype=np.uint8))
                if json.loads(json.dumps(result)) != case["selection_output_PRIVATE"]:
                    raise ValueError("Frozen status recognition was not reproduced")
                label = labels["annotations"][str(case["index"])]
                agreement = status_agreement(result, label, negative_words=negative_words)
                metrics.update(correct=agreement.correct, incorrect=agreement.incorrect,
                               missed=agreement.missed, unknown=agreement.unknown, frames=1)
                if not result["candidates"]:
                    continue
                token = (physical_groups[sha], number)
                if token in positive_rounds:
                    raise ValueError("At most one status-positive frame per source/Round required")
                positive_rounds.add(token)
                metrics["positive_frames"] += 1
                if agreement.unknown:
                    continue
                metrics["resolved_positive_frames"] += 1
                if agreement.incorrect:
                    continue
                metrics["all_correct_frames"] += 1
                if agreement.missed:
                    continue
                metrics["fully_read_frames"] += 1
                if sample["native_pixel_sha256"] != original["native_pixel_sha256"]:
                    metrics["new_acquisition_not_original"] += 1
                    continue
                points.append(ReviewedStatusPoint(
                    sha, bindings[sha]["timeline_sha256"], bindings[sha]["index_sha256"],
                    sec, number, original, native,
                    tuple(tuple(p["box_1080p"]) for p in result["candidates"]),
                    tuple(label["visible_words_top_to_bottom"]),
                ))
        if used_sources != set(bindings):
            raise ValueError("Unused sources cannot inherit status calibration")
        review = cls(hashlib.sha256(raw).hexdigest(), reader.fingerprint,
                     manifest["label_source"], bindings, tuple(points), dict(metrics), scope)
        if review.lower < QUALITY_TARGET:
            raise ValueError("Raw status review fails the Wilson 95% lower target")
        return review
