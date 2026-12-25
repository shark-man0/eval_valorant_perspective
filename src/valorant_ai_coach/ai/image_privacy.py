"""Copies of the evidence images for the remote AI, with the names of people hidden.

The images kept locally do not change. What a judgement needs stays in the copy: in the
kill feed the portraits, team colours, weapon and the local player's frame, in the combat
report the damage, and the minimap, HP, ammo and abilities.

Hidden (positions are the game's at 1920x1080, scaled to the image):

* the kill feed: everything between the two portraits except the weapon and its icons;
* the combat report: the killer's name and the names under the weapons;
* the buy menu and the scoreboard: the players' names;
* the lower left: chat, voice, the spectated player's name;
* the Discord overlay at its default place: voice members and the notification;
* any other line of small white text outside the game's own text, such as the names over
  teammates' heads and on their cards in the buy phase.

This lowers what leaves the computer; it does not make an image anonymous. Text is found
by its shape, so a name that is faint, coloured or over a white background can stay, and an
overlay somewhere else is only covered when it is small white text.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

# Part of the cache keys: change it whenever the hidden areas change.
IMAGE_PRIVACY_VERSION = "names_hidden_v1"
IMAGE_PRIVACY_NOTE = (
    "画像のプレイヤー名、チャット、通話の表示は、送る前に隠してある。無地の四角や帯は隠した跡で、"
    "ゲーム内の物や遮蔽物ではない。キルの表示では、両端の顔、色（緑は味方、赤は敵）、武器、"
    "本人を示す黄色い枠から、誰が誰を倒したかを読む。"
)

Image = NDArray[np.uint8]
Box = tuple[int, int, int, int]  # x0, y0, x1, y1

_WIDTH, _HEIGHT = 1920, 1080
_ASPECT_TOLERANCE = 0.01
_JPEG_QUALITY = 92
_FILL = (96, 96, 96)

# Kill feed: entries end at the same right edge and follow at a fixed pitch.
_FEED_LEFT, _FEED_TOP, _FEED_ROWS, _FEED_PITCH, _FEED_HEIGHT = 1200, 96, 6, 39.6, 34
_FEED_VICTIM_PORTRAIT = 1842
_FEED_PRESENT = (1740, 1815)  # inside the victim's name, whatever its length
_FEED_KILLER_PORTRAIT = 50  # at least
_FEED_BOUNDARY = (1560, 1826)  # where the killer's colour can meet the victim's
_FEED_BOUNDARY_LEAST = 0.75
_FEED_WEAPON_REACH, _FEED_NAME_REACH = 230, 200

_REPORT = (1510, 325, 1900, 760)
_REPORT_NAMES = (1590, 1800)  # columns of the names; the damage stands on both sides
_REPORT_BANNER_NAME = (1512, 1800)

_BUY_CARD_TOPS = (120, 368, 511, 654, 797)
_BUY_NAME = (126, 5, 382, 36)  # relative to the card's top

_VOICE_TOP, _VOICE_PITCH, _VOICE_ROWS = 82, 38, 9
_VOICE_LABEL_X = 78
_VOICE_LABEL_MAX_X = 262
_VOICE_AVATAR = (30, 64)
_TOAST = (8, 8, 312, 100)
_TOAST_BGR = (53, 48, 47)

_LOWER_LEFT = (0, 660, 520, 1050)
_CHAT_TOP = 885
_SPECTATE_HINT = (100, 853, 280, 880)  # "switch player": the game's own text
_BUY_PHASE_WORDS = (770, 178, 1150, 238)
_SCOREBOARD = (572, 312, 1348, 760)
_SCOREBOARD_LINES = (338, 739)  # under the headings and under the last player
_SCOREBOARD_NAMES = ((640, 342, 838, 509), (640, 570, 838, 738))
_BIG_MAP = (530, 160, 1375, 860)
_BIG_MAP_GREY = 118

# The game's own text and icons, where white text is not a person's name.
_GAME_TEXT: tuple[Box, ...] = (
    (395, 0, 1530, 128),  # scores and portraits
    (0, 0, 480, 510),  # place name and minimap
    (500, 930, 1440, 1080),  # HP, abilities, ammo
    (1650, 960, 1920, 1080),  # credits
    (1735, 0, 1920, 45),  # spectator count
    (1735, 175, 1920, 285),  # frame rate
)
# These only where a teammate's card cannot stand in front of or behind them.
_PHASE_BANNER: Box = (690, 105, 1230, 292)
_WEAPON_LIST: Box = (1650, 600, 1920, 960)
_ABILITIES: Box = (500, 850, 1440, 930)


class UnsendableImage(ValueError):
    """The names in an image cannot be hidden, so it must not leave the computer."""


def can_hide_names(data: bytes) -> bool:
    """Whether the image can be read and has the 16:9 shape the positions are made for."""
    try:
        _decode(data)
    except UnsendableImage:
        return False
    return True


def remote_images(
    encoded: Sequence[bytes],
    check_cancel: Callable[[], None] = lambda: None,
) -> list[bytes]:
    """JPEG copies without names of the images of one Round, in order."""
    copies: list[bytes] = []
    for hidden in hide_names([_decode(data) for data in encoded], check_cancel):
        written, data = cv2.imencode(".jpg", hidden, [cv2.IMWRITE_JPEG_QUALITY, _JPEG_QUALITY])
        if not written:
            raise UnsendableImage("名前を隠した画像を書き出せません")
        copies.append(data.tobytes())
    return copies


class NameHidingTransport:
    """Semantic Vision's transport, given copies of the images without names.

    ``model`` is part of that adapter's cache key, so answers about other copies are not
    used again.
    """

    def __init__(self, transport: Any) -> None:
        self._transport = transport
        self.model = f"{transport.model}+{IMAGE_PRIVACY_VERSION}"

    def __call__(self, content: list[dict[str, Any]], schema: dict[str, Any]) -> dict[str, Any]:
        places = [i for i, part in enumerate(content) if part["type"] == "input_image"]
        copies = remote_images(
            [base64.b64decode(content[i]["image_url"].partition(",")[2]) for i in places]
        )
        sent = list(content)
        for place, data in zip(places, copies, strict=True):
            sent[place] = {**content[place], "image_url": data_url(data)}
        note = {
            "type": "input_text",
            "text": (
                "Names of people are hidden: plain rectangles and bars are not objects or cover."
            ),
        }
        result: dict[str, Any] = self._transport([*sent[:1], note, *sent[1:]], schema)
        return result


def data_url(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")


def _decode(data: bytes) -> Image:
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
    if image is None:
        raise UnsendableImage("画像を読めません")
    height, width = image.shape[:2]
    if abs(width / height / (_WIDTH / _HEIGHT) - 1) > _ASPECT_TOLERANCE:
        raise UnsendableImage("縦横比が16:9ではありません")
    return np.asarray(image, np.uint8)


def hide_names(
    images: Sequence[Image],
    check_cancel: Callable[[], None] = lambda: None,
) -> list[Image]:
    """Copies of 16:9 BGR images of one Round with the names hidden.

    They are read together because the Discord overlay stays in place while its faint labels
    can be too weak to find in a single image.
    """
    full = [_full_size(image) for image in images]
    voice = _voice_rows(full)
    copies = []
    for image, view in zip(images, full, strict=True):
        check_cancel()
        copies.append(_hide(image, view, voice))
    return copies


def _full_size(image: Image) -> Image:
    if image.shape[:2] == (_HEIGHT, _WIDTH):
        return image
    return np.asarray(cv2.resize(image, (_WIDTH, _HEIGHT), interpolation=cv2.INTER_CUBIC), np.uint8)


def _hide(image: Image, view: Image, voice: Sequence[Box]) -> Image:
    result = image.copy()
    buy_menu = _is_buy_menu(view)
    for label in voice:
        _hide_voice_label(result, view, label)
    if np.all(np.abs(_part(view, _TOAST).astype(int) - _TOAST_BGR) <= 2, axis=2).mean() > 0.3:
        _fill(result, _TOAST)
    if buy_menu:
        for top in _BUY_CARD_TOPS:
            x0, y0, x1, y1 = _BUY_NAME
            _fill(result, (x0, top + y0, x1, top + y1))
        return result
    known = list(_GAME_TEXT)
    known.append((_FEED_LEFT, 90, _WIDTH, _FEED_TOP + _FEED_HEIGHT))
    feed, entries = _feed_names(view)
    known += [(_FEED_LEFT, y0 - 3, _WIDTH, y1 + 3) for y0, y1 in entries]
    if _is_big_map(view):
        known.append(_BIG_MAP)
    if _is_report(view):
        known.append(_REPORT)
        for box in _report_names(view):
            _fill(result, box)
    for box in _lower_left_lines(view):
        _fill(result, box)
    faint = _faint(view)
    glyphs = _glyphs(faint)
    lines = _text_lines(_white(view), strict=True)
    lines += _text_lines(faint, strict=True, short=False)
    lines = [_whole_line(line, glyphs) for line in lines]
    lines = [line for line in lines if not _is_hit_effect(view, line)]
    buy_phase, scoreboard = _is_buy_phase(view), _is_scoreboard(view)
    if buy_phase or scoreboard:
        # Teammates' cards float in the scene with coloured, faint names, and nobody aims.
        gray = np.asarray(cv2.cvtColor(view, cv2.COLOR_BGR2GRAY), np.uint8)
        for level in (gray, view[:, :, 1]):
            strokes = _strokes(level, 24) & (level > 70)
            level_glyphs = _glyphs(strokes)
            lines += [_whole_line(line, level_glyphs) for line in _text_lines(strokes)]
    if not buy_phase:
        known += [_WEAPON_LIST, _ABILITIES]
    if not scoreboard:
        known.append(_PHASE_BANNER)
    else:
        # The table's own text is pure white; fainter text shines through from behind it.
        lines = [
            line
            for line in lines
            if not _inside(line, _SCOREBOARD)
            or np.percentile(_part(view, line).min(axis=2), 97) < 200
        ]
        for box in _SCOREBOARD_NAMES:
            _fill(result, box)
    for box in lines:
        if not any(_inside(box, area) for area in known):
            _fill(result, _grown(box, 5))
    # Last: it keeps the team colours of the entries.
    for box, colour in feed:
        _fill(result, box, colour)
    return result


# --- text ---------------------------------------------------------------------------


def _strokes(gray: Image, contrast: int) -> NDArray[np.bool_]:
    """Pixels brighter than what is around them within the width of a stroke."""
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))
    around = cv2.morphologyEx(gray, cv2.MORPH_OPEN, kernel)
    return np.asarray(cv2.subtract(gray, around) > contrast, np.bool_)


def _white(view: Image) -> NDArray[np.bool_]:
    low, high = view.min(axis=2), view.max(axis=2)
    return np.asarray(_strokes(low, 45) & (low > 150) & (high - low < 65), np.bool_)


def _faint(view: Image) -> NDArray[np.bool_]:
    """White text that is fading, or whose edges are."""
    low, high = view.min(axis=2), view.max(axis=2)
    return np.asarray(_strokes(low, 26) & (low > 110) & (high - low < 95), np.bool_)


def _glyphs(strokes: NDArray[np.bool_]) -> list[Box]:
    count, _, stats, _ = cv2.connectedComponentsWithStats(strokes.astype(np.uint8), connectivity=8)
    return [
        (int(x), int(y), int(x + w), int(y + h))
        for x, y, w, h, area in stats[1:count]
        if 3 <= h <= 28 and w <= 44 and area >= 4
    ]


def _is_hit_effect(view: Image, line: Box) -> bool:
    """White sparks in the bright red of a hit, not letters."""
    area = _part(view, line)
    red = (area[:, :, 2] > 190) & (area[:, :, :2].max(axis=2) < 130)
    return bool(red.mean() > 0.15)


def _whole_line(line: Box, glyphs: Sequence[Box]) -> Box:
    """The line with the glyphs next to it: a wide gap or a weak letter can split a name."""
    x0, y0, x1, y1 = line
    reach = max(8, round(0.9 * (y1 - y0)))
    beside = sorted(g for g in glyphs if g[1] >= y0 - 4 and g[3] <= y1 + 4)
    for g in beside:
        if g[0] <= x1 + reach and g[2] > x1:
            x1 = g[2]
    for g in reversed(beside):
        if g[2] >= x0 - reach and g[0] < x0:
            x0 = g[0]
    return x0, y0, x1, y1


def _text_lines(
    strokes: NDArray[np.bool_],
    *,
    strict: bool = False,
    short: bool = True,
    rows: int = 1,
) -> list[Box]:
    """Lines of small text: glyphs of like height side by side.

    ``strict`` is for the scene, where covering an enemy or a weapon costs a judgement:
    most of the shapes must be as tall as the line, which edges and highlights are not.
    ``short`` also takes names of three letters, when they are clear enough. ``rows`` is
    how many rows of text may touch each other.
    """
    glyphs = _glyphs(strokes)
    marks = np.zeros(strokes.shape, np.uint8)
    for gx0, gy0, gx1, gy1 in glyphs:
        marks[gy0:gy1, gx0:gx1] = 1
    joined = cv2.morphologyEx(marks, cv2.MORPH_CLOSE, np.ones((1, 15), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(joined, connectivity=8)
    lines: list[Box] = []
    for x, y, w, h, _ in stats[1:count].tolist():
        if not (8 <= h <= 34 * rows and w * rows >= 2 * h):
            continue
        inside = [g for g in glyphs if x <= g[0] < x + w and y <= g[1] < y + h]
        tall = sum(g[3] - g[1] >= 0.45 * min(h, 30) for g in inside)
        if len(inside) < 3 or tall < 2:
            continue
        if strict and not (tall >= 4 and tall >= 0.45 * len(inside)):
            filled = strokes[y : y + h, x : x + w].mean()
            if not (short and tall >= 3 and tall >= 0.7 * len(inside) and filled >= 0.25):
                continue
        lines.append((x, y, x + w, y + h))
    return lines


def _lower_left_lines(view: Image) -> list[Box]:
    x0, y0, x1, y1 = _LOWER_LEFT
    part = _part(view, _LOWER_LEFT)
    gray = np.asarray(cv2.cvtColor(part, cv2.COLOR_BGR2GRAY), np.uint8)
    glyphs = _glyphs(_faint(part))
    found = _text_lines(_strokes(gray, 40) & (gray > 110), rows=3)
    # Lines of the background can run into the text; pure white leaves them out.
    found += [_whole_line(line, glyphs) for line in _text_lines(_white(part))]
    lines = [(x0 + a, y0 + b, x0 + c, y0 + d) for a, b, c, d in found]
    boxes = [
        _grown(line, 6)
        for line in lines
        if line[3] < _CHAT_TOP + 30 and not _inside(line, _SPECTATE_HINT)
    ]
    chat = [line for line in lines if line[3] >= _CHAT_TOP + 30]
    if chat:
        # Chat has words in several colours, and the end of a message can be too short to
        # be found: all of it goes, with one more row.
        boxes.append(
            (20, min(line[1] for line in chat) - 6, 480, max(line[3] for line in chat) + 24)
        )
    return boxes


# --- kill feed ------------------------------------------------------------------------


def _feed_names(
    view: Image,
) -> tuple[list[tuple[Box, tuple[int, int, int]]], list[tuple[int, int]]]:
    """The parts of each entry between the portraits that are not weapon or icon, and the
    top and bottom of the entries."""
    rows: list[tuple[int, int]] = []
    boxes: list[tuple[Box, tuple[int, int, int]]] = []
    area = (
        _FEED_LEFT,
        _FEED_TOP - 4,
        _FEED_VICTIM_PORTRAIT,
        _FEED_TOP + round(_FEED_ROWS * _FEED_PITCH),
    )
    gray = np.asarray(cv2.cvtColor(_part(view, area), cv2.COLOR_BGR2GRAY), np.uint8)
    strokes = _strokes(gray, 14) & (gray > 90)
    glyphs = _glyphs(strokes)
    lines = [
        (area[0] + x0 - 5, area[1] + y0 - 4, area[0] + x1 + 5, area[1] + y1 + 4)
        for x0, y0, x1, y1 in (
            _whole_line(line, glyphs) for line in _text_lines(strokes, strict=True)
        )
    ]
    for row in range(_FEED_ROWS):
        top = _FEED_TOP + round(row * _FEED_PITCH)
        band = view[top + 2 : top + _FEED_HEIGHT - 2, _FEED_LEFT:_FEED_VICTIM_PORTRAIT]
        y0, y1 = top + 4, top + _FEED_HEIGHT - 4  # the local player's frame stays
        hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
        hue, sat, val = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        ally = (hue >= 65) & (hue <= 100) & (sat > 35) & (val > 90)
        enemy = ((hue < 10) | (hue > 168)) & (sat > 35) & (val > 110)
        middle = _team_boundary(ally, enemy)
        if middle is not None:
            rows.append((top, top + _FEED_HEIGHT))
            kept = _weapon_start(band, middle)
            start = _killer_portrait_end(view, top, kept)
            for x0, x1, near in (
                (start, kept, slice(middle - 20, middle - 8)),
                (middle + 5, band.shape[1], slice(middle + 4, middle + 16)),
            ):
                box = (_FEED_LEFT + x0, y0, _FEED_LEFT + x1, y1)
                boxes.append((box, _median_colour(band[:, near], (ally | enemy)[:, near])))
            continue
        white = (sat < 90) & (val > 150)
        solid = (ally | enemy | white).mean(axis=0) >= 0.85
        full = (sat > 90) & (ally & (hue >= 74) & (hue <= 84) | enemy & ((hue < 4) | (hue > 173)))
        present = slice(_FEED_PRESENT[0] - _FEED_LEFT, _FEED_PRESENT[1] - _FEED_LEFT)
        if solid[present].mean() >= 0.8 and full[:, present].mean() >= 0.4:
            # An entry sliding in is one plain bar, with the start of a name before it.
            left = max(0, _run_start(solid) - 32)
            box = (_FEED_LEFT + left, y0, _FEED_VICTIM_PORTRAIT, y1)
            boxes.append((box, _median_colour(band[:, left:], (ally | enemy)[:, left:])))
            continue
        # Not an entry, or one fading away: only what still looks like text.
        for line in lines:
            if top <= (line[1] + line[3]) / 2 < top + _FEED_PITCH:
                blue, green, red = np.median(_part(view, line).reshape(-1, 3), axis=0)
                boxes.append((line, (int(blue), int(green), int(red))))
    return boxes, rows


def _run_start(solid: NDArray[np.bool_]) -> int:
    """Where the run of solid columns through the victim's name begins."""
    start, gap = _FEED_PRESENT[0] - _FEED_LEFT, 0
    for x in range(start, -1, -1):
        if solid[x]:
            start, gap = x, 0
        else:
            gap += 1
            if gap > 4:
                break
    return start


