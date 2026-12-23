"""Shared view reader plus a weak claim that the Round is live from the timer shape."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from ..evidence import digest
from ..replay import file_sha, read_json
from . import timer_replacement_classifier, timer_replacement_shape
from .shared_view import SharedViewObserver
from .timer_replacement_classifier import (
    MINIMUM_MARGIN,
    MINIMUM_SIMILARITY,
    NEAREST_PROTOTYPES,
    classify_shape,
)
from .timer_replacement_shape import FEATURE_SIZE, shape_feature

CONFIG_KEYS = {"base_config", "top_icon_model"}
# A stored model records the SHA-256 of the feature and classifier files it was fitted
# with. Those files were moved here with the same arithmetic, so the recorded values are
# compared with the originals; the hashes of the files used now are in the bindings.
FITTED_FEATURE_SHA256 = "de2f7328a8559e70743ef8c7f15be109a53951f7d1f070d7e2df75303b4fb37f"
FITTED_CLASSIFIER_SHA256 = "758974fe4542fcb68adfe1d8b1e387bbf394eef152fdf575b4ed95d27720508f"


def load_shape_model(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the prototypes and what identifies them; refuse any other method."""
    stored = read_json(path)
    if (
        stored["feature_code_sha256"] != FITTED_FEATURE_SHA256
        or stored["classifier_code_sha256"] != FITTED_CLASSIFIER_SHA256
        or stored["K"] != NEAREST_PROTOTYPES
        or stored["threshold"] != MINIMUM_SIMILARITY
        or stored["margin"] != MINIMUM_MARGIN
    ):
        raise ValueError("Frozen top-shape code and gates required")
    binding = {
        "weights_sha256": file_sha(path),
        **{
            key: stored[key]
            for key in (
                "training_groups",
                "excluded_physical_match",
                "fit_class_counts",
                "human_labels_fit",
            )
        },
    }
    model = {key: stored[key] for key in ("status", "positive", "negative")}
    if stored["status"] == "AVAILABLE":
        for key in ("positive", "negative"):
            rows = np.asarray(stored[key], np.float64)
            if (
                rows.ndim != 2
                or rows.shape[1] != FEATURE_SIZE
                or not 3 <= len(rows) <= 4096
                or not np.isfinite(rows).all()
            ):
                raise ValueError("Bounded finite pixel prototypes required")
            model[key] = rows
    return model, binding


class RoundShapeObserver:
    def __init__(self, config_path: Path) -> None:
        config = read_json(config_path)
        if set(config) != CONFIG_KEYS:
            raise ValueError(
                "Round shape configuration requires exactly " + ", ".join(sorted(CONFIG_KEYS))
            )
        self.shared = SharedViewObserver(Path(config["base_config"]))
        self.model, model_binding = load_shape_model(Path(config["top_icon_model"]))
        common = {
            "wrapper_code_sha256": file_sha(Path(__file__)),
            "feature_code_sha256": file_sha(Path(timer_replacement_shape.__file__)),
            "classifier_code_sha256": file_sha(Path(timer_replacement_classifier.__file__)),
            "base_primary": self.shared.bindings["primary_recognizer_fingerprint"],
            "roi": [0.42, 0, 0.16, 0.13],
        }
        self.shape_producer = digest({**common, "model": model_binding})
        shared_suppliers = self.shared.bindings["supplier_producer_fingerprints"]
        self.bindings: dict[str, Any] = {
            "schema": "development_shared_round_shape_runtime_v2",
            "base": self.shared.bindings,
            "base_observer_fingerprint": self.shared.bindings["base_observer_fingerprint"],
            "primary_recognizer_fingerprint": digest(
                {"base_primary": common["base_primary"], "top_shape": self.shape_producer}
            ),
            "primary_model": model_binding,
            "common": common,
            "baseline_producer_fingerprints": list(shared_suppliers),
            "supplier_producer_fingerprints": [*shared_suppliers, self.shape_producer],
            "configuration_sha256": file_sha(config_path),
            "source_time_roster_initialization_inputs": False,
        }
        self.fingerprint = digest(self.bindings)

    def inspect(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        measurement = self.shared.inspect(image)
        base = measurement["supplier_observations"][0]
        h, w = image.shape[:2]
        x, width, height = round(0.42 * w), round(0.16 * w), round(0.13 * h)
        vector, geometry = shape_feature(
            image[:height, x : x + width], (w, h), (x, 0, width, height)
        )
        prediction = classify_shape(vector, geometry, base, self.model)
        claim = {
            "producer_fingerprint": self.shape_producer,
            "signals": ["active"] if prediction["value"] == "ACTIVE_CANDIDATE" else [],
            "context": {
                "stream_kind": "hud_round_shape_claim",
                "unqualified_round_model": True,
                "profile_fingerprint": self.shared.base.bindings["profile"],
            },
            "raw": {
                "schema": "development_round_shape_claim_v1",
                "prediction": prediction,
                "geometry": geometry,
                "qualification": "unadopted_development_candidate",
                "no_spike_event_claim": True,
                "formal_outputs": 0,
            },
        }
        measurement["supplier_observations"].append(claim)
        measurement["signals"] = sorted(set(measurement["signals"]) | set(claim["signals"]))
        return measurement
