"""Development evaluation path with the Map position candidates (#194, #197).

The formal path is not touched: its Round packages, candidates, decisions and storage
stay exactly as ``timeline_evaluation`` produced them. This module builds a *separate*
development package per confirmed Round:

    formal package (unchanged)  +  development Map Facts/Events  ->  RuleSelector
                                                                  ->  readiness only

and reports which rules the Map candidates would make evaluable. Nothing here is
scored, sent to the coach, stored or shown as a result.

Map candidates in, development items out
---------------------------------------
Input is a ``development_map_position_candidates`` file (``facts/map_position_promotion``)
bound to the same canonical timeline (``timeline_sha256``). Only ``eligible`` positions
are used (confirmed Round, own live view, corroborated or temporally supported,
calibrated confidence >= 0.60). Each becomes, at its own second:

* ``spatial_context_available = true`` with the position's calibrated confidence;
* ``zone_id = <zone>`` only when the candidate attached a Zone (never guessed): the
  Map owner's verified Zone (``zone_layer: verified``) first, otherwise the unverified
  callout region the position is inside (``zone_layer: callout_unverified``, #199).

``position_hold``, ``position_change``, ``site_arrival`` (``site_entry`` in v3 files)
and ``entry`` candidates become Events of the same type at their first second. Every
item carries a ``dev-map-`` id and ``qualification: development_only``, so
``split_development_candidates`` removes all of them from the formal path; this module
checks that it does.

Round-level selection follows the formal ``RuleSelector`` (a fact anywhere in the Round
satisfies a predicate). Because that is coarse for positions, the report also counts,
for each rule, how many of its trigger Events have an eligible position within
``ALIGN_SECONDS`` of their own time.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from valorant_ai_coach.rules.policy_runtime import (
    DEVELOPMENT_QUALIFICATION,
    split_development_candidates,
)
from valorant_ai_coach.rules.selector import RuleSelector

SCHEMAS = {
    "development_map_position_candidates_v1",
    "development_map_position_candidates_v2",
    "development_map_position_candidates_v3",  # #199: callout regions, site entries
    "development_map_position_candidates_v4",  # #202: site arrivals and entries
}
PREFIX = "dev-map-"
SOURCE = "development_map_candidates"
# ``site_entry`` is the v3 name of ``site_arrival`` (a move into a site, not an entry).
EVENT_TYPES = ("position_hold", "position_change", "site_entry", "site_arrival", "entry")
ALIGN_SECONDS = 1
SCORED_CONFIDENCE_FLOOR = 0.55  # the formal scorability floor (timeline_evaluation)


class DevelopmentMapError(ValueError):
    """The candidate file is not a development Map candidate file for this timeline."""


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_candidates(path: Path, *, timeline_sha256: str) -> dict[str, Any]:
    """Read a candidate file bound to the canonical timeline with ``timeline_sha256``."""
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if (
        data.get("schema") not in SCHEMAS
        or data.get("qualification") != "development_candidate"
        or data.get("formal_outputs") != 0
        or data.get("continuous_path_inferred") is not False
        or data.get("instantaneous_speed_inferred") is not False
    ):
        raise DevelopmentMapError("A development Map position candidate file is required")
    if data.get("timeline_sha256") != timeline_sha256:
        raise DevelopmentMapError("The candidates belong to another timeline")
    data["file_sha256"] = _sha(path)
    return data


def _span(item: Mapping[str, Any]) -> tuple[int, int]:
    """First and last second of a candidate event (a site entry spans before..after)."""
    first = item.get("start_sec", item.get("before_sec"))
    last = item.get("end_sec", item.get("after_sec", first))
    return int(first), int(last)


def _event(kind: str, round_no: int, item: Mapping[str, Any]) -> dict[str, Any]:
    # A hold or change is placed at its first second; a site entry when it is observed.
    second = int(item["after_sec"]) if "after_sec" in item else _span(item)[0]
    attributes = {
        key: value for key, value in item.items()
        if key not in {"type", "round_no", "confidence", "evidence_refs"}
    }
    attributes.update({
        "qualification": DEVELOPMENT_QUALIFICATION, "source": SOURCE,
        "evidence_refs": list(item.get("evidence_refs", [])),
    })
    return {
        "event_id": f"{PREFIX}{kind}-R{round_no}-{second}", "time_sec": float(second),
        "type": kind, "actor": "player", "attributes": attributes,
        "confidence": float(item["confidence"]),
    }


def round_items(
    candidates: Mapping[str, Any], round_no: int, start_sec: float, end_sec: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Counter[str]]:
    """Development Facts and Events of one confirmed Round.

    A candidate is used only when its own Round number and its seconds both fall in
    this Round's window; anything else is counted and left out.
    """
    counts: Counter[str] = Counter()
    facts: list[dict[str, Any]] = []
    for position in candidates.get("positions", []):
        if not position.get("eligible"):
            continue
        second = int(position["sec"])
        inside = start_sec <= second <= end_sec
        if position.get("round_no") != round_no:
            if inside:
                counts["positions_round_number_differs"] += 1
            continue
        if not inside:
            counts["positions_outside_round_window"] += 1
            continue
        counts["positions"] += 1
        evidence = {"evidence_refs": list(position.get("evidence_refs", [])),
                    "support": position.get("support_detail")}
        base = {"confidence": float(position["confidence"]), "source": SOURCE,
                "provenance_event_ids": [], "time_sec": float(second), "time_range": None,
                "qualification": DEVELOPMENT_QUALIFICATION, "evidence": evidence}
        facts.append({"fact_id": f"{PREFIX}F{second}-spatial",
                      "key": "spatial_context_available", "value": True, **base})
        zone, layer = position.get("zone_id"), "verified"
        if not zone and position.get("callout_zone_status") == "inside":
            zone, layer = position.get("callout_zone_id"), "callout_unverified"
        if zone:
            counts[f"positions_with_zone_{layer}"] += 1
            facts.append({"fact_id": f"{PREFIX}F{second}-zone", "key": "zone_id",
                          "value": str(zone), **base,
                          "evidence": {**evidence, "zone_layer": layer}})
    events: list[dict[str, Any]] = []
    for item in candidates.get("events", []):
        kind = str(item.get("type"))
        if kind not in EVENT_TYPES or item.get("round_no") != round_no:
            continue
        first, last = _span(item)
        if not (start_sec <= first and last <= end_sec):
            counts["events_outside_round_window"] += 1
            continue
        counts[f"event_{kind}"] += 1
        events.append(_event(kind, round_no, item))
    return facts, events, counts


def development_package(
    formal: Mapping[str, Any], facts: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """The formal package plus development items; the formal part is not modified."""
    package = dict(formal)
    package["events"] = [*formal.get("events", []), *events]
    package["deterministic_facts"] = [*formal.get("deterministic_facts", []), *facts]
    stripped, _ = split_development_candidates(package)
    expected, _ = split_development_candidates(formal)
    if (stripped["events"] != expected["events"]
            or stripped["deterministic_facts"] != expected["deterministic_facts"]):
        raise DevelopmentMapError("Development Map items would leak into the formal path")
    return package


def _status(candidate: Any, required: Iterable[str], best: Mapping[str, float],
            decided: Mapping[str, Any]) -> str:
    if candidate.rule_id in decided:
        return "deterministic_decided"
    if candidate.missing_fact_keys:
        return "missing_facts"
    if any(best.get(key, 0.0) < SCORED_CONFIDENCE_FLOOR for key in required):
        return "low_confidence"
    return "ready_for_api"


def evaluate_round(
    analysis: Any, candidates: Mapping[str, Any], selector: RuleSelector,
    registry: Mapping[str, Any], start_sec: float, end_sec: float,
) -> dict[str, Any]:
    """Formal and development readiness of one confirmed Round, side by side."""
    formal = analysis.round_package
    facts, events, counts = round_items(
        candidates, int(formal["round_no"]), start_sec, end_sec)
    package = development_package(formal, facts, events)
    best: dict[str, float] = {}
    for fact in package["deterministic_facts"]:
        best[str(fact["key"])] = max(best.get(str(fact["key"]), 0.0), float(fact["confidence"]))
    map_seconds = sorted({int(fact["time_sec"]) for fact in facts})
    rows = {}
    for candidate in selector.select(package):
        rule = registry.get(candidate.rule_id, {})
        required = [str(p["fact_key"]) for p in rule.get("required_state_predicates", [])]
        triggers = set(rule.get("trigger_event_types", []))
        trigger_times = [float(e["time_sec"]) for e in package["events"]
                         if e["type"] in triggers]
        aligned = sum(
            1 for t in trigger_times
            if any(abs(t - s) <= ALIGN_SECONDS for s in map_seconds))
        rows[candidate.rule_id] = {
            "status": _status(candidate, required, best, analysis.deterministic_decisions),
            "missing": list(candidate.missing_fact_keys),
            "matched": list(candidate.matched_event_types),
            "uses_map": bool(
                {e for e in candidate.matched_event_types if e in EVENT_TYPES}
                or set(required) & {"spatial_context_available", "zone_id"}
                or set(candidate.supporting_fact_keys) & {"zone_id"}),
            "trigger_events": len(trigger_times),
            "trigger_events_with_map_position": aligned,
        }
    formal_rows = {}
    formal_best: dict[str, float] = {}
    for fact in formal.get("deterministic_facts", []):
        formal_best[str(fact["key"])] = max(
            formal_best.get(str(fact["key"]), 0.0), float(fact["confidence"]))
    for candidate in analysis.candidates:
        rule = registry.get(candidate.rule_id, {})
        required = [str(p["fact_key"]) for p in rule.get("required_state_predicates", [])]
        formal_rows[candidate.rule_id] = {
            "status": _status(candidate, required, formal_best,
                              analysis.deterministic_decisions),
            "missing": list(candidate.missing_fact_keys),
        }
    return {"round_no": int(formal["round_no"]), "counts": dict(counts),
            "formal": formal_rows, "development": rows}


def summarize(rounds: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """36-match style totals: formal vs development readiness per rule."""
    per_rule: dict[str, dict[str, Counter[str]]] = {}
    missing: dict[str, dict[str, Counter[str]]] = {"formal": {}, "development": {}}
    alignment: dict[str, Counter[str]] = {}
    items: Counter[str] = Counter()
    for row in rounds:
        items.update(row["counts"])
        for side in ("formal", "development"):
            for rule, value in row[side].items():
                per_rule.setdefault(rule, {"formal": Counter(), "development": Counter()})[
                    side][value["status"]] += 1
                if value["missing"]:
                    missing[side].setdefault(rule, Counter()).update(value["missing"])
        for rule, value in row["development"].items():
            if value["uses_map"]:
                counter = alignment.setdefault(rule, Counter())
                counter["rounds"] += 1
                counter["trigger_events"] += value["trigger_events"]
                counter["trigger_events_with_map_position"] += (
                    value["trigger_events_with_map_position"])
    totals: dict[str, Counter[str]] = {side: Counter() for side in ("formal", "development")}
    for counts in per_rule.values():
        for side in totals:
            totals[side].update(counts[side])

    def ready(side: str) -> list[str]:
        return sorted(r for r, c in per_rule.items() if c[side].get("ready_for_api")
                      or c[side].get("deterministic_decided"))

    return {
        "qualification": DEVELOPMENT_QUALIFICATION, "formal_outputs": 0,
        "used_by_formal_path": False,
        "rounds": len(rounds), "items": dict(sorted(items.items())),
        "totals": {side: dict(sorted(c.items())) for side, c in totals.items()},
        "rules_evaluable": {"formal": ready("formal"), "development": ready("development")},
        "rules_newly_evaluable": sorted(set(ready("development")) - set(ready("formal"))),
        "rules_no_longer_evaluable": sorted(set(ready("formal")) - set(ready("development"))),
        "per_rule": {rule: {side: dict(sorted(c.items())) for side, c in sides.items()}
                     for rule, sides in sorted(per_rule.items())},
        "missing_fact_keys": {side: {r: dict(sorted(c.items())) for r, c in sorted(m.items())}
                              for side, m in missing.items()},
        "map_alignment": {r: dict(c) for r, c in sorted(alignment.items())},
    }
