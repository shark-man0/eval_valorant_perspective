"""Kill-feed entries with agent identities from official kill-feed portraits.

Game knowledge used: each entry is a band whose killer half is coloured by the
killer's team (teal = recorder's team, red = opponents) and whose victim half
by the victim's team; the killer portrait sits at the left end, the victim
portrait at the right end, and portraits are the agents' official kill-feed
portraits. The victim portrait is always inside the fixed kill-feed region
(entries are right-aligned); the killer portrait can be cut off by long names,
in which case the killer is left unknown rather than guessed.

The local player's own entries carry a thin pale-yellow frame around the local
player's half of the band (killer half when the local player killed, victim half
when the local player died) and an arrow outside that end. The frame is read as
two thin parallel lines hugging the band's top and bottom edge; a frame that ends
at the right edge of the feed is on the victim end (entries are right-aligned),
otherwise on the killer end. A thick yellowish background is not a frame line:
rows a few pixels outside a line must be free of frame colour.

Entries are development observations. They become candidate kill events only
after de-duplication over time (an entry stays on screen for several seconds).
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
from numpy.typing import NDArray

from .assets import ReferenceAssets
from .catalog import GameKnowledge

READER_VERSION = "kill_feed_v3"
# x0, y0, x1, y1 in 1920x1080 pixels: six entry rows from the first one's top.
FEED_BOX = (1440, 85, 1918, 330)
# DEVELOPMENT (36 development recordings): the first entry's top is 10 px below the
# box top and entries follow about 39-40 px apart, 6 px from one to the next. The
# list is read from the first row down to its first gap; what lies above the first
# row (the top bar) or after the gap (the background, the death recap) is not feed.
FIRST_ROW_TOP = 10
ROW_PITCH = 40
ROW_GAP_MAX = 12
MIN_BAND_HEIGHT = 18
# A band taller than one entry is a feed region the team colours cannot separate
# (e.g. a teal background): the whole read is unreadable.
MAX_BAND_HEIGHT = 44
BAND_FILL = 0.25
# Team colour is closed over text and icons (white) before rows are counted.
BAND_CLOSE = (3, 15)  # (rows, columns)
PORTRAIT_SIZES = ((52, 26), (60, 30), (68, 34))  # (w, h) candidates at 1080p
KILLER_MIN_SCORE = 0.7
# DEVELOPMENT (36 development recordings, 1080p): local-player frame lines are
# about 2 px thick and 70-230 px long, 26-40 px apart (band height).
FRAME_MIN_RUN = 70
VICTIM_FRAME_MIN_RUN = 50  # the victim end's frame spans the victim half only
FRAME_GAP = (26, 40)
FRAME_MAX_THICKNESS = 3.2  # frame-coloured pixels per column in a 3-row line window
FRAME_OUTSIDE_MAX = 0.3  # share of a line's columns with frame colour 2-6 rows away
FRAME_BAND_OVERLAP = 0.6  # share of the band's height inside the frame
VICTIM_HUE_MAX = 50
# The weapon icon is the widest white silhouette in the band, between the two
# portraits (white hair or masks read as white) and at least this tall; name glyphs
# are separate shapes.
WEAPON_MIN_HEIGHT = 7
WEAPON_MIN_WIDTH = 20
VICTIM_PORTRAIT_WIDTH = 55
KILLER_PORTRAIT_WIDTH = 50
VICTIM_END = 30  # a frame ending this close to the feed's right edge is on the victim end


@dataclass(frozen=True)
class FeedEntry:
    y: int
    killer_team: str  # "ally" (recorder's team) or "enemy"
    victim_team: str
    killer: str | None
    killer_score: float
    victim: str | None
    victim_score: float
    recorder_victim: bool = False  # local-player highlight on the victim end
    recorder_killer: bool = False  # local-player highlight on the killer end
    weapon_width: int | None = None  # width (px at 1080p) of the kill's weapon icon


def _team_masks(hsv: NDArray[np.uint8]) -> tuple[NDArray[np.bool_], NDArray[np.bool_]]:
    hue, sat, val = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    ally = (hue >= 70) & (hue <= 100) & (sat > 80) & (val > 100)
    enemy = ((hue < 8) | (hue > 170)) & (sat > 100) & (val > 120)
    return ally, enemy


def _frame_colour(hsv: NDArray[np.uint8], victim_end: bool = False) -> NDArray[np.bool_]:
    """The game's local-player frame: pale yellow. On the victim end the frame is
    paler over the red half, so its colour range is wider there."""
    hue, sat, val = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    if victim_end:
        return (hue >= 20) & (hue <= VICTIM_HUE_MAX) & (sat >= 40) & (val >= 165)
    return (hue >= 26) & (hue <= 46) & (sat >= 50) & (val >= 180)


def _weapon_width(hsv: NDArray[np.uint8], top: int, bottom: int, x0: int, x1: int,
                  ) -> int | None:
    """Width of the band's weapon icon: its widest white silhouette between the
    killer portrait (left end) and the victim portrait (right end)."""
    centre = (top + bottom) // 2
    y0, y1 = max(0, centre - 15), min(hsv.shape[0], centre + 15)
    band = hsv[y0:y1]
    white = ((band[:, :, 1] < 70) & (band[:, :, 2] > 185)).astype(np.uint8)
    count, _, stats, _ = cv2.connectedComponentsWithStats(white, connectivity=8)
    widths = [
        int(stats[i, cv2.CC_STAT_WIDTH]) for i in range(1, count)
        if stats[i, cv2.CC_STAT_HEIGHT] >= WEAPON_MIN_HEIGHT
        and stats[i, cv2.CC_STAT_LEFT] >= x0 + KILLER_PORTRAIT_WIDTH
        and stats[i, cv2.CC_STAT_LEFT] + stats[i, cv2.CC_STAT_WIDTH] < x1 - VICTIM_PORTRAIT_WIDTH
    ]
    widest = max(widths, default=0)
    return widest if widest >= WEAPON_MIN_WIDTH else None


def _feed_list(bands: list[tuple[int, int]]) -> list[tuple[int, int]] | None:
    """The bands that are feed entries: from the first row down, each starting
    within ``ROW_GAP_MAX`` of the previous one's bottom. None when the list cannot
    be read: a band taller than one entry in it, or a band over the first row's top
    that runs into the first row."""
    listed: list[tuple[int, int]] = []
    for top, bottom in bands:
        if not listed:
            if top < FIRST_ROW_TOP - 6:
                if bottom > FIRST_ROW_TOP + 4:
                    return None  # the background covers the first row
                continue  # the top bar above the feed
            if top >= FIRST_ROW_TOP + ROW_PITCH:
                return []  # no entry in the first row: the rest is background
        elif top - listed[-1][1] > ROW_GAP_MAX:
            break  # the end of the list
        if bottom - top > MAX_BAND_HEIGHT:
            return None
        listed.append((top, bottom))
    return listed


def _runs(row: NDArray[np.bool_], min_length: int) -> list[tuple[int, int]]:
    edges = np.diff(np.concatenate([[0], row.astype(np.int8), [0]]))
    starts, ends = np.where(edges == 1)[0], np.where(edges == -1)[0]
    return [(int(a), int(b)) for a, b in zip(starts, ends, strict=True) if b - a >= min_length]


def _frame_lines(colour: NDArray[np.bool_], min_run: int = FRAME_MIN_RUN,
                 ) -> list[tuple[int, int, int, bool, bool]]:
    """Thin horizontal lines of frame colour: (row, x0, x1, clear above, clear
    below). A frame's top line has no frame colour a few rows above it and its
    bottom line none a few rows below it; the side towards the band may hold a
    yellowish portrait."""
    closed = cv2.morphologyEx(colour.astype(np.uint8), cv2.MORPH_CLOSE,
                              np.ones((1, 7), np.uint8)).astype(bool)
    lines: list[tuple[int, int, int, bool, bool]] = []
    for y in range(4, closed.shape[0] - 6):
        for a, b in _runs(closed[y], min_run):
            if any(abs(y - line[0]) <= 2 and abs(a - line[1]) < 15 for line in lines):
                continue  # the same line, read again one row lower
            core = closed[y:y + 3, a:b]
            if core.any(axis=0).mean() <= 0.9 or core.sum() / (b - a) > FRAME_MAX_THICKNESS:
                continue
            above = closed[y - 4:y - 2, a:b].any(axis=0).mean() < FRAME_OUTSIDE_MAX
            below = closed[y + 3:y + 6, a:b].any(axis=0).mean() < FRAME_OUTSIDE_MAX
            if above or below:
                lines.append((y, a, b, bool(above), bool(below)))
    return lines


def _frames(colour: NDArray[np.bool_], width: int, min_run: int = FRAME_MIN_RUN,
            ) -> list[tuple[int, int, str]]:
    """Local-player frames: (top row, bottom row, end) for every top line and
    bottom line one band height apart with overlapping extents."""
    lines = _frame_lines(colour, min_run)
    out = []
    for ya, a0, a1, clear_above, _ in lines:
        for yb, b0, b1, _, clear_below in lines:
            if not (clear_above and clear_below and FRAME_GAP[0] <= yb - ya <= FRAME_GAP[1]):
                continue
            if min(a1, b1) - max(a0, b0) >= 0.6 * min(a1 - a0, b1 - b0):
                end = "victim" if min(a1, b1) >= width - VICTIM_END else "killer"
                out.append((ya, yb, end))
    return out


def _bands(fill: NDArray[np.float64]) -> list[tuple[int, int]]:
    rows = fill > BAND_FILL
    bands, start = [], None
    for y, on in enumerate([*rows.tolist(), False]):
        if on and start is None:
            start = y
        elif not on and start is not None:
            if y - start >= MIN_BAND_HEIGHT:
                bands.append((start, y))
            start = None
    return bands


class KillFeedReader:
    def __init__(self, knowledge: GameKnowledge | None = None,
                 assets: ReferenceAssets | None = None) -> None:
        """Without reference assets, entries are read without portrait identities."""
        agents = knowledge.agents if knowledge is not None and assets is not None else ()
        self.names = tuple(agent.name for agent in agents)
        self.templates: list[list[NDArray[np.float32]]] = []
        for agent in agents:
            assert assets is not None
            icon = assets.image(agent.asset_id("killfeedportrait"))
            alpha = icon[:, :, 3:4].astype(np.float32) / 255.0
            gray = cv2.cvtColor(icon[:, :, :3], cv2.COLOR_BGR2GRAY).astype(np.float32)[:, :, None]
            composed = (gray * alpha + 60.0 * (1 - alpha))[:, :, 0]
            variants = []
            for width, height in PORTRAIT_SIZES:
                small = cv2.resize(composed, (width, height), interpolation=cv2.INTER_AREA)
                variants.append(np.asarray(small, np.float32))
                variants.append(np.asarray(small[:, ::-1], np.float32))  # victims face left
            self.templates.append(variants)

    @staticmethod
    def to_full(crop: NDArray[np.uint8]) -> NDArray[np.uint8]:
        x0, y0, x1, y1 = FEED_BOX
        if crop.shape[:2] != (y1 - y0, x1 - x0):
            crop = np.asarray(cv2.resize(crop, (x1 - x0, y1 - y0), interpolation=cv2.INTER_LINEAR),
                              dtype=np.uint8)
        return crop

    def _match(self, window: NDArray[np.float32]) -> tuple[str | None, float]:
        best, best_name = -1.0, None
        for name, variants in zip(self.names, self.templates, strict=True):
            for template in variants:
                th, tw = template.shape
                if th > window.shape[0] or tw > window.shape[1]:
                    continue
                score = float(cv2.matchTemplate(window, template, cv2.TM_CCOEFF_NORMED).max())
                if score > best:
                    best, best_name = score, name
        return best_name, best

    def read(self, crop: NDArray[np.uint8]) -> list[FeedEntry]:
        """Entries of a readable feed; an unreadable feed reads as empty."""
        return self.read_or_none(crop) or []

    def read_or_none(self, crop: NDArray[np.uint8]) -> list[FeedEntry] | None:
        """Entries, or None when the feed list is unreadable (see ``_feed_list``)."""
        full = self.to_full(crop)
        hsv = np.asarray(cv2.cvtColor(full, cv2.COLOR_BGR2HSV), dtype=np.uint8)
        gray = cv2.cvtColor(full, cv2.COLOR_BGR2GRAY).astype(np.float32)
        ally, enemy = _team_masks(hsv)
        width = full.shape[1]
        frames = [f for f in _frames(_frame_colour(hsv), width) if f[2] == "killer"]
        frames += [f for f in _frames(_frame_colour(hsv, victim_end=True), width,
                                      VICTIM_FRAME_MIN_RUN) if f[2] == "victim"]
        closed = cv2.morphologyEx((ally | enemy).astype(np.uint8), cv2.MORPH_CLOSE,
                                  np.ones(BAND_CLOSE, np.uint8))
        listed = _feed_list([
            (top, bottom) for top, bottom in _bands(closed.mean(axis=1).astype(np.float64))
            if (closed[top:bottom].mean(axis=0) > 0.5).sum() >= 40
        ])
        if listed is None:
            return None
        entries = []
        for top, bottom in listed:
            columns = np.where(closed[top:bottom].mean(axis=0) > 0.5)[0]
            x0, x1 = int(columns.min()), int(columns.max()) + 1
            span = x1 - x0
            left = slice(x0, x0 + span // 4)
            # Victim name area: just left of the victim portrait.
            right = slice(max(x0, x1 - 150), max(x0 + 1, x1 - 100))
            def team(columns: slice, top: int = top, bottom: int = bottom) -> str:
                ally_px = ally[top:bottom, columns].sum()
                return "ally" if ally_px >= enemy[top:bottom, columns].sum() else "enemy"

            # A frame belongs to the band it overlaps by most of the band's height
            # (the framed half is paler, so the band's own top or bottom can be read
            # a few rows inside the frame).
            ends = {
                end for ya, yb, end in frames
                if min(yb, bottom) - max(ya, top) >= FRAME_BAND_OVERLAP * (bottom - top)
            }
            recorder_killer, recorder_victim = "killer" in ends, "victim" in ends
            # The local player is on the recorder's team: the framed half is "ally"
            # whatever its (paler) fill reads.
            killer_team = "ally" if recorder_killer else team(left)
            victim_team = "ally" if recorder_victim else team(right)
            victim, victim_score = (None, 0.0)
            killer, killer_score = (None, 0.0)
            if self.templates:
                pad = 4
                y0, y1 = max(0, top - pad), min(full.shape[0], bottom + pad)
                victim, victim_score = self._match(
                    gray[y0:y1, max(0, x1 - 100):min(full.shape[1], x1 + 4)])
                if x0 > 3:  # killer portrait fully inside the region
                    killer, killer_score = self._match(gray[y0:y1, max(0, x0 - 4):x0 + 80])
                    if killer_score < KILLER_MIN_SCORE:
                        killer = None
            entries.append(FeedEntry((top + bottom) // 2, killer_team, victim_team,
                                     killer, killer_score, victim, victim_score,
                                     recorder_victim, recorder_killer,
                                     _weapon_width(hsv, top, bottom, x0, x1)))
        return entries
