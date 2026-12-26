"""The recorder's place and the match's map, from the region name the game prints.

The game writes the name of the viewed player's region above the minimap ("A メイン").
``knowledge/label_reader.py`` reads it and ``extract_second_features.py`` stores it with
the other per-second readings; this module puts it into the Rounds that the shared
timeline confirmed. It needs no region polygons and no position on the minimap.

* The map is the one that prints the names read in the match. A name of another map is a
  misread and is not used; without a clear map no place is given.
* The name belongs to whoever is viewed. A reading counts only in a second that the
  timeline observed as the recorder's own view while alive, with the recorder's agent in
  the HUD of the same frame.
* A place fills the snapshot of its second. A new snapshot is added only where the place
  changes and the next or the previous reading agrees, so a name passed for a moment adds
  none.

``CONFIDENCE`` is a development value (``promoted_from_shared_timeline``), not an
independent qualification: of 219 names read on frames labelled by eye without seeing the
reading, none was wrong (7 maps, 31 DEVELOPMENT recordings; docs/game_knowledge_base.md).
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from valorant_ai_coach.knowledge import GameKnowledge, load_game_knowledge
from valorant_ai_coach.knowledge.label_reader import printed_regions
from valorant_ai_coach.rules.second_series import SecondRecord

from .second_feature_promotion import (
    SecondFeaturePolicy,
    SecondFeaturePromoter,
    _empty_snapshot,
    _event_order,
)
from .timeline_promotion import PromotionResult, RoundPromotion, TimelinePromoter, TimelineView

PRODUCER = "location_label_promotion_v1"
PROMOTION_RULE = "printed_region_name_in_observed_self_alive_second"
CONFIDENCE = 0.9  # as the alive counts
MIN_MAP_READINGS = 20  # readings that name the map, about one Round
MIN_MAP_SHARE = 0.95  # of all readings; the others are misreads
MIN_MAP_LEAD = 10  # readings that no other map prints
MAX_NEIGHBOUR_GAP_SEC = 2


@dataclass(frozen=True, slots=True)
class Place:
    zone_id: str  # "corrode_a_main"
    zone_name: str  # as printed: "A メイン"


@dataclass(slots=True)
class LocationLabelReport:
    map_name: str | None = None
    counts: Counter[str] = field(default_factory=Counter)
    rejected: Counter[str] = field(default_factory=Counter)
    # Round -> second -> place, also for the seconds without a snapshot.
    places: dict[int, dict[int, Place]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "producer": PRODUCER,
            "independent_qualification": "not_met_development_only",
            "map": self.map_name,
            "counts": dict(sorted(self.counts.items())),
            "rejected": dict(sorted(self.rejected.items())),
            "rounds": [{"round_no": number, "place_seconds": len(places),
                        "zones": len({place.zone_id for place in places.values()})}
                       for number, places in sorted(self.places.items())],
        }


def zone_id(map_name: str, super_region: str, region: str) -> str:
    """The form of the formal Map positions: the map's name, then the region's."""
    return "_".join(f"{map_name} {super_region} {region}".lower().split())


def match_map(readings: Sequence[Mapping[str, str]]) -> str | None:
    """The one map that prints (nearly) all names; ``readings`` are map -> name."""
    seen = [reading for reading in readings if reading]
    votes = Counter(name for reading in seen for name in reading)
    ranked = votes.most_common(2)
    if not ranked:
        return None
    best, count = ranked[0]
    other = ranked[1][1] if len(ranked) > 1 else 0
    clear = (count >= MIN_MAP_READINGS and count >= MIN_MAP_SHARE * len(seen)
             and count - other >= MIN_MAP_LEAD)
    return best if clear else None


class LocationLabelPromoter:
    def __init__(self, knowledge: GameKnowledge | None = None) -> None:
        self.knowledge = knowledge or load_game_knowledge()
        self.min_agent_score = SecondFeaturePolicy.load().agent_min_score

    def augment(
        self, view: TimelineView, result: PromotionResult, records: Sequence[SecondRecord],
        *, recorder_agent: str | None, frame_refs: Mapping[float, str] | None = None,
    ) -> LocationLabelReport:
        """Call after ``SecondFeaturePromoter``, which checks that the readings belong to
        the timeline's recording and finds the recorder's agent."""
        report = LocationLabelReport()
        readings: dict[int, Mapping[str, str]] = {}
        refs: dict[int, str] = {}
        used: set[str] = set()
        taken: set[int] = set()
        for record in sorted(records, key=lambda r: r.observation.sec):
            seen, second = record.observation, math.floor(record.observation.sec)
            ref = (frame_refs or {}).get(float(seen.sec))
            if second in taken or not 0 <= second < len(view) or (ref and ref in used):
                continue  # as SecondFeaturePromoter: one new image a second
            taken.add(second)
            if ref:
                used.add(ref)
                refs[second] = ref
            if not record.location:
                continue
            if not SecondFeaturePromoter._own_live(view.row(second)):
                report.rejected["not_own_live_view"] += 1
            elif (recorder_agent is None or not seen.hud_present
                  or seen.viewed_agent != recorder_agent
                  or seen.viewed_score < self.min_agent_score):
                report.rejected["hud_not_recorder"] += 1
            else:
                readings[second] = record.location
        report.map_name = match_map(list(readings.values()))
        if report.map_name is None:
            if readings:
                report.rejected["map_unclear"] += len(readings)
            return report
        regions = printed_regions(self.knowledge)
        places: dict[int, Place] = {}
        for second, reading in readings.items():
            text = reading.get(report.map_name)
            if text is None:
                report.rejected["not_on_the_map"] += 1
                continue
            places[second] = Place(
                zone_id(report.map_name, *regions[text][report.map_name]), text)
        for item in result.rounds:
            if item.confirmed:
                self._round(view, item, places, refs, report)
        return report

    def _round(
        self, view: TimelineView, item: RoundPromotion, places: Mapping[int, Place],
        refs: Mapping[int, str], report: LocationLabelReport,
    ) -> None:
        assert item.window is not None
        inside = {second: place for second, place in sorted(places.items())
                  if item.window[0] <= second < item.window[1]}
        ended = [int(e["time_sec"]) for e in item.events if e["type"] == "round_end"]
        if (respawn := _respawn(inside, ended[0] if ended else None)) is not None:
            report.rejected["next_round_spawn"] += sum(s >= respawn for s in inside)
            inside = {s: place for s, place in inside.items() if s < respawn}
        report.places[item.round_no] = inside
        report.counts["place_seconds"] += len(inside)
        snapshots = {int(s["time_sec"]): s for s in item.snapshots}
        events = {int(e["time_sec"]): e for e in item.events if e["type"] == "state_snapshot"}
        last: Place | None = None
        for second, place in inside.items():
            snapshot = snapshots.get(second)
            held = any(inside.get(second + step * gap) == place for step in (-1, 1)
                       for gap in range(1, MAX_NEIGHBOUR_GAP_SEC + 1))
            if snapshot is None and (place == last or not held):
                continue
            last = place
            row = view.row(second)
            assert row is not None
            evidence = [refs[second]] if second in refs else []
            if snapshot is None:
                snapshot = _empty_snapshot(second)
                item.snapshots.append(snapshot)
                item.events.append(TimelinePromoter._event(
                    "state_snapshot", item.round_no, second, actor="system",
                    confidence=CONFIDENCE, attributes={
                        "fields": ["player_location"], "producer": PRODUCER,
                        "promotion_rule": PROMOTION_RULE},
                    evidence_refs=[*evidence, *row.evidence_refs]))
                report.counts["snapshots_added"] += 1
            elif (event := events.get(second)) is not None:
                attributes = event["attributes"]
                known = attributes["evidence_provenance"]["evidence_refs"]
                known.extend(ref for ref in evidence if ref not in known)
                attributes["fields"] = sorted({*attributes.get("fields", ()), "player_location"})
            snapshot["player_location"] = {"zone_id": place.zone_id,
                                           "zone_name": place.zone_name}
            snapshot.setdefault("source_confidence", {})["player_location"] = CONFIDENCE
            report.counts["snapshots_with_place"] += 1
        item.snapshots.sort(key=lambda s: float(s["time_sec"]))
        item.events.sort(key=_event_order)


def _respawn(places: Mapping[int, Place], round_end: int | None) -> int | None:
    """The second after the Round ended in which the player is suddenly at a spawn: they
    were put there for the next Round, before this Round's window closes."""
    last: Place | None = None
    for second, place in places.items():
        if (round_end is not None and second > round_end and place != last
                and place.zone_id.endswith("_side_spawn")):
            return second
        last = place
    return None


def drop_contradicted_zones(
    items: Mapping[int, dict[str, list[dict[str, Any]]]], report: LocationLabelReport,
) -> None:
    """Withhold a ``zone_id`` Fact of a polygon where the game prints another region.

    Polygons were drawn by hand; the printed name is the game's own. A plant area lies
    inside the printed site, so it is no contradiction."""
    for number, item in items.items():
        places = report.places.get(number, {})
        kept = []
        for fact in item["facts"]:
            place = places.get(int(fact["time_sec"])) if fact["key"] == "zone_id" else None
            if place is not None:
                same = str(fact["value"]).replace("_plant", "_site") == place.zone_id
                report.counts["polygon_zones_agree" if same else "polygon_zones_withheld"] += 1
                if not same:
                    continue
            kept.append(fact)
        item["facts"] = kept
