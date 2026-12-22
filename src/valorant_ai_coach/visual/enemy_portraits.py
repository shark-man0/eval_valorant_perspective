"""Match red minimap proposals to pinned official portraits on a verified map.

These are development observations. Portrait similarity and a red ring are not
an independently qualified enemy identity, an exhaustive enemy count, or a lost
enemy event. The caller still owns exact source, native pixels and shared state.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.knowledge.assets import ReferenceAssets
from valorant_ai_coach.temporal.map_canonical_pass import RegistrationModes
from valorant_ai_coach.temporal.map_direct_recorder import DensePortraitSearch

from .minimap_enemy_candidates import (
    RedPortraitParameters,
    _measure,
    inspect_red_portraits,
    red_mask,
)

VERSION = "development_registered_enemy_portraits_v2"
_AXIS = np.arange(9) - 4
_DISC = np.hypot(_AXIS[:, None], _AXIS[None, :]) <= 4


@dataclass(frozen=True)
class EnemyPortraitParameters:
    similarity_min: float = .76
    agent_margin_min: float = .08
    ring_directions_min: int = 10
    opposite_pairs_min: int = 3
    map_distance_max_px: float = 3.


def _feature(patch: NDArray[np.uint8], *, gray: bool) -> NDArray[np.float32]:
    image = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY) if gray else patch
    values = image[_DISC].astype(np.float32)
    values -= values.mean(axis=0)
    return np.asarray((values / max(float(np.linalg.norm(values)), 1e-8)).ravel(), np.float32)


class EnemyPortraitReader:
    """Use official assets only; no recording-derived portrait templates are fitted."""

    def __init__(self, assets: ReferenceAssets,
                 parameters: EnemyPortraitParameters | None = None) -> None:
        self.parameters = parameters or EnemyPortraitParameters()
        references = [(r.asset_id.split(":")[1], assets.image(r.asset_id))
                      for r in assets.records.values()
                      if r.kind == "agent" and r.variant in {"displayicon", "killfeedportrait"}]
        patches = DensePortraitSearch(references, augment=True).anchor_templates()
        if len({uid for uid, _ in patches}) < 2:
            raise ValueError("Competing official Agent portraits required")
        self._agents = tuple(sorted({uid for uid, _ in patches}))
        self._indices = {uid: [i for i, (agent, _) in enumerate(patches) if agent == uid]
                         for uid in self._agents}
        self._color = np.stack([_feature(p, gray=False) for _, p in patches])
        self._gray = np.stack([_feature(p, gray=True) for _, p in patches])
        self.fingerprint = hashlib.sha256(json.dumps({
            "version": VERSION, "parameters": asdict(self.parameters),
            "assets_digest": assets.content_digest,
            "patches": [(uid, hashlib.sha256(p.tobytes()).hexdigest()) for uid, p in patches],
        }, sort_keys=True).encode("utf-8")).hexdigest()

    def inspect(self, roi: NDArray[np.uint8], modes: RegistrationModes) -> dict[str, Any]:
        if roi.dtype != np.uint8 or roi.shape != (427, 455, 3):
            raise ValueError("Exact canonical 1080p minimap ROI required")
        result: dict[str, Any] = {
            "schema": VERSION, "model_sha256": self.fingerprint,
            "opencv_version": cv2.__version__, "qualification": "development_only",
            "formal_outputs": 0, "observed_enemy_count": None,
            "roi_pixel_sha256": hashlib.sha256(roi.tobytes()).hexdigest(),
            "reference_sha256": modes.reference_sha256, "candidates": [],
            "status": "UNKNOWN", "exhaustive": False,
        }
        fit = modes.verify(roi)
        if fit is None:
            return {**result, "reason": "map_registration_unverified"}
        mode, score, runner = fit
        placed = cv2.warpPerspective(modes.atlas_mask, modes.modes[mode], (455, 427),
                                    flags=cv2.INTER_NEAREST)
        distance = cv2.distanceTransform((placed == 0).astype(np.uint8), cv2.DIST_L2, 5)
        p = self.parameters
        geometry = RedPortraitParameters(min_directions=p.ring_directions_min,
                                         min_opposite_pairs=p.opposite_pairs_min)
        proposals = inspect_red_portraits(roi, RedPortraitParameters(
            min_directions=8, min_opposite_pairs=2, min_ring_share=.12,
            min_surrounding_floor=0.))
        red = red_mask(roi, geometry)
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        floor = (hsv[:, :, 1] <= 40) & (hsv[:, :, 2] >= 110) & (hsv[:, :, 2] <= 215)
        gray = np.asarray(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY), dtype=np.uint8)
        candidates: list[dict[str, Any]] = []
        for proposal in proposals["proposals"]:
            x, y = proposal["center_roi_px"]
            local: list[dict[str, Any]] = []
            for yy in range(y - 2, y + 3):
                for xx in range(x - 2, x + 3):
                    if not (18 <= xx < 437 and 18 <= yy < 409):
                        continue
                    measured = _measure(red, gray, floor, xx, yy, geometry)
                    if not measured.passes_pixel_checks:
                        continue
                    patch = roi[yy-4:yy+5, xx-4:xx+5]
                    combined = np.minimum(self._color @ _feature(patch, gray=False),
                                          self._gray @ _feature(patch, gray=True))
                    scores = sorted(((float(combined[ix].max()), uid)
                                     for uid, ix in self._indices.items()), reverse=True)
                    local.append({"center_roi_px": [xx, yy], "agent_uuid": scores[0][1],
                                  "similarity": scores[0][0],
                                  "agent_margin": scores[0][0] - scores[1][0],
                                  "ring_geometry": asdict(measured)})
            if not local:
                continue
            best = max(local, key=lambda r: r["similarity"])
            xx, yy = best["center_roi_px"]
            if (best["similarity"] < p.similarity_min
                    or best["agent_margin"] < p.agent_margin_min
                    or float(distance[yy, xx]) > p.map_distance_max_px
                    or not placed[yy-4:yy+5, xx-4:xx+5][_DISC].all()):
                continue
            best["portrait_core_inside_verified_floor"] = True
            candidates.append(best)
        keep: list[dict[str, Any]] = []
        for candidate in sorted(candidates, key=lambda r: -r["similarity"]):
            if all(math.dist(candidate["center_roi_px"], q["center_roi_px"]) >= 14 for q in keep):
                keep.append(candidate)
        result.update(status="CANDIDATE" if keep else "UNKNOWN", candidates=keep,
                      reason="temporal_and_semantic_quality_review_required",
                      proposal_budget_truncated=proposals["truncated"],
                      registration={"mode": mode, "floor_iou": score, "runner_up_iou": runner})
        return result
