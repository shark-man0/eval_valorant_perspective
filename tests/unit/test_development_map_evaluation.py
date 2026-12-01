"""Development evaluation path with Map candidates, kept apart from the formal path."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from valorant_ai_coach.application import development_map_evaluation as dme
from valorant_ai_coach.rules.policy_runtime import split_development_candidates
from valorant_ai_coach.rules.selector import RuleSelector

TIMELINE = "a" * 64

REGISTRY = {
    "rules": {
        # Needs a spatial context fact; triggered by an engagement or a Map event.
        "POS-01": {"trigger_event_types": ["engagement_start", "position_hold",
                                           "position_change"],
                   "required_state_predicates": [{"fact_key": "spatial_context_available",
                                                  "op": "eq", "value": True,
                                                  "missing_policy": "allow_unscored"}],
                   "supporting_fact_keys": [], "priority": "mvp_required",
                   "temporal_level": "micro", "label_mode": "llm_contextual"},
        # Triggered only by a Map event.
        "MOV-03": {"trigger_event_types": ["peek", "position_change"],
                   "required_state_predicates": [], "supporting_fact_keys": ["zone_id"],
                   "priority": "important", "temporal_level": "micro",
                   "label_mode": "llm_contextual"},
        # Already evaluable from formal facts; must stay so.
        "AIM-03": {"trigger_event_types": ["shot"], "required_state_predicates": [],
                   "supporting_fact_keys": [], "priority": "important",
                   "temporal_level": "micro", "label_mode": "llm_contextual"},
    }
}


def _candidates(**extra: Any) -> dict[str, Any]:
    positions = [
        {"sec": s, "round_no": 2, "eligible": True, "confidence": 0.862,
         "support_detail": "corroborated", "zone_id": "bind_a_plant" if s == 112 else None,
         "evidence_refs": [f"sample:{s:064x}"]}
        for s in range(110, 116)
    ]
    positions.append({"sec": 117, "round_no": 2, "eligible": False, "confidence": 0.551,
                      "support_detail": "isolated:self_ring", "zone_id": None,
                      "evidence_refs": []})
    positions.append({"sec": 300, "round_no": 5, "eligible": True, "confidence": 0.862,
                      "support_detail": "corroborated", "zone_id": None, "evidence_refs": []})
    return {
        "schema": "development_map_position_candidates_v2",
        "qualification": "development_candidate", "formal_outputs": 0,
        "timeline_sha256": TIMELINE, "continuous_path_inferred": False,
        "instantaneous_speed_inferred": False, "positions": positions,
        "events": [
            {"type": "position_change", "round_no": 2, "start_sec": 110, "end_sec": 112,
             "observed_seconds": 3, "from_zone_id": None, "to_zone_id": "bind_a_plant",
             "displacement_m": 9.0, "confidence": 0.862, "evidence_refs": ["sample:x"]},
            {"type": "position_hold", "round_no": 2, "start_sec": 112, "end_sec": 115,
             "observed_seconds": 4, "zone_id": None, "confidence": 0.862,
             "evidence_refs": []},
        ],
        **extra,
    }


def _write(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "candidates_PRIVATE.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@dataclass
class Analysis:
    round_package: dict[str, Any]
    candidates: tuple[Any, ...] = ()
    deterministic_decisions: dict[str, Any] = field(default_factory=dict)
    admission: str = "confirmed"


def _formal() -> dict[str, Any]:
    return {
        "round_no": 2,
        "events": [{"event_id": "tl-shot-R2-111", "time_sec": 111.0, "type": "shot",
                    "actor": "player", "attributes": {}, "confidence": 0.8}],
        "deterministic_facts": [{"fact_id": "FB0001", "key": "side", "value": "attack",
                                 "confidence": 1.0, "provenance_event_ids": []}],
    }


def test_only_development_candidate_files_bound_to_this_timeline_are_read(tmp_path: Path):
    path = _write(tmp_path, _candidates())
    data = dme.load_candidates(path, timeline_sha256=TIMELINE)
    assert data["file_sha256"] and data["schema"].endswith("_v2")
    with pytest.raises(dme.DevelopmentMapError, match="another timeline"):
        dme.load_candidates(path, timeline_sha256="b" * 64)
    for bad in ({"formal_outputs": 1}, {"qualification": "formal"},
                {"continuous_path_inferred": True}, {"schema": "something_else"}):
        with pytest.raises(dme.DevelopmentMapError, match="development Map"):
            dme.load_candidates(_write(tmp_path, _candidates(**bad)), timeline_sha256=TIMELINE)


def test_round_items_use_eligible_positions_of_this_round_only():
    facts, events, counts = dme.round_items(_candidates(), 2, 100.0, 120.0)
    spatial = [f for f in facts if f["key"] == "spatial_context_available"]
    assert [int(f["time_sec"]) for f in spatial] == list(range(110, 116))  # 117 not eligible
    assert [f["value"] for f in facts if f["key"] == "zone_id"] == ["bind_a_plant"]
    assert all(f["fact_id"].startswith("dev-map-") for f in facts)
    assert all(f["qualification"] == "development_only" for f in facts)
    assert {e["type"] for e in events} == {"position_change", "position_hold"}
    assert all(e["event_id"].startswith("dev-map-")
               and e["attributes"]["qualification"] == "development_only" for e in events)
    assert counts["positions"] == 6 and counts["positions_with_zone_verified"] == 1
    # The window decides too: a candidate of the round outside the window is left out.
    _, events, counts = dme.round_items(_candidates(), 2, 100.0, 113.0)
    assert counts["events_outside_round_window"] == 1
    assert counts["positions_outside_round_window"] == 2


def test_development_items_never_reach_the_formal_path():
    facts, events, _ = dme.round_items(_candidates(), 2, 100.0, 120.0)
    formal = _formal()
    package = dme.development_package(formal, facts, events)
    stripped, counts = split_development_candidates(package)
    assert stripped["events"] == formal["events"]
    assert stripped["deterministic_facts"] == formal["deterministic_facts"]
    assert counts["development_facts"] == len(facts)
    assert formal == _formal()  # not modified


def test_map_facts_make_rules_evaluable_only_on_the_development_side():
    selector = RuleSelector(REGISTRY)
    formal = _formal()
    analysis = Analysis(formal, tuple(selector.select(formal)))
    row = dme.evaluate_round(analysis, _candidates(), selector, REGISTRY["rules"], 100.0, 120.0)
    assert row["formal"] == {"AIM-03": {"status": "ready_for_api", "missing": []}}
    development = row["development"]
    assert development["AIM-03"]["status"] == "ready_for_api"  # not regressed
    assert development["POS-01"]["status"] == "ready_for_api"
    assert development["MOV-03"]["status"] == "ready_for_api"
    assert development["POS-01"]["uses_map"] and not development["AIM-03"]["uses_map"]
    assert development["POS-01"]["trigger_events_with_map_position"] == 2
    summary = dme.summarize([row])
    assert summary["rules_newly_evaluable"] == ["MOV-03", "POS-01"]
    assert summary["rules_no_longer_evaluable"] == []
    assert summary["used_by_formal_path"] is False and summary["formal_outputs"] == 0


def test_without_a_spatial_fact_the_rule_stays_missing_on_both_sides():
    selector = RuleSelector(REGISTRY)
    formal = _formal()
    formal["events"].append({"event_id": "tl-engagement_start-R2-111", "time_sec": 111.0,
                             "type": "engagement_start", "actor": "player",
                             "attributes": {}, "confidence": 0.8})
    analysis = Analysis(formal, tuple(selector.select(formal)))
    empty = _candidates(positions=[], events=[])
    row = dme.evaluate_round(analysis, empty, selector, REGISTRY["rules"], 100.0, 120.0)
    assert row["formal"]["POS-01"]["missing"] == ["spatial_context_available"]
    assert row["development"]["POS-01"]["status"] == "missing_facts"


def test_v3_candidates_add_callout_zones_and_site_entries_with_their_layer():
    data = _candidates(schema="development_map_position_candidates_v3")
    data["positions"][2].update(zone_id=None, callout_zone_status="inside",
                                callout_zone_id="bind_a_short")
    data["positions"][3].update(callout_zone_status="boundary", callout_zone_id="bind_a_bath")
    data["events"].append({"type": "site_entry", "round_no": 2, "before_sec": 113,
                           "after_sec": 115, "site": "A", "zone_id": "bind_a_site",
                           "from_zone_id": "bind_a_short", "confidence": 0.7976,
                           "evidence_refs": ["sample:y"]})
    facts, events, counts = dme.round_items(data, 2, 100.0, 120.0)
    zones = [(f["value"], f["evidence"]["zone_layer"]) for f in facts if f["key"] == "zone_id"]
    assert zones == [("bind_a_short", "callout_unverified")]  # boundary is not inside
    entry = next(e for e in events if e["type"] == "site_entry")
    assert entry["time_sec"] == 115.0 and entry["attributes"]["site"] == "A"
    assert counts["event_site_entry"] == 1
    # The entry must lie wholly inside the Round.
    _, events, counts = dme.round_items(data, 2, 114.0, 120.0)
    assert counts["events_outside_round_window"] >= 1
    assert not [e for e in events if e["type"] == "site_entry"]
