"""Versioned Marked-word extension; the frozen seven-word reader is unchanged.

Marked is an adverse tracking effect, not a claim that its caster is on screen.
Only the literal observed Japanese word is added. No effect owner, duration,
absence or formal Fact is inferred here. Old review fingerprints cannot qualify
this reader: it needs a new, fixed development review with the expanded scope.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .status_badges import LABELS
from .status_shapes import ShapeParameters, SyntheticStatusBadgeReader

VERSION = "development_marked_status_shapes_v1"
WORD_SCOPE = "negative_words_with_marked_v1"
MARKED_WORD = "マークした"
NEGATIVE_WORDS = LABELS | {MARKED_WORD}


class MarkedStatusBadgeReader:
    def __init__(self, directory: Path, params: ShapeParameters | None = None) -> None:
        self.base = SyntheticStatusBadgeReader(directory, params)
        self.params = self.base.params
        self.fingerprint = hashlib.sha256(json.dumps({
            "version": VERSION, "base_model_sha256": self.base.fingerprint,
            "word_scope": WORD_SCOPE, "negative_words": sorted(NEGATIVE_WORDS),
            "implementation_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        }, sort_keys=True).encode("utf-8")).hexdigest()

    def inspect_status_roi(self, roi: NDArray[np.uint8]) -> dict[str, Any]:
        result = self.base.inspect_status_roi(roi)
        candidates = []
        for measurement in result["measurements"]:
            scores = measurement.get("word_scores", {})
            score = scores.get(MARKED_WORD, 0.)
            runner = max((v for word, v in scores.items() if word != MARKED_WORD), default=0.)
            # Exact-word admission is stricter than the parent's family-only
            # admission. Ambiguity with any other word stays unresolved.
            if score >= self.params.score_min and score - runner >= self.params.margin_min:
                measurement.update(
                    literal_label_ja=MARKED_WORD, negative_family_candidate=True,
                    literal_negative_candidates=[MARKED_WORD], glyph_agreement=score,
                    word_margin=score - runner, negative_family_margin=score - runner,
                )
            if measurement["negative_family_candidate"]:
                candidates.append({**measurement, "effect_type": "observed_negative_hud_label",
                                   "affected_side": "UNKNOWN", "duration_sec": None})
        result.update(schema=VERSION, model_sha256=self.fingerprint,
                      base_model_sha256=self.base.fingerprint, word_scope=WORD_SCOPE,
                      candidates=candidates, status="CANDIDATE" if candidates else "UNKNOWN")
        return result

    def inspect(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        if image.dtype != np.uint8 or image.shape != (1080, 1920, 3):
            raise ValueError("Native 1080p BGR frame required")
        result = self.inspect_status_roi(image[800:990, 1180:1395])
        result["native_pixel_sha256"] = hashlib.sha256(image.tobytes()).hexdigest()
        return result
