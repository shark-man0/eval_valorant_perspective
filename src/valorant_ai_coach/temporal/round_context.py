"""Per-round side and spike plant on the common timeline (development only).

The common one-second timeline (``timeline_1s_PRIVATE.csv``) says which phase each
second is in (BUY, ACTIVE, ENDED, ...) and, where it was read, the round number. This
module adds, per round, the recorder's side (attack or defense), when the spike was
planted and on which site. It keeps no state machine of its own: rounds are the
timeline's own phase runs, and every value below comes from one keyframe reading per
second (``scripts/round_context/extract_minimap_features.py``).

Evidence and game knowledge used:

* **Plant time.** The top bar's centre shows the round timer until the spike is
  planted and a red spike icon afterwards (``knowledge.top_bar``). A plant is a run of
  at least ``PLANTED_MIN_RUN`` consecutive keyframes with the icon; it happened after the
  last keyframe without the icon and at or before the first keyframe with it. A single
  keyframe (seen in buy phases) is not a plant. Where the icon's shape was measured
  (``knowledge.top_bar.spike_icon_shape``), a keyframe counts only if its red is where
  the icon is and not around it: a red screen effect behind the timer, fire or paint
  on the bar, or the red low-time timer also fill the centre with red.
* **Side.** The recorder's minimap has a fixed orientation per side, so each recording
  shows the minimap in two placements, 180 degrees apart. The placements are the Map
  pass's registration modes (``map_canonical_pass.RegistrationModes``) against the
  official map image. Which placement is attack is decided by game knowledge: the
  callouts' attacker and defender spawns, projected through each placement, put the
  recorder's own spawn at the bottom of the minimap. Independently, attackers always see
  the spike on their minimap (carried or dropped), defenders only once it is planted:
  the share of buy-phase seconds with a spike-coloured icon must be clearly higher in
  the attack placement. If the two disagree, no side is given for the recording.
* **Plant site.** After a plant the attackers' minimap shows a gold spike icon at the
  plant, the defenders' a small red marker. Icons in the planted run are mapped to the
  official map image through the second's placement and kept only on the map's floor
  (the minimap is translucent over the game view). A gold position held for
  ``SITE_MIN_SECONDS`` distinct seconds, or else a red marker (alone on the floor) held
  ``RED_MIN_SECONDS``, is the plant; its nearest ``Site`` callout names the site when it
  is clearly nearer than any other site. Without either, the site the recorder stood on
  after the plant (Map position candidates; defenders mostly go by sound) is used, with
  its own reason.

Rounds are not confirmed here. Values are development readings (``formal_outputs: 0``);
anything not decided is ``UNKNOWN``.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import statistics
import tarfile
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.knowledge import GameKnowledge, load_game_knowledge
from valorant_ai_coach.knowledge.catalog import GameMap
from valorant_ai_coach.knowledge.top_bar import SPIKE_RED_FILL, spike_icon_shaped

VERSION = "development_round_context_v1"
FEATURES_SCHEMA = "development_minimap_features_v1"
ATTACK = "attack"
DEFENSE = "defense"
UNKNOWN = "UNKNOWN"
PLANTED = "PLANTED"
NOT_PLANTED = "NOT_PLANTED"

KEYFRAME_GAP_SEC = 1.6  # consecutive keyframes (one per second) are at most this apart
PLANTED_MIN_RUN = 2
SIDE_MIN_SECONDS = 3
SIDE_MIN_SHARE = 0.8
# Buy-phase seconds with a spike-coloured icon: attack placement minus defense placement.
VISIBILITY_MIN_SECONDS = 10
VISIBILITY_MIN_GAP = 0.3
SITE_MIN_SECONDS = 3
SITE_CLUSTER = 12 / 1024  # normalized reference distance of one held position
SITE_MAX_DISTANCE = 0.2  # normalized distance to the nearest Site callout
SITE_MIN_RATIO = 2.0  # second-nearest site / nearest site
# Spike icon colour on the minimap (OpenCV HSV) and the smallest blob kept.
GOLD_HUE = (15, 32)
GOLD_MIN_SATURATION = 140
GOLD_MIN_VALUE = 150
GOLD_MIN_AREA = 8
# Defenders see the planted spike as a small red marker instead.
RED_MIN_AREA = 12
RED_MAX_AREA = 45
RED_MAX_SIZE = (6, 11)  # width, height in minimap pixels; the marker is taller than wide
RED_MIN_SECONDS = 2
# The marker (a red "?") sits alone on the floor; an enemy portrait or an ability icon
# has coloured pixels around its red parts. Ring around the blob, in minimap pixels:
RED_RING = (5.0, 10.0)
RED_RING_MAX_SATURATION = 0.35  # share of saturated pixels in the ring
RED_RING_MAX_RED = 30  # other red pixels in the ring
# The recorder's own position after the plant (Map candidates): seconds on one site.
RECORDER_SITE_MIN_SECONDS = 2
# A blob counts only on (or within this many reference pixels of) the map's floor:
# the minimap is translucent over the game view, which can show the same colours.
FLOOR_MARGIN_PX = 16.0

_ROUND_STATES = ("BUY", "ACTIVE", "ENDED")
_BREAK_STATES = ("ENDED", "INTERMISSION", "OUT_OF_ROUND")


# ---------------------------------------------------------------------------
# Readings


@dataclass(frozen=True)
class Blob:
    """A coloured blob on the minimap ROI; ``floor_px`` is its distance in reference
    pixels from the official map's floor under the keyframe's placement (None: not
    measured)."""

    x: float
    y: float
    area: int
    width: int = 0
    height: int = 0
    floor_px: float | None = None
    ring_saturation: float | None = None  # see ``ring_features``
    ring_red: int | None = None

    @property
    def on_floor(self) -> bool:
        return self.floor_px is None or self.floor_px <= FLOOR_MARGIN_PX

    @property
    def isolated(self) -> bool:
        """Alone on the floor, as the defenders' marker is (None: not measured)."""
        if self.ring_saturation is None or self.ring_red is None:
            return True
        return (self.ring_saturation < RED_RING_MAX_SATURATION
                and self.ring_red < RED_RING_MAX_RED)

    @property
    def marker_shaped(self) -> bool:
        """Sized and shaped like the defenders' red marker: taller than wide (a kill
        cross is as wide as it is tall)."""
        return self.width <= RED_MAX_SIZE[0] and self.width < self.height <= RED_MAX_SIZE[1]

    @classmethod
    def of(cls, values: Sequence[Any]) -> Blob:
        def optional(index: int) -> Any:
            return values[index] if len(values) > index else None

        floor, saturation, red = optional(5), optional(6), optional(7)
        return cls(float(values[0]), float(values[1]), int(values[2]),
                   int(values[3]) if len(values) > 3 else 0,
                   int(values[4]) if len(values) > 4 else 0,
                   None if floor is None else float(floor),
                   None if saturation is None else float(saturation),
                   None if red is None else int(red))


