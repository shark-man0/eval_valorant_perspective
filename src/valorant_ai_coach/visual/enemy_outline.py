"""Whether an enemy's body is on the main screen, from the red outline the game draws.

VALORANT outlines every enemy player with a thin bright red line and draws none around
teammates. ``candidates`` finds small groups of thin red pixels; tracers, abilities and red
scenery have them too, so a small network then judges each group from its surroundings.

The weights come from patches of development recordings and stay in the private knowledge
cache (``scripts/knowledge/build_enemy_outline_model.py``). The outline colour is the
game's default red; a recording with another enemy highlight colour reads as no enemy.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

REGION = (300, 130, 1620, 880)  # x0, y0, x1, y1 of a 1920x1080 frame
# Red HUD or weapon parts: the minimap, the kill feed and the recorder's own hands.
_MASKED = ((0, 0, 480, 480), (1350, 0, 1920, 330), (1080, 600, 1920, 1080))
_RED_MIN = 40  # how far a thin line's red stands out, of 255
_PIXELS_MIN = 10
_CANDIDATES_MAX = 4
PATCH = 64
_PATCH_MARGIN = 1.5  # the patch's side over the candidate's longer side
_PATCH_SIDE_MIN = 24
_NO_CANDIDATE = -9.0
WEIGHTS_NAME = "enemy_outline_v1.npz"
MANIFEST_NAME = "enemy_outline_v1.json"

Box = tuple[int, int, int, int]


class EnemyOutlineModelUnavailable(RuntimeError):
    """The private weights have not been built on this machine."""


def _allowed() -> np.ndarray:
    x0, y0, x1, y1 = REGION
    allowed = np.ones((1080, 1920), np.uint8)
    for left, top, right, bottom in _MASKED:
        allowed[top:bottom, left:right] = 0
    return allowed[y0:y1, x0:x1]


_ALLOWED = _allowed()


def _thin_red(image: np.ndarray, size: int) -> np.ndarray:
    red = cv2.subtract(image[..., 2], cv2.max(image[..., 0], image[..., 1]))
    wide = cv2.morphologyEx(red, cv2.MORPH_OPEN, np.ones((size, size), np.uint8))
    return np.asarray(cv2.subtract(red, wide))


def candidates(region: np.ndarray) -> list[Box]:
    """Groups of thin red pixels in a BGR crop of ``REGION``, the largest first."""
    x0, y0, x1, y1 = REGION
    if region.shape != (y1 - y0, x1 - x0, 3):
        raise ValueError("The enemy outline needs the REGION crop of a 1920x1080 frame")
    mask = (_thin_red(region, 5) >= _RED_MIN).astype(np.uint8) & _ALLOWED
    joined = cv2.dilate(mask, np.ones((11, 7), np.uint8))
    count, areas, _, _ = cv2.connectedComponentsWithStats(joined, connectivity=8)
    labels: np.ndarray = np.where(mask > 0, areas, 0).astype(np.int64)
    pixels = np.bincount(labels.ravel(), minlength=count)
    pixels[0] = 0
    boxes = []
    for index in np.argsort(-pixels, kind="stable")[:_CANDIDATES_MAX]:
        if pixels[index] < _PIXELS_MIN:
            break
        ys, xs = np.nonzero(labels == index)
        boxes.append((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))
    return boxes


def patch(region: np.ndarray, box: Box) -> np.ndarray:
    """The candidate and its surroundings, scaled to ``PATCH`` pixels."""
    x0, y0, x1, y1 = box
    half = max(x1 - x0, y1 - y0, _PATCH_SIDE_MIN) * _PATCH_MARGIN / 2
    scale = PATCH / (2 * half)
    move = np.array([[scale, 0, (half - (x0 + x1) / 2) * scale],
                     [0, scale, (half - (y0 + y1) / 2) * scale]], np.float32)
    return np.asarray(cv2.warpAffine(region, move, (PATCH, PATCH), flags=cv2.INTER_LINEAR,
                                     borderMode=cv2.BORDER_REPLICATE))


def _edge_directions(gray: np.ndarray) -> np.ndarray:
    """Edge strength in 8 directions over an 8x8 grid, normalised with the neighbours."""
    values = gray.astype(np.float32)
    dx = cv2.Sobel(values, cv2.CV_32F, 1, 0, ksize=1)
    dy = cv2.Sobel(values, cv2.CV_32F, 0, 1, ksize=1)
    strength = np.hypot(dx, dy)
    direction = ((np.arctan2(dy, dx) % np.pi) * 8 / np.pi).astype(int) % 8
    cells = np.stack([
        cv2.resize(np.where(direction == k, strength, 0), (8, 8), interpolation=cv2.INTER_AREA)
        for k in range(8)], -1)
    around = np.sqrt(cv2.blur((cells**2).sum(-1), (3, 3))) + 3
    return np.asarray(cells / around[..., None]).ravel()


def features(image: np.ndarray) -> np.ndarray:
    """What the network sees of one patch: shape, outline and colour."""
    red = _thin_red(image, 9)
    outline = cv2.resize(red.astype(np.float32), (16, 16), interpolation=cv2.INTER_AREA)
    colour = cv2.resize(cv2.cvtColor(image, cv2.COLOR_BGR2LAB), (8, 8),
                        interpolation=cv2.INTER_AREA)
    return np.concatenate([
        _edge_directions(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)), _edge_directions(red),
        np.sqrt(outline.ravel()) / 6, colour.ravel() / 64.0 - 2,
    ]).astype(np.float32)


@dataclass(frozen=True)
class EnemyOutlineReader:
    mean: np.ndarray
    scale: np.ndarray
    hidden: np.ndarray
    hidden_bias: np.ndarray
    output: np.ndarray
    output_bias: float

    @classmethod
    def load(cls, cache: Path) -> EnemyOutlineReader:
        weights, manifest = cache / WEIGHTS_NAME, cache / MANIFEST_NAME
        if not weights.is_file() or not manifest.is_file():
            raise EnemyOutlineModelUnavailable(f"{WEIGHTS_NAME} is not in the knowledge cache")
        expected = json.loads(manifest.read_text(encoding="utf-8"))["sha256"]
        if hashlib.sha256(weights.read_bytes()).hexdigest() != expected:
            raise ValueError(f"{WEIGHTS_NAME} does not match its manifest")
        with np.load(weights, allow_pickle=False) as data:
            reader = cls(data["mean"], data["scale"], data["hidden"], data["hidden_bias"],
                         data["output"], float(data["output_bias"]))
        inputs = features(np.zeros((PATCH, PATCH, 3), np.uint8)).size
        if reader.mean.shape != (inputs,) or reader.hidden.shape[0] != inputs:
            raise ValueError(f"{WEIGHTS_NAME} was built for other features")
        return reader

    def patch_score(self, image: np.ndarray) -> float:
        """Log-odds that the patch shows an enemy player."""
        values = (features(image) - self.mean) / self.scale
        hidden = np.maximum(values @ self.hidden + self.hidden_bias, 0)
        return float(hidden @ self.output) + self.output_bias

    def score(self, region: np.ndarray) -> float:
        """The best candidate's log-odds; far below zero without any candidate."""
        return max((self.patch_score(patch(region, box)) for box in candidates(region)),
                   default=_NO_CANDIDATE)
