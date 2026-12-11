"""Red portrait-shaped minimap proposals, never enemy Facts or Events.

A red pixel, question mark, corpse cross or ability is not a spotted enemy.
This reader measures an enclosing ring and a textured, non-red interior. Those
measurements still need semantic review: a ring-shaped ability can pass them.
No detection does not establish that no enemy is visible.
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

VERSION = "development_minimap_red_portrait_proposals_v1"


@dataclass(frozen=True)
class RedPortraitParameters:
    min_saturation: int = 90
    min_value: int = 90
    hue_margin: int = 8
    ring_inner: int = 6
    ring_outer: int = 10
    interior_radius: int = 4
    min_ring_share: float = .20
    min_directions: int = 12
    min_opposite_pairs: int = 4
    max_interior_red: float = .25
    min_interior_texture: float = 18.
    min_surrounding_floor: float = .25
    separation_px: int = 14
    max_proposals: int = 64

    def fingerprint(self) -> str:
        data = json.dumps({"version": VERSION, **asdict(self)}, sort_keys=True)
        return hashlib.sha256(data.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RedPortraitProposal:
    center_roi_px: tuple[int, int]
    ring_directions: int
    opposite_pairs: int
    interior_red_fraction: float
    interior_texture: float
    surrounding_floor_fraction: float
    passes_pixel_checks: bool
    reason: str


def red_mask(image: NDArray[np.uint8], p: RedPortraitParameters) -> NDArray[np.uint8]:
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    hue, sat, val = np.moveaxis(hsv, -1, 0)
    return np.asarray(((hue <= p.hue_margin) | (hue >= 180 - p.hue_margin))
                      & (sat >= p.min_saturation) & (val >= p.min_value), dtype=np.uint8)


def _measure(mask: NDArray[np.uint8], gray: NDArray[np.uint8], floor: NDArray[np.bool_],
             x: int, y: int,
             p: RedPortraitParameters) -> RedPortraitProposal:
    margin = max(18, p.ring_outer)
    if not (margin <= x < mask.shape[1] - margin
            and margin <= y < mask.shape[0] - margin):
        return RedPortraitProposal((x, y), 0, 0, 0., 0., 0., False, "clipped_ring")
    angles = np.arange(16) * math.tau / 16
    radii = np.arange(p.ring_inner, p.ring_outer + 1)[:, None]
    xs = np.rint(x + radii * np.cos(angles)).astype(int)
    ys = np.rint(y + radii * np.sin(angles)).astype(int)
    rays = mask[ys, xs].any(axis=0)
    directions = int(rays.sum())
    opposite = int((rays[:8] & rays[8:]).sum())
    axis = np.arange(-p.interior_radius, p.interior_radius + 1)
    dy, dx = np.meshgrid(axis, axis, indexing="ij")
    disk = dx * dx + dy * dy <= p.interior_radius**2
    yy, xx = y + dy[disk], x + dx[disk]
    filled = float(mask[yy, xx].mean())
    texture = float(gray[yy, xx].std())
    axis = np.arange(-18, 19)
    dy, dx = np.meshgrid(axis, axis, indexing="ij")
    band = (dx * dx + dy * dy >= 12**2) & (dx * dx + dy * dy <= 18**2)
    floor_share = float(floor[y + dy[band], x + dx[band]].mean())
    if directions < p.min_directions or opposite < p.min_opposite_pairs:
        reason = "incomplete_ring"
    elif filled > p.max_interior_red:
        reason = "filled_red_shape"
    elif texture < p.min_interior_texture:
        reason = "untextured_interior"
    elif floor_share < p.min_surrounding_floor:
        reason = "no_surrounding_map_floor"
    else:
        reason = "semantic_review_required"
    return RedPortraitProposal((x, y), directions, opposite, filled, texture, floor_share,
                               reason == "semantic_review_required", reason)


def inspect_red_portraits(
    roi: NDArray[np.uint8], parameters: RedPortraitParameters | None = None,
) -> dict[str, Any]:
    """Read the canonical 1080p minimap crop without assigning enemy identity."""
    if roi.dtype != np.uint8 or roi.shape != (427, 455, 3):
        raise ValueError("Exact canonical 1080p minimap ROI required")
    p = parameters or RedPortraitParameters()
    mask = red_mask(roi, p)
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    floor = np.asarray((hsv[:, :, 1] <= 40) & (hsv[:, :, 2] >= 110)
                       & (hsv[:, :, 2] <= 215), dtype=np.bool_)
    gray = np.asarray(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY), dtype=np.uint8)
    axis = np.arange(-p.ring_outer, p.ring_outer + 1)
    dy, dx = np.meshgrid(axis, axis, indexing="ij")
    distance = dx * dx + dy * dy
    annulus = np.asarray((distance >= p.ring_inner**2)
                         & (distance <= p.ring_outer**2), dtype=np.float32)
    response = cv2.filter2D(mask.astype(np.float32), -1, annulus / annulus.sum(),
                           borderType=cv2.BORDER_CONSTANT)
    peaks = ((response >= p.min_ring_share)
             & (response >= cv2.dilate(response, np.ones((9, 9), np.uint8)) - 1e-6))
    yy, xx = np.nonzero(peaks)
    order = sorted(zip(xx.tolist(), yy.tolist(), strict=True),
                   key=lambda xy: (-float(response[xy[1], xy[0]]), xy[1], xy[0]))
    proposals: list[RedPortraitProposal] = []
    truncated = False
    for x, y in order:
        if any(math.dist((x, y), q.center_roi_px) < p.separation_px for q in proposals):
            continue
        if len(proposals) >= p.max_proposals:
            truncated = True
            break
        local = [_measure(mask, gray, floor, x + ox, y + oy, p)
                 for oy in range(-2, 3) for ox in range(-2, 3)]
        best = max(local, key=lambda q: (q.passes_pixel_checks, q.ring_directions,
                                        q.opposite_pairs, -q.interior_red_fraction,
                                        q.interior_texture))
        proposals.append(best)
    return {"schema": VERSION, "parameters_sha256": p.fingerprint(),
            "roi_pixel_sha256": hashlib.sha256(roi.tobytes()).hexdigest(),
            "qualification": "development_only", "formal_outputs": 0,
            "observed_enemy_count": None, "truncated": truncated,
            "proposals": [asdict(q) for q in proposals],
            "passing_pixel_checks": sum(q.passes_pixel_checks for q in proposals)}