BlobValues = tuple[float, float, int, int, int]


def _blobs(mask: NDArray[np.bool_], min_area: int) -> tuple[BlobValues, ...]:
    count, _, stats, centroids = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
    return tuple(
        (round(float(centroids[i][0]), 2), round(float(centroids[i][1]), 2),
         int(stats[i, cv2.CC_STAT_AREA]), int(stats[i, cv2.CC_STAT_WIDTH]),
         int(stats[i, cv2.CC_STAT_HEIGHT]))
        for i in range(1, count) if stats[i, cv2.CC_STAT_AREA] >= min_area
    )


def gold_blobs(roi: NDArray[np.uint8]) -> tuple[BlobValues, ...]:
    """(x, y, area, width, height) of spike-gold blobs on a BGR minimap crop."""
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = ((hsv[:, :, 0] >= GOLD_HUE[0]) & (hsv[:, :, 0] <= GOLD_HUE[1])
            & (hsv[:, :, 1] >= GOLD_MIN_SATURATION) & (hsv[:, :, 2] >= GOLD_MIN_VALUE))
    return _blobs(mask, GOLD_MIN_AREA)


def red_blobs(roi: NDArray[np.uint8]) -> tuple[BlobValues, ...]:
    """(x, y, area, width, height) of saturated red blobs (defender spike marker sized)."""
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = (((hsv[:, :, 0] <= 8) | (hsv[:, :, 0] >= 170))
            & (hsv[:, :, 1] >= GOLD_MIN_SATURATION) & (hsv[:, :, 2] >= GOLD_MIN_VALUE))
    return tuple(b for b in _blobs(mask, RED_MIN_AREA) if b[2] <= RED_MAX_AREA)


def ring_features(roi: NDArray[np.uint8], x: float, y: float) -> tuple[float, int]:
    """Share of saturated pixels and count of red pixels in the ring ``RED_RING``
    around (x, y) on a BGR minimap crop."""
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV).astype(np.int16)
    rows, cols = np.ogrid[: roi.shape[0], : roi.shape[1]]
    distance = np.hypot(cols - x, rows - y)
    ring = (distance > RED_RING[0]) & (distance <= RED_RING[1])
    if not ring.any():
        return 0.0, 0
    hue, saturation, value = hsv[:, :, 0][ring], hsv[:, :, 1][ring], hsv[:, :, 2][ring]
    red = ((hue <= 10) | (hue >= 165)) & (saturation >= 90) & (value >= 90)
    return round(float((saturation >= 90).mean()), 3), int(red.sum())


@dataclass(frozen=True)
class KeyframeReading:
    sec: float  # seconds after the timeline's native start
    pts_tick: int
    planted_fraction: float | None
    mode: int | None  # registration mode (minimap placement) of this keyframe
    gold: tuple[Blob, ...] = ()
    red: tuple[Blob, ...] = ()
    icon: tuple[float, float] | None = None  # spike icon (inside, outside); None: not measured

    @property
    def planted(self) -> bool | None:
        if self.planted_fraction is None:
            return None
        if self.planted_fraction < SPIKE_RED_FILL:
            return False
        return self.icon is None or spike_icon_shaped(*self.icon)

    @property
    def gold_on_floor(self) -> tuple[Blob, ...]:
        return tuple(b for b in self.gold if b.on_floor)


@dataclass(frozen=True)
class MinimapFeatures:
    source_id: str
    source_sha256: str
    map_id: str | None
    reference_size: tuple[int, int]
    modes: tuple[NDArray[np.float64], ...]  # reference -> minimap ROI homographies
    start_pts_tick: int
    time_base: str
    readings: tuple[KeyframeReading, ...]
    header: dict[str, Any] = field(default_factory=dict)


def _open_text(path: Path) -> io.TextIOBase:
    if path.suffix == ".gz":
        return io.TextIOWrapper(gzip.GzipFile(fileobj=path.open("rb")), encoding="utf-8")
    return io.TextIOWrapper(path.open("rb"), encoding="utf-8")


