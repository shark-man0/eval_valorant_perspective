"""Which site the spike is on, from which ear hears its beeps louder (development).

The game pans a sound towards the ear on its side, so with the recorder's view direction
the left-minus-right level of each beep says on which side the spike is. The view
direction is read from the pointer next to the recorder's ring on the minimap
(``scripts/audio/extract_view_direction.py``). The minimap is turned between halves (its
orientation follows the side), so the turn from minimap pixels to the map reference image
is fitted per Round from the recorder's 5 Hz trajectory.

For every on-schedule beep after the plant with a view direction and a position, the
observation is the beep's balance and, per site, ``sin`` of the angle from the view
direction to the site (positive: to the right). A table learned from Rounds with a known
site gives how likely each balance is at each angle. Walls muffle a beep but do not move
it to the other ear, which is what the loudness alone gets wrong.
"""

from __future__ import annotations

import csv
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

MINIMAP_ROI_PX = (20, 48, 476, 476)  # 1080p minimap_normal, widened to even sizes for yuv420
_POINTER_ANGLES = np.deg2rad(np.arange(0, 360, 4))
_POINTER_RADII = np.arange(10.5, 15.51, 0.5)
SIDE_EDGES: tuple[float, ...] = (-math.inf, -0.6, -0.2, 0.2, 0.6, math.inf)
BALANCE_EDGES_DB: tuple[float, ...] = (-math.inf, -8, -2, 2, 8, math.inf)
MIN_POINTER_SCORE = 0.4  # share of pointer-coloured samples in the best direction
MAX_VIEW_GAP_S = 0.15
MAX_POSITION_GAP_S = 0.3
MIN_FIT_POINTS = 10
MIN_FIT_SPREAD_PX2 = 100.0


def pointer_direction(rgb: NDArray[np.uint8], x: float, y: float
                      ) -> tuple[float, float]:
    """Direction (degrees, 0 = right, 90 = down) of the pale-gold pointer just outside the
    highlighted ring at (x, y) on an RGB minimap crop, and the share of pointer-coloured
    samples in that direction."""
    h, w, _ = rgb.shape
    xs = (x + np.outer(np.cos(_POINTER_ANGLES), _POINTER_RADII)).round().astype(int)
    ys = (y + np.outer(np.sin(_POINTER_ANGLES), _POINTER_RADII)).round().astype(int)
    px = rgb[ys.clip(0, h - 1), xs.clip(0, w - 1)].astype(np.float32)
    r, g, b = px[..., 0], px[..., 1], px[..., 2]
    gold = ((r > 170) & (g > 150) & ((r + g) / 2 - b > 45)).mean(axis=1)
    smooth = np.convolve(np.r_[gold[-2:], gold, gold[:2]], np.ones(5) / 5, "valid")
    i = int(np.argmax(smooth))
    return float(np.rad2deg(_POINTER_ANGLES[i])), float(smooth[i])


@dataclass(frozen=True)
class ViewSample:
    second: float
    yaw_deg: float  # minimap pixels: 0 = right, 90 = down
    score: float


def read_view_csv(path: Path) -> list[ViewSample]:
    with path.open(encoding="utf-8", newline="") as handle:
        return [ViewSample(float(r["second"]), float(r["yaw_deg"]), float(r["peak"]))
                for r in csv.DictReader(handle)]


@dataclass(frozen=True)
class RingSample:
    """The highlighted ring on the minimap: the recorder, or the ally being spectated."""

    second: float
    x: float  # minimap pixels
    y: float
    yaw_deg: float
    score: float


def read_ring_csv(path: Path) -> list[RingSample]:
    with path.open(encoding="utf-8", newline="") as handle:
        return [RingSample(float(r["second"]), float(r["x"]), float(r["y"]),
                           float(r["yaw_deg"]), float(r["peak"]))
                for r in csv.DictReader(handle)]


def fit_similarity(roi_px: Sequence[Sequence[float]], reference_px: Sequence[Sequence[float]]
                   ) -> tuple[NDArray[np.float64], NDArray[np.float64]] | None:
    """``reference = A @ roi + t`` with ``A`` a scaled rotation (possibly flipped)."""
    rotation = fit_rotation(roi_px, reference_px)
    if rotation is None:
        return None
    r = np.asarray(roi_px, float).reshape(-1, 2)
    m = np.asarray(reference_px, float).reshape(-1, 2)
    rc, mc = r - r.mean(0), m - m.mean(0)
    scale = float(np.sum((rotation @ rc.T).T * mc) / np.sum(rc ** 2))
    a: NDArray[np.float64] = scale * rotation
    return a, m.mean(0) - a @ r.mean(0)


