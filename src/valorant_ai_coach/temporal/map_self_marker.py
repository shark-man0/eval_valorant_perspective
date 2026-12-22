"""Development-only learned reading of the viewed player's minimap marker.

The game draws the player whose view is on screen with a pale gold highlight: usually a
ring around the portrait, sometimes a filled pale disc, often partly hidden under
teammates stacked on the same spot. ``map_self_ring`` accepts only a closed, unoccluded
ring, which leaves about a quarter of own-live seconds without a position. This module
keeps the same colour evidence but decides with a small learned scorer:

1. **Candidates.** Centres where pale gold forms a ring rather than a filled area
   (annulus support minus interior and halo support), strongest first.
2. **Features.** Rotation-invariant polar profiles around each centre: for gold,
   saturated yellow, teal, red, white and dark pixels and for brightness/saturation,
   the magnitudes of the angular Fourier coefficients at eleven radii, plus the longest
   gold arc. A partly covered ring keeps its radius and colour but loses angular
   coverage; the profile records both.
3. **Score.** A small multilayer perceptron (weights in a private ``.npz``) maps the
   features to the probability that the centre is the highlighted marker.

Candidates are saved as fixed-size patches, so a model can be retrained on newly
labelled patches and the stored patches rescored without decoding the video again.

The marker identifies *the viewed player*, not the recorder. Ownership comes from the
canonical timeline (camera SELF and life ALIVE at both bracketing seconds); callers must
not use a reading outside that. Nothing here is qualified.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

VERSION = "development_map_self_marker_v1"
FEATURE_VERSION = "development_map_self_marker_features_v1"

ColorImage = NDArray[np.uint8]
FloatArray = NDArray[np.float32]

PATCH_RADIUS = 18  # patches are (2r+1)^2: the largest feature radius plus interpolation
ANGLES = 24
RADII = np.array([0, 2, 3.5, 5, 6.5, 8, 9.5, 11, 12.5, 14, 16], np.float32)
_THETA = np.arange(ANGLES) * (math.tau / ANGLES)
_DX = (RADII[:, None] * np.cos(_THETA)[None]).astype(np.float32)
_DY = (RADII[:, None] * np.sin(_THETA)[None]).astype(np.float32)


def _kernel(inner: float, outer: float) -> FloatArray:
    yy, xx = np.mgrid[-17:18, -17:18]
    distance = np.hypot(xx, yy)
    kernel = ((distance >= inner) & (distance <= outer)).astype(np.float32)
    return np.asarray(kernel / kernel.sum(), dtype=np.float32)


_RING = _kernel(6.0, 10.5)
_INNER = _kernel(0.0, 4.0)
_HALO = _kernel(12.5, 16.0)


def channels(roi: ColorImage) -> FloatArray:
    """Eight per-pixel maps: gold, yellow, teal, red, white, dark, value, saturation."""
    if roi.ndim != 3 or roi.shape[2] != 3 or roi.dtype != np.uint8:
        raise ValueError("BGR uint8 image required")
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    hue, sat, val = (hsv[..., i].astype(np.float32) for i in range(3))
    gold = (hue >= 15) & (hue <= 40) & (sat >= 25) & (sat <= 115) & (val >= 185)
    yellow = (hue >= 18) & (hue <= 40) & (sat > 115) & (val >= 120)
    teal = (hue >= 75) & (hue <= 100) & (sat >= 60) & (val >= 120)
    red = ((hue <= 8) | (hue >= 170)) & (sat >= 100) & (val >= 120)
    white = (sat < 30) & (val >= 200)
    dark = val < 60
    maps = [m.astype(np.float32) for m in (gold, yellow, teal, red, white, dark)]
    return np.stack(maps + [val / 255.0, sat / 255.0], axis=0).astype(np.float32)


def ring_votes(gold: FloatArray) -> FloatArray:
    """Pale gold on the marker annulus minus half of it inside and just outside."""
    ring = cv2.filter2D(gold, cv2.CV_32F, _RING, borderType=cv2.BORDER_CONSTANT)
    inner = cv2.filter2D(gold, cv2.CV_32F, _INNER, borderType=cv2.BORDER_CONSTANT)
    halo = cv2.filter2D(gold, cv2.CV_32F, _HALO, borderType=cv2.BORDER_CONSTANT)
    return np.asarray(ring - 0.5 * inner - 0.5 * halo, dtype=np.float32)


def candidate_centres(
    votes: FloatArray, *, limit: int = 12, threshold: float = 0.04, separation: int = 3,
) -> list[tuple[int, int, float]]:
    """Strongest local vote maxima, at least ``separation`` pixels apart."""
    scored = votes.copy()
    found: list[tuple[int, int, float]] = []
    for _ in range(limit):
        _, best, _, (x, y) = cv2.minMaxLoc(scored)
        if best < threshold:
            break
        scored[max(0, y - separation):y + separation + 1,
               max(0, x - separation):x + separation + 1] = -9.0
        found.append((int(x), int(y), float(best)))
    return found


def patch_at(roi: ColorImage, x: int, y: int) -> ColorImage:
    """The (2r+1)^2 BGR patch centred on (x, y), zero outside the image."""
    r = PATCH_RADIUS
    height, width = roi.shape[:2]
    out = np.zeros((2 * r + 1, 2 * r + 1, 3), np.uint8)
    x0, x1, y0, y1 = max(0, x - r), min(width, x + r + 1), max(0, y - r), min(height, y + r + 1)
    out[y0 - (y - r):y1 - (y - r), x0 - (x - r):x1 - (x - r)] = roi[y0:y1, x0:x1]
    return out


# The highlight ring's pale gold peaks between 8 and 10 pixels from the centre (radial
# profile of 3,000 confident 5 Hz readings); the view-direction pointer lies beyond it,
# and the portrait inside (within 4.5 pixels) is not pale gold.
_RING_BAND = _kernel(8.0, 10.0)
_PORTRAIT = _kernel(0.0, 4.5)


def refine_centre(patch: ColorImage, window: int = 5) -> tuple[float, float]:
    """Sub-pixel offset of the ring centre from the patch centre.

    The candidate centre is an integer pixel of a wide contrast vote. The pointer that
    shows the view direction, a pale gold filled disc or a neighbouring gold icon can
    pull it several pixels off the portrait. Here the vote is the pale gold on the ring's
    own band (8 to 10 pixels) minus the pale gold where the portrait should be (within
    4.5 pixels). Its peak is searched within ``window`` pixels, with a slight preference
    for the candidate centre, and refined with a parabola along each axis (at most half
    a pixel).

    On four recordings this left the centre almost still when only the view turned
    (0.58 pixels per unit change of the pointer direction before, 0.09 after), lowered
    the frame-to-frame jitter from 0.61 to 0.30 pixels per axis and brought the 95th
    percentile distance to the Map library's positions from 3.8 to 2.4 pixels. Of 40
    seconds where the earlier centre lay more than 6 pixels from the Map library's
    position, 23 moved within 6 pixels of it.
    """
    maps = channels(patch)
    votes = (cv2.filter2D(maps[0], cv2.CV_32F, _RING_BAND, borderType=cv2.BORDER_CONSTANT)
             - cv2.filter2D(maps[0], cv2.CV_32F, _PORTRAIT, borderType=cv2.BORDER_CONSTANT))
    r = PATCH_RADIUS
    yy, xx = np.mgrid[-window:window + 1, -window:window + 1]
    area = votes[r - window:r + window + 1, r - window:r + window + 1] - 0.004 * np.hypot(
        xx, yy)
    iy, ix = np.unravel_index(int(np.argmax(area)), area.shape)
    cy, cx = r - window + int(iy), r - window + int(ix)

    def vertex(before: float, here: float, after: float) -> float:
        bend = before - 2 * here + after
        return 0.0 if bend >= 0 else max(-0.5, min(0.5, 0.5 * (before - after) / bend))

    dx = vertex(*(float(votes[cy, cx + k]) for k in (-1, 0, 1))) if 0 < cx < 2 * r else 0.0
    dy = vertex(*(float(votes[cy + k, cx]) for k in (-1, 0, 1))) if 0 < cy < 2 * r else 0.0
    return cx - r + dx, cy - r + dy


def _longest(values: NDArray[np.bool_]) -> int:
    doubled = np.concatenate([values, values])
    best = run = 0
    for value in doubled:
        run = run + 1 if value else 0
        best = max(best, run)
    return min(best, len(values))


def features(maps: FloatArray, x: float, y: float) -> FloatArray:
    """Rotation-invariant polar description of the neighbourhood of (x, y)."""
    mx = np.asarray(x + _DX, dtype=np.float32)
    my = np.asarray(y + _DY, dtype=np.float32)
    polar = np.stack([cv2.remap(m, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                                borderValue=0) for m in maps], axis=0)
    spectrum = np.abs(np.fft.rfft(polar, axis=2))[:, :, :6] / ANGLES
    gold = polar[0] > 0.5
    arcs = [_longest(gold[r]) / ANGLES for r in range(3, 9)]
    band = (polar[0, 3:8] > 0.5).any(axis=0)
    covered = ((polar[2, 3:8] > 0.5) | (polar[3, 3:8] > 0.5)).any(axis=0)
    extra = [band.mean(), _longest(band) / ANGLES, covered.mean(), (band | covered).mean(),
             _longest(band | covered) / ANGLES, polar[6, 0:2].std(), polar[6, :3].std()]
    return np.concatenate([spectrum.ravel(), arcs, extra]).astype(np.float32)


def patch_features(patch: ColorImage, vote: float) -> FloatArray:
    """Features of a stored patch's centre; identical to reading the full image there."""
    maps = channels(patch)
    return np.concatenate([features(maps, PATCH_RADIUS, PATCH_RADIUS), [vote]]).astype(
        np.float32)