def _icon(values: Any) -> tuple[float, float] | None:
    return None if values is None else (float(values[0]), float(values[1]))


def load_icon_shapes(path: Path) -> dict[int, tuple[float, float]]:
    """Spike icon shapes measured after extraction: one ``{"pts", "icon"}`` per line."""
    with _open_text(path) as handle:
        rows = [json.loads(line) for line in handle if line.strip()]
    return {int(r["pts"]): (float(r["icon"][0]), float(r["icon"][1])) for r in rows}


def load_features(path: Path, icon_shapes: Mapping[int, tuple[float, float]] | None = None
                  ) -> MinimapFeatures:
    """Read ``extract_minimap_features.py`` output (header line, then one per keyframe).

    ``icon_shapes`` adds spike icon shapes measured later, by keyframe pts."""
    with _open_text(path) as handle:
        lines = [json.loads(line) for line in handle if line.strip()]
    if not lines or lines[0].get("schema") != FEATURES_SCHEMA:
        raise ValueError("Minimap feature file without its header")
    header, rows = lines[0], lines[1:]
    shapes = icon_shapes or {}
    size = header.get("reference_size") or (1024, 1024)
    start = int(header["start_pts_tick"])
    num, den = (int(v) for v in str(header["time_base"]).split("/"))
    readings = tuple(sorted(
        (KeyframeReading(
            sec=(int(r["pts"]) - start) * num / den, pts_tick=int(r["pts"]),
            planted_fraction=r.get("planted_fraction"), mode=r.get("mode"),
            gold=tuple(Blob.of(g) for g in r.get("gold", ())),
            red=tuple(Blob.of(g) for g in r.get("red", ())),
            icon=_icon(r.get("icon")) if "icon" in r else shapes.get(int(r["pts"])))
         for r in rows),
        key=lambda r: r.sec))
    return MinimapFeatures(
        source_id=header["source_id"], source_sha256=header["source_sha256"],
        map_id=header.get("map_id"),
        reference_size=(int(size[0]), int(size[1])),
        modes=tuple(np.asarray(m, dtype=np.float64) for m in header.get("modes", [])),
        start_pts_tick=start, time_base=str(header["time_base"]), readings=readings,
        header=header)


# ---------------------------------------------------------------------------
# Geometry


def _to_reference(matrix: NDArray[np.float64], point: Sequence[float]) -> tuple[float, float]:
    x, y, w = np.linalg.solve(matrix, np.asarray([point[0], point[1], 1.0]))
    return float(x / w), float(y / w)


def _to_roi(matrix: NDArray[np.float64], point: Sequence[float]) -> tuple[float, float]:
    x, y, w = matrix @ np.asarray([point[0], point[1], 1.0])
    return float(x / w), float(y / w)


def _callout(game_map: GameMap, region: str, super_region: str) -> tuple[float, float] | None:
    for callout in game_map.callouts:
        if callout.region == region and callout.super_region == super_region:
            return callout.minimap_xy
    return None


@dataclass(frozen=True)
class PlacementSide:
    side: str  # ATTACK / DEFENSE / UNKNOWN
    attacker_spawn_y: float | None
    defender_spawn_y: float | None


def placement_sides(
    modes: Sequence[NDArray[np.float64]], game_map: GameMap, reference_size: tuple[int, int],
) -> list[PlacementSide]:
    """Side of each minimap placement: the recorder's own spawn is at the bottom."""
    attacker = _callout(game_map, "Spawn", "Attacker Side")
    defender = _callout(game_map, "Spawn", "Defender Side")
    out: list[PlacementSide] = []
    for matrix in modes:
        if attacker is None or defender is None:
            out.append(PlacementSide(UNKNOWN, None, None))
            continue
        width, height = reference_size
        a = _to_roi(matrix, (attacker[0] * width, attacker[1] * height))[1]
        d = _to_roi(matrix, (defender[0] * width, defender[1] * height))[1]
        side = ATTACK if a > d else DEFENSE if d > a else UNKNOWN
        out.append(PlacementSide(side, round(a, 1), round(d, 1)))
    return out


# ---------------------------------------------------------------------------
# Rounds from the timeline


@dataclass(frozen=True)
class RoundSpan:
    index: int  # 1-based order in the recording
    start: int  # first second (BUY or ACTIVE)
    end: int  # one past the last BUY/ACTIVE/ENDED second
    number: int | None  # timeline round number when every reading in the span agrees
    number_candidates: tuple[int, ...]
    states: Mapping[int, str]


def _state(row: Mapping[str, str]) -> str:
    return row.get("round") or UNKNOWN


