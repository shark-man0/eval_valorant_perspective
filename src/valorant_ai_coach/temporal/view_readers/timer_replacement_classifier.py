"""Mean similarity to the three nearest prototypes, with noise shapes as competitors."""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray

from .timer_replacement_shape import current_context_eligible

NEAREST_PROTOTYPES = 3
MINIMUM_SIMILARITY = 0.90
MINIMUM_MARGIN = 0.04


def classify_shape(
    vector: NDArray[np.float64],
    geometry: dict[str, Any],
    base: dict[str, Any],
    model: dict[str, Any],
) -> dict[str, Any]:
    if model["status"] != "AVAILABLE":
        return {"value": "UNKNOWN", "reason": "model_unavailable"}
    scores: dict[str, float] = {}
    for label in ("positive", "negative"):
        similarities = np.asarray(model[label], np.float64) @ vector
        scores[label] = float(np.mean(np.sort(similarities)[-NEAREST_PROTOTYPES:]))
    margin = scores["positive"] - scores["negative"]
    eligible = geometry["eligible_geometry"] and current_context_eligible(base)
    accepted = eligible and scores["positive"] >= MINIMUM_SIMILARITY and margin >= MINIMUM_MARGIN
    return {
        "value": "ACTIVE_CANDIDATE" if accepted else "UNKNOWN",
        "positive_similarity": scores["positive"],
        "negative_similarity": scores["negative"],
        "margin": margin,
        "current_pixel_context_eligible": bool(eligible),
        "unknown_possible": True,
        "semantic_qualification": False,
        "reason": (
            "weak_three_prototype_timer_replacement_shape"
            if accepted
            else "unsupported_or_below_fixed_similarity_gates"
        ),
    }
