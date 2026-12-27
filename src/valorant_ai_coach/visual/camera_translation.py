"""How far the recorder moved between two frames, from what a turn of the view leaves over.

Turning the view shifts the whole scene as one rotation. Moving also shifts near things more
than far ones. ``measure`` follows background corners from one frame to the next, takes out
the rotation that fits them best and returns the shift that is left. It has no scale: the
same step leaves more of it near a wall than in the open.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

import cv2
import numpy as np

WIDTH, HEIGHT = 960, 540
_FOCAL = WIDTH / 2 / float(np.tan(np.radians(103 / 2)))  # the game's fixed horizontal view
_CENTRE = np.array([WIDTH / 2, HEIGHT / 2])
# HUD, crosshair and held weapon, in the coordinates of the reduced frame.
_MASKED = ((0, 0, 960, 60), (690, 0, 960, 145), (880, 0, 960, 540), (0, 440, 960, 540),
           (0, 430, 260, 540), (455, 245, 505, 295), (480, 255, 960, 540))
_MINIMAP = ((120, 130), 130)
_MIN_CORNERS = 20
_RETURN_MAX = 0.7  # px a corner may miss its start when it is followed back
_SCALE = 0.5  # px from which a residual counts less: enemies and effects move by themselves


@dataclass(frozen=True)
class Translation:
    corners: int
    median: float  # px left over after the rotation
    upper_quartile: float
    with_zoom: float  # median left over when the view may also zoom (aiming down sights)
    vertical: float  # share of the direction of movement that is up or down, 0 to 1
    on_screen: float  # share of the corners that stay put on a moving screen (a scope)


def _allowed() -> np.ndarray:
    allowed = np.full((HEIGHT, WIDTH), 255, np.uint8)
    for x0, y0, x1, y1 in _MASKED:
        allowed[y0:y1, x0:x1] = 0
    cv2.circle(allowed, *_MINIMAP, 0, -1)
    return allowed


_ALLOWED = _allowed()


def reduce(gray: np.ndarray) -> np.ndarray:
    """A gray frame at the size that ``measure`` works on."""
    return np.asarray(cv2.resize(gray, (WIDTH, HEIGHT), interpolation=cv2.INTER_AREA))


def _follow(
    before: np.ndarray, after: np.ndarray, corners: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    moved, found, _ = cast(Any, cv2.calcOpticalFlowPyrLK)(
        before, after, corners, None, winSize=(21, 21), maxLevel=4)
    return np.asarray(moved), np.asarray(found).ravel() == 1


def _project(view: np.ndarray, rays: np.ndarray) -> np.ndarray:
    rotation, _ = cv2.Rodrigues(view[:3])
    seen = rays @ rotation.T
    zoom = 1 + (view[3] if len(view) > 3 else 0.0)
    return np.asarray(seen[:, :2] / seen[:, 2:] * _FOCAL * zoom + _CENTRE)


def _fit(rays: np.ndarray, there: np.ndarray, size: int) -> np.ndarray:
    """What the best rotation (``size`` 3), or rotation and zoom (4), leaves of every corner."""
    turn = np.median(there - (rays[:, :2] * _FOCAL + _CENTRE), axis=0) / _FOCAL
    view = np.zeros(size)
    view[:2] = -turn[1], turn[0]
    step = 1e-5
    for _ in range(25):
        left = _project(view, rays) - there
        slope = np.stack([(_project(view + row * step, rays) - there - left) / step
                          for row in np.eye(size)], axis=-1)
        weight = (1 + (left / _SCALE) ** 2) ** -0.25
        change = -np.linalg.lstsq((slope * weight[..., None]).reshape(-1, size),
                                  (left * weight).reshape(-1), rcond=None)[0]
        view = view + change
        if np.abs(change).max() < 1e-7:
            break
    return np.asarray(there - _project(view, rays))


def _vertical_share(left: np.ndarray, there: np.ndarray) -> float:
    """Every corner drifts along the line through one point: the direction of movement."""
    x, y = (there - _CENTRE).T
    rows = np.stack([left[:, 1] * _FOCAL, -left[:, 0] * _FOCAL, left[:, 0] * y - left[:, 1] * x],
                    axis=-1)
    rows *= np.minimum(1.0, 2 / np.maximum(np.linalg.norm(left, axis=1), 1e-3))[:, None]
    return float(abs(np.linalg.svd(rows, full_matrices=False)[2][-1][1]))


def measure(before: np.ndarray, after: np.ndarray) -> Translation | None:
    """The movement between two reduced frames, or None with too little background to follow."""
    corners = cv2.goodFeaturesToTrack(before, 400, 0.01, 7, mask=_ALLOWED)
    if corners is None or len(corners) < _MIN_CORNERS:
        return None
    moved, found = _follow(before, after, np.asarray(corners))
    back, returned = _follow(after, before, moved)
    kept = found & returned & (
        np.linalg.norm((back - corners).reshape(-1, 2), axis=1) < _RETURN_MAX)
    here = corners.reshape(-1, 2)[kept].astype(float)
    there = moved.reshape(-1, 2)[kept].astype(float)
    if len(here) < _MIN_CORNERS:
        return None
    rays = np.column_stack([(here - _CENTRE) / _FOCAL, np.ones(len(here))])
    left = _fit(rays, there, 3)
    size = np.linalg.norm(left, axis=1)
    flow = np.linalg.norm(there - here, axis=1)
    return Translation(
        corners=len(here), median=float(np.median(size)),
        upper_quartile=float(np.percentile(size, 75)),
        with_zoom=float(np.median(np.linalg.norm(_fit(rays, there, 4), axis=1))),
        vertical=_vertical_share(left, there),
        on_screen=float((flow < 0.25).mean()) if np.median(flow) > 1.5 else 0.0)