def segment_rounds(rows: Sequence[Mapping[str, str]]) -> list[RoundSpan]:
    """Rounds as the timeline's own phase runs.

    A round starts at BUY after any other known phase, or at ACTIVE after ENDED,
    INTERMISSION or OUT_OF_ROUND (a missed buy phase), or at the recording's first
    BUY/ACTIVE. UNKNOWN seconds do not split or start rounds. A round ends after its last
    BUY/ACTIVE/ENDED second.
    """
    by_second = {int(r["recording_second"]): r for r in rows}
    starts: list[int] = []
    previous: str | None = None
    for second in sorted(by_second):
        state = _state(by_second[second])
        if state == UNKNOWN:
            continue
        new_buy = state == "BUY" and previous != "BUY"
        missed_buy = state == "ACTIVE" and (previous is None or previous in _BREAK_STATES)
        if new_buy or missed_buy:
            starts.append(second)
        previous = state
    spans: list[RoundSpan] = []
    seconds = sorted(by_second)
    for index, start in enumerate(starts):
        limit = starts[index + 1] if index + 1 < len(starts) else seconds[-1] + 1
        inside = [s for s in seconds if start <= s < limit]
        known = [s for s in inside if _state(by_second[s]) in _ROUND_STATES]
        end = max(known) + 1 if known else start + 1
        numbers = Counter(
            int(by_second[s]["round_number"]) for s in inside if s < end
            and str(by_second[s].get("round_number", "")).isdigit())
        number = next(iter(numbers)) if len(numbers) == 1 else None
        spans.append(RoundSpan(
            index=index + 1, start=start, end=end, number=number,
            number_candidates=tuple(sorted(numbers)),
            states={s: _state(by_second[s]) for s in inside if s < end}))
    return spans


# ---------------------------------------------------------------------------
# Plants and sites


@dataclass(frozen=True)
class PlantRun:
    readings: tuple[KeyframeReading, ...]
    after_sec: float | None  # last keyframe without the icon (None: not read)

    @property
    def first_sec(self) -> float:
        return self.readings[0].sec

    @property
    def last_sec(self) -> float:
        return self.readings[-1].sec


def plant_runs(readings: Sequence[KeyframeReading]) -> list[PlantRun]:
    """Runs of consecutive planted keyframes, at least ``PLANTED_MIN_RUN`` long."""
    runs: list[PlantRun] = []
    current: list[KeyframeReading] = []
    before: KeyframeReading | None = None
    last: KeyframeReading | None = None

    def close() -> None:
        if len(current) >= PLANTED_MIN_RUN:
            after = (before.sec if before is not None and before.planted is False
                     and current[0].sec - before.sec <= KEYFRAME_GAP_SEC else None)
            runs.append(PlantRun(tuple(current), after))

    for reading in readings:
        contiguous = last is not None and reading.sec - last.sec <= KEYFRAME_GAP_SEC
        if reading.planted:
            if current and not contiguous:
                close()
                current = []
            if not current:
                before = last if contiguous else None
            current.append(reading)
        else:
            if current:
                close()
                current = []
        last = reading
    if current:
        close()
    return runs


@dataclass(frozen=True)
class SiteResult:
    site: str
    reason: str
    reference_xy: tuple[float, float] | None = None  # normalized, official map image
    seconds: int = 0
    nearest_distance: float | None = None
    runner_up_distance: float | None = None


