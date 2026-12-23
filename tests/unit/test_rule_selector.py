from __future__ import annotations

import json
from pathlib import Path

from valorant_ai_coach.facts import FactBuilder
from valorant_ai_coach.rules import RuleSelector

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "config" / "rule_trigger_registry_v2.json"


def package(case_id: str) -> dict:
    path = ROOT / "tests" / "cases" / case_id / "input.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    return FactBuilder().enrich(raw)


def test_missing_policy_allow_unscored_keeps_candidate() -> None:
    selected = {
        candidate.rule_id: candidate
        for candidate in RuleSelector(REGISTRY).select(package("TC-038"))
    }
    assert "POS-01" in selected
    assert selected["POS-01"].missing_fact_keys == ("spatial_context_available",)


def test_missing_policy_exclude_and_role_gate() -> None:
    selector = RuleSelector(REGISTRY)
    assert "ROLE-06" in selector.select_ids(package("TC-030"))
    assert "ROLE-06" not in selector.select_ids(package("TC-031"))
    assert "ROLE-02" in selector.select_ids(package("TC-035"))
    assert "ROLE-02" not in selector.select_ids(package("TC-036"))


def test_evaluable_candidates_first_then_priority_order() -> None:
    candidates = RuleSelector(REGISTRY).select(package("TC-029"))
    ranks = {"mvp_required": 0, "important": 1, "additional": 2}
    keys = [(bool(item.missing_fact_keys), ranks[item.priority]) for item in candidates]
    assert keys == sorted(keys)
    assert {"AIM-02", "DEC-01"}.issubset({item.rule_id for item in candidates})


def _rule(priority: str, gate: str | None = None) -> dict:
    predicates = (
        [{"fact_key": gate, "op": "exists", "missing_policy": "allow_unscored"}] if gate else []
    )
    return {
        "trigger_event_types": ["shot"],
        "required_state_predicates": predicates,
        "supporting_fact_keys": [],
        "priority": priority,
        "temporal_level": "micro",
        "label_mode": "llm_contextual",
    }


def test_candidates_are_not_capped_and_missing_facts_do_not_push_out_evaluable_ones() -> None:
    # 14 mvp rules that miss a fact and 3 lower-priority rules that can be judged.
    rules = {f"M-{n:02d}": _rule("mvp_required", gate="absent_fact") for n in range(14)}
    rules |= {f"E-{n:02d}": _rule("additional") for n in range(3)}
    selector = RuleSelector({"display": {"max_rules_per_round": 12}, "rules": rules})
    candidates = selector.select(
        {"events": [{"type": "shot"}], "deterministic_facts": []}
    )
    assert len(candidates) == 17  # the display limit does not cut candidates
    assert [c.rule_id for c in candidates[:3]] == ["E-00", "E-01", "E-02"]
    assert all(c.missing_fact_keys == ("absent_fact",) for c in candidates[3:])
    assert selector.display_limit == 12


def test_normal_round_has_no_trigger_fallback_noise() -> None:
    # round_start/state_snapshot are deliberately non-action events.
    assert RuleSelector(REGISTRY).select_ids(package("TC-037")) == []


def test_unmatched_action_does_not_receive_arbitrary_mvp_fallback() -> None:
    selector = RuleSelector(
        {
            "rules": {
                "AIM-02": {
                    "trigger_event_types": ["shot"],
                    "required_state_predicates": [],
                    "supporting_fact_keys": [],
                    "priority": "mvp_required",
                    "temporal_level": "micro",
                    "label_mode": "deterministic_if_confident_else_llm",
                }
            },
        }
    )

    assert selector.select_ids(
        {"events": [{"type": "movement_state"}], "deterministic_facts": []}
    ) == []


def _candidates(events: list[str], facts: dict[str, object]) -> dict:
    value = {
        "events": [{"type": kind} for kind in events],
        "deterministic_facts": [{"key": key, "value": item} for key, item in facts.items()],
    }
    return {item.rule_id: item for item in RuleSelector(REGISTRY).select(value)}


def test_anti_eco_needs_an_enemy_eco() -> None:
    assert "ADV-06" not in _candidates(["buy_phase"], {})
    assert "ADV-06" not in _candidates(["buy_phase"], {"enemy_eco_likely": False})
    assert "ADV-06" in _candidates(["buy_phase"], {"enemy_eco_likely": True})


def test_ultimate_rule_needs_a_used_ultimate() -> None:
    assert "ADV-08" not in _candidates(["utility_used"], {"ultimate_available": True})
    assert "ADV-08" in _candidates(["utility_used"], {"ultimate_used": True})


def test_numbers_rule_skips_rounds_whose_differences_were_all_brief() -> None:
    state = {"numbers_state": "disadvantage"}
    assert "INFO-03" not in _candidates(["kill"], {**state, "numbers_imbalance_only_brief": True})
    assert "INFO-03" in _candidates(["kill"], {**state, "numbers_imbalance_only_brief": False})
    # The condition only rules a scene out: without the fact nothing counts as missing.
    assert _candidates(["kill"], state)["INFO-03"].missing_fact_keys == ()


def test_the_players_own_smoke_is_no_disadvantage() -> None:
    def ids(*events: dict) -> list[str]:
        return RuleSelector(REGISTRY).select_ids(
            {"events": list(events), "deterministic_facts": [
                {"key": "player_role", "value": "controller"}]})

    smoke = {"type": "utility_used", "actor": "player", "attributes": {"slot": 2}}
    assert "ROLE-02" in ids(smoke) and "DEC-03" not in ids(smoke)
    hit = {"type": "utility_used", "actor": "enemy", "attributes": {"affects_player_area": True}}
    assert "DEC-03" in ids(hit)
    assert "DEC-03" in ids(smoke, {"type": "engagement_start"})