def fit_rotation(roi_px: Sequence[Sequence[float]], reference_px: Sequence[Sequence[float]]
                 ) -> NDArray[np.float64] | None:
    """Orthogonal 2x2 map from minimap pixels to reference pixels (may include a flip)."""
    r = np.asarray(roi_px, float).reshape(-1, 2)
    m = np.asarray(reference_px, float).reshape(-1, 2)
    if len(r) < MIN_FIT_POINTS or len(r) != len(m):
        return None
    rc, mc = r - r.mean(0), m - m.mean(0)
    if float((rc ** 2).sum()) < MIN_FIT_SPREAD_PX2:
        return None
    u, _, vt = np.linalg.svd(rc.T @ mc)
    out: NDArray[np.float64] = (u @ vt).T
    return out


@dataclass(frozen=True)
class DirectionObservation:
    second: float
    balance_db: float  # left minus right
    side_by_site: Mapping[str, float]  # sin(angle from view to site); > 0: to the right


def direction_observations(
    beeps: Iterable[tuple[float, float]], views: Sequence[ViewSample],
    positions: Sequence[tuple[float, float, float]], rotation: NDArray[np.float64],
    sites_px: Mapping[str, tuple[float, float]], *, plant_s: float, end_s: float,
) -> list[DirectionObservation]:
    """``beeps`` are (second, balance_db) of on-schedule beeps; ``positions`` are
    (second, x, y) on the reference image."""
    vt = np.array([v.second for v in views], float)
    pt = np.array([p[0] for p in positions], float)
    if not len(vt) or not len(pt):
        return []
    out: list[DirectionObservation] = []
    for second, balance in beeps:
        if not plant_s - 0.3 <= second <= end_s:
            continue
        j = int(np.argmin(np.abs(vt - second)))
        i = int(np.argmin(np.abs(pt - second)))
        if (abs(vt[j] - second) > MAX_VIEW_GAP_S or views[j].score < MIN_POINTER_SCORE
                or abs(pt[i] - second) > MAX_POSITION_GAP_S):
            continue
        a = math.radians(views[j].yaw_deg)
        v = rotation @ np.array([math.cos(a), math.sin(a)])
        yaw = math.atan2(v[1], v[0])
        x, y = positions[i][1], positions[i][2]
        out.append(DirectionObservation(second, balance, {
            s: math.sin(math.atan2(c[1] - y, c[0] - x) - yaw) for s, c in sites_px.items()}))
    return out


def _bin(edges: Sequence[float], values: NDArray[np.float64]) -> NDArray[np.intp]:
    return np.clip(np.searchsorted(edges, values, side="right") - 1, 0, len(edges) - 2)


@dataclass(frozen=True)
class DirectionModel:
    """log P(balance bin | side bin), learned from Rounds with a known site."""

    log_prob: NDArray[np.float64]
    counts: NDArray[np.float64] | None = None

    @classmethod
    def fit(cls, rows: Iterable[tuple[float, float]], alpha: float = 1.0) -> DirectionModel:
        """``rows`` are (sin of the angle to the true site, balance dB)."""
        pairs = list(rows)
        counts = np.zeros((len(SIDE_EDGES) - 1, len(BALANCE_EDGES_DB) - 1))
        if pairs:
            np.add.at(counts, (_bin(SIDE_EDGES, np.array([p[0] for p in pairs])),
                               _bin(BALANCE_EDGES_DB, np.array([p[1] for p in pairs]))), 1.0)
        smoothed = counts + alpha
        return cls(np.log(smoothed / smoothed.sum(axis=1, keepdims=True)), counts)

    def score(self, obs: Sequence[DirectionObservation]) -> dict[str, float]:
        """Per site, the summed log-likelihood divided by the square root of the count."""
        if not obs:
            return {}
        sites = sorted(set.intersection(*(set(o.side_by_site) for o in obs)))
        bal = _bin(BALANCE_EDGES_DB, np.array([o.balance_db for o in obs]))
        weight = 1 / math.sqrt(len(obs))
        return {s: float(weight * self.log_prob[
            _bin(SIDE_EDGES, np.array([o.side_by_site[s] for o in obs])), bal].sum())
            for s in sites}

    def to_json(self) -> dict[str, Any]:
        return {"side_edges": [e if math.isfinite(e) else ("-inf" if e < 0 else "inf")
                               for e in SIDE_EDGES],
                "balance_edges_db": [e if math.isfinite(e) else ("-inf" if e < 0 else "inf")
                                     for e in BALANCE_EDGES_DB],
                "min_pointer_score": MIN_POINTER_SCORE,
                "counts": None if self.counts is None else self.counts.tolist(),
                "log_prob": self.log_prob.tolist()}

    @classmethod
    def from_json(cls, doc: Mapping[str, Any]) -> DirectionModel:
        if ([float(e) for e in doc["side_edges"]] != list(SIDE_EDGES)
                or [float(e) for e in doc["balance_edges_db"]] != list(BALANCE_EDGES_DB)):
            raise ValueError("Direction model bins differ from this code")
        counts = doc.get("counts")
        return cls(np.array(doc["log_prob"], float),
                   None if counts is None else np.array(counts, float))
