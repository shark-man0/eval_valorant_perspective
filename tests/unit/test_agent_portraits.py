"""The top bar's portraits, drawn here with made-up icons instead of the private ones."""

from __future__ import annotations

from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from valorant_ai_coach.knowledge.agent_portraits import (
    ALLY_LEFT,
    ENEMY_LEFT,
    ICON_SIZE,
    ICON_TOP,
    AgentPortraitReader,
    match_team,
)
from valorant_ai_coach.knowledge.top_bar import ALLY_CENTERS_X, BAR_ORIGIN, ENEMY_CENTERS_X

NAMES = ("A", "B", "C", "D", "E", "F", "G")


def _icon(seed: int) -> np.ndarray:
    """An asymmetric picture on a transparent ground, like an official icon."""
    colour = cv2.resize(np.random.default_rng(seed).integers(0, 256, (8, 8, 3), np.uint8),
                        (256, 256), interpolation=cv2.INTER_NEAREST)
    alpha = np.zeros((256, 256), np.uint8)
    cv2.ellipse(alpha, (128, 140), (100, 116), 0, 0, 360, 255, -1)
    return np.dstack([colour, alpha])


ICONS = {f"agent:{name}": _icon(seed) for seed, name in enumerate(NAMES)}
READER = AgentPortraitReader(
    SimpleNamespace(agents=[SimpleNamespace(name=name, asset_id=lambda _, n=name: f"agent:{n}")
                            for name in NAMES]),  # type: ignore[arg-type]
    SimpleNamespace(image=ICONS.__getitem__))  # type: ignore[arg-type]


def _bar(ally: str, enemy: str, *, red: str = "", mirror_enemy: bool = True) -> np.ndarray:
    """Living players packed to the centre: ``ally`` ends there, ``enemy`` starts there."""
    bar = np.full((100, 1155, 3), (90, 110, 90), np.uint8)
    bar[:, 700:] = (70, 70, 170)
    placed = list(zip(ally, ALLY_CENTERS_X[5 - len(ally):], [False] * 5, strict=False))
    placed += list(zip(enemy, ENEMY_CENTERS_X, [True] * 5, strict=False))
    for name, centre, is_enemy in placed:
        icon = cv2.resize(ICONS[f"agent:{name}"], (ICON_SIZE, ICON_SIZE),
                          interpolation=cv2.INTER_AREA).astype(np.float32)
        if is_enemy and mirror_enemy:
            icon = icon[:, ::-1]
        if name in red:
            icon[:, :, 2] = 120 + icon[:, :, 2] / 2
            icon[:, :, :2] *= 0.1
        x = centre - BAR_ORIGIN[0] + (ENEMY_LEFT if is_enemy else ALLY_LEFT)
        ground = bar[ICON_TOP:ICON_TOP + ICON_SIZE, x:x + ICON_SIZE]
        alpha = icon[:, :, 3:4] / 255
        ground[:] = (icon[:, :, :3] * alpha + ground * (1 - alpha)).astype(np.uint8)
    return bar


def _names(bar: np.ndarray, team: str) -> list[str | None]:
    return [p.agent for p in READER.read(bar) if p.team == team]


def test_both_teams_are_read_and_the_dead_are_left_out() -> None:
    bar = _bar("ABC", "CDEFG")
    assert _names(bar, "ally") == ["A", "B", "C"]
    assert _names(bar, "enemy") == ["C", "D", "E", "F", "G"]
    assert [p.slot for p in READER.read(bar) if p.team == "ally"] == [2, 3, 4]


def test_the_opponents_icons_are_mirrored() -> None:
    assert _names(_bar("A", "BCD", mirror_enemy=False), "enemy") == [None, None, None]


def test_a_portrait_drawn_in_red_is_read_by_its_red_channel() -> None:
    bar = _bar("ABCDE", "FG", red="BF")
    assert _names(bar, "ally") == ["A", "B", "C", "D", "E"]
    assert _names(bar, "enemy") == ["F", "G"]


def test_an_unknown_picture_is_not_named() -> None:
    bar = _bar("ABCDE", "FG")
    x = ALLY_CENTERS_X[1] - BAR_ORIGIN[0] + ALLY_LEFT
    bar[ICON_TOP:ICON_TOP + ICON_SIZE, x:x + ICON_SIZE] = _icon(99)[::6, ::6, :3][:40, :40]
    assert _names(bar, "ally") == ["A", None, "C", "D", "E"]


def test_a_half_scale_bar_is_refused() -> None:
    with pytest.raises(ValueError, match="1155x100"):
        READER.read(np.zeros((50, 578, 3), np.uint8))


def test_match_team_needs_full_frames_that_agree() -> None:
    team = ("A", "B", "C", "D", "E")
    partial: list[tuple[str | None, ...]] = [("A", "C"), ("A", None, "C", "D", "E")]
    assert match_team([team] * 3 + partial) == team
    assert match_team([team] * 2 + partial) is None
    assert match_team([team] * 5 + [("A", "B", "C", "D", "F")] * 5) is None
    assert match_team([("A", "A", "C", "D", "E")] * 9) is None
