"""Observe a post-pistol team budget constraint on confirmed Rounds."""

from __future__ import annotations

from collections import Counter
from typing import Any

from valorant_ai_coach.knowledge import GameKnowledge, load_game_knowledge

from .timeline_promotion import FORMAL_QUALIFICATION, PromotionResult, RoundPromotion

CONTEXT_KIND = "post_lost_pistol_team_budget"


def _score(item: RoundPromotion) -> tuple[int, int] | None:
    raw = item.round_meta.get("score_before")
    if not isinstance(raw, dict):
        return None
    ally, enemy = raw.get("ally"), raw.get("enemy")
    if type(ally) is int and type(enemy) is int and ally >= 0 and enemy >= 0:
        return ally, enemy
    return None


class SaveContextPromoter:
    """A team resource constraint, with the player's decision left unknown."""

    def __init__(self, knowledge: GameKnowledge | None = None) -> None:
        self.knowledge = knowledge or load_game_knowledge()

    def augment(self, result: PromotionResult) -> dict[str, Any]:
        knowledge = self.knowledge
        half = int(knowledge.rule("regulation_rounds_per_half"))
        team = int(knowledge.rule("team_size"))
        reference = max(w.cost for w in knowledge.weapons if w.category == "Rifle" and w.cost)
        reference += int(knowledge.rule("heavy_shield_cost"))
        # The existing pistol economic bound allows ten kill rewards, including
        # revives, across the team, and allows the plant bonus on either side.
        bound = (
            int(knowledge.rule("credits_half_start"))
            + int(knowledge.rule("round_loss_credits")[0])
            + int(knowledge.rule("spike_plant_credits"))
            + int(knowledge.rule("kill_credits")) * (2 * team) / team
        )
        bound = min(bound, float(knowledge.rule("credits_cap")))
        confirmed = {r.round_no: r for r in result.rounds if r.confirmed}
        counts: Counter[str] = Counter()
        for first in (1, half + 1):
            prior, current = confirmed.get(first), confirmed.get(first + 1)
            if prior is None or current is None:
                counts["pistol_round_or_successor_unconfirmed"] += 1
                continue
            before, after = _score(prior), _score(current)
            if (prior.round_meta.get("round_result") != "loss" or before is None
                    or after != (before[0], before[1] + 1) or sum(before) != first - 1):
                counts["pistol_loss_not_corroborated"] += 1
                continue
            if bound >= reference:
                counts["budget_not_below_reference"] += 1
                continue
            target = next((e for e in current.events if e["type"] == "buy_phase"), None)
            if target is None:
                counts["confirmed_buy_phase_missing"] += 1
                continue
            assert prior.end is not None and prior.start is not None
            confidence = min(float(target["confidence"]), result.policy.boundary_confidence)
            target["attributes"]["team_budget_context"] = {
                "kind": CONTEXT_KIND, "observed": True,
                "qualification": FORMAL_QUALIFICATION,
                "producer": "save_context_promotion_v1", "confidence": confidence,
                "team_average_credit_upper_bound": bound,
                "rifle_and_heavy_shield_reference_cost": reference,
                "decision": "UNKNOWN", "player_credits": "UNKNOWN",
                "score_before": list(after),
                "evidence_refs": [
                    target["event_id"],
                    *prior.end.evidence_refs,
                    *prior.start.evidence_refs,
                ],
                "rule_source": "game_knowledge_economy",
            }
            counts["save_context_rounds"] += 1
        return {"version": "save_context_promotion_v1", "counts": dict(counts),
                "qualification": FORMAL_QUALIFICATION}