@dataclass(frozen=True)
class MarkerModel:
    """Standardisation and a ReLU perceptron with a logistic output."""

    mean: FloatArray
    scale: FloatArray
    weights: tuple[FloatArray, ...]
    biases: tuple[FloatArray, ...]
    sha256: str

    @classmethod
    def load(cls, path: Path) -> MarkerModel:
        data = path.read_bytes()
        with np.load(path, allow_pickle=False) as z:
            if str(z["feature_version"]) != FEATURE_VERSION:
                raise ValueError("Model was trained on other features")
            layers = int(z["layers"])
            return cls(z["mean"].astype(np.float32), z["scale"].astype(np.float32),
                       tuple(z[f"w{i}"].astype(np.float32) for i in range(layers)),
                       tuple(z[f"b{i}"].astype(np.float32) for i in range(layers)),
                       hashlib.sha256(data).hexdigest())

    def score(self, rows: FloatArray) -> FloatArray:
        if rows.ndim != 2 or rows.shape[1] != self.mean.shape[0]:
            raise ValueError("Feature rows of the model's width required")
        hidden = (rows - self.mean) / self.scale
        last = len(self.weights) - 1
        for index, (weight, bias) in enumerate(zip(self.weights, self.biases, strict=True)):
            hidden = hidden @ weight + bias
            if index < last:
                hidden = np.maximum(hidden, 0.0)
        logits = np.clip(hidden[:, 0], -40.0, 40.0)
        return np.asarray(1.0 / (1.0 + np.exp(-logits)), dtype=np.float32)