def _held(points: Sequence[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
    """The largest set of points (sec, x, y) within ``SITE_CLUSTER`` of one point,
    counted in distinct seconds."""
    best: list[tuple[float, float, float]] = []
    for point in points:
        near = [p for p in points if math.dist(p[1:], point[1:]) <= SITE_CLUSTER]
        if len({p[0] for p in near}) > len({p[0] for p in best}):
            best = near
    return best


def locate_site(
    readings: Iterable[KeyframeReading], modes: Sequence[NDArray[np.float64]],
    game_map: GameMap | None, reference_size: tuple[int, int],
) -> SiteResult:
    """Site of the spike icon held in place after the plant.

    The gold icon (the attackers' view) must be held ``SITE_MIN_SECONDS``. Otherwise the
    defenders' red marker is used: shaped like it (``Blob.marker_shaped``), alone on the
    floor (``Blob.isolated``) and held ``RED_MIN_SECONDS``. Defenders often learn the
    site by sound, so the marker can appear well after the plant. Only blobs on the map
    floor count.
    """
    if game_map is None or not modes:
        return SiteResult(UNKNOWN, "map_unregistered")
    width, height = reference_size
    readings = list(readings)
    gold: list[tuple[float, float, float]] = []
    red: list[tuple[float, float, float]] = []
    for reading in readings:
        if reading.mode is None or not 0 <= reading.mode < len(modes):
            continue
        matrix = modes[reading.mode]
        for blob in reading.gold_on_floor:
            rx, ry = _to_reference(matrix, (blob.x, blob.y))
            gold.append((reading.sec, rx / width, ry / height))
        for blob in reading.red:
            if blob.on_floor and blob.marker_shaped and blob.isolated:
                rx, ry = _to_reference(matrix, (blob.x, blob.y))
                red.append((reading.sec, rx / width, ry / height))
    best, reason = _held(gold), "gold_icon"
    held = len({p[0] for p in best})
    if held < SITE_MIN_SECONDS:
        marker = _held(red)
        seconds = len({p[0] for p in marker})
        if seconds >= RED_MIN_SECONDS:
            best, reason, held = marker, "defender_marker", seconds
        else:
            return SiteResult(UNKNOWN, "icon_not_held", seconds=held)
    x = statistics.median(p[1] for p in best)
    y = statistics.median(p[2] for p in best)
    sites = sorted(
        (math.dist((x, y), c.minimap_xy), c.super_region)
        for c in game_map.callouts if c.region == "Site")
    if not sites:
        return SiteResult(UNKNOWN, "no_site_callouts", (x, y), held)
    nearest, letter = sites[0]
    runner = sites[1][0] if len(sites) > 1 else math.inf
    common = dict(reference_xy=(round(x, 4), round(y, 4)), seconds=held,
                  nearest_distance=round(nearest, 4),
                  runner_up_distance=None if math.isinf(runner) else round(runner, 4))
    if nearest > SITE_MAX_DISTANCE:
        return SiteResult(UNKNOWN, "far_from_sites", **common)  # type: ignore[arg-type]
    if runner < SITE_MIN_RATIO * nearest:
        return SiteResult(UNKNOWN, "between_sites", **common)  # type: ignore[arg-type]
    return SiteResult(letter, reason, **common)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Assembly


@dataclass
class RoundContext:
    span: RoundSpan
    side: str = UNKNOWN
    side_reason: str = "not_read"
    side_seconds: int = 0
    side_share: float | None = None
    plant_after_sec: float | None = None
    plant_by_sec: float | None = None
    plant_site: str = UNKNOWN
    plant_site_reason: str = "no_plant"
    plant: PlantRun | None = None
    site: SiteResult | None = None
    extra_plant_runs: int = 0


def _visibility(
    spans: Sequence[RoundSpan], by_second: Mapping[int, KeyframeReading], mode_count: int,
) -> list[tuple[int, int]]:
    """(buy seconds, buy seconds with a spike-coloured icon) per placement."""
    out = [[0, 0] for _ in range(mode_count)]
    for span in spans:
        for second, state in span.states.items():
            reading = by_second.get(second)
            if state != "BUY" or reading is None or reading.mode is None:
                continue
            if 0 <= reading.mode < mode_count:
                out[reading.mode][0] += 1
                out[reading.mode][1] += bool(reading.gold_on_floor)
    return [(a, b) for a, b in out]


def recorder_site(positions: Mapping[int, str], start: int, end: int) -> SiteResult | None:
    """The site the recorder stood on after the plant, from the Map position candidates.

    Defenders mostly find the spike by sound and go to retake it; when the minimap shows
    no icon, a site the recorder held for ``RECORDER_SITE_MIN_SECONDS`` (twice as long as
    any other site) is taken. Weaker than an icon: the reason says where it came from.
    """
    votes = Counter(positions[s] for s in range(start, end) if s in positions)
    if not votes:
        return None
    ranked = votes.most_common(2)
    letter, seconds = ranked[0]
    if seconds < RECORDER_SITE_MIN_SECONDS or (len(ranked) > 1 and ranked[1][1] * 2 > seconds):
        return None
    return SiteResult(letter, "recorder_on_site", seconds=seconds)


def candidate_timeline_sha256(path: Path) -> str:
    """Map candidates identify the canonical timeline JSON, not the tarball or CSV."""
    if tarfile.is_tarfile(path):
        with path.open("rb") as raw, gzip.GzipFile(fileobj=raw) as unzipped, \
                tarfile.TarFile(fileobj=unzipped) as archive:
            for member in archive:
                if member.name.removeprefix("./") == "timeline/timeline_PRIVATE.json":
                    stream = archive.extractfile(member)
                    if stream is not None:
                        with stream:
                            digest = hashlib.sha256()
                            while block := stream.read(1 << 20):
                                digest.update(block)
                            return digest.hexdigest()
        raise ValueError("Missing canonical timeline JSON for Map position candidates")
    receipt_path = path.with_name("completion_PRIVATE.json")
    if receipt_path.is_file():
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        hashes = receipt.get("output_sha256s", receipt.get("artifact_sha256s", {}))
        with path.open("rb") as stream:
            csv_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        if hashes.get("timeline_1s_PRIVATE.csv") == csv_sha and hashes.get("timeline_PRIVATE.json"):
            return str(hashes["timeline_PRIVATE.json"])
    raise ValueError("Map candidates require a timeline bundle or a matching CSV receipt")


# The positions read here have the same fields in both; v4 only renames and adds events.
MAP_POSITION_SCHEMAS = frozenset({
    "development_map_position_candidates_v3", "development_map_position_candidates_v4",
})


def load_map_positions(path: Path, map_id: str | None, timeline_sha256: str) -> dict[int, str]:
    """Seconds the recorder was on a site (``area_role`` ``site``) in the Map position
    candidates (``MAP_POSITION_SCHEMAS``), keyed by recording second."""
    with _open_text(path) as handle:
        document = json.load(handle)
    if document.get("schema") not in MAP_POSITION_SCHEMAS:
        raise ValueError("Unsupported Map position candidates")
    if (len(timeline_sha256) != 64 or any(c not in "0123456789abcdef" for c in timeline_sha256)
            or document.get("timeline_sha256") != timeline_sha256):
        raise ValueError("Map position candidates are for another timeline or lack its hash")
    if map_id and document.get("map_id") != map_id:
        raise ValueError("Map position candidates are for another map")
    return {int(p["sec"]): str(p["area_site"]) for p in document.get("positions", [])
            if p.get("eligible") and p.get("area_role") == "site" and p.get("area_site")}


def build(
    rows: Sequence[Mapping[str, str]], features: MinimapFeatures,
    knowledge: GameKnowledge | None = None, positions: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    knowledge = knowledge or load_game_knowledge()
    game_map = knowledge.map(features.map_id) if features.map_id else None
    spans = segment_rounds(rows)
    by_second: dict[int, KeyframeReading] = {}
    for reading in features.readings:
        by_second.setdefault(int(math.floor(reading.sec)), reading)
    modes = features.modes
    placements = (placement_sides(modes, game_map, features.reference_size)
                  if game_map is not None else [PlacementSide(UNKNOWN, None, None)] * len(modes))
    visibility = _visibility(spans, by_second, len(modes))
    side_of_mode = [p.side for p in placements]
    side_check = "not_checked"
    attack = [i for i, s in enumerate(side_of_mode) if s == ATTACK]
    defense = [i for i, s in enumerate(side_of_mode) if s == DEFENSE]
    if len(modes) == 2 and len(attack) == 1 and len(defense) == 1:
        (a_total, a_seen), (d_total, d_seen) = visibility[attack[0]], visibility[defense[0]]
        if min(a_total, d_total) >= VISIBILITY_MIN_SECONDS:
            gap = a_seen / a_total - d_seen / d_total
            side_check = ("agrees" if gap >= VISIBILITY_MIN_GAP
                          else "contradicts" if gap <= -VISIBILITY_MIN_GAP else "inconclusive")
        else:
            side_check = "too_few_buy_seconds"
    else:
        side_of_mode = [UNKNOWN] * len(modes)
        side_check = "placements_not_one_per_side"
    if side_check == "contradicts":
        side_of_mode = [UNKNOWN] * len(modes)

    runs = plant_runs(features.readings)
    contexts = [RoundContext(span) for span in spans]
    for run in runs:
        second = int(math.floor(run.first_sec))
        owner = next((c for c in contexts if c.span.start <= second < c.span.end), None)
        if owner is None:
            continue
        if owner.plant is not None:
            owner.extra_plant_runs += 1
            continue
        owner.plant = run
    for context in contexts:
        span = context.span
        votes = Counter(
            by_second[s].mode for s in span.states
            if s in by_second and by_second[s].mode is not None)
        total = sum(votes.values())
        context.side_seconds = total
        if total < SIDE_MIN_SECONDS:
            context.side_reason = "too_few_minimap_seconds"
        else:
            mode, count = votes.most_common(1)[0]
            context.side_share = round(count / total, 3)
            side = side_of_mode[mode] if mode is not None and mode < len(side_of_mode) else UNKNOWN
            if context.side_share < SIDE_MIN_SHARE:
                context.side_reason = "placements_mixed"
            elif side == UNKNOWN:
                context.side_reason = "placement_side_unknown"
            else:
                context.side, context.side_reason = side, "minimap_placement"
        if context.plant is not None:
            run = context.plant
            context.plant_after_sec = run.after_sec
            context.plant_by_sec = run.first_sec
            window = [by_second[s] for s in range(int(run.first_sec), span.end)
                      if s in by_second and by_second[s].planted]
            context.site = locate_site(window, modes, game_map, features.reference_size)
            if context.site.site == UNKNOWN and positions:
                on_site = recorder_site(positions, int(run.first_sec), span.end)
                if on_site is not None:
                    context.site = on_site
            context.plant_site, context.plant_site_reason = context.site.site, context.site.reason

    first_half = _first_half_side(contexts, knowledge)
    return {
        "contexts": contexts, "placements": placements, "visibility": visibility,
        "side_check": side_check, "map": game_map, "first_half_side": first_half,
        "by_second": by_second, "runs": runs,
    }


def _first_half_side(contexts: Sequence[RoundContext], knowledge: GameKnowledge) -> str | None:
    """First-half side if every numbered regulation round agrees with the half structure."""
    per_half = int(knowledge.rule("regulation_rounds_per_half"))
    implied = set()
    for context in contexts:
        number = context.span.number
        if number is None or context.side == UNKNOWN or number > 2 * per_half:
            continue
        flipped = DEFENSE if context.side == ATTACK else ATTACK
        implied.add(context.side if number <= per_half else flipped)
    return next(iter(implied)) if len(implied) == 1 else ("conflict" if implied else None)


def _half_structure(context: RoundContext, first_half: str | None, per_half: int) -> str:
    number = context.span.number
    if first_half not in (ATTACK, DEFENSE) or number is None or context.side == UNKNOWN:
        return "not_checked"
    if number > 2 * per_half:
        return "overtime"
    expected = first_half if number <= per_half else (DEFENSE if first_half == ATTACK else ATTACK)
    return "agrees" if expected == context.side else "contradicts"


# ---------------------------------------------------------------------------
# Output

ROUND_COLUMNS = (
    "source_id", "round_index", "round_number", "round_number_candidates", "start_second",
    "end_second", "side", "side_reason", "side_seconds", "side_share", "half_structure",
    "plant_after_sec", "plant_by_sec", "plant_site", "plant_site_reason",
    "plant_icon_seconds", "plant_reference_x", "plant_reference_y",
    "plant_site_distance", "plant_runner_up_distance", "extra_plant_runs", "qualification",
)
SECOND_COLUMNS = ("side", "side_reason", "spike", "plant_site")


def _fmt(value: Any) -> str:
    if value is None:
        return UNKNOWN
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value)


def round_rows(result: Mapping[str, Any], source_id: str,
               knowledge: GameKnowledge | None = None) -> list[dict[str, str]]:
    knowledge = knowledge or load_game_knowledge()
    per_half = int(knowledge.rule("regulation_rounds_per_half"))
    out = []
    for c in result["contexts"]:
        site: SiteResult | None = c.site
        out.append({
            "source_id": source_id, "round_index": str(c.span.index),
            "round_number": _fmt(c.span.number),
            "round_number_candidates": "|".join(map(str, c.span.number_candidates)) or UNKNOWN,
            "start_second": str(c.span.start), "end_second": str(c.span.end),
            "side": c.side, "side_reason": c.side_reason, "side_seconds": str(c.side_seconds),
            "side_share": _fmt(c.side_share),
            "half_structure": _half_structure(c, result["first_half_side"], per_half),
            "plant_after_sec": _fmt(c.plant_after_sec), "plant_by_sec": _fmt(c.plant_by_sec),
            "plant_site": c.plant_site, "plant_site_reason": c.plant_site_reason,
            "plant_icon_seconds": _fmt(site.seconds if site else None),
            "plant_reference_x": _fmt(site.reference_xy[0] if site and site.reference_xy else None),
            "plant_reference_y": _fmt(site.reference_xy[1] if site and site.reference_xy else None),
            "plant_site_distance": _fmt(site.nearest_distance if site else None),
            "plant_runner_up_distance": _fmt(site.runner_up_distance if site else None),
            "extra_plant_runs": str(c.extra_plant_runs), "qualification": "development_only",
        })
    return out


def second_values(result: Mapping[str, Any]) -> dict[int, dict[str, str]]:
    """Per-second side, spike state and plant site inside the timeline's rounds."""
    by_second: Mapping[int, KeyframeReading] = result["by_second"]
    out: dict[int, dict[str, str]] = {}
    for c in result["contexts"]:
        span = c.span
        plant_from = math.floor(c.plant_by_sec) if c.plant_by_sec is not None else None
        plant_to = math.floor(c.plant.last_sec) if c.plant is not None else None
        before = (math.floor(c.plant_after_sec) if c.plant_after_sec is not None
                  else None)
        for second, state in span.states.items():
            reading = by_second.get(second)
            if plant_from is not None and plant_to is not None and plant_from <= second <= plant_to:
                spike = PLANTED if reading is None or reading.planted is not False else UNKNOWN
            elif (reading is not None and reading.planted is False and state in ("BUY", "ACTIVE")
                  and (plant_from is None or (before is not None and second <= before))):
                spike = NOT_PLANTED
            else:
                spike = UNKNOWN
            out[second] = {
                "side": c.side, "side_reason": c.side_reason, "spike": spike,
                "plant_site": c.plant_site if spike == PLANTED else UNKNOWN,
            }
    return out


TIMELINE_COLUMNS = ("source_id", "recording_second", "round", "round_number", "life", "camera")
_EXPORT_STATES = {"round": "round_state", "life": "life_state", "camera": "camera_state"}


def _json_value(cell: str | None) -> str:
    if not cell:
        return UNKNOWN
    try:
        value = json.loads(cell)
    except json.JSONDecodeError:
        return cell
    if isinstance(value, dict):
        value = value.get("value")
    return UNKNOWN if value is None else str(value)


def _keep(reader: Iterable[Mapping[str, str]], source_id: str | None) -> list[dict[str, str]]:
    """Normalize the acquisition CSV or the application export to ``TIMELINE_COLUMNS``.

    The application export (``application export``) has ``timestamp`` and JSON states;
    its ``native_start_seconds`` is kept as ``_native_start`` for the time-origin check.
    """
    # Application exports carry very long fields; only a few columns are kept.
    csv.field_size_limit(1 << 30)
    out: list[dict[str, str]] = []
    for row in reader:
        if "round_state" in row:
            kept = {"source_id": source_id or UNKNOWN,
                    "recording_second": str(int(float(row["timestamp"]))),
                    "round_number": _json_value(row.get("round_number"))}
            kept.update({k: _json_value(row.get(v)) for k, v in _EXPORT_STATES.items()})
            kept["_native_start"] = row.get("native_start_seconds", "")
        else:
            kept = {k: row.get(k) or UNKNOWN for k in TIMELINE_COLUMNS}
        out.append(kept)
    return out


def read_timeline_rows(
    path: Path, source_id: str | None = None, acquisition: Path | None = None,
) -> tuple[list[dict[str, str]], dict[str, Any] | None]:
    """The columns this module uses (``TIMELINE_COLUMNS``) of ``timeline_1s_PRIVATE.csv``,
    read as a stream from the CSV or a ``timeline.tgz`` / ``acquisition.tgz`` bundle, and
    the acquisition's completion receipt (source SHA-256 and native start tick) when one
    is found. An application-export bundle's own receipt has neither, so the
    acquisition bundle can be given apart."""
    rows: list[dict[str, str]] = []
    receipt: dict[str, Any] | None = None
    for bundle in (path, acquisition):
        if bundle is None:
            continue
        if not (bundle.suffix in (".tgz", ".gz") and tarfile.is_tarfile(bundle)):
            if bundle is not path:
                raise ValueError("Expected a tar archive for acquisition")
            with bundle.open(newline="", encoding="utf-8") as csv_file:
                rows = _keep(csv.DictReader(csv_file), source_id)
            continue
        with bundle.open("rb") as raw, gzip.GzipFile(fileobj=raw) as unzipped, \
                tarfile.TarFile(fileobj=unzipped) as archive:
            for member in archive:
                name = member.name.rsplit("/", 1)[-1]
                if name not in ("timeline_1s_PRIVATE.csv", "completion_PRIVATE.json"):
                    continue
                member_file = archive.extractfile(member)
                assert member_file is not None
                text = io.TextIOWrapper(member_file, encoding="utf-8", newline="")
                if name.endswith(".csv"):
                    if bundle is path:
                        rows = _keep(csv.DictReader(text), source_id)
                else:
                    loaded = json.loads(text.read())
                    if "source_sha256" in loaded:
                        receipt = loaded
    if not rows:
        raise ValueError("timeline_1s_PRIVATE.csv not found")
    return rows, receipt


def write_outputs(
    output: Path, rows: Sequence[Mapping[str, str]], features: MinimapFeatures,
    result: Mapping[str, Any], receipt: Mapping[str, Any] | None,
    inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    output.mkdir(parents=True, exist_ok=True)
    source_id = rows[0]["source_id"] if rows else features.source_id
    table = round_rows(result, source_id)
    with (output / "round_context_PRIVATE.csv").open(
            "w", newline="", encoding="utf-8") as table_file:
        writer = csv.DictWriter(table_file, fieldnames=list(ROUND_COLUMNS))
        writer.writeheader()
        writer.writerows(table)
    seconds = second_values(result)
    columns = list(TIMELINE_COLUMNS) + list(SECOND_COLUMNS)
    with (output / "timeline_1s_context_PRIVATE.csv").open(
            "w", newline="", encoding="utf-8") as seconds_file:
        writer = csv.DictWriter(seconds_file, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            extra = seconds.get(int(row["recording_second"]),
                                {"side": UNKNOWN, "side_reason": "outside_round",
                                 "spike": UNKNOWN, "plant_site": UNKNOWN})
            writer.writerow({**{k: row.get(k, UNKNOWN) for k in TIMELINE_COLUMNS}, **extra})
    contexts: list[RoundContext] = result["contexts"]
    summary = {
        "version": VERSION, "source_id": source_id,
        "source_sha256": features.source_sha256,
        "map_id": features.map_id, "map_name": result["map"].name if result["map"] else None,
        "timeline_source_sha256": receipt.get("source_sha256") if receipt else None,
        "timeline_native_start_pts_tick": receipt.get("native_start_pts_tick") if receipt else None,
        "features_start_pts_tick": features.start_pts_tick,
        "placements": [p.__dict__ for p in result["placements"]],
        "buy_spike_visibility": [{"buy_seconds": a, "with_icon": b}
                                 for a, b in result["visibility"]],
        "side_check": result["side_check"], "first_half_side": result["first_half_side"],
        "rounds": len(contexts),
        "rounds_with_side": sum(c.side != UNKNOWN for c in contexts),
        "plants": sum(c.plant is not None for c in contexts),
        "plants_with_site": sum(c.plant_site != UNKNOWN for c in contexts),
        "plant_site_reasons": dict(Counter(
            c.plant_site_reason for c in contexts if c.plant is not None)),
        "plant_runs_outside_rounds": len(result["runs"]) - sum(
            (c.plant is not None) + c.extra_plant_runs for c in contexts),
        "half_structure": dict(Counter(r["half_structure"] for r in table)),
        "keyframes": len(features.readings),
        "keyframes_with_placement": sum(r.mode is not None for r in features.readings),
        "formal_outputs": 0, "qualification": "development_only",
        "inputs": dict(inputs or {}),
        "extraction": {k: v for k, v in features.header.items()
                       if k not in ("modes", "schema")},
    }
    (output / "round_context_summary_PRIVATE.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def check_binding(features: MinimapFeatures, receipt: Mapping[str, Any] | None,
                  rows: Sequence[Mapping[str, str]]) -> None:
    """Features and timeline must describe the same source and the same time origin."""
    if rows and rows[0]["source_id"] not in (features.source_id, UNKNOWN):
        raise ValueError("Timeline and features name different sources")
    origin = rows[0].get("_native_start") if rows else None
    if origin:
        second = int(rows[0]["recording_second"])
        expected = Fraction(features.start_pts_tick) * Fraction(features.time_base) + second
        if Fraction(origin) != expected:
            raise ValueError("Timeline and features use different native time origins")
    if receipt is None:
        return
    if receipt.get("source_sha256") != features.source_sha256:
        raise ValueError("Timeline and features were made from different source bytes")
    start = int(receipt.get("native_start_pts_tick", features.start_pts_tick))
    if start != features.start_pts_tick:
        raise ValueError("Timeline and features use different native start ticks")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--timeline", type=Path, required=True,
                        help="timeline.tgz or timeline_1s_PRIVATE.csv")
    parser.add_argument("--acquisition", type=Path,
                        help="acquisition.tgz, for the source SHA-256 and native start tick")
    parser.add_argument("--features", type=Path, required=True,
                        help="extract_minimap_features.py output (.jsonl / .jsonl.gz)")
    parser.add_argument("--icon-shape", type=Path,
                        help="spike icon shapes measured after extraction (optional)")
    parser.add_argument("--map-candidates", type=Path,
                        help="Map position candidates of the same recording (optional)")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    features = load_features(
        args.features, load_icon_shapes(args.icon_shape) if args.icon_shape else None)
    rows, receipt = read_timeline_rows(args.timeline, features.source_id, args.acquisition)
    check_binding(features, receipt, rows)
    positions = (load_map_positions(args.map_candidates, features.map_id,
                                    candidate_timeline_sha256(args.timeline))
                 if args.map_candidates else None)
    result = build(rows, features, positions=positions)
    inputs = {name: None if path is None else {
        "file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        for name, path in (("map_candidates", args.map_candidates),
                           ("icon_shape", args.icon_shape))}
    summary = write_outputs(args.output, rows, features, result, receipt, inputs)
    print(json.dumps({k: summary[k] for k in (
        "source_id", "map_name", "side_check", "first_half_side", "rounds",
        "rounds_with_side", "plants", "plants_with_site", "half_structure")},
        ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