def _team_boundary(ally: NDArray[np.bool_], enemy: NDArray[np.bool_]) -> int | None:
    """The column where the killer's colour gives way to the victim's, None without an entry.

    Both colours are full there, whatever shows through the rest of the band.
    """
    score = ally.mean(axis=0) - enemy.mean(axis=0)
    total = np.concatenate(([0.0], np.cumsum(score)))
    first, last = (x - _FEED_LEFT for x in _FEED_BOUNDARY)
    best, found = _FEED_BOUNDARY_LEAST, None
    for x in range(first, last):
        left, right = (total[x - 8] - total[x - 20]) / 12, (total[x + 14] - total[x + 2]) / 12
        if left * right < 0 and min(abs(left), abs(right)) > best:
            best, found = min(abs(left), abs(right)), x
    if found is None:
        return None
    # The best place to cut: the most killer colour before it and victim colour after it.
    near = score[found - 20 : found + 20]
    side = np.sign(total[found - 8] - total[found - 20])
    return found - 20 + int(np.argmax(np.cumsum(near * side)))


def _weapon_start(band: Image, middle: int) -> int:
    """The left end of the weapon and its icons, which stand right before the boundary.

    Only shapes that text of this size cannot have are kept; at anything else it stops.
    """
    first = middle - _FEED_WEAPON_REACH
    white = (band[:, first:middle].min(axis=2) > 170).astype(np.uint8)
    count, _, stats, _ = cv2.connectedComponentsWithStats(white, connectivity=8)
    parts = sorted(
        (
            (int(x), int(x + w), int(y), int(y + h))
            for x, y, w, h, area in stats[1:count]
            if area >= 5
        ),
        key=lambda part: -part[1],
    )
    weapons = [p for p in parts if p[1] - p[0] >= 40 and p[3] - p[2] >= 12]
    if weapons:
        return first + max(0, weapons[0][0] - 3)
    groups: list[list[tuple[int, int, int, int]]] = []
    for part in parts:
        if groups and min(p[0] for p in groups[-1]) - part[1] < 6:
            groups[-1].append(part)
        else:
            groups.append([part])
    kept = middle
    for group in groups:
        x0, x1 = min(p[0] for p in group), max(p[1] for p in group)
        height = max(p[3] for p in group) - min(p[2] for p in group)
        if x0 >= _FEED_WEAPON_REACH - 14:
            continue  # the boundary's own edge
        if not (height >= 21 and 14 <= x1 - x0 <= 40):
            break
        kept = first + max(0, x0 - 3)
    return kept


