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


def test_the_players_own_smoke_alone_is_no_disadvantage() -> None:
    controller = {"player_role": "controller"}
    alone = _candidates(["utility_used"], controller)
    assert "ROLE-02" in alone and "DEC-03" not in alone
    with_fight = _candidates(["utility_used", "engagement_start"], controller)
    assert with_fight["DEC-03"].matched_event_types == ("engagement_start",)
    # Under an effect that was read, what the player used is part of the decision.
    under_effect = _candidates(
        ["utility_used"], {**controller, "disadvantageous_effect_active": True})
    assert under_effect["DEC-03"].matched_event_types == ("utility_used",)


def test_seeing_an_enemy_is_a_lurk_scene_only_with_the_observed_lurk_context() -> None:
    selector = RuleSelector(REGISTRY)

    def candidates(event_types: list[str], facts: dict[str, object]) -> set[str]:
        return set(selector.select_ids({
            "events": [{"type": kind} for kind in event_types],
            "deterministic_facts": [{"key": k, "value": v} for k, v in facts.items()],
        }))

    assert "ADV-04" not in candidates(["enemy_spotted"], {})
    assert "INFO-04" in candidates(["enemy_spotted"], {"enemy_spotted_count": 1})
    assert "ADV-04" in candidates(["enemy_spotted"], {"lurk_context_observed": True})
    assert "ADV-04" in candidates(["position_hold"], {})
