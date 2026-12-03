"""How likely the enemy team is to be on an eco, from the Round history.

Whether the enemy actually saved cannot be observed from the recorder's view. What
can be read is the history that makes an eco likely: who won each Round of the
half, how many enemies survived, how many allies they killed. This module follows
the enemy's average credits through a half with the game's credit rules
(``game_rules_v1.json``) and a typical buy behaviour, and calls a Round

* not likely an eco (``False``) when the estimate is clearly above a full buy or
  most enemies kept their weapons, in the pistol Round itself (both teams start
  equal), in the Round after a pistol Round the enemy won (its bonus Round) and in
  overtime (fixed credits),
* and nothing otherwise (the estimate then goes on with the more likely buy), or
  once a Round of the half has no known result.

An estimate short of a full buy is not called an eco: such an enemy may save or
force-buy, and in the 36 development matches the kill feed showed bought weapons
(SMGs, rifles) in most of those Rounds. ``True`` comes only from the credit upper
bound after a lost pistol Round (``SecondFeaturePromoter._enemy_economy``).

The buy behaviour and the unread quantities are assumptions (DEVELOPMENT values
below); the result is a likelihood, never a statement of what the enemy bought.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# DEVELOPMENT assumptions about a typical buy behaviour (per enemy, credits).
PISTOL_SPEND = 800  # the whole half-start amount in the pistol Round
ECO_SPEND = 400  # a light shield or a sidearm in a saved Round
ABILITY_SPEND = 300  # abilities bought with a full buy
UNKNOWN_KILLS = 1  # allies killed by the enemy when the top bar was not read
PLANT_SHARE = 0.5  # chance an attacking enemy plants, when the plant was not read
MARGIN = 600  # the estimate must be this far from a full buy to call a Round
MOSTLY_KEPT = 3  # survivors keeping a bought weapon: not an eco
FEW_KEPT = 1  # at most this many survivors with a bought weapon: an eco may follow
# DEVELOPMENT (36 development matches, 1080p): kill-feed weapon icon widths. Ability
# and ultimate kill icons under 24 px (no buy information), Classic 25-29,
# Shorty/Sheriff/Ghost 35-52; Ghost with its suppressor and the Stinger share 60-64
# (unclear); Spectre and up 68 or more.
ABILITY_MAX_PX = 23
SIDEARM_MAX_PX = 52
BOUGHT_MIN_PX = 68


@dataclass(frozen=True, slots=True)
class RoundHistory:
    """What is known of one Round, from the recorder's team's side."""

    number: int
    result: str | None  # "win" | "loss" (the recorder's team), None unknown
    ally_deaths: int | None  # allies the enemy eliminated
    enemy_deaths: int | None  # enemies the recorder's team eliminated
    enemy_attacking: bool | None


@dataclass(frozen=True, slots=True)
class EcoEstimate:
    number: int
    enemy_eco_likely: bool | None
    reason: str
    enemy_average_credits: int | None
    enemy_kept_weapons: int | None
    observed: bool = False  # from the weapons the kill feed showed


def weapon_evidence(widths: Sequence[int]) -> tuple[bool, str] | None:
    """What the enemies' kills in the kill feed say of their buy: only sidearms
    suggests an eco, only bought weapons (SMGs, shotguns, rifles, snipers, heavies)
    that the enemy is not on one. Mixed or unclear icons say nothing; ability kills
    are left out."""
    weapons = [w for w in widths if w > ABILITY_MAX_PX]  # ability kills say nothing
    sidearms = sum(1 for w in weapons if w <= SIDEARM_MAX_PX)
    bought = sum(1 for w in weapons if w >= BOUGHT_MIN_PX)
    unclear = len(weapons) - sidearms - bought
    if unclear or (sidearms and bought) or not weapons:
        return None
    if sidearms:
        return True, "enemy_kills_with_sidearms_only"
    return False, "enemy_kills_with_bought_weapons"


def _rule(rules: Mapping[str, Any], key: str) -> Any:
    return rules[key]


def estimate_half(
    rounds: Sequence[RoundHistory], rules: Mapping[str, Any], *, half_start: int,
    full_buy: int,
) -> list[EcoEstimate]:
    """Estimates for the Rounds of one half, in order from ``half_start``. A gap in
    the Round numbers or an unknown result ends the estimates of the half."""
    team = int(_rule(rules, "team_size"))
    win = int(_rule(rules, "round_win_credits"))
    losses = [int(v) for v in _rule(rules, "round_loss_credits")]
    survivor_loss = 1000  # a player who survives a lost Round (game_rules_v1 note)
    kill = int(_rule(rules, "kill_credits"))
    plant = int(_rule(rules, "spike_plant_credits"))
    cap = int(_rule(rules, "credits_cap"))
    credits = float(_rule(rules, "credits_half_start"))
    kept: int | None = 0
    streak = 0
    out: list[EcoEstimate] = []
    previous: RoundHistory | None = None
    previous_bonus = False
    for expected, history in enumerate(rounds, start=half_start):
        if history.number != expected:
            break
        # -- the enemy's likely buy in this Round
        bought: bool | None
        if history.number == half_start:
            value, reason, bought = False, "pistol_round", None
            spend = float(PISTOL_SPEND)
        elif previous is not None and previous.number == half_start and previous.result == "loss":
            value, reason, bought = False, "enemy_bonus_round_after_pistol_win", True
            spend = credits
        elif kept is not None and kept >= MOSTLY_KEPT:
            value, reason, bought = False, "enemy_kept_weapons", True
            spend = min(credits, full_buy * (team - kept) / team + ABILITY_SPEND)
        elif credits >= full_buy + MARGIN:
            value, reason, bought = False, "enemy_can_full_buy", True
            spend = min(credits, full_buy + ABILITY_SPEND)
        elif credits <= full_buy - MARGIN and kept is not None and kept <= FEW_KEPT:
            # Short of a full buy, the enemy may save or force-buy. In the 36
            # development matches the kill feed showed bought weapons in most of
            # these Rounds, so they are not called an eco (only the credit bound
            # after a lost pistol Round is).
            value, reason, bought = None, "enemy_short_of_full_buy", False
            spend = min(credits, float(ECO_SPEND))
        else:
            # Too close to call: the estimate goes on with the more likely buy.
            value, reason, bought = None, "undecided", credits >= full_buy
            spend = (
                min(credits, full_buy + ABILITY_SPEND) if bought
                else min(credits, float(ECO_SPEND))
            )
        out.append(EcoEstimate(history.number, value, reason, round(credits), kept))
        if history.result not in {"win", "loss"}:
            break
        credits = max(0.0, credits - spend)
        # -- the enemy's income from this Round
        survivors = None if history.enemy_deaths is None else max(
            0, team - history.enemy_deaths
        )
        if history.result == "loss":  # the recorder's team lost: the enemy won
            credits += win
            streak = 0
        else:
            bonus = losses[min(streak, len(losses) - 1)]
            saved = survivors if survivors is not None else 0
            credits += (saved * survivor_loss + (team - saved) * bonus) / team
            streak += 1
        deaths = history.ally_deaths if history.ally_deaths is not None else UNKNOWN_KILLS
        credits += kill * deaths / team
        if history.enemy_attacking is not False:
            share = 1.0 if history.enemy_attacking else 0.5
            credits += plant * PLANT_SHARE * share
        credits = min(credits, float(cap))
        previous_bonus = reason == "enemy_bonus_round_after_pistol_win"
        # -- bought weapons the enemy keeps for the next Round
        if survivors is None:
            kept = None
        elif bought or previous_bonus:
            kept = survivors
        else:
            kept = 0
        previous = history
    return out
