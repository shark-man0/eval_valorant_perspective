"""Names the game itself prints: the region above the minimap and the held weapon.

Game knowledge used: both texts come from a closed vocabulary (the callouts of the 13
maps, the 21 weapons) and stand at fixed places. The region name is centred above the
minimap. The weapon name is right-aligned under its icon in the inventory, in the row
of its slot, and it is the *base* weapon's name whatever skin is equipped: the skin's
name is a smaller line below it (two when it is long) that is not read here. So a region
needs no polygon and a weapon no table of skins or skin silhouettes.

Each word is compared with a template rendered from an open font
(``scripts/knowledge/build_label_templates.py``); no private cache is needed. A label is
returned only when every part of it matches and no other label of the vocabulary comes
close; otherwise the reading is empty, never the nearest guess.

Both names describe the *viewed* player: consumers must restrict them to the recorder's
own live view. They are development observations of the Japanese client at 16:9, not
formal Facts.
"""

from __future__ import annotations

import base64
import json
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.resources import resource_path

from .catalog import DEFAULT_VERSION, KNOWLEDGE_DIR, GameKnowledge, load_game_knowledge

ImageU8 = NDArray[np.uint8]

READER_VERSION = "hud_labels_v3"
TEMPLATE_SCHEMA = "hud_label_templates_v1"
LANGUAGE = "ja-JP"
FRAME_SIZE = (1920, 1080)
# x0, y0, x1, y1 in 1920x1080 pixels, with room for the longest name.
LOCATION_ROI = (120, 8, 380, 48)
WEAPON_ROI = (1690, 690, 1850, 900)
# Text origins, measured on the repository's own frames (one match, 1080p).
LOCATION_CENTER_X = 247.5
LOCATION_Y = 14
WORD_GAP = 4.2
WEAPON_RIGHT_X = 1841.0
WEAPON_ROWS = {"primary": 872, "sidearm": 788, "melee": 704}
SHIFT_X, SHIFT_Y = 4, 2  # how far a word may lie from its place
WEAPON_SHIFT_X = 6  # a weapon just drawn is still sliding in, 5 px to the left
# A skin name too long for its line wraps and pushes the weapon's name up by 11 px; 7 and
# 14 px occur while the melee weapon is held (13,379 frames of 31 recordings).
WEAPON_RISE = 14
# Strokes are about 2 px wide: a white top-hat of this size keeps them and drops the
# scene behind the text.
STROKE_KERNEL = (9, 9)
# DEVELOPMENT (76 frames in the repository, apparently all of one match): every
# readable region name scores 0.67 or more in its weaker part and the blurred ones behind
# the buy menu 0.60 or less. Weapon names score 0.75 or more, frames without one 0.29 or
# less; another weapon's name can reach 0.63.
MIN_LOCATION_SCORE = 0.62
MIN_WEAPON_SCORE = 0.7
MIN_MARGIN = 0.12
# Sharp text needs less: "C Site" leads "B Site" by only 0.10 to 0.12 on real frames. Not
# so blurred text, where "B Lobby" was once taken for "A Lobby" with that lead. "Mid Bend"
# leads "Mid Vent" by 0.04 to 0.06 and needs the map (31 DEVELOPMENT recordings).
SHARP_LOCATION_SCORE, SHARP_LOCATION_MARGIN = 0.7, 0.08


def template_path(version: str = DEFAULT_VERSION) -> str:
    return f"{KNOWLEDGE_DIR}/hud_label_templates_ja_{version}.json"


def _strokes(image: ImageU8) -> ImageU8:
    """Thin white strokes. The darkest channel is high only where all three are."""
    grey = np.asarray(image.min(axis=2) if image.ndim == 3 else image, np.uint8)
    opened = cv2.morphologyEx(grey, cv2.MORPH_OPEN, np.ones(STROKE_KERNEL, np.uint8))
    return np.asarray(cv2.subtract(grey, opened), np.uint8)


@dataclass(frozen=True)
class _Word:
    advance: float
    offset: tuple[int, int]
    strokes: ImageU8


def _load_words(kind: str, version: str) -> dict[str, _Word]:
    data = json.loads(resource_path(template_path(version)).read_text(encoding="utf-8"))
    if (data.get("schema") != TEMPLATE_SCHEMA or data.get("language") != LANGUAGE
            or data.get("game_version") != version):
        raise ValueError("Label templates of this game version and language required")
    words = {}
    for row in data["styles"][kind]["words"]:
        width, height = row["size"]
        pixels = np.frombuffer(zlib.decompress(base64.b64decode(row["pixels"])), np.uint8)
        words[row["text"]] = _Word(float(row["advance"]), (row["offset"][0], row["offset"][1]),
                                   _strokes(pixels.reshape(height, width)))
    return words


