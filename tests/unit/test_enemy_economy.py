"""The enemy's likely eco from the half's Round history."""

from __future__ import annotations

from valorant_ai_coach.facts.enemy_economy import RoundHistory, estimate_half
from valorant_ai_coach.knowledge import load_game_knowledge

KEYS = ("team_size", "round_win_credits", "round_loss_credits", "kill_credits",
        "spike_plant_credits", "credits_cap", "credits_half_start")


def _rules():
    knowledge = load_game_knowledge()
    return {key: knowledge.rule(key) for key in KEYS}


def _half(results, *, start=1, deaths=(2, 5)):
    return [RoundHistory(start + i, r, deaths[0], deaths[1], None)
            for i, r in enumerate(results)]


def _values(rounds, start=1):
    return [(e.number, e.enemy_eco_likely, e.reason)
            for e in estimate_half(rounds, _rules(), half_start=start, full_buy=3900)]


def test_the_pistol_round_and_the_enemy_bonus_round_are_not_ecos():
    # The recorder's team lost the pistol Round: the enemy's next Round is its bonus.
    out = _values(_half(["loss", "win"]))
    assert out[0] == (1, False, "pistol_round")
    assert out[1] == (2, False, "enemy_bonus_round_after_pistol_win")


def test_an_enemy_winning_streak_means_it_can_full_buy():
    out = _values(_half(["loss", "loss", "loss", "loss", "loss"]))
    # After spending everything on its bonus Round the enemy is near a full buy;
    # two more wins put it clearly above.
    assert out[2][1] is None
    assert [v for _, v, _ in out[3:]] == [False, False]


def test_an_enemy_short_of_a_full_buy_is_left_undecided():
    # The enemy lost the pistol Round and its next one: it may save or force-buy.
    out = _values(_half(["win", "win", "win"]))
    assert out[1][1] is None and out[1][2] == "enemy_short_of_full_buy"


def test_a_round_without_a_result_ends_the_half():
    out = _values(_half(["loss", None, "loss", "loss"]))
    assert [n for n, _, _ in out] == [1, 2]


def test_survivors_with_bought_weapons_are_not_an_eco():
    rounds = [RoundHistory(13, "loss", 3, 0, None), RoundHistory(14, "loss", 2, 1, None),
              RoundHistory(15, "win", 1, 5, None)]
    out = _values(rounds, start=13)
    assert out[2][1] is False  # four enemies survived the bonus Round with their buys


def test_the_kill_feed_weapons_of_enemy_kills():
    from valorant_ai_coach.facts.enemy_economy import weapon_evidence

    assert weapon_evidence([27, 45]) == (True, "enemy_kills_with_sidearms_only")
    assert weapon_evidence([78, 96]) == (False, "enemy_kills_with_bought_weapons")
    assert weapon_evidence([27, 96]) is None  # a kept rifle among pistols: unclear
    assert weapon_evidence([62]) is None  # suppressed Ghost or Stinger
    assert weapon_evidence([21, 27]) == (True, "enemy_kills_with_sidearms_only")
    assert weapon_evidence([21]) is None and weapon_evidence([]) is None
