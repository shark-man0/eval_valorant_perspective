"""Round-shape reader plus the shared rule for an own view during the buy phase."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .. import current_view_claims
from ..current_view_claims import project_purchase_self_claim
from ..evidence import digest
from ..replay import file_sha
from .round_shape_view import RoundShapeObserver


class PurchaseViewObserver(RoundShapeObserver):
    """Entry point of the view readers; named by ``parent_observer`` in a configuration."""

    def __init__(self, config_path: Path) -> None:
        super().__init__(config_path)
        parent = self.bindings
        rule_sha = file_sha(Path(current_view_claims.__file__))
        old_view = self.shared.camera_producer
        new_view = digest(
            {"parent_view_producer": old_view, "current_buy_self_rule_sha256": rule_sha}
        )
        bindings = deepcopy(parent)
        for field in ("baseline_producer_fingerprints", "supplier_producer_fingerprints"):
            bindings[field] = [new_view if p == old_view else p for p in parent[field]]
        bindings.update(
            schema="development_purchase_view_runtime_v2",
            parent_primary_recognizer_fingerprint=parent["primary_recognizer_fingerprint"],
            current_view_rule_sha256=rule_sha,
            wrapper_code_sha256=file_sha(Path(__file__)),
            primary_recognizer_fingerprint=digest(
                {
                    "parent": parent["primary_recognizer_fingerprint"],
                    "current_view_rule_sha256": rule_sha,
                }
            ),
        )
        self.bindings = bindings
        self.fingerprint = digest(bindings)

    def inspect(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        before = super().inspect(image)
        after, count = project_purchase_self_claim(before)
        after["parent_supplier_observations"] = deepcopy(before["supplier_observations"])
        after["purchase_view_candidates_added"] = count
        return after
