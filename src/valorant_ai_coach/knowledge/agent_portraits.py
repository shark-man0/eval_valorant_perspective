"""Agents of both teams from the portraits on the top bar.

The game draws the official display icon there at a fixed size and place (40 px at
1920x1080). The opponents' icons are mirrored, so that both teams look at the timer. A
portrait is therefore compared pixel by pixel with the official icons at exactly that
size, over each icon's opaque pixels only: the team colour, the game behind the bar and
the "ultimate ready" tile behind a portrait do not take part. Nothing is learned from
recordings. A half-scale bar does not keep enough of the icon for this.

During Clove's ultimate the portrait is drawn in red alone, so a red portrait is compared
by its red channel. During Veto's ultimate the game shows another picture, which is not
among the official icons: that portrait stays unread, like one behind a menu.

Readings are development observations of what the HUD shows, not formal Facts.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import cv2
import numpy as np
from numpy.typing import NDArray

from .assets import ReferenceAssets
from .catalog import GameKnowledge
from .top_bar import ALLY_CENTERS_X, BAR_ORIGIN, ENEMY_CENTERS_X, TopBarReading, read_top_bar

READER_VERSION = "agent_portraits_v1"
BAR_SHAPE = (100, 1155, 3)
# 1920x1080 pixels. Size and place were found by searching sizes and +-3 px on
# DEVELOPMENT frames: the right icon scores 0.90-0.96 there, any other at most 0.6.
ICON_SIZE = 40
ICON_TOP = 30
ALLY_LEFT, ENEMY_LEFT = -19, -22  # from the slot centres of ``top_bar``
SEARCH = 1  # pixels each way
OPAQUE = 0.9
MIN_SCORE = 0.7
MIN_MARGIN = 0.15
# Mean of red minus the larger of green and blue over a portrait's middle. DEVELOPMENT
# (47 recordings): Clove's red portraits 100-125, any other portrait or menu below 70.
RED_PORTRAIT = 85.0
TEAM_SIZE = 5
TEAM_MIN_FRAMES = 3
TEAM_MIN_SHARE = 0.9


@dataclass(frozen=True)
class PortraitReading:
    team: str  # "ally" (recorder's team) or "enemy"
    slot: int  # slot order of ``top_bar``
    agent: str | None  # None: no icon is clearly the best
    score: float  # masked correlation with the best icon
    margin: float  # to the second best icon


class IconBank:
    """Official icons at one size, compared by masked correlation in one matrix product."""

    def __init__(self, icons: Sequence[NDArray[np.uint8]], size: int, *,
                 mirrored: bool = False, channels: tuple[int, ...] = (0, 1, 2)) -> None:
        self.size, self.channels = size, channels
        templates, masks = [], []
        for icon in icons:
            alpha = icon[:, :, 3:4].astype(np.float32) / 255.0
            stacked = np.dstack([icon[:, :, :3].astype(np.float32) * alpha, alpha])
            small = cv2.resize(stacked, (size, size), interpolation=cv2.INTER_AREA)
            if mirrored:
                small = small[:, ::-1]
            mask = small[:, :, 3] > OPAQUE
            colour = (small[:, :, :3] / np.maximum(small[:, :, 3:4], 1e-3))[:, :, channels]
            colour = (colour - colour[mask].mean(axis=0)) * mask[:, :, None]
            templates.append((colour / max(float(np.linalg.norm(colour)), 1e-6)).ravel())
            masks.append(mask.ravel())
        self.templates = np.stack(templates).astype(np.float32)
        self.masks = np.stack(masks).astype(np.float32)
        self.counts = self.masks.sum(axis=1)

    def scores(self, patches: NDArray[np.uint8]) -> NDArray[np.float32]:
        """(patches, icons) correlations of ``size`` x ``size`` BGR patches."""
        # Centred values keep the float32 variance exact enough.
        x = patches[..., self.channels].astype(np.float32) - 128.0
        x = x.reshape(len(patches), -1, len(self.channels))
        products = x.reshape(len(x), -1) @ self.templates.T
        variance = np.zeros_like(products)
        for channel in range(len(self.channels)):
            values = x[:, :, channel]
            total = values @ self.masks.T
            variance += (values * values) @ self.masks.T - total * total / self.counts
        return np.asarray(products / np.sqrt(np.maximum(variance, 1.0)), np.float32)

    def scores_near(self, image: NDArray[np.uint8], places: Sequence[tuple[int, int]],
                    ) -> NDArray[np.float32]:
        """Every icon's best score within ``SEARCH`` pixels of each (x, y) place."""
        size, shifts = self.size, range(-SEARCH, SEARCH + 1)
        patches = np.stack([image[y + dy:y + dy + size, x + dx:x + dx + size]
                            for x, y in places for dy in shifts for dx in shifts])
        scores = self.scores(patches).reshape(len(places), -1, len(self.templates))
        return np.asarray(scores.max(axis=1), np.float32)