@dataclass(frozen=True)
class LabelReading:
    text: str | None  # as printed, None when no label was read
    name: str | None  # the canonical English name
    score: float  # weakest part of the best label
    margin: float  # its lead over the closest other label, in the part that differs most


@dataclass(frozen=True)
class LocationReading(LabelReading):
    """A printed name can stand for two regions of different maps (Breeze's "A Ramp" and
    Split's "A Ramps"): ``name`` is None then, unless the map was given."""

    region: str | None = None
    super_region: str | None = None
    maps: tuple[str, ...] = ()  # the maps that print this name
    # Map -> name, for the maps on which an unread name is clear: "Mid Bend" and "Mid
    # Vent" look alike, but no map has both.
    by_map: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class WeaponReading(LabelReading):
    slot: str | None = None


def _crop(image: ImageU8, roi: tuple[int, int, int, int]) -> ImageU8:
    """The region of a full frame at 1080p scale; a crop of that size is kept."""
    x0, y0, x1, y1 = roi
    height, width = image.shape[:2]
    if (width, height) == (x1 - x0, y1 - y0):
        return image
    if width * FRAME_SIZE[1] != height * FRAME_SIZE[0]:
        raise ValueError("A 16:9 frame or the exact label region is required")
    scale = width / FRAME_SIZE[0]
    part = image[round(y0 * scale):round(y1 * scale), round(x0 * scale):round(x1 * scale)]
    if scale == 1:
        return part
    return np.asarray(cv2.resize(part, (x1 - x0, y1 - y0), interpolation=(
        cv2.INTER_AREA if scale > 1 else cv2.INTER_CUBIC)), np.uint8)


class _Matches:
    """Correlation of each word at every place of one region."""

    def __init__(self, image: ImageU8, roi: tuple[int, int, int, int],
                 words: dict[str, _Word]) -> None:
        self.origin = roi[:2]
        self.strokes = _strokes(_crop(image, roi)).astype(np.float32)
        self.words = words
        self._maps: dict[str, NDArray[np.float32]] = {}

    def at(self, text: str, x: float, y: float, slide: int = SHIFT_X,
           rise: int = 0) -> float:
        """The best score of the word with its text origin near (x, y): up to ``slide``
        pixels beside it and ``SHIFT_Y`` below or ``rise + SHIFT_Y`` above it."""
        word = self.words[text]
        if text not in self._maps:
            self._maps[text] = np.asarray(cv2.matchTemplate(
                self.strokes, word.strokes.astype(np.float32), cv2.TM_CCOEFF_NORMED), np.float32)
        scores = self._maps[text]
        column = round(x) + word.offset[0] - self.origin[0]
        row = round(y) + word.offset[1] - self.origin[1]
        window = scores[max(0, row - rise - SHIFT_Y):max(0, row + SHIFT_Y + 1),
                        max(0, column - slide):max(0, column + slide + 1)]
        return float(window.max()) if window.size else 0.0


def _decide(candidates: Mapping[str, tuple[float, ...]],
            weights: Mapping[str, tuple[float, ...]],
            limits: tuple[tuple[float, float], ...],  # (score, margin), one must be met
            ) -> tuple[str | None, float, float]:
    """(label or None, weakest part, margin) from each label's scores per part.

    Two labels can share a part ("A Lobby", "B Lobby"), so the best label's margin over
    a rival is taken in the part where it leads the most, not in their averages.
    """
    def mean(label: str) -> float:
        parts, sizes = candidates[label], weights[label]
        return sum(p * w for p, w in zip(parts, sizes, strict=True)) / sum(sizes)

    best = max(candidates, key=mean)
    weakest = min(candidates[best])
    margin = min((max(a - b for a, b in zip(candidates[best], parts, strict=True))
                  for label, parts in candidates.items() if label != best), default=weakest)
    accepted = any(weakest >= score and margin >= lead for score, lead in limits)
    return best if accepted else None, weakest, margin


def printed_regions(knowledge: GameKnowledge) -> dict[str, dict[str, tuple[str, str]]]:
    """Printed name -> map name -> (super region, region)."""
    labels: dict[str, dict[str, tuple[str, str]]] = {}
    for game_map in knowledge.maps:
        for callout in game_map.callouts:
            region, super_region = callout.names[LANGUAGE]
            in_maps = labels.setdefault(f"{super_region} {region}", {})
            if game_map.name in in_maps:
                raise ValueError(f"{game_map.name} prints one name for two regions")
            in_maps[game_map.name] = (callout.super_region, callout.region)
    return labels


