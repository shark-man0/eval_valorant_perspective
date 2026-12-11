"""Pixel-level reading of ally marker candidates on a canonical minimap crop.

Development only. The reader looks for the in-game ally marker: a round agent portrait
inside a thin teal ring (with a teal view pointer on one side). It does not decide who
the player is, and it never turns colour alone into a team or recorder decision:

* ``ring``: the share of 16 directions in which a teal pixel lies on the ring band
  around the centre (``ring_radius_px``). A teal wall, door or path line covers only a
  few directions; a ring covers most of them.
* ``interior``: inside the ring (``interior_radius_px``) the pixels must not be teal
  (a filled teal shape is not a portrait) and must not be mostly dark (an ability or
  utility icon is a dark disc with a white glyph; an ally ability icon can also wear a
  teal ring). A grey icon (white or grey glyph, no skin tone, little colour) is not a
  portrait either: ``interior_warm`` is the share of skin- or red-toned pixels and
  ``interior_mean_saturation`` the mean saturation inside the ring.
* ``static teal overlay``: teal drawn into the map (teleporter or path lines and their
  arrow ends) is teal on nearly every frame of a recording; a ring that sits on it is
  part of the map, not a marker. When the caller gives ``static_teal`` (the share of a
  recording's frames in which each ROI pixel is teal), a candidate whose ring band has
  ``overlay_max_ring_share`` or more pixels that are teal in at least
  ``overlay_frequency`` of the frames is rejected. No labels are used to build it.
* ``recorder reference``: the recorder's own marker is read separately by the existing
  self-ring reader (``map_self_ring``). A candidate is called "not the recorder" only
  when that reader found exactly one own marker and the candidate is clearly apart from
  it. Without that reference the recorder status stays UNKNOWN.
* ``overlap``: two candidates closer than ``overlap_distance_px`` share pixels; both are
  flagged, and so is a candidate that touches the recorder's own marker.

Parameters are fixed in :class:`MarkerParameters` and their SHA-256 goes into every
bundle. They were chosen on the TUNE recordings of the development sample plan only.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

VERSION = "development_ally_marker_reader_v3"

ColorImage = NDArray[np.uint8]


@dataclass(frozen=True)
class MarkerParameters:
    teal_hue: tuple[int, int] = (70, 104)  # OpenCV hue (0-180)
    teal_min_saturation: int = 60
    teal_min_value: int = 80
    ring_radius_px: tuple[float, float] = (7.0, 11.0)
    interior_radius_px: float = 5.0
    directions: int = 16
    min_ring_directions: int = 9
    max_interior_teal: float = 0.25
    dark_value: int = 60
    max_interior_dark: float = 0.55
    # A portrait is textured; a flat floor, wall or path end inside a teal outline is not.
    min_interior_value_std: float = 25.0
    max_interior_floor_grey: float = 0.5
    # A ring is thin: just outside it the pixels are mostly not teal (a pointer is short).
    outer_radius_px: tuple[float, float] = (13.0, 16.0)
    max_outer_teal: float = 0.4
    # A grey ability or utility glyph: almost no warm pixels and little colour overall.
    warm_hue: tuple[int, int] = (25, 160)  # warm means hue < first or > second
    warm_min_saturation: int = 50
    icon_max_warm: float = 0.05
    icon_max_mean_saturation: float = 70.0
    # Map-drawn teal: a pixel teal in this share of frames is part of the map.
    overlay_frequency: float = 0.5
    overlay_max_ring_share: float = 0.1
    overlay_sample_frames: int = 300
    peak_window_px: int = 9
    min_annulus_share: float = 0.18
    overlap_distance_px: float = 15.0
    recorder_apart_px: float = 12.0

    def sha256(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


@dataclass
class MarkerCandidate:
    roi_center_px: tuple[float, float]
    ring_directions: int
    annulus_share: float
    interior_teal: float
    interior_dark: float
    interior_value_std: float = 0.0
    interior_floor_grey: float = 0.0
    outer_teal: float = 0.0
    interior_warm: float = 0.0
    interior_mean_saturation: float = 0.0
    overlay_share: float = 0.0
    overlap_with: list[int] = field(default_factory=list)
    touches_recorder: bool = False
    accepted: bool = False
    reject_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "roi_center_px": [round(self.roi_center_px[0], 2), round(self.roi_center_px[1], 2)],
            "ring_directions": self.ring_directions,
            "annulus_share": round(self.annulus_share, 4),
            "interior_teal": round(self.interior_teal, 4),
            "interior_dark": round(self.interior_dark, 4),
            "interior_value_std": round(self.interior_value_std, 2),
            "interior_floor_grey": round(self.interior_floor_grey, 4),
            "outer_teal": round(self.outer_teal, 4),
            "interior_warm": round(self.interior_warm, 4),
            "interior_mean_saturation": round(self.interior_mean_saturation, 2),
            "overlay_share": round(self.overlay_share, 4),
            "overlap_with": list(self.overlap_with),
            "touches_recorder": self.touches_recorder,
            "accepted": self.accepted,
            "reject_reason": self.reject_reason,
        }


def teal_mask(roi: ColorImage, p: MarkerParameters) -> NDArray[np.uint8]:
    hsv: NDArray[np.uint8] = np.asarray(cv2.cvtColor(roi, cv2.COLOR_BGR2HSV), dtype=np.uint8)
    hue, sat, val = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    mask = ((hue >= p.teal_hue[0]) & (hue <= p.teal_hue[1])
            & (sat >= p.teal_min_saturation) & (val >= p.teal_min_value))
    return np.asarray(mask, dtype=np.uint8)


def _disk(radius: float) -> NDArray[np.float32]:
    size = int(math.ceil(radius))
    ys, xs = np.mgrid[-size:size + 1, -size:size + 1]
    return np.asarray(np.hypot(xs, ys) <= radius, dtype=np.float32)


def _annulus(inner: float, outer: float) -> NDArray[np.float32]:
    size = int(math.ceil(outer))
    ys, xs = np.mgrid[-size:size + 1, -size:size + 1]
    distance = np.hypot(xs, ys)
    return np.asarray((distance >= inner) & (distance <= outer), dtype=np.float32)


def _ring_directions(mask: NDArray[np.uint8], x: float, y: float,
                     p: MarkerParameters) -> int:
    height, width = mask.shape
    angles = np.arange(p.directions) * (math.tau / p.directions)
    radii = np.arange(p.ring_radius_px[0], p.ring_radius_px[1] + 0.01, 1.0)[:, None]
    xs = np.clip(np.rint(x + radii * np.cos(angles)).astype(int), 0, width - 1)
    ys = np.clip(np.rint(y + radii * np.sin(angles)).astype(int), 0, height - 1)
    return int(mask[ys, xs].any(axis=0).sum())


def _band(shape: tuple[int, ...], x: float, y: float, inner: float, outer: float,
          ) -> tuple[NDArray[np.intp], NDArray[np.intp]]:
    size = int(math.ceil(outer))
    ys, xs = np.mgrid[-size:size + 1, -size:size + 1]
    distance = np.hypot(xs, ys)
    keep = (distance >= inner) & (distance <= outer)
    yy, xx = np.rint(y).astype(int) + ys[keep], np.rint(x).astype(int) + xs[keep]
    inside = (yy >= 0) & (yy < shape[0]) & (xx >= 0) & (xx < shape[1])
    return yy[inside], xx[inside]


def _interior(roi_hsv: NDArray[np.uint8], mask: NDArray[np.uint8], x: float, y: float,
              p: MarkerParameters,
              ) -> tuple[float, float, float, float, float, float, float]:
    yy, xx = _band(mask.shape, x, y, 0.0, p.interior_radius_px)
    if yy.size == 0:
        return 1.0, 1.0, 0.0, 1.0, 1.0, 0.0, 0.0
    pixels = roi_hsv[yy, xx]
    teal = float(mask[yy, xx].mean())
    dark = float((pixels[:, 2] < p.dark_value).mean())
    std = float(pixels[:, 2].std())
    grey = float(((pixels[:, 1] <= 40) & (pixels[:, 2] >= 110) & (pixels[:, 2] <= 215)).mean())
    oy, ox = _band(mask.shape, x, y, *p.outer_radius_px)
    outer = float(mask[oy, ox].mean()) if oy.size else 1.0
    hue, sat = pixels[:, 0], pixels[:, 1]
    warm = float((((hue < p.warm_hue[0]) | (hue > p.warm_hue[1]))
                  & (sat > p.warm_min_saturation)).mean())
    return teal, dark, std, grey, outer, warm, float(sat.mean())


def static_teal_overlay(rois: list[ColorImage], parameters: MarkerParameters | None = None,
                        ) -> NDArray[np.float32] | None:
    """Share of the given crops in which each pixel is teal (crops of another size are skipped)."""
    p = parameters or MarkerParameters()
    total: NDArray[np.float32] | None = None
    used = 0
    for roi in rois:
        mask = teal_mask(roi, p).astype(np.float32)
        if total is None:
            total = np.zeros_like(mask)
        if mask.shape != total.shape:
            continue
        total += mask
        used += 1
    if total is None or used == 0:
        return None
    return np.asarray(total / used, dtype=np.float32)


def _overlay_share(static_teal: NDArray[np.float32], x: float, y: float,
                   p: MarkerParameters) -> float:
    yy, xx = _band(static_teal.shape, x, y, *p.ring_radius_px)
    if yy.size == 0:
        return 0.0
    return float((static_teal[yy, xx] >= p.overlay_frequency).mean())


def read_markers(
    roi: ColorImage, *, recorder_center_px: tuple[float, float] | None = None,
    parameters: MarkerParameters | None = None,
    static_teal: NDArray[np.float32] | None = None,
) -> list[MarkerCandidate]:
    """Every ring-shaped teal candidate on the crop, accepted or rejected with a reason."""
    p = parameters or MarkerParameters()
    mask = teal_mask(roi, p)
    hsv: NDArray[np.uint8] = np.asarray(cv2.cvtColor(roi, cv2.COLOR_BGR2HSV), dtype=np.uint8)
    annulus = _annulus(*p.ring_radius_px)
    share = cv2.filter2D(mask.astype(np.float32), -1, annulus / annulus.sum(),
                         borderType=cv2.BORDER_CONSTANT)
    window = np.ones((p.peak_window_px, p.peak_window_px), np.uint8)
    peaks = (share >= p.min_annulus_share) & (share >= cv2.dilate(share, window) - 1e-6)
    ys, xs = np.nonzero(peaks)
    order = np.argsort(-share[ys, xs])
    taken: list[tuple[int, int]] = []
    candidates: list[MarkerCandidate] = []
    half = p.peak_window_px // 2
    for index in order:
        x, y = int(xs[index]), int(ys[index])
        if any(abs(x - tx) <= half and abs(y - ty) <= half for tx, ty in taken):
            continue  # flat plateau of equal peaks: keep one
        taken.append((x, y))
        directions = _ring_directions(mask, x, y, p)
        teal, dark, std, grey, outer, warm, saturation = _interior(hsv, mask, x, y, p)
        overlay = (_overlay_share(static_teal, x, y, p)
                   if static_teal is not None and static_teal.shape == mask.shape else 0.0)
        candidate = MarkerCandidate((float(x), float(y)), directions, float(share[y, x]),
                                    teal, dark, std, grey, outer, warm, saturation, overlay)
        if directions < p.min_ring_directions:
            candidate.reject_reason = "not_a_ring"
        elif outer > p.max_outer_teal:
            candidate.reject_reason = "not_a_thin_ring"
        elif teal > p.max_interior_teal:
            candidate.reject_reason = "filled_teal_shape"
        elif dark > p.max_interior_dark:
            candidate.reject_reason = "dark_icon_interior"
        elif std < p.min_interior_value_std or grey > p.max_interior_floor_grey:
            candidate.reject_reason = "flat_interior_not_a_portrait"
        elif warm < p.icon_max_warm and saturation < p.icon_max_mean_saturation:
            candidate.reject_reason = "grey_icon_interior"
        elif overlay >= p.overlay_max_ring_share:
            candidate.reject_reason = "static_teal_overlay"
        else:
            candidate.accepted = True
        candidates.append(candidate)
    accepted = [c for c in candidates if c.accepted]
    for i, a in enumerate(accepted):
        for j, b in enumerate(accepted):
            if i != j and math.dist(a.roi_center_px, b.roi_center_px) < p.overlap_distance_px:
                a.overlap_with.append(j)
        if recorder_center_px is not None and math.dist(
                a.roi_center_px, recorder_center_px) < p.recorder_apart_px + 4:
            a.touches_recorder = True
    return candidates


def accepted_markers(candidates: list[MarkerCandidate]) -> list[MarkerCandidate]:
    return [c for c in candidates if c.accepted]
