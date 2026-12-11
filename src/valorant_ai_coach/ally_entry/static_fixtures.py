"""Map fixtures that look like ally markers, found from where readings never move.

Development only. Some map objects (for example teleporter ends) wear a teal ring
around a textured centre and pass the per-frame marker reader. An ally rarely stands on
the same spot for most of a recording's Rounds; a fixture is there in nearly all of
them. A fixture is a reference position (``cell_m`` cells, joined with their neighbours)
holding a reading in at least ``min_round_share`` of the Rounds that had any reading and
in at least ``min_frame_share`` of the frames read. Fixtures found on one recording apply
to every recording of the same map reference, because the object is part of the map.

Nothing here uses labels. Readings within ``exclusion_radius_m`` of a fixture are
dropped with the reason ``static_map_fixture``; readings without a verified map
position cannot be checked and are left as they are.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass

from .models import MarkerObservation


@dataclass(frozen=True)
class FixtureParameters:
    cell_m: float = 0.8
    min_round_share: float = 0.8
    min_frame_share: float = 0.10
    min_rounds: int = 5
    exclusion_radius_m: float = 1.25

    def sha256(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


def find_fixtures(observations: Iterable[MarkerObservation], *, frames_read: int,
                  px_per_m: float, parameters: FixtureParameters | None = None,
                  ) -> list[dict[str, float]]:
    """Fixture points (reference px) of one recording, strongest first."""
    p = parameters or FixtureParameters()
    cell = p.cell_m * px_per_m
    frames: dict[tuple[int, int], set[str]] = defaultdict(set)
    rounds: dict[tuple[int, int], set[int]] = defaultdict(set)
    points: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
    all_rounds: set[int] = set()
    for obs in observations:
        all_rounds.add(obs.round_no)
        if obs.map_reference_px is None:
            continue
        key = (round(obs.map_reference_px[0] / cell), round(obs.map_reference_px[1] / cell))
        frames[key].add(obs.sample_sha256 or obs.observation_id)
        rounds[key].add(obs.round_no)
        points[key].append(obs.map_reference_px)
    if frames_read <= 0 or len(all_rounds) < p.min_rounds:
        return []
    found: list[dict[str, float]] = []
    for key in points:
        near_frames: set[str] = set()
        near_rounds: set[int] = set()
        near_points: list[tuple[float, float]] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                other = (key[0] + dx, key[1] + dy)
                near_frames |= frames.get(other, set())
                near_rounds |= rounds.get(other, set())
                near_points += points.get(other, [])
        round_share = len(near_rounds) / len(all_rounds)
        frame_share = len(near_frames) / frames_read
        if round_share < p.min_round_share or frame_share < p.min_frame_share:
            continue
        xs = sorted(x for x, _ in near_points)
        ys = sorted(y for _, y in near_points)
        centre = (xs[len(xs) // 2], ys[len(ys) // 2])
        if any(math.dist(centre, (f["x"], f["y"])) <= cell for f in found):
            continue
        found.append({"x": round(centre[0], 2), "y": round(centre[1], 2),
                      "round_share": round(round_share, 3),
                      "frame_share": round(frame_share, 3)})
    found.sort(key=lambda f: -f["frame_share"])
    return found


def near_fixture(point: tuple[float, float] | None, fixtures: Iterable[dict[str, float]], *,
                 px_per_m: float, parameters: FixtureParameters | None = None) -> bool:
    if point is None:
        return False
    p = parameters or FixtureParameters()
    radius = p.exclusion_radius_m * px_per_m
    return any(math.dist(point, (f["x"], f["y"])) <= radius for f in fixtures)