class LocationLabelReader:
    """The region name above the minimap, for one map or, without one, for all maps."""

    def __init__(self, knowledge: GameKnowledge | None = None) -> None:
        knowledge = knowledge or load_game_knowledge()
        self.words = _load_words("location", knowledge.game_version)
        self.labels = printed_regions(knowledge)
        self.maps = tuple(game_map.name for game_map in knowledge.maps)

    def read(self, image: ImageU8, map_name: str | None = None) -> LocationReading:
        """``image`` is a full frame or the ``LOCATION_ROI`` crop."""
        texts = [text for text, maps in self.labels.items()
                 if map_name is None or map_name in maps]
        if not texts:
            raise ValueError(f"Unknown map: {map_name}")
        matches = _Matches(image, LOCATION_ROI, self.words)
        scores, weights = {}, {}
        for text in texts:
            first, second = text.split(" ", 1)
            a, b = self.words[first].advance, self.words[second].advance
            x = LOCATION_CENTER_X - (a + WORD_GAP + b) / 2
            scores[text] = (matches.at(first, x, LOCATION_Y),
                            matches.at(second, x + a + WORD_GAP, LOCATION_Y))
            weights[text] = (a, b)
        limits = ((MIN_LOCATION_SCORE, MIN_MARGIN),
                  (SHARP_LOCATION_SCORE, SHARP_LOCATION_MARGIN))
        read, score, margin = _decide(scores, weights, limits)
        if read is None:
            by_map = {}
            if map_name is None and score >= MIN_LOCATION_SCORE:
                for one in self.maps:
                    own = {t: s for t, s in scores.items() if one in self.labels[t]}
                    if (clear := _decide(own, weights, limits)[0]) is not None:
                        by_map[one] = clear
            return LocationReading(None, None, score, margin, by_map=by_map)
        in_maps = self.labels[read]
        meanings = {in_maps[map_name]} if map_name else set(in_maps.values())
        super_region, region = meanings.pop() if len(meanings) == 1 else (None, None)
        name = None if region is None else f"{super_region} {region}"
        return LocationReading(read, name, score, margin, region, super_region,
                               tuple(in_maps))


class WeaponLabelReader:
    """The name under the highlighted weapon of the inventory, and its slot."""

    def __init__(self, knowledge: GameKnowledge | None = None) -> None:
        knowledge = knowledge or load_game_knowledge()
        self.words = _load_words("weapon", knowledge.game_version)
        self.names = {weapon.names[LANGUAGE]: weapon.name for weapon in knowledge.weapons}
        self.slots = {
            weapon.names[LANGUAGE]: {"Sidearm": "sidearm", "Melee": "melee"}.get(
                weapon.category, "primary") for weapon in knowledge.weapons}

    def read(self, image: ImageU8) -> WeaponReading:
        """``image`` is a full frame or the ``WEAPON_ROI`` crop. A name counts only in
        its own slot's row, so a sidearm's name in the primary row is not read."""
        matches = _Matches(image, WEAPON_ROI, self.words)
        scores = {text: (matches.at(text, WEAPON_RIGHT_X - self.words[text].advance,
                                    WEAPON_ROWS[slot], WEAPON_SHIFT_X, WEAPON_RISE),)
                  for text, slot in self.slots.items()}
        read, score, margin = _decide(
            scores, dict.fromkeys(scores, (1.0,)), ((MIN_WEAPON_SCORE, MIN_MARGIN),))
        if read is None:
            return WeaponReading(None, None, score, margin)
        return WeaponReading(read, self.names[read], score, margin, self.slots[read])


def location_record(place: LocationReading) -> dict[str, Any]:
    """One row's ``location`` in the per-second readings."""
    return {"text": place.text, "name": place.name, "maps": list(place.maps),
            "by_map": dict(place.by_map),
            "score": round(place.score, 3), "margin": round(place.margin, 3)}


class LabelReaders:
    """``extract_second_features.py --labels-only``: both names, no followers needed."""

    followers = 0

    def __init__(self) -> None:
        self.location, self.weapon = LocationLabelReader(), WeaponLabelReader()

    def read(self, frame: ImageU8, after: list[ImageU8]) -> dict[str, Any]:
        place, weapon = self.location.read(frame), self.weapon.read(frame)
        return {
            "location": location_record(place),
            "weapon": {"text": weapon.text, "name": weapon.name, "slot": weapon.slot,
                       "score": round(weapon.score, 3), "margin": round(weapon.margin, 3)},
            "label_reader": READER_VERSION,
        }


def common_maps(readings: Iterable[LocationReading]) -> tuple[str, ...]:
    """The maps that print every region name read, in alphabetical order.

    The names seen over a match narrow its map down without looking at the minimap. An
    empty result means that the readings contradict each other (or that none was read).
    """
    seen = [set(reading.maps) for reading in readings if reading.text is not None]
    return tuple(sorted(set.intersection(*seen))) if seen else ()