def _killer_portrait_end(view: Image, top: int, kept: int) -> int:
    """The right end of the killer's portrait, from which the name runs to the weapon.

    Above and below the letters the band is smooth, while a portrait fills its height.
    """
    gray = cv2.cvtColor(view[:, _FEED_LEFT:_FEED_VICTIM_PORTRAIT], cv2.COLOR_BGR2GRAY)
    margins = np.concatenate((gray[top + 3 : top + 8], gray[top + 27 : top + 31])).astype(int)
    edges = np.zeros(margins.shape[1])
    edges[1:-1] = (np.abs(margins[:, 2:] - margins[:, :-2]) > 25).mean(axis=0)
    total = np.concatenate(([0.0], np.cumsum(edges)))
    width = _FEED_KILLER_PORTRAIT

    def contrast(x: int) -> float:
        portrait = (total[x] - total[x - width]) / width
        return float(portrait - (total[kept] - total[x]) / (kept - x))

    return max(range(max(width, kept - _FEED_NAME_REACH), kept - 14), key=contrast)


# --- panels ---------------------------------------------------------------------------


def _is_buy_menu(view: Image) -> bool:
    """The top lines of the players' cards at the left."""
    gray = cv2.cvtColor(view[:, 40:125], cv2.COLOR_BGR2GRAY).astype(int)
    lines = sum(
        bool(gray[top - 1 : top + 2].max(axis=0).mean() - gray[top - 5].mean() > 40)
        for top in _BUY_CARD_TOPS
    )
    return lines >= 3


