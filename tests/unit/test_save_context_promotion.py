from __future__ import annotations

from dataclasses import replace

from tests.unit.test_timeline_formal_promotion import SOURCE_VIDEO, two_rounds
from valorant_ai_coach.application.timeline_evaluation import evaluate_timeline, scorability
from valorant_ai_coach.facts.save_context_promotion import SaveContextPromoter
from valorant_ai_coach.facts.timeline_promotion import TimelinePromoter


def test_optional_budget_context_makes_eco02_available_without_inventing_a_save_action():
    result = evaluate_timeline(two_rounds(), match_id="DEV-budget", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(), save_economy_context=True)
    contexts = [e["attributes"]["team_budget_context"] for p in result.packages
                for e in p["events"] if "team_budget_context" in e["attributes"]]
    assert len(contexts) == 1
    assert contexts[0]["decision"] == contexts[0]["player_credits"] == "UNKNOWN"
    assert contexts[0]["team_average_credit_upper_bound"] < (
        contexts[0]["rifle_and_heavy_shield_reference_cost"])
    assert contexts[0]["evidence_refs"]
    assert not any(e["type"] == "save_decision" for p in result.packages for e in p["events"])
    score = scorability(result)
    assert score["per_rule"]["ECO-02"]["ready_for_api"] == 1
    assert "ADV-07" not in score["per_rule"]
    assert result.save_context["counts"]["save_context_rounds"] == 1


def test_budget_context_requires_pistol_loss_corroboration_and_a_confirmed_purchase_phase():
    result = TimelinePromoter().promote(two_rounds(), [(1, 0, 66), (2, 66, 132)])
    prior, current = result.rounds[:2]
    prior.round_meta["round_result"] = "win"
    SaveContextPromoter().augment(result)
    assert all("team_budget_context" not in e["attributes"] for e in current.events)
    prior.round_meta["round_result"] = "loss"
    current.round_meta["score_before"] = {"ally": 5, "enemy": 4}
    SaveContextPromoter().augment(result)
    assert all("team_budget_context" not in e["attributes"] for e in current.events)
    current.round_meta["score_before"] = {"ally": 0, "enemy": 1}
    current.events = [e for e in current.events if e["type"] != "buy_phase"]
    report = SaveContextPromoter().augment(result)
    assert report["counts"]["confirmed_buy_phase_missing"] == 1
    report = SaveContextPromoter().augment(replace(result, rounds=(prior,)))
    assert report["counts"]["pistol_round_or_successor_unconfirmed"] == 2


def test_budget_context_is_absent_without_the_explicit_option():
    result = evaluate_timeline(two_rounds(), match_id="DEV-budget", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter())
    assert result.save_context is None
    assert "ECO-02" not in scorability(result)["per_rule"]


def test_invalid_budget_confidence_never_supplies_a_save_fact():
    from valorant_ai_coach.facts import FactBuilder

    for value in (None, True, float("nan"), 2.0, "0.8"):
        package = {"round_meta": {}, "state_snapshots": [], "events": [{
            "event_id": "tl-buy", "type": "buy_phase", "time_sec": 0.0,
            "actor": "system", "confidence": 0.9,
            "attributes": {"team_budget_context": {
                "kind": "post_lost_pistol_team_budget", "observed": True,
                "confidence": value,
            }},
        }]}
        assert not any(f.key == "save_context_observed" for f in FactBuilder().build(package))