def _is_red(portrait: NDArray[np.uint8]) -> bool:
    middle = portrait[8:32, 8:32].astype(np.int16)
    return float((middle[:, :, 2] - middle[:, :, :2].max(axis=2)).mean()) >= RED_PORTRAIT


class AgentPortraitReader:
    def __init__(self, knowledge: GameKnowledge, assets: ReferenceAssets) -> None:
        self.names = tuple(agent.name for agent in knowledge.agents)
        icons = [assets.image(agent.asset_id("displayicon")) for agent in knowledge.agents]
        self._banks = {
            team: (IconBank(icons, ICON_SIZE, mirrored=mirrored),
                   IconBank(icons, ICON_SIZE, mirrored=mirrored, channels=(2,)))
            for team, mirrored in (("ally", False), ("enemy", True))}

    def pick(self, scores: NDArray[np.float32]) -> tuple[str | None, float, float]:
        """(agent or None, best score, margin to the second best)."""
        order = np.argsort(-scores)
        best, margin = float(scores[order[0]]), float(scores[order[0]] - scores[order[1]])
        clear = best >= MIN_SCORE and margin >= MIN_MARGIN
        return self.names[int(order[0])] if clear else None, best, margin

    def read(self, crop: NDArray[np.uint8], bar: TopBarReading | None = None,
             ) -> list[PortraitReading]:
        """The portraits on the full-resolution top bar; dead players have none."""
        if crop.shape != BAR_SHAPE:
            raise ValueError("Full-resolution 1155x100 top bar required")
        bar = bar or read_top_bar(crop)
        out = []
        for team, centers, left, reading in (
                ("ally", ALLY_CENTERS_X, ALLY_LEFT, bar.ally),
                ("enemy", ENEMY_CENTERS_X, ENEMY_LEFT, bar.enemy)):
            slots = [slot for slot, present in enumerate(reading.present) if present]
            if not slots:
                continue
            places = [(centers[slot] + left - BAR_ORIGIN[0], ICON_TOP - BAR_ORIGIN[1])
                      for slot in slots]
            colour, red = self._banks[team]
            for slot, (x, y), scores in zip(slots, places, colour.scores_near(crop, places),
                                            strict=True):
                agent, best, margin = self.pick(scores)
                if agent is None and _is_red(crop[y:y + ICON_SIZE, x:x + ICON_SIZE]):
                    agent, best, margin = self.pick(red.scores_near(crop, [(x, y)])[0])
                out.append(PortraitReading(team, slot, agent, best, margin))
        return out


def match_team(frames: Iterable[Sequence[str | None]]) -> tuple[str, ...] | None:
    """One team's agents in bar order, from its portraits in every frame of one match.

    Only frames that show all five, all read, count: the five and their order never
    change within a match. None when too few frames do, or when they disagree.
    """
    full = Counter(tuple(str(name) for name in names) for names in frames
                   if len(names) == TEAM_SIZE and None not in names
                   and len(set(names)) == TEAM_SIZE)
    if not full:
        return None
    team, count = full.most_common(1)[0]
    enough = count >= TEAM_MIN_FRAMES and count >= TEAM_MIN_SHARE * full.total()
    return team if enough else None
