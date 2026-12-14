"""Recompute a frozen development review of pixel-bound minimap portraits.

The review calibrates a conservative presence observation, not Agent identity or
the total enemy team. Only its individually reviewed positive frames can be
promoted. A passing review never qualifies arbitrary unseen recordings/frames.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from dataclasses import asdict, dataclass
from fractions import Fraction
from importlib import import_module
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from valorant_ai_coach.knowledge.assets import ReferenceAssets
from valorant_ai_coach.recordings.catalog import RecordingCatalog
from valorant_ai_coach.temporal.evidence import freeze_native_sample, is_sha
from valorant_ai_coach.temporal.map_canonical_pass import RegistrationModes
from valorant_ai_coach.temporal.map_coordinate_review import wilson_lower
from valorant_ai_coach.visual.enemy_portraits import EnemyPortraitParameters, EnemyPortraitReader

from .map_review import read_pixels

STRICT_PARAMETERS = EnemyPortraitParameters(similarity_min=.84)
MATCH_DISTANCE_PX = 8
QUALITY_TARGET = .90
_READER_MODULES = (
    "visual.enemy_portraits", "visual.minimap_enemy_candidates", "temporal.map_canonical_pass",
    "temporal.map_direct_recorder", "knowledge.assets",
)


def reader_fingerprints() -> dict[str, str]:
    result = {}
    for name in _READER_MODULES:
        filename = import_module(f"valorant_ai_coach.{name}").__file__
        if filename is None:
            raise ValueError("Enemy reader implementation is unavailable")
        result[name] = hashlib.sha256(Path(filename).read_bytes()).hexdigest()
    return result


def _bytes(base: Path, reference: dict[str, str]) -> bytes:
    if not is_sha(reference.get("sha256")):
        raise ValueError("Pinned enemy review input required")
    data = (base / reference["path"]).resolve().read_bytes()
    if hashlib.sha256(data).hexdigest() != reference["sha256"]:
        raise ValueError("Enemy review input changed")
    return data


def _json(base: Path, reference: dict[str, str]) -> Any:
    return json.loads(_bytes(base, reference))


def _number(value: Any, limit: int) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value < limit:
        raise ValueError("Finite coordinates inside the original minimap are required")
    return float(value)


@dataclass(frozen=True)
class PortraitAgreement:
    correct: int
    incorrect: int
    missed: int
    unknown: int


def portrait_agreement(result: dict[str, Any], label: dict[str, Any]) -> PortraitAgreement:
    """Score-order nearest unused centre, with ambiguous regions kept unresolved."""
    if type(label.get("frame_unknown")) is not bool:
        raise ValueError("Explicit frame uncertainty required")
    centres = [(_number(x, 455), _number(y, 427)) for x, y in label["enemy_centres"]]
    if len(set(centres)) != len(centres):
        raise ValueError("Distinct annotated portraits required")
    boxes = []
    for x0, y0, x1, y1 in label["unknown_boxes"]:
        bounds = (_number(x0, 455), _number(y0, 427), _number(x1, 455), _number(y1, 427))
        if bounds[2] < bounds[0] or bounds[3] < bounds[1]:
            raise ValueError("Ordered uncertainty regions required")
        boxes.append(bounds)
    used: set[int] = set()
    correct = incorrect = unknown = 0
    for prediction in result["candidates"]:
        x, y = prediction["center_roi_px"]
        if label["frame_unknown"] or any(x0 <= x <= x1 and y0 <= y <= y1
                                          for x0, y0, x1, y1 in boxes):
            unknown += 1
            continue
        nearest = sorted((math.dist((x, y), centre), i)
                         for i, centre in enumerate(centres) if i not in used)
        if nearest and nearest[0][0] <= MATCH_DISTANCE_PX:
            correct += 1
            used.add(nearest[0][1])
        else:
            incorrect += 1
    return PortraitAgreement(correct, incorrect, len(centres) - len(used), unknown)


@dataclass(frozen=True)
class ReviewedEnemyPoint:
    source_sha256: str
    sec: int
    round_no: int
    sample: dict[str, Any]
    native_claims: dict[str, Any]
    portrait_count: int
    centres: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class ReviewedEnemyQuality:
    receipt_sha256: str
    model_sha256: str
    label_source: str
    bindings: dict[str, dict[str, Any]]
    points: tuple[ReviewedEnemyPoint, ...]
    metrics: dict[str, int]

    @property
    def lower(self) -> float:
        marker = wilson_lower(self.metrics["correct"],
                              self.metrics["correct"] + self.metrics["incorrect"]) or 0.
        frame = wilson_lower(self.metrics["all_correct_frames"],
                             self.metrics["resolved_positive_frames"]) or 0.
        return min(marker, frame)

    @classmethod
    def load(cls, path: Path, catalog: RecordingCatalog,
             assets: ReferenceAssets) -> ReviewedEnemyQuality:
        raw = path.read_bytes()
        manifest = json.loads(raw)
        if (manifest.get("schema") != "reviewed_enemy_presence_v1"
                or manifest.get("label_source") not in {"ai_visual", "human"}
                or manifest.get("status") != "provisional"
                or manifest.get("independently_qualified") != 0):
            raise ValueError("Explicit provisional enemy development review required")
        declared = manifest["development_recordings"]
        catalog.guard(list(declared), "development_analysis")
        for rid, sha in declared.items():
            rec = catalog.state.recordings[rid]
            if rec.split != "DEVELOPMENT" or rec.source_sha256 != sha:
                raise ValueError("Enemy review source must remain current DEVELOPMENT")
        base = path.parent
        frozen = _json(base, manifest["frozen_protocol"])
        scoring = _json(base, manifest["scoring_protocol"])
        cohort = _json(base, manifest["cohort"])
        labels = _json(base, manifest["labels"])
        pin = _json(base, manifest["label_pin"])
        reader = EnemyPortraitReader(assets, STRICT_PARAMETERS)
        if (frozen["parameters"] != asdict(STRICT_PARAMETERS)
                or frozen["model_sha256"] != reader.fingerprint
                or frozen["assets_digest"] != assets.content_digest
                or frozen["reader_pins"] != reader_fingerprints()):
            raise ValueError("Enemy reader or fixed model changed after the review")
        if (scoring["distance_px"] != MATCH_DISTANCE_PX
                or scoring["precision_target_wilson95_lower"] != QUALITY_TARGET
                or scoring["positive_frame_target_wilson95_lower"] != QUALITY_TARGET
                or scoring["frozen_model_protocol_sha256"] != manifest["frozen_protocol"]["sha256"]
                or pin["model_protocol_sha256"] != manifest["frozen_protocol"]["sha256"]
                or pin["labels_sha256"] != manifest["labels"]["sha256"]
                or pin["cohort_sha256"] != manifest["cohort"]["sha256"]
                or pin["scoring_protocol_sha256"] != manifest["scoring_protocol"]["sha256"]
                or pin.get("model_outputs_inspected_before_pin") is not False
                or labels["cohort_sha256"] != manifest["cohort"]["sha256"]
                or labels["scoring_protocol_sha256"] != manifest["scoring_protocol"]["sha256"]
                or labels.get("model_outputs_inspected") is not False
                or labels.get("label_source") != manifest["label_source"]
                or labels.get("status") != "provisional"):
            raise ValueError("Frozen enemy review protocol or blind label pin differs")
        if (not cohort or set(labels["annotations"]) != set(map(str, range(len(cohort))))
                or [row["index"] for row in cohort] != list(range(len(cohort)))):
            raise ValueError("Every fixed enemy review case must remain in the denominator")
        bindings, inputs = {}, {}
        for binding in manifest["bindings"]:
            rid, sha = binding["recording_id"], binding["source_sha256"]
            if declared.get(rid) != sha or sha in bindings:
                raise ValueError("Unique reviewed enemy source bindings required")
            index = _json(base, binding["index"])
            report = _json(base, binding["report"])
            rounds = _json(base, binding["rounds"])["formal_promotion"]["rounds"]
            atlas_bytes = _bytes(base, binding["atlas"])
            reference = hashlib.sha256(atlas_bytes).hexdigest()
            if (index["source"]["source_sha256"] != sha
                    or report["canonical_pass"]["source_sha256"] != sha
                    or index["input_sha256"] != report["timeline_sha256"]
                    or report["canonical_pass"]["atlas_sha256"] != reference):
                raise ValueError("Enemy registration and native index belong to another input")
            atlas = cv2.imdecode(np.frombuffer(atlas_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
            if atlas is None or atlas.dtype != np.uint8:
                raise ValueError("Original enemy reference pixels required")
            modes = RegistrationModes.from_fits("unknown", reference,
                                                np.asarray(atlas, dtype=np.uint8), [])
            for mode in report["canonical_pass"]["registration_modes"]:
                matrix = np.asarray(mode["matrix"], dtype=float)
                if matrix.shape != (3, 3) or not np.isfinite(matrix).all():
                    raise ValueError("Finite enemy map registration required")
                modes.modes.append(matrix)
                modes.support.append(mode["support"])
            bindings[sha] = {"recording_id": rid, "timeline_sha256": index["input_sha256"],
                             "index_sha256": binding["index"]["sha256"],
                             "reference_sha256": reference}
            inputs[sha] = (index, modes, rounds)
        if set(declared.values()) != set(bindings):
            raise ValueError("Unreviewed enemy sources cannot inherit a review")
        frames_root = (base / manifest["frames_directory"]).resolve()
        metrics: Counter[str] = Counter(correct=0, incorrect=0, missed=0, unknown=0,
                                        frames=0, positive_frames=0,
                                        resolved_positive_frames=0, all_correct_frames=0)
        points: list[ReviewedEnemyPoint] = []
        seen_samples: set[str] = set()
        positive_rounds: set[tuple[str, int]] = set()
        reviewed_sources: set[str] = set()
        for case in cohort:
            i, rid = case["index"], case["recording_id"]
            sample = freeze_native_sample(case["sample"])
            sha, key, sec = sample["source_sha256"], sample["sample_sha256"], case["sec"]
            if (declared.get(rid) != sha or key in seen_samples
                    or type(sec) is not int or sec < 0
                    or sample["native_pts_tick"] * Fraction(sample["native_time_base"]) != sec):
                raise ValueError("Unique original integer native enemy samples required")
            seen_samples.add(key)
            reviewed_sources.add(sha)
            index, modes, rounds = inputs[sha]
            native = index["native_frames"].get(key, {})
            windows = [r for r in rounds if r.get("start") and r.get("end")
                       and r["start"]["time_sec"] <= sec < r["end"]["time_sec"]]
            if (native.get("sample") != sample or len(windows) != 1
                    or windows[0]["round_no"] != case["round_no"]):
                raise ValueError("Enemy review sample or confirmed Round binding changed")
            image_path = (frames_root / f"native-{i:03d}.png").resolve()
            if not image_path.is_relative_to(frames_root):
                raise ValueError("Enemy review image escaped its evidence directory")
            image = read_pixels(image_path)
            if (image is None or image.shape != (1080, 1920, 3)
                    or hashlib.sha256(image.tobytes()).hexdigest()
                    != sample["native_pixel_sha256"]):
                raise ValueError("Original full native enemy pixels required")
            result = reader.inspect(image[48:475, 20:475], modes)
            if json.loads(json.dumps(result)) != case["selection_output_PRIVATE"]:
                raise ValueError("Frozen enemy recognition was not reproduced")
            label = labels["annotations"][str(i)]
            if label.get("label_source") != manifest["label_source"]:
                raise ValueError("Enemy annotation origin changed")
            agreement = portrait_agreement(result, label)
            metrics.update(correct=agreement.correct, incorrect=agreement.incorrect,
                           missed=agreement.missed, unknown=agreement.unknown, frames=1)
            if not result["candidates"]:
                continue
            token = (sha, case["round_no"])
            if token in positive_rounds:
                raise ValueError("At most one model-positive frame per reviewed Round required")
            positive_rounds.add(token)
            metrics["positive_frames"] += 1
            if agreement.unknown:
                continue
            metrics["resolved_positive_frames"] += 1
            if agreement.incorrect:
                continue
            metrics["all_correct_frames"] += 1
            points.append(ReviewedEnemyPoint(
                sha, sec, case["round_no"], sample, native, len(result["candidates"]),
                tuple(tuple(p["center_roi_px"]) for p in result["candidates"]),
            ))
        if reviewed_sources != set(bindings):
            raise ValueError("Unused enemy sources cannot inherit calibration")
        review = cls(hashlib.sha256(raw).hexdigest(), reader.fingerprint,
                     manifest["label_source"], bindings, tuple(points), dict(metrics))
        if review.lower < QUALITY_TARGET:
            raise ValueError("Raw enemy review fails the Wilson 95% lower target")
        return review