def save_model(path: Path, *, mean: FloatArray, scale: FloatArray,
               weights: list[FloatArray], biases: list[FloatArray], **meta: Any) -> None:
    arrays: dict[str, Any] = {"mean": mean, "scale": scale, "layers": len(weights),
                              "feature_version": FEATURE_VERSION}
    for i, (w, b) in enumerate(zip(weights, biases, strict=True)):
        arrays[f"w{i}"] = np.asarray(w, np.float32)
        arrays[f"b{i}"] = np.asarray(b, np.float32)
    for key, value in meta.items():
        arrays[f"meta_{key}"] = np.asarray(value)
    with path.open("wb") as handle:
        np.savez(handle, **arrays)


def read_frame(roi: ColorImage, model: MarkerModel | None = None, *, limit: int = 12,
               ) -> dict[str, Any]:
    """Candidates of one minimap image, with patches and (given a model) scores."""
    maps = channels(roi)
    centres = candidate_centres(ring_votes(maps[0]), limit=limit)
    rows = [np.concatenate([features(maps, x, y), [v]]) for x, y, v in centres]
    scores = (model.score(np.asarray(rows, np.float32)).tolist()
              if model is not None and rows else [None] * len(rows))
    return {"centres": centres, "patches": [patch_at(roi, x, y) for x, y, _ in centres],
            "scores": scores}


def decide(centres: list[tuple[int, int, float]], scores: list[float], *,
           accept: float = 0.7, rival: float = 0.3, separation: float = 6.0,
           ) -> dict[str, Any]:
    """Single-frame decision: one clear marker or an abstention with its reason."""
    if not centres:
        return {"status": "ABSENT", "center_roi_px": None, "score": None}
    order = sorted(range(len(centres)), key=lambda i: -scores[i])
    best = order[0]
    rivals = [scores[i] for i in order[1:]
              if math.dist(centres[i][:2], centres[best][:2]) > separation]
    runner = max(rivals, default=0.0)
    if scores[best] < accept:
        status = "ABSENT"
    elif runner > rival:
        status = "AMBIGUOUS"
    else:
        status = "UNIQUE"
    return {"status": status,
            "center_roi_px": list(centres[best][:2]) if status == "UNIQUE" else None,
            "score": float(scores[best]), "runner_up_score": float(runner)}
