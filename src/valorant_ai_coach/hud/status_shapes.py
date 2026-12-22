"""Literal status-word candidates from a pinned bank of external font glyphs.

No recording pixels are fitted into this bank. A word shape is an observation
candidate, never a calibrated probability, affected-side assertion or Fact.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.temporal.evidence import is_sha

from .status_badges import LABELS, badge_boxes

VERSION = "development_synthetic_status_shapes_v3"
CONTRAST_LABELS = frozenset({"マークした", "回復", "ヒール", "強化", "オーバーヒール"})
ALL_WORDS = LABELS | CONTRAST_LABELS
HEIGHT = 28
BANK_NAME = "status_shapes_v1.npz"
MANIFEST_NAME = "status_shapes_v1.json"


@dataclass(frozen=True)
class ShapeParameters:
    score_min: float = .90
    margin_min: float = .08
    aspect_relative_tolerance: float = .15
    white_saturation_max: int = 100
    white_value_min: int = 150

    def __post_init__(self) -> None:
        if (not all(math.isfinite(v) and 0 < v <= 1 for v in
                    (self.score_min, self.margin_min, self.aspect_relative_tolerance))
                or any(type(v) is not int or not 0 <= v <= 255
                       for v in (self.white_saturation_max, self.white_value_min))):
            raise ValueError("Finite status shape parameters required")


def normalized_mask(mask: NDArray[np.uint8]) -> NDArray[np.uint8] | None:
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return None
    cropped = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    width = round(cropped.shape[1] * HEIGHT / cropped.shape[0])
    if not 1 <= width <= 256:
        return None
    return np.asarray(cv2.resize(cropped, (width, HEIGHT), interpolation=cv2.INTER_NEAREST),
                      dtype=np.uint8)


def word_mask(crop: NDArray[np.uint8], params: ShapeParameters) -> NDArray[np.uint8] | None:
    if not crop.size:
        return None
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    binary = np.asarray((hsv[:, :, 1] < params.white_saturation_max)
                        & (hsv[:, :, 2] > params.white_value_min), dtype=np.uint8)
    count, _, stats, _ = cv2.connectedComponentsWithStats(binary)
    # Literal glyphs have vertical structure; a duration bar does not. Derive
    # the word's band from tall components, retaining detached strokes inside
    # that band. Do not stretch the word to include an underline/progress bar.
    tall = [stats[i] for i in range(1, count) if stats[i][3] >= 6]
    if not tall:
        return None
    top = max(0, min(int(row[1]) for row in tall) - 1)
    bottom = min(binary.shape[0], max(int(row[1] + row[3]) for row in tall) + 1)
    binary[:top] = 0
    binary[bottom:] = 0
    return normalized_mask(binary)


def glyph_agreement(observed: NDArray[np.uint8], expected: NDArray[np.uint8]) -> float:
    """Minimum bidirectional foreground agreement within one normalized pixel."""
    template = np.asarray(cv2.resize(expected, (observed.shape[1], HEIGHT),
                                    interpolation=cv2.INTER_NEAREST), dtype=np.uint8)
    near_observed = cv2.dilate(observed, np.ones((3, 3), np.uint8))
    near_template = cv2.dilate(template, np.ones((3, 3), np.uint8))
    return min(float(near_observed[template > 0].mean()),
               float(near_template[observed > 0].mean()))


class SyntheticStatusBadgeReader:
    def __init__(self, directory: Path, params: ShapeParameters | None = None) -> None:
        self.params = params or ShapeParameters()
        manifest_bytes = (directory / MANIFEST_NAME).read_bytes()
        meta = json.loads(manifest_bytes)
        bank = (directory / BANK_NAME).read_bytes()
        bank_sha = hashlib.sha256(bank).hexdigest()
        if (meta.get("schema") != "synthetic_status_shape_bank_v2"
                or meta.get("template_origin") != "fixed_external_fonts"
                or meta.get("recording_pixel_templates") != 0
                or meta.get("sha256") != bank_sha
                or not meta.get("fonts") or not meta.get("renderer")):
            raise ValueError("Pinned external-font status shape bank required")
        font_shas = {font.get("sha256") for font in meta["fonts"]}
        if not all(is_sha(sha) for sha in font_shas):
            raise ValueError("Pinned external font identities required")
        self.templates: list[tuple[str, NDArray[np.uint8]]] = []
        with np.load(BytesIO(bank), allow_pickle=False) as archive:
            entries = meta["templates"]
            if (not entries or len({e["key"] for e in entries}) != len(entries)
                    or set(archive.files) != {e["key"] for e in entries}):
                raise ValueError("Every unique status template must be declared")
            for entry in entries:
                word = entry["word"]
                array = archive[entry["key"]]
                if (word not in ALL_WORDS or entry.get("font_sha256") not in font_shas
                        or type(entry.get("size")) is not int or not 16 <= entry["size"] <= 24
                        or array.dtype != np.uint8 or array.ndim != 2
                        or array.shape[0] != HEIGHT or not 1 <= array.shape[1] <= 256
                        or not np.isin(array, [0, 1]).all() or not array.any()):
                    raise ValueError("Binary native status word templates required")
                self.templates.append((word, array.copy()))
        if {word for word, _ in self.templates} != ALL_WORDS:
            raise ValueError("All negative and contrast words must be represented")
        self.fingerprint = hashlib.sha256(json.dumps({
            "version": VERSION, "bank_sha256": bank_sha,
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "parameters": asdict(self.params), "opencv": cv2.__version__,
            "implementation_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "geometry_sha256": hashlib.sha256(
                Path(__file__).with_name("status_badges.py").read_bytes()).hexdigest(),
        }, sort_keys=True).encode("utf-8")).hexdigest()

    def classify(self, mask: NDArray[np.uint8]) -> dict[str, Any]:
        if (mask.dtype != np.uint8 or mask.ndim != 2 or mask.shape[0] != HEIGHT
                or not 1 <= mask.shape[1] <= 256 or not np.isin(mask, [0, 1]).all()
                or not mask.any()):
            raise ValueError("Normalized binary status mask required")
        by_word: dict[str, float] = {}
        for word, expected in self.templates:
            if abs(mask.shape[1] / expected.shape[1] - 1) > self.params.aspect_relative_tolerance:
                continue
            score = glyph_agreement(mask, expected)
            by_word[word] = max(score, by_word.get(word, 0.))
        ranked = sorted(by_word.items(), key=lambda item: (-item[1], item[0]))
        negative = [(word, score) for word, score in ranked if word in LABELS]
        contrast = [(word, score) for word, score in ranked if word in CONTRAST_LABELS]
        score = negative[0][1] if negative else 0.
        literal_margin = score - negative[1][1] if len(negative) > 1 else score
        family_margin = score - contrast[0][1] if contrast else score
        family = bool(negative and score >= self.params.score_min
                      and family_margin >= self.params.margin_min)
        literal = (negative[0][0] if family and literal_margin >= self.params.margin_min else None)
        return {"literal_label_ja": literal, "negative_family_candidate": family,
                "literal_negative_candidates": [word for word, value in negative
                    if family and value >= self.params.score_min
                    and score - value < self.params.margin_min],
                "glyph_agreement": score, "word_margin": literal_margin,
                "negative_family_margin": family_margin,
                "word_scores": dict(ranked), "confidence_is_probability": False}

    def inspect_status_roi(self, roi: NDArray[np.uint8]) -> dict[str, Any]:
        """Inspect a 215x190 ROI without asserting full-frame/native evidence."""
        if roi.dtype != np.uint8 or roi.shape != (190, 215, 3):
            raise ValueError("Original 1080p status ROI required")
        # Reuse only red geometry. Its helper validates a full-frame geometry.
        canvas = np.zeros((1080, 1920, 3), np.uint8)
        canvas[800:990, 1180:1395] = roi
        boxes = badge_boxes(canvas)
        measurements, candidates = [], []
        for x, y, width, height in boxes:
            left, right = max(0, x + 33 - 1180), min(215, x + width - 2 - 1180)
            top, bottom = max(0, y + 2 - 800), min(190, y + height - 2 - 800)
            crop = roi[top:bottom, left:right]
            mask = word_mask(crop, self.params)
            result = ({"literal_label_ja": None, "negative_family_candidate": False,
                       "reason": "word_pixels_unreadable"}
                      if mask is None else self.classify(mask))
            item = {"box_1080p": [x, y, width, height], **result,
                    "word_pixel_sha256": hashlib.sha256(crop.tobytes()).hexdigest()}
            measurements.append(item)
            if result["negative_family_candidate"]:
                candidates.append({**item, "effect_type": "observed_negative_hud_label",
                                   "affected_side": "UNKNOWN", "duration_sec": None})
        return {"schema": VERSION, "model_sha256": self.fingerprint,
                "qualification": "development_only", "formal_outputs": 0,
                "status": "CANDIDATE" if candidates else "UNKNOWN", "candidates": candidates,
                "measurements": measurements, "disadvantageous_effect_active": None,
                "roi_pixel_sha256": hashlib.sha256(roi.tobytes()).hexdigest(),
                "confidence_is_probability": False, "independently_qualified": 0}

    def inspect(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        if image.dtype != np.uint8 or image.shape != (1080, 1920, 3):
            raise ValueError("Native 1080p BGR frame required")
        result = self.inspect_status_roi(image[800:990, 1180:1395])
        result["native_pixel_sha256"] = hashlib.sha256(image.tobytes()).hexdigest()
        return result
