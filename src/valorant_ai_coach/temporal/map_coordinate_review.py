"""Score blinded minimap rim annotations without treating them as human GT.

The annotator bounds the four outer edges of the marker's circular rim, excluding
its directional wedge. These measurements bound its centre. An occluded or
unidentifiable marker is UNKNOWN, never a convenient negative or a guessed point.
This module only measures coordinate agreement; it cannot qualify a producer.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import cv2
import numpy as np

Verdict = Literal["CORRECT", "REFUTED", "UNCLEAR", "IDENTITY_UNKNOWN"]


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Finite numeric coordinates required")
    return float(value)


def _interval(value: Any, limit: int) -> tuple[float, float]:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("Each rim edge needs its lower and upper pixel bounds")
    low, high = (_number(v) for v in value)
    if not 0 <= low <= high < limit:
        raise ValueError("Ordered rim bounds must lie inside the original ROI")
    return low, high


@dataclass(frozen=True)
class CentreBounds:
    x: tuple[float, float]
    y: tuple[float, float]

    def __post_init__(self) -> None:
        for interval in (self.x, self.y):
            low, high = (_number(v) for v in interval)
            if not 0 <= low <= high:
                raise ValueError("Ordered nonnegative centre bounds required")

    @classmethod
    def from_rim(cls, annotation: Mapping[str, Any], *, width: int, height: int,
                 ) -> CentreBounds | None:
        if annotation.get("label_source") not in {"ai_visual", "human"}:
            raise ValueError("Explicit annotation origin required")
        if annotation.get("identity") == "UNKNOWN":
            return None
        if annotation.get("identity") != "SELF":
            raise ValueError("SELF or UNKNOWN annotation identity required")
        if annotation.get("centre_definition") != "circular_rim_excluding_direction_wedge":
            raise ValueError("The marker's circular rim must define its centre")
        left = _interval(annotation.get("left"), width)
        right = _interval(annotation.get("right"), width)
        top = _interval(annotation.get("top"), height)
        bottom = _interval(annotation.get("bottom"), height)
        if left[1] >= right[0] or top[1] >= bottom[0]:
            raise ValueError("Opposing rim edges must be distinct")
        return cls(((left[0] + right[0]) / 2, (left[1] + right[1]) / 2),
                   ((top[0] + bottom[0]) / 2, (top[1] + bottom[1]) / 2))


@dataclass(frozen=True)
class CoordinateAgreement:
    verdict: Verdict
    error_lower_m: float | None
    error_upper_m: float | None


def coordinate_agreement(
    centre: CentreBounds | None, predicted_reference_px: Sequence[float],
    reference_to_roi: Sequence[Sequence[float]], *, reference_px_per_m: float,
    correct_distance_m: float = 2.5,
) -> CoordinateAgreement:
    """All possible centres must be within the distance limit to count correct."""
    if centre is None:
        return CoordinateAgreement("IDENTITY_UNKNOWN", None, None)
    scale, threshold = _number(reference_px_per_m), _number(correct_distance_m)
    if scale <= 0 or threshold <= 0 or len(predicted_reference_px) != 2:
        raise ValueError("Positive scale, distance and a two-dimensional prediction required")
    predicted = tuple(_number(v) for v in predicted_reference_px)
    matrix = np.asarray(reference_to_roi, dtype=object)
    if matrix.shape != (3, 3):
        raise ValueError("A finite invertible projective registration is required")
    matrix = np.asarray([[_number(v) for v in row] for row in matrix.tolist()], dtype=float)
    try:
        inverse = np.linalg.inv(matrix)
    except np.linalg.LinAlgError as exc:
        raise ValueError("A finite invertible projective registration is required") from exc
    roi = np.asarray([[centre.x[0], centre.y[0], 1],
                      [centre.x[0], centre.y[1], 1],
                      [centre.x[1], centre.y[1], 1],
                      [centre.x[1], centre.y[0], 1]], dtype=float)
    projected = roi @ inverse.T
    weights = projected[:, 2]
    if (not np.isfinite(projected).all() or np.any(np.abs(weights) < 1e-12)
            or not (np.all(weights > 0) or np.all(weights < 0))):
        raise ValueError("Annotation crosses the registration's projective horizon")
    corners = projected[:, :2] / weights[:, None]
    # A zero-width centre interval is still a valid measured interval. OpenCV
    # also measures distances to such degenerate line/point contours.
    low = max(0., -cv2.pointPolygonTest(corners.astype(np.float32), predicted, True)) / scale
    high = max(math.dist(predicted, corner) for corner in corners) / scale
    verdict: Verdict = "CORRECT" if high <= threshold else (
        "REFUTED" if low > threshold else "UNCLEAR")
    return CoordinateAgreement(verdict, low, high)


def wilson_lower(correct: int, total: int) -> float | None:
    if type(correct) is not int or type(total) is not int or not 0 <= correct <= total:
        raise ValueError("Valid integer success and sample counts required")
    if total == 0:
        return None
    z = 1.959963984540054
    rate = correct / total
    return (rate + z * z / (2 * total)
            - z * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total))) / (
                1 + z * z / total)