def _is_buy_phase(view: Image) -> bool:
    """The large words of the buy phase; those of a Round's end are shorter."""
    x0, y0, x1, y1 = _BUY_PHASE_WORDS
    letters = view[y0:y1, x0:x1].min(axis=2) > 190
    return bool(letters[:, :80].mean() > 0.12 and letters[:, -80:].mean() > 0.12)


def _is_scoreboard(view: Image) -> bool:
    """The two thin lines across the table."""
    x0, _, x1, _ = _SCOREBOARD
    gray = cv2.cvtColor(view[:, x0 + 4 : x1 - 4], cv2.COLOR_BGR2GRAY).astype(int)
    return all(
        bool((gray[y - 2 : y + 3].max(axis=0) - gray[y - 6 : y - 3].max(axis=0) > 12).mean() > 0.8)
        for y in _SCOREBOARD_LINES
    )


def _is_big_map(view: Image) -> bool:
    area = _part(view, _BIG_MAP)[::2, ::2].astype(int)
    grey = (area.max(axis=2) - area.min(axis=2) < 8) & (
        np.abs(area.mean(axis=2) - _BIG_MAP_GREY) < 6
    )
    return bool(grey.mean() > 0.12)


def _is_report(view: Image) -> bool:
    x0, _, x1, _ = _REPORT
    gray = cv2.cvtColor(view[420:740], cv2.COLOR_BGR2GRAY).astype(np.float32) + 8
    left = gray[:, x0 - 8 : x0 - 2].mean(axis=1) / gray[:, x0 + 3 : x0 + 9].mean(axis=1)
    right = gray[:, x1 + 3 : x1 + 9].mean(axis=1) / gray[:, x1 - 8 : x1 - 2].mean(axis=1)
    edge = ((left > 1.2).mean() + (right > 1.2).mean()) / 2
    return bool(edge > 0.4 or _report_banner(view) is not None)


def _report_banner(view: Image) -> tuple[int, int] | None:
    """Top and bottom of the killer's name strip, which has the team's colour."""
    x0, y0, x1, y1 = _REPORT
    hsv = cv2.cvtColor(view[y0:y1, x0 + 90 : x1 - 60], cv2.COLOR_BGR2HSV)
    hue, sat, val = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    team = (((hue < 8) | (hue > 170)) | ((hue >= 70) & (hue <= 100))) & (sat > 100) & (val > 130)
    rows = np.flatnonzero(team.mean(axis=1) > 0.85)
    if not 14 <= rows.size <= 40 or rows[-1] - rows[0] > 40:
        return None
    return y0 + int(rows[0]), y0 + int(rows[-1]) + 1


def _report_names(view: Image) -> list[Box]:
    boxes: list[Box] = []
    banner = _report_banner(view)
    if banner is not None:
        boxes.append((_REPORT_BANNER_NAME[0], banner[0], _REPORT_BANNER_NAME[1], banner[1]))
    x0, x1 = _REPORT_NAMES
    y0, y1 = _REPORT[1], _REPORT[3]
    gray = np.asarray(cv2.cvtColor(view[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY), np.uint8)
    for a, b, c, d in _text_lines(_strokes(gray, 28)):
        line = (x0 + a, y0 + b, x0 + c, y0 + d)
        # The killer's card picture stands over the strip; it shows no name.
        if banner is None or not (banner[0] - 90 < line[1] < banner[0]):
            boxes.append(_grown(line, 6))
    return boxes


# --- Discord --------------------------------------------------------------------------


def _voice_rows(views: Sequence[Image]) -> list[Box]:
    """The labels of the voice members, found by their dark box in enough of the images."""
    if not views:
        return []
    height = _VOICE_TOP + _VOICE_ROWS * _VOICE_PITCH
    grays = (
        np.stack([cv2.cvtColor(view[:height, :300], cv2.COLOR_BGR2GRAY) for view in views]).astype(
            np.float32
        )
        + 8
    )
    ends: dict[int, int] = {}
    for row in range(_VOICE_ROWS):
        y, x = _VOICE_TOP + row * _VOICE_PITCH, _VOICE_LABEL_X

        def darker(outside: NDArray[Any], inside: NDArray[Any]) -> NDArray[np.bool_]:
            ratio = outside.mean(axis=(1, 2)) / inside.mean(axis=(1, 2))
            return np.asarray(ratio > 1.18, np.bool_)

        left = darker(
            grays[:, y - 7 : y + 8, x - 6 : x - 2], grays[:, y - 7 : y + 8, x + 1 : x + 5]
        )
        top = darker(
            grays[:, y - 14 : y - 11, x + 3 : x + 34], grays[:, y - 9 : y - 7, x + 3 : x + 34]
        )
        below = darker(
            grays[:, y + 12 : y + 15, x + 3 : x + 34], grays[:, y + 7 : y + 9, x + 3 : x + 34]
        )
        seen = left & (top | below)
        spoken = np.array([_is_voice_text(view, y) for view in views])
        if seen.mean() < 0.3 and not spoken.any():
            continue
        # The label ends where most of the images turn brighter again. The minimap has such
        # edges too, so the last one counts.
        end = x + 40
        strip = grays[seen, y - 7 : y + 8].mean(axis=1)
        for column in range(x + 24, _VOICE_LABEL_MAX_X - 4) if seen.any() else ():
            ratio = strip[:, column + 2 : column + 5].mean(axis=1) / strip[
                :, column - 4 : column - 1
            ].mean(axis=1)
            if np.median(ratio) > 1.18:
                end = column + 3
        ends[row] = end if seen.mean() >= 0.3 else _VOICE_LABEL_MAX_X
    # Members are listed without a gap from the first place on; the first one can be missed.
    # What stands further down alone is an edge of the minimap.
    last = 0 if 0 in ends else 1
    if last not in ends:
        return []
    while last + 1 in ends:
        last += 1
    return [
        (
            _VOICE_LABEL_X - 2,
            _VOICE_TOP + row * _VOICE_PITCH - 12,
            ends.get(row, _VOICE_LABEL_MAX_X),
            _VOICE_TOP + row * _VOICE_PITCH + 12,
        )
        for row in range(last + 1)
    ]


def _is_voice_text(view: Image, y: int) -> bool:
    """The name of a member who is speaking: white on a dark box, beside the picture."""
    area = view[y - 9 : y + 10, _VOICE_LABEL_X + 1 : _VOICE_LABEL_X + 40]
    low = area.min(axis=2)
    text = np.flatnonzero((low > 160).any(axis=0))
    return bool(
        np.median(area.max(axis=2)) < 60
        and text.size >= 10
        and text[0] <= 9
        and (low[1:3].max() < 110)
        and (low[-2:].max() < 110)
    )


def _hide_voice_label(result: Image, view: Image, label: Box) -> None:
    x0, y0, x1, y1 = label
    _fill(result, (_VOICE_AVATAR[0], y0 - 5, _VOICE_AVATAR[1], y1 + 5))
    gray = cv2.cvtColor(_part(view, label), cv2.COLOR_BGR2GRAY)
    if np.median(gray[:, :40]) < 70 and np.percentile(gray[:, :40], 95) > 140:
        # Speaking: a dark box, as wide as the name.
        dark = view[y0 + 3 : y0 + 5, x0 + 4 : _VOICE_LABEL_MAX_X].max(axis=(0, 2)) < 70
        width = int(np.argmin(dark)) if not dark.all() else dark.size
        _fill(result, (x0, y0, x0 + max(width + 8, 42), y1))
        return
    # A member who is not speaking is drawn faintly over the minimap. Smoothing over the
    # height of a letter takes the thin strokes away and leaves the map and its markers.
    box = _scaled(label, result)
    size = max(3, round(13 * result.shape[0] / _HEIGHT)) | 1
    x0, y0, x1, y1 = box
    pad = size
    area = result[max(0, y0 - pad) : y1 + pad, max(0, x0 - pad) : x1 + pad]
    smooth = cv2.medianBlur(area, size)
    top, left = y0 - max(0, y0 - pad), x0 - max(0, x0 - pad)
    result[y0:y1, x0:x1] = smooth[top : top + y1 - y0, left : left + x1 - x0]


# --- boxes ----------------------------------------------------------------------------


def _part(view: Image, box: Box) -> Image:
    x0, y0, x1, y1 = box
    return view[y0:y1, x0:x1]


def _inside(box: Box, area: Box) -> bool:
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return area[0] <= x <= area[2] and area[1] <= y <= area[3]


def _grown(box: Box, margin: int) -> Box:
    return box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin


def _median_colour(band: Image, team: NDArray[np.bool_]) -> tuple[int, int, int]:
    pixels = band[team] if team.any() else band.reshape(-1, 3)
    blue, green, red = (int(value) for value in np.median(pixels, axis=0))
    return blue, green, red


def _scaled(box: Box, image: Image) -> Box:
    height, width = image.shape[:2]
    fx, fy = width / _WIDTH, height / _HEIGHT
    return (
        max(0, int(np.floor(box[0] * fx))),
        max(0, int(np.floor(box[1] * fy))),
        min(width, int(np.ceil(box[2] * fx))),
        min(height, int(np.ceil(box[3] * fy))),
    )


def _fill(image: Image, box: Box, colour: tuple[int, int, int] = _FILL) -> None:
    x0, y0, x1, y1 = _scaled(box, image)
    image[y0:y1, x0:x1] = colour
