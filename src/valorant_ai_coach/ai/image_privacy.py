"""Copies of the evidence images for the remote AI, with the names of people hidden.

The images kept locally do not change. What a judgement needs stays in the copy: in the
kill feed the portraits, team colours, weapon and the local player's frame, in the combat
report the damage, and the minimap, HP, ammo and abilities.

Hidden (positions are the game's at 1920x1080, scaled to the image):

* the kill feed: everything between the two portraits except the weapon and its icons; in an
  entry that is almost gone, the weapon too;
* the combat report: the killer's name and the names under the weapons;
* the buy menu, the scoreboard and the page about an agent: the players' names;
* the lower left: chat, voice, the spectated player's name;
* the Discord overlay at its default place: voice members with their tags, and the notification;
* behind the minimap, in the buy phase and with the scoreboard: the light green letters of
  names on cards; the floor, lines and markers of the map stay, and with them the letters that
  touch a marker;
* any other line of small white text outside the game's own text, such as the names over
  teammates' heads;
* in the buy phase and behind the scoreboard: faint and light green text, and the row of the
  name on teammates' cards, found from the thin lines of the card. This also covers a little
  of the scene, but only while nobody fights.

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
IMAGE_PRIVACY_VERSION = "names_hidden_v4"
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
_FEED_WEAPON = 90  # a pistol with its icon
_FEED_LONGEST = 1400  # the left end of an entry with two long names
_FEED_RING = (18, 23)  # radius of the white ring between the names of a revival

_REPORT = (1510, 325, 1900, 760)
_REPORT_NAMES = (1590, 1800)  # columns of the names; the damage stands on both sides
_REPORT_NAME_CENTRE = 1729.5  # every name under a weapon is centred here
_REPORT_NAME_SPAN = (1669, 1790)  # between the portrait and the figure: the longest name
_REPORT_BANNER_NAME = (1512, 1800)
_REPORT_BANNER_HEIGHT = 24

_BUY_CARD_TOPS = (120, 368, 511, 654, 797)
_BUY_NAME = (126, 5, 382, 36)  # relative to the card's top

_VOICE_TOP, _VOICE_PITCH, _VOICE_ROWS = 82, 38, 9
_VOICE_LABEL_X = 78
_VOICE_LABEL_MAX_X = 262
_VOICE_FAR_X = 292  # no faint label with its tag goes further
_VOICE_BOX_MAX_X = 420  # of a speaking member, whose name and tag stand on a dark box
_VOICE_TAG_GAP = 26  # between the name and the tag
_VOICE_AVATAR = (30, 64)
_TOAST = (8, 8, 312, 100)
# The page about an agent: a dark sheet, the agent's large name and below it the player's.
_AGENT_PAGE_PLAIN: tuple[Box, ...] = ((480, 4, 780, 125), (1140, 4, 1440, 125))
_AGENT_PAGE_TITLE = (780, 25, 1140, 90)
_AGENT_PAGE_NAME = (700, 92, 1220, 128)
_TOAST_BGR = (53, 48, 47)
_TOAST_BOX = (10, 10, 310, 77)  # with a message of one line

_LOWER_LEFT = (0, 660, 520, 1050)
_CHAT_TOP = 885
_CHAT_LEFT = (34, 46)  # where every message begins
_SPECTATE_HINT = (100, 853, 280, 880)  # "switch player": the game's own text
_PHASE_PANEL = (738, 136, 1182, 280)
_BUY_PHASE_WORDS = (770, 178, 1150, 238)
_SCOREBOARD = (572, 312, 1348, 760)
_SCOREBOARD_LINES = (338, 739)  # under the headings and under the last player
_SCOREBOARD_NAMES = ((640, 342, 838, 509), (640, 570, 838, 738))
# The marks of won and lost Rounds: names behind them are too broken up to be found.
_SCOREBOARD_ROUNDS = (652, 512, 1345, 568)
# Beside the names: the numbers and weapons, which stay readable over a smoothed scene.
_SCOREBOARD_CELLS = ((838, 340, 1348, 510), (838, 569, 1348, 738))
_SCOREBOARD_PORTRAITS = (530, 335, 650, 745)  # with the marks beside them
_BIG_MAP = (530, 160, 1375, 860)
_RING_LEAST = 10  # of 24 points: another marker or the map can hide more than half of a ring
_RING_CLEAR = 12
_BIG_MAP_GREY = 118

# A teammate's card in the buy phase: a portrait, and beside it the row of the name over
# the row of the weapons. Thin lines run along the top, between the rows, and the bottom.
_CARD_ROW, _CARD_WIDTH = 32, 260
_CARD_LINE_LEAST = 48  # the report or the banner can cover the rest

_SCORES_AND_BELOW: Box = (395, 0, 1530, 128)  # with the portraits and the spike's icon
_MINIMAP: Box = (0, 40, 480, 510)
_PLACE_AND_MINIMAP: Box = (0, 0, 480, 510)
_TOP_TEXT: tuple[Box, ...] = ((60, 12, 440, 48), (900, 25, 1020, 75))  # place, time
_SCORES: Box = (395, 0, 1530, 80)
_LOWER_HUD: Box = (500, 930, 1440, 1080)  # HP, abilities, ammo
_CROSSHAIR: Box = (946, 526, 974, 554)
_AIM: Box = (922, 502, 998, 578)  # around the crosshair
_FRAME_RATE: Box = (1735, 175, 1920, 285)
# The game's own text and icons, where white text is not a person's name.
_GAME_TEXT: tuple[Box, ...] = (
    _SCORES_AND_BELOW,
    _PLACE_AND_MINIMAP,
    _LOWER_HUD,
    (1650, 960, 1920, 1080),  # credits
    (1735, 0, 1920, 45),  # spectator count
    _FRAME_RATE,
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
    voice = [_with_speakers(label, full) for label in _voice_rows(full)]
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
    drawn = _map_pixels(view) if voice and not buy_menu else None
    for label in voice:
        _hide_voice_label(result, view, label, whole=buy_menu)
        if drawn is not None:
            own, markers, players = drawn
            _hide_voice_rest(result, label, own | markers)
            if not _is_speaking(view, label):
                _keep_players(result, image, label, players)
    if _is_toast(view):
        _fill(result, _TOAST)
    if buy_menu:
        for top in _BUY_CARD_TOPS:
            x0, y0, x1, y1 = _BUY_NAME
            _fill(result, (x0, top + y0, x1, top + y1))
        return result
    if _is_agent_page(view):
        _fill(result, _AGENT_PAGE_NAME, _median_colour(_part(view, _AGENT_PAGE_NAME)))
    known = list(_GAME_TEXT)
    known.append((_FEED_LEFT, 90, _WIDTH, _FEED_TOP + _FEED_HEIGHT))
    feed, entries, fading = _feed_names(view)
    for y0, y1 in fading:
        _smooth(result, view, (_FEED_LONGEST, y0, _FEED_VICTIM_PORTRAIT, y1))
    if entries and _FEED_TOP + 10 < min(entries)[0] < _FEED_TOP + 1.5 * _FEED_PITCH:
        # The first entry fades away before the others move up: its colours are too weak to
        # tell the names from the weapon, so all of its strokes go.
        first = (_FEED_LONGEST, _FEED_TOP, _FEED_VICTIM_PORTRAIT, _FEED_TOP + _FEED_HEIGHT)
        gray = np.asarray(cv2.cvtColor(_part(view, first), cv2.COLOR_BGR2GRAY), np.uint8)
        # Lines of the scene can join the letters at one contrast and not at the other.
        if any(_text_lines(_strokes(gray, contrast), strict=True) for contrast in (10, 20)):
            _smooth(result, view, first)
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
    minimap = _part(result, _scaled(_MINIMAP, result)).copy()
    crosshair = _part(result, _scaled(_CROSSHAIR, result)).copy()
    # The kills and the damage stand in front of the cards.
    in_front = [(_FEED_LEFT, y0, _WIDTH, y1) for y0, y1 in entries]
    report: list[Box] = []
    if _is_report(view):
        left, top, right, bottom = _shown_report(view)
        report = [(left + 10, top + 16, right, bottom)]  # its place has a margin
        in_front += report
    if scoreboard:
        # The table's own text is pure white. A name can end outside the table.
        lines = [part for line in lines for part in _beside_scoreboard(line)]
    if buy_phase or scoreboard:
        # Nobody aims now, so covering a little of the scene costs nothing.
        rows = _card_rows(view)
        for name in _card_names(view, rows, scoreboard=scoreboard):
            if _overlap(name, _AIM) and not any(_overlap(name, row) for row in rows):
                continue  # rather a sign of the scene than a card without its frame
            for box in _beside(name, in_front):
                _fill(result, box)
        faint_lines = _faint_lines(view, scoreboard=scoreboard)
        if scoreboard:
            _smooth_scoreboard(result, view)
            faint_lines = [
                line
                for line in faint_lines
                if not any(_inside(line, cells) for cells in _SCOREBOARD_CELLS)
            ]
        lines += faint_lines
    else:
        for box in _late_card_names(view):
            _fill(result, box)
    if buy_phase and not scoreboard and not _is_big_map(view):
        lines = _crossed_names(view, lines)
    if not buy_phase:
        known += [_WEAPON_LIST, _ABILITIES]
    if not scoreboard:
        known.append(_PHASE_BANNER)
    else:
        for box in (*_SCOREBOARD_NAMES, _SCOREBOARD_ROUNDS):
            _fill(result, box)
    for box in lines:
        if not any(_inside(box, area) for area in known):
            for part in _beside(_grown(box, 5), report):
                _fill(result, part)
    if buy_phase or scoreboard:
        _clear_minimap(result, minimap, rows, *(drawn or _map_pixels(view)))
        _part(result, _scaled(_CROSSHAIR, result))[:] = crosshair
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


def _low_high(view: Image) -> tuple[Image, Image]:
    """The weakest and the strongest colour of every pixel, much faster than along an axis."""
    blue, green, red = cv2.split(view)
    low = cv2.min(cv2.min(blue, green), red)
    high = cv2.max(cv2.max(blue, green), red)
    return np.asarray(low, np.uint8), np.asarray(high, np.uint8)


def _white(view: Image) -> NDArray[np.bool_]:
    low, high = _low_high(view)
    return np.asarray(_strokes(low, 45) & (low > 150) & (high - low < 65), np.bool_)


def _faint(view: Image) -> NDArray[np.bool_]:
    """White text that is fading, or whose edges are."""
    low, high = _low_high(view)
    return np.asarray(_strokes(low, 26) & (low > 110) & (high - low < 95), np.bool_)


def _glyphs(strokes: NDArray[np.bool_]) -> list[Box]:
    count, _, stats, _ = cv2.connectedComponentsWithStats(strokes.astype(np.uint8), connectivity=8)
    stats = stats[1:count]
    height = stats[:, 3]
    stats = stats[(height >= 3) & (height <= 28) & (stats[:, 2] <= 44) & (stats[:, 4] >= 4)]
    return [(x, y, x + w, y + h) for x, y, w, h, _ in stats.tolist()]


def _table_text(view: Image) -> NDArray[np.bool_]:
    """The scoreboard's own text: pure white, unlike what shines through from behind it."""
    x0, y0, x1, y1 = _SCOREBOARD
    table = np.zeros(view.shape[:2], np.uint8)
    table[y0:y1, x0:x1] = view[y0:y1, x0:x1].min(axis=2) >= 185
    return np.asarray(cv2.dilate(table, np.ones((9, 9), np.uint8)) > 0, np.bool_)


def _smooth_scoreboard(result: Image, view: Image) -> None:
    """Takes away what shines through beside the names, and keeps the table's own text."""
    for cells in _SCOREBOARD_CELLS:
        area = _part(view, cells)
        # White, or yellow in the player's own row.
        own = (area[:, :, 1:].min(axis=2) >= 175) & (area[:, :, 0] >= 90)
        # The rows of the dead are dark, with grey text.
        height = area.shape[0] / 5
        for row in range(5):
            band = slice(round(row * height), round((row + 1) * height))
            inside = own[band][5:-5]  # without the frame of the player's own row
            if np.median(area[band].max(axis=2)) < 75 and inside.mean() < 0.005:
                grey = np.ptp(area[band].astype(int), axis=2) < 45
                own[band] |= grey & (area[band].min(axis=2) >= 100)
        kept = cv2.dilate(own.astype(np.uint8), np.ones((5, 5), np.uint8))
        _smooth(result, view, cells, np.asarray(kept, np.uint8))


def _smooth(result: Image, view: Image, box: Box, kept: NDArray[np.uint8] | None = None) -> None:
    """Takes the strokes of letters away and leaves the larger shapes and colours."""
    area = _part(view, box)
    smooth = cv2.medianBlur(area, 17)
    if kept is not None:
        smooth = np.where(kept[:, :, None] > 0, area, smooth)
    x0, y0, x1, y1 = _scaled(box, result)
    place = result[y0:y1, x0:x1]
    if place.shape != area.shape:
        smooth = cv2.resize(smooth, (place.shape[1], place.shape[0]), interpolation=cv2.INTER_AREA)
    place[:] = smooth


def _beside_scoreboard(line: Box) -> list[Box]:
    x0, y0, x1, y1 = line
    left, top, right, bottom = _SCOREBOARD
    if not top <= (y0 + y1) / 2 <= bottom or x1 <= left or x0 >= right:
        return [line]
    return [part for part in ((x0, y0, left - 5, y1), (right + 5, y0, x1, y1)) if part[0] < part[2]]


def _faint_lines(view: Image, *, scoreboard: bool) -> list[Box]:
    """Faint text of any colour, on teammates' cards or behind the scoreboard."""
    ignored = _table_text(view) if scoreboard else np.zeros(view.shape[:2], np.bool_)
    lines: list[Box] = []
    for level in (np.asarray(cv2.cvtColor(view, cv2.COLOR_BGR2GRAY), np.uint8), view[:, :, 1]):
        strokes = _strokes(level, 24) & (level > 70) & ~ignored
        glyphs = _glyphs(strokes)
        lines += [_whole_line(line, glyphs) for line in _text_lines(strokes)]
    if scoreboard:
        lines = [line for line in lines if not _inside(line, _SCOREBOARD_PORTRAITS)]
    return lines


def _card_names(view: Image, rows: Sequence[Box], *, scoreboard: bool) -> list[Box]:
    """Names on teammates' cards, also where the cards stand over the minimap or the scores."""
    report = [_shown_report(view)] if _is_report(view) else []
    own_lines = [_LOWER_HUD, _FRAME_RATE, *report, *([_SCOREBOARD] if scoreboard else [])]
    names = []
    for row in rows:
        x0, y0, x1, y1 = row
        if any(_inside(row, area) for area in own_lines):
            continue
        # The minimap has many short lines of its own.
        if x1 - x0 < 80 and _inside(row, _MINIMAP):
            continue
        # The place and the time stay readable; a card there is hidden on both sides of them.
        parts = [row]
        for left, top, right, bottom in _TOP_TEXT:
            if y0 < bottom - 10 and y1 > top:
                parts = [
                    part
                    for px0, _, px1, _ in parts
                    for part in ((px0, y0, min(px1, left), y1), (max(px0, right), y0, px1, y1))
                    if part[0] < part[2]
                ]
        names += parts
    # A card can stand over the minimap, whose own green lines are not in a card's row.
    smaller = {_SCORES_AND_BELOW: _SCORES, _PLACE_AND_MINIMAP: _TOP_TEXT[0]}
    own_text = [smaller.get(area, area) for area in _GAME_TEXT] + report
    ignored = _table_text(view) if scoreboard else np.zeros(view.shape[:2], np.bool_)
    names += [
        _grown(line, 5)
        for line in _light_green_lines(view, ignored)
        if not any(_inside(line, area) for area in own_text)
        and (
            not _inside(line, _PLACE_AND_MINIMAP)
            or any(_inside(line, _grown(row, 6)) for row in rows)
        )
    ]
    # The report hides a card but for its upper part.
    lower = [(x0, y0 + 16, x1, y1) for x0, y0, x1, y1 in report]
    cells = [*_SCOREBOARD_CELLS, _SCOREBOARD_PORTRAITS] if scoreboard else []
    own_text = [*smaller.values(), *_GAME_TEXT[2:], _MINIMAP, _WEAPON_LIST, *lower, *cells]
    names += [
        _grown(line, 5)
        for line in _tinted_lines(view, *_tinted(view))
        if not any(_inside(line, area) for area in own_text)
    ]
    return names


def _late_card_names(view: Image) -> list[Box]:
    """Names on cards that are still there without the heading of the buy phase.

    The scene counts now, so only light green text that stands in a card's row.
    """
    rows = [row for row in _card_rows(view, whole=True) if row[2] - row[0] >= 80]
    if not rows:
        return []
    ignored = np.zeros(view.shape[:2], np.bool_)
    return [
        _grown(line, 5)
        for line in _light_green_lines(view, ignored)
        if any(_inside(line, _grown(row, 6)) for row in rows)
    ]


def _crossed_names(view: Image, lines: Sequence[Box]) -> list[Box]:
    """The lines of the buy phase with the white names that something crosses.

    Teammates stand close together then, so one name runs into another or into a marker. Only
    for the buy phase: with no enemy about, a bar too many costs nothing, but around the crosshair
    only the lines given stay.
    """
    white = _white(view)
    glyphs = _glyphs(white)
    found = [*lines, *_text_lines(white), *_text_lines(white, strict=True, rows=2)]
    whole = [_whole_line(line, glyphs, reach=1.4) for line in found]
    joined = [
        (one[0], min(one[1], other[1]), other[2], max(one[3], other[3]))
        for one in whole
        for other in whole
        if 0 < other[0] - one[2] < 3 * min(one[3] - one[1], other[3] - other[1])
        and abs(one[1] - other[1]) <= 4
        and abs(one[3] - other[3]) <= 4
    ]
    sure, guessed = whole[: len(lines)], whole[len(lines) :] + joined
    return sure + [box for box in guessed if not _overlap(box, _AIM)]


def _clear_minimap(
    result: Image,
    before: Image,
    rows: Sequence[Box],
    own: NDArray[np.bool_],
    markers: NDArray[np.bool_],
    _: NDArray[np.bool_],
) -> None:
    """Takes away the names on cards behind the minimap and keeps the map.

    The map is opaque, so a card is only seen beside its floor. ``before`` is the place of the
    minimap without the bars over the cards: the bars go from the floor, lines and markers, and
    from the gaps between them where no letters are. ``own`` is the map itself.
    """
    x0, y0, x1, y1 = _MINIMAP
    area = np.asarray(
        cv2.resize(before, (x1 - x0, y1 - y0), interpolation=cv2.INTER_CUBIC), np.uint8
    )
    smooth, letters = _tinted(area)
    lines = np.zeros(own.shape, np.bool_)
    # The weapons on a card are whiter than its name.
    weapons = cv2.dilate((area.min(axis=2) > 190).astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
    letters &= ~own & ~markers & ~weapons
    letters[: _SCORES[3] - y0, _SCORES[0] - x0 :] = False
    # A barrier has the floor all around it, a letter at most on one side.
    free = cv2.blur((~letters).astype(np.float32), (15, 15))
    letters &= cv2.blur(own.astype(np.float32), (15, 15)) < 0.6 * free
    found = _tinted_lines(area, smooth, letters)
    for line in _text_lines(letters):
        x, y, right, bottom = _whole_line(line, _glyphs(letters))
        blue, green, red = np.median(area[y:bottom, x:right][letters[y:bottom, x:right]], axis=0)
        if green - red >= 12 and blue - red >= 4:
            found.append((x, y, right, bottom))
    for left, top, right, bottom in found:
        lines[max(top - 5, 0) : bottom + 5, max(left - 16, 0) : right + 16] = True
    # A name of which the map leaves two letters is no line, but the card has its row.
    for rx0, ry0, rx1, ry1 in rows:
        lines[max(ry0 - y0, 0) : max(ry1 - y0, 0), max(rx0 - x0 - 100, 0) : rx1 - x0 + 100] = True
    # A card's row can reach over the map from its side, though no card is behind the map.
    text = (letters | (_white(area) & ~own)).astype(np.float32)
    beside = cv2.dilate(own.astype(np.uint8), np.ones((25, 25), np.uint8)) > 0
    free_gaps = beside & (cv2.blur(text, (61, 27)) < 0.02)
    letters &= lines
    letters = (cv2.dilate(letters.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0) & ~own
    place = _part(result, _scaled(_MINIMAP, result))
    size = (place.shape[1], place.shape[0])
    kept = cv2.resize((own | free_gaps).astype(np.uint8), size, interpolation=cv2.INTER_NEAREST) > 0
    gone = cv2.resize(letters.astype(np.float32), size, interpolation=cv2.INTER_AREA) > 0
    place[kept] = before[kept]
    # What is under a bar stays under it.
    gone &= ~kept & (place == before).all(axis=2)
    place[gone] = cv2.resize(smooth, size, interpolation=cv2.INTER_AREA)[gone]


def _map_pixels(view: Image) -> tuple[NDArray[np.bool_], NDArray[np.bool_], NDArray[np.bool_]]:
    """The minimap itself, its markers with what is around them, and the clearest players."""
    area = _part(view, _MINIMAP)
    near = _near_markers(area)
    own = _minimap_pixels(area, near)
    if own.mean() < 0.03:  # no minimap is shown, or nearly nothing of it
        return own, near, np.zeros_like(own)
    around, players = _round_markers(area, cv2.blur(own.astype(np.float32), (41, 41)) > 0.2)
    return own | around, near | around, players


def _tinted(area: Image) -> tuple[Image, NDArray[np.bool_]]:
    """The area without thin strokes, and the strokes that are greener than what is around them."""
    height, width = area.shape[:2]
    small = cv2.resize(area, (width // 2, height // 2), interpolation=cv2.INTER_AREA)
    smooth = np.asarray(cv2.resize(cv2.medianBlur(small, 9), (width, height)), np.uint8)
    green = cv2.subtract(area[:, :, 1], smooth[:, :, 1], dtype=cv2.CV_16S)
    red = cv2.subtract(area[:, :, 2], smooth[:, :, 2], dtype=cv2.CV_16S)
    return smooth, np.asarray((green > 5) & (green - red > 4), np.bool_)


def _tinted_lines(area: Image, smooth: Image, letters: NDArray[np.bool_]) -> list[Box]:
    """Lines of the light green names whose letters run into each other.

    What counts is the colour the letters add to what is behind them: green, some blue, and
    less red. Leaves add no blue, and white text adds as much red.
    """
    joined = cv2.morphologyEx(letters.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((1, 13), np.uint8))
    joined = cv2.morphologyEx(joined, cv2.MORPH_OPEN, np.ones((3, 9), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(joined, connectivity=8)
    lines: list[Box] = []
    for x, y, w, h, _ in stats[1:count].tolist():
        if not (8 <= h <= 26 and w >= max(24, 1.6 * h)):
            continue
        place = (slice(y, y + h), slice(x, x + w))
        inside = letters[place]
        if not 0.22 < inside.mean() < 0.75:
            continue
        pixels = area[place][inside].astype(np.int16)
        blue, green, red = np.median(pixels - smooth[place][inside], axis=0)
        if green < 10 or green - red < 9 or blue - red < 4:
            continue
        core = pixels[pixels[:, 1] >= np.percentile(pixels[:, 1], 60)].mean(axis=0)
        blue, green, red = core
        if green - red < 7 or blue - red < -10 or green - blue < 4 or green > 205:
            continue
        # Every row through letters crosses many strokes.
        rows = inside[h // 4 : 3 * h // 4].astype(np.int8)
        if (np.diff(rows, axis=1) == 1).sum(axis=1).mean() * h / w >= 0.8:
            lines.append((x, y, x + w, y + h))
    return lines


def _minimap_pixels(area: Image, markers: NDArray[np.bool_]) -> NDArray[np.bool_]:
    """The floor of the minimap with its lines and the markers on it."""
    low, high = area.min(axis=2), area.max(axis=2)
    grey = (high - low < 12) & (low >= 108) & (high <= 205)
    # Letters behind the map leave no room for a square this large between them.
    flat = cv2.morphologyEx(grey.astype(np.uint8), cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    plain = np.abs(area.astype(np.int16).mean(axis=2) - _BIG_MAP_GREY) <= 3
    count, labels, stats, _ = cv2.connectedComponentsWithStats(flat, connectivity=4)
    shares = np.bincount(
        np.asarray(labels.ravel(), np.int64), weights=plain.ravel(), minlength=count
    )
    floor = (stats[:, 4] >= 300) & (shares >= 0.3 * stats[:, 4])
    floor[0] = False
    if not floor.any():
        return np.zeros(grey.shape, np.bool_)
    # What a teammate sees is a lighter floor, piece by piece beside the plain one.
    for _ in range(3):
        beside = cv2.dilate(floor[labels].astype(np.uint8), np.ones((7, 7), np.uint8)) > 0
        floor[np.unique(labels[beside])] = True
        floor[0] = False
    own = floor[labels].astype(np.uint8)
    near = cv2.dilate(own, np.ones((9, 9), np.uint8)) > 0
    lines = near & (low > 140) & (high - low < 40)
    blue, green, red = (area[:, :, i].astype(np.int16) for i in range(3))
    olive = np.minimum(green, red) - blue
    site = (olive > 22) & (olive < 75) & (np.abs(green - red) < 14) & (green > 110)
    site_floor = cv2.morphologyEx(site.astype(np.uint8), cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    around = cv2.dilate(own, np.ones((25, 25), np.uint8)) > 0
    return np.asarray((own > 0) | lines | ((site_floor > 0) | markers) & around, np.bool_)


def _near_markers(area: Image) -> NDArray[np.bool_]:
    """The markers of the players, the spike, abilities and barriers, by colours no name has."""
    blue, green, red = (area[:, :, i].astype(np.int16) for i in range(3))
    strong = (
        (2 * green - blue - red > 90)
        | (np.minimum(green, red) - blue > 80)
        | (red - np.maximum(green, blue) > 70)
    )
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        strong.astype(np.uint8), connectivity=8
    )
    large = stats[:, 4] >= 12
    large[0] = False
    marked = large[labels]
    # The scene has these weaker colours too, but not in the size of a marker: enemies, the
    # crosses of the dead, and the black circles of the abilities with their white sign.
    white = area.min(axis=2) > 170
    for colour, least, sign in (
        (red - np.maximum(green, blue) > 45, 20, False),
        (blue - red > 60, 20, False),
        (area.max(axis=2) < 48, 60, True),
    ):
        count, labels, stats, _ = cv2.connectedComponentsWithStats(
            colour.astype(np.uint8), connectivity=8
        )
        for index, (x, y, w, h, size) in enumerate(stats[1:count].tolist(), start=1):
            if size < least or max(w, h) > 34 or min(w, h) < 6 or max(w, h) > 2.2 * min(w, h):
                continue
            place = (slice(y, y + h), slice(x, x + w))
            if sign and (min(w, h) < 14 or white[place].mean() < 0.06):
                continue
            marked[place] |= labels[place] == index
    round_shape = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (21, 21))
    markers = cv2.morphologyEx(marked.astype(np.uint8), cv2.MORPH_CLOSE, round_shape)
    return np.asarray(cv2.dilate(markers, round_shape) > 0, np.bool_)


def _round_markers(
    area: Image, floor_near: NDArray[np.bool_]
) -> tuple[NDArray[np.bool_], NDArray[np.bool_]]:
    """The markers by their shape: a coloured ring of a player, a black disc of an ability.

    The rings are often too pale to be known by their colour alone. The second result has only
    the players whose ring is seen well, with nothing around them.
    """
    soft = cv2.blur(area, (3, 3)).astype(np.int16)
    blue, green, red = cv2.split(soft)
    high, low = cv2.max(cv2.max(blue, green), red), cv2.min(cv2.min(blue, green), red)
    olive = np.minimum(green, red) - blue
    # The floor, also below a label of the overlay, and the sites.
    floor = (high - low < 14) & (low > 55) & (high < 235)
    floor |= (olive > 18) & (olive < 75) & (np.abs(green - red) < 14) & (green > 75)
    on_map = _on_circle(floor, 16) >= 8
    seen = np.zeros(floor.shape, np.uint8)
    for colour, least, possible in (
        (2 * green - blue - red, 38, None),
        (olive, 24, (np.abs(green - red) < 26) & (green > 70)),
        (red - np.maximum(green, blue), 45, None),
    ):
        level = colour.astype(np.float32)
        ring = (level > least) & (level > cv2.blur(level, (35, 35)) + 14)
        if possible is not None:
            ring &= possible
        outside = _on_circle(ring, 14)
        inside = cv2.blur(ring.astype(np.float32), (9, 9))
        # A portrait can have the colour of its ring too, but is not full of it like a badge.
        shape = on_map & ((inside < 0.5) | ((outside < 8) & (inside < 0.75))) & (outside < 14)
        points = np.maximum(_on_circle(ring, 9), _on_circle(ring, 10))
        seen = np.maximum(seen, np.where(shape, points, 0).astype(np.uint8))
    sign = (
        cv2.blur(
            (cv2.min(cv2.min(*cv2.split(area)[:2]), area[:, :, 2]) > 150).astype(np.float32),
            (13, 13),
        )
        > 0.06
    )
    dark = high < 70
    disc = np.maximum(_on_circle(dark, 7), _on_circle(dark, 10)) >= 15
    ability = sign & disc & (_on_circle(~dark, 14) >= 12)
    around = _discs(seen >= _RING_LEAST, 18) | _discs(ability, 14)
    # A dark box of the overlay in a colourful scene has such shapes too, but no floor.
    clear = floor_near & (seen >= _RING_CLEAR)
    # A teammate can cover most of the ring of an enemy, which is then dark red at best.
    amount = cv2.blur((red - np.maximum(green, blue)).astype(np.float32), (3, 3))
    covered = np.maximum(_on_circle(amount > 12, 9), _on_circle(amount > 12, 10)) >= 8
    players = _discs(clear | (covered & _discs(clear, 20)), 13)
    around |= players
    # The crosses of the dead, also several on top of each other.
    for colour, least in ((blue - red, 60), (red - np.maximum(green, blue), 45)):
        level = colour.astype(np.float32)
        cross = (level > least) & (level > cv2.blur(level, (45, 45)) + 25)
        count, labels, stats, _ = cv2.connectedComponentsWithStats(
            cross.astype(np.uint8), connectivity=8
        )
        size = stats[:, 4]
        small = (size >= 20) & (size <= 500) & (stats[:, 2:4].max(axis=1) <= 50)
        # The red badge of a voice row is wide and low.
        small &= stats[:, 2] <= 2.2 * stats[:, 3]
        small[0] = False
        beside_map = np.bincount(
            np.asarray(labels.ravel(), np.int64), weights=on_map.ravel(), minlength=count
        )
        small &= beside_map >= 0.5 * size
        crosses = small[labels].astype(np.uint8)
        around |= cv2.dilate(crosses, np.ones((9, 9), np.uint8)) > 0
        players |= floor_near & (cv2.dilate(crosses, np.ones((7, 7), np.uint8)) > 0)
    return around, players


def _on_circle(pixels: NDArray[np.bool_], radius: int) -> NDArray[np.uint8]:
    """For every place, how many of 24 points on the circle around it are set."""
    height, width = pixels.shape
    padded = cv2.copyMakeBorder(
        pixels.astype(np.uint8), radius, radius, radius, radius, cv2.BORDER_CONSTANT
    )
    count = np.zeros((height, width), np.uint8)
    for angle in np.arange(24) * np.pi / 12:
        y, x = (radius + round(radius * float(turn(angle))) for turn in (np.sin, np.cos))
        cv2.add(count, padded[y : y + height, x : x + width], count)
    return count


def _discs(centres: NDArray[np.bool_], radius: int) -> NDArray[np.bool_]:
    shape = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    return np.asarray(cv2.dilate(centres.astype(np.uint8), shape) > 0, np.bool_)


def _light_green_lines(view: Image, ignored: NDArray[np.bool_]) -> list[Box]:
    """Lines in the light green of teammates' names, however little they stand out."""
    smooth = cv2.GaussianBlur(view, (3, 3), 0).astype(np.int16)
    green = 2 * smooth[:, :, 1] - smooth[:, :, 0] - smooth[:, :, 2]
    level = np.asarray(np.clip(green + 100, 0, 255), np.uint8)
    strokes = _strokes(level, 14) & (level > 112) & ~ignored
    glyphs = _glyphs(strokes)
    lines = []
    for found in _text_lines(strokes):
        line = _whole_line(found, glyphs)
        x0, y0, x1, y1 = line
        blue, middle_green, red = np.median(_part(view, line)[strokes[y0:y1, x0:x1]], axis=0)
        if 8 <= y1 - y0 <= 34 and middle_green > 85 and middle_green - max(blue, red) >= 10:
            lines.append(line)
    return lines


def _card_rows(view: Image, *, whole: bool = False) -> list[Box]:
    """The rows of the names on the cards of teammates, from the thin lines of the cards.

    ``whole`` takes only cards whose three lines can all be seen.
    """
    gray = np.asarray(cv2.cvtColor(view, cv2.COLOR_BGR2GRAY), np.int16)
    height, width = gray.shape
    contrast = np.zeros_like(gray)
    contrast[4:-4] = gray[4:-4] - np.maximum(gray[:-8], gray[8:])
    marks = cv2.morphologyEx(
        (contrast > 6).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((1, 9), np.uint8)
    )
    marks = cv2.morphologyEx(marks, cv2.MORPH_OPEN, np.ones((1, _CARD_LINE_LEAST), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(marks, connectivity=8)
    faint = cv2.blur((contrast > 2).astype(np.float32), (21, 1))
    rows: list[Box] = []
    for x, y, w, h, _ in stats[1:count].tolist():
        if h > 5:
            continue
        middle = y + h // 2

        def line_at(row: int, x: int = x, w: int = w) -> float:
            near = range(max(row - 2, 0), min(row + 3, height))
            return max((float((contrast[r, x : x + w] > 2).mean()) for r in near), default=0.0)

        above = 1.0 if middle < _CARD_ROW + 4 else line_at(middle - _CARD_ROW)
        below = line_at(middle + _CARD_ROW)
        if max(above, below) < 0.5 or min(above, below) < (0.5 if whole else 0.18):
            continue
        # A bright background can hide a part of the line.
        along = faint[y : y + h].max(axis=0) > 0.6
        x0, x1 = x, x + w
        while x0 > 0 and along[x0 - 1]:
            x0 -= 1
        while x1 < width and along[x1]:
            x1 += 1
        rows.append((x0, max(middle - _CARD_ROW + 1, 0), x1, middle - 1))
    return _joined_rows(rows)


def _joined_rows(rows: Sequence[Box]) -> list[Box]:
    """One row where a busy background or the banner of the phase breaks a card's line."""
    joined: list[Box] = []
    left, top, right, _ = _PHASE_PANEL
    for x0, y0, x1, y1 in sorted(rows):
        if y0 < top < y1 and abs(x0 - right) < 15:
            x0 -= _CARD_WIDTH
        if y0 < top < y1 and abs(x1 - left) < 15:
            x1 += _CARD_WIDTH
        for i, (a0, b0, a1, b1) in enumerate(joined):
            if abs(b0 - y0) <= 2 and x0 - a1 < _CARD_WIDTH:
                joined[i] = (min(a0, x0), min(b0, y0), max(a1, x1), max(b1, y1))
                break
        else:
            joined.append((x0, y0, x1, y1))
    return joined


def _is_hit_effect(view: Image, line: Box) -> bool:
    """White sparks in the bright red of a hit, not letters."""
    area = _part(view, line)
    red = (area[:, :, 2] > 190) & (area[:, :, :2].max(axis=2) < 130)
    return bool(red.mean() > 0.15)


def _whole_line(line: Box, glyphs: Sequence[Box], *, reach: float = 0.9) -> Box:
    """The line with the glyphs next to it: a wide gap or a weak letter can split a name."""
    x0, y0, x1, y1 = line
    gap = max(8, round(reach * (y1 - y0)))
    beside = sorted(g for g in glyphs if g[1] >= y0 - 4 and g[3] <= y1 + 4)
    for g in beside:
        if g[0] <= x1 + gap and g[2] > x1:
            x1 = g[2]
    for g in reversed(beside):
        if g[2] >= x0 - gap and g[0] < x0:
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
        # Two names that cross are twice as tall as their letters.
        height = h / rows if strict else h
        tall = sum(g[3] - g[1] >= 0.45 * min(height, 30) for g in inside)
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
    # A message about to go is fainter than any text in the scene may be, but in its place.
    fading = [] if chat else _text_lines(_strokes(gray, 18) & (gray > 60), strict=True)
    chat += [
        (x0 + a, y0 + b - 17, x0 + c, y0 + d)  # with the row above, which can be fainter yet
        for a, b, c, d in fading
        if y0 + d >= _CHAT_TOP + 15 and _CHAT_LEFT[0] <= x0 + a <= _CHAT_LEFT[1]
    ]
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
) -> tuple[list[tuple[Box, tuple[int, int, int]]], list[tuple[int, int]], list[tuple[int, int]]]:
    """The parts of each entry between the portraits that are not weapon or icon, the top and
    bottom of the entries, and those of entries too faint to tell their parts."""
    rows: list[tuple[int, int]] = []
    fading: list[tuple[int, int]] = []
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
        ring = _revival_ring(view, top)
        if (
            ring is not None
            # Red hair on a portrait before the ring can look like the boundary.
            and (middle is None or middle < ring[0] - _FEED_LEFT - ring[1])
            and _stands_in_one_colour(ring, ally, enemy)
        ):
            # Both sides have one team's colour; the ring stands between the names.
            rows.append((top, top + _FEED_HEIGHT))
            centre, radius = ring[0] - _FEED_LEFT, ring[1] + 5
            start = _killer_portrait_end(view, top, centre - radius)
            for x0, x1 in ((start, centre - radius), (centre + radius, band.shape[1])):
                box = (_FEED_LEFT + x0, y0, _FEED_LEFT + x1, y1)
                boxes.append((box, _median_colour(band[:, x0:x1], (ally | enemy)[:, x0:x1])))
            continue
        if middle is None:
            middle = _single_bar_end(view, top)
        if middle is not None:
            rows.append((top, top + _FEED_HEIGHT))
            kept = _weapon_start(band, middle)
            # A weapon that was not found stands between the longest name and the boundary.
            reach = _FEED_NAME_REACH + (_FEED_WEAPON if kept == middle else 0)
            start = _killer_portrait_end(view, top, kept, reach)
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
            left = _name_before_bar(band, left)
            box = (_FEED_LEFT + left, y0, _FEED_VICTIM_PORTRAIT, y1)
            boxes.append((box, _median_colour(band[:, left:], (ally | enemy)[:, left:])))
            continue
        found = [line for line in lines if top <= (line[1] + line[3]) / 2 < top + _FEED_PITCH]
        if row < 2 and len(found) < 2:
            # With both names found the weapon can stay, otherwise the whole entry goes.
            bottom = _faint_bar_bottom(view, top + _FEED_HEIGHT)
            if bottom is not None:
                fading.append((bottom - _FEED_HEIGHT, bottom))
                continue
        # Not an entry, or one fading away: only what still looks like text.
        boxes += [(line, _median_colour(_part(view, line))) for line in found]
    return boxes, rows, fading


def _faint_bar_bottom(view: Image, expected: int) -> int | None:
    """The straight lower edge of a faint entry, along the whole of it.

    The entries move up while the oldest one fades, so it can be a little higher.
    """
    first, last = _FEED_BOUNDARY[0] - 60, _FEED_VICTIM_PORTRAIT
    for bottom in range(expected, expected - 17, -2):
        rows = view[bottom - 5 : bottom + 7, first:last].astype(np.int16)
        above, below = rows[:3], rows[-3:]
        # The letters end above, and the scene goes on evenly on both sides of the edge.
        step = np.abs(above.mean(axis=0) - below.mean(axis=0)).max(axis=1)
        even = np.maximum(np.ptp(above, axis=0).max(axis=1), np.ptp(below, axis=0).max(axis=1))
        if ((step > 4) & (even <= 0.5 * step + 2)).mean() > 0.85:
            band = view[bottom - _FEED_HEIGHT : bottom, _FEED_LONGEST:last]
            gray = np.asarray(cv2.cvtColor(band, cv2.COLOR_BGR2GRAY), np.uint8)
            named = any(_text_lines(_strokes(gray, least), strict=True) for least in (10, 20))
            return bottom if named else None
    return None


def _revival_ring(view: Image, top: int) -> tuple[int, int] | None:
    """Centre and radius of the white ring in the entry of a revival, None without one."""
    white = (view[top - 8 : top + _FEED_HEIGHT + 8].min(axis=2) > 185).astype(np.float32)
    turn = np.linspace(0, 2 * np.pi, 48, endpoint=False)
    first, last = _FEED_BOUNDARY
    best, found = 0.8, None
    for radius in range(*_FEED_RING):
        for shift in (-2, 0, 2):
            y = np.rint(8 + _FEED_HEIGHT / 2 + shift + radius * np.sin(turn)).astype(int)
            x = np.rint(radius * np.cos(turn)).astype(int)
            on = np.mean(
                [white[row, first + dx : last + dx] for row, dx in zip(y, x, strict=True)], axis=0
            )
            if on.max() > best:
                best, found = float(on.max()), (first + int(np.argmax(on)), radius)
    return found


def _stands_in_one_colour(
    ring: tuple[int, int], ally: NDArray[np.bool_], enemy: NDArray[np.bool_]
) -> bool:
    centre, radius = ring[0] - _FEED_LEFT, ring[1]
    sides = (
        slice(centre - radius - 14, centre - radius - 4),
        slice(centre + radius + 4, centre + radius + 14),
    )
    return any(all(team[:, side].mean() > 0.6 for side in sides) for team in (ally, enemy))


def _name_before_bar(band: Image, left: int) -> int:
    """The left end of the letters before ``left``; a portrait also fills the rows around them."""
    low = band.min(axis=2)
    letters = (low[6:-6] > 160).any(axis=0)
    margins = np.vstack((low[:3], low[-3:])).astype(np.int16)
    edges = np.zeros(low.shape[1])
    edges[1:-1] = (np.abs(margins[:, 2:] - margins[:, :-2]) > 20).mean(axis=0)
    start = left
    for x in range(left, max(left - _FEED_NAME_REACH, 0), -1):
        if edges[x] > 0.3:
            break
        if letters[x]:
            start = x
        elif start - x > 12:
            break
    return max(start - 4, 0)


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


def _single_bar_end(view: Image, top: int) -> int | None:
    """Where the killer's bar ends in an entry whose other half is still too pale for a colour.

    The bar has one plain colour between two straight edges, which a wall seldom has.
    """
    first, last = _FEED_BOUNDARY
    rows = view[top - 3 : top + _FEED_HEIGHT + 3, first - 100 : last + 20]
    band = np.asarray(rows[5:-5], np.uint8)
    hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
    hue, sat = hsv[:, :, 0], hsv[:, :, 1]
    rim = rows.astype(np.int16)
    edge = np.minimum(np.abs(rim[0] - rim[6]).max(axis=1), np.abs(rim[-1] - rim[-7]).max(axis=1))
    edges = np.concatenate(([0.0], np.cumsum(edge > 24)))
    for team in ((hue >= 72) & (hue <= 86), (hue < 5) | (hue > 172)):
        total = np.concatenate(([0.0], np.cumsum((team & (sat > 85)).mean(axis=0))))
        for x in range(last - first + 100, 99, -1):
            left, right = (total[x - 8] - total[x - 20]) / 12, (total[x + 14] - total[x + 4]) / 10
            if left < 0.95 or right > 0.15 or edges[x - 15] - edges[x - 85] < 60:
                continue
            bar = band[:, x - 20 : x - 8].reshape(-1, 3)
            if bar.std(axis=0).max() < 12:
                return first - 107 + x - _FEED_LEFT
    return None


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
    # A white hat on the killer's portrait is as wide. It reaches the entry's upper edge, and a
    # name and a pistol follow it.
    hat = weapons and weapons[0][2] == 0
    if hat and any(
        p[0] - weapons[0][1] >= 55 and p[1] - p[0] >= 24 and p[3] - p[2] >= 16 for p in parts
    ):
        weapons = []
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


def _killer_portrait_end(view: Image, top: int, kept: int, reach: int = _FEED_NAME_REACH) -> int:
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

    return max(range(max(width, kept - reach), kept - 14), key=contrast)


# --- panels ---------------------------------------------------------------------------


def _is_toast(view: Image) -> bool:
    """A message of the voice chat program: a box of one colour at a fixed place."""
    distance = np.abs(_part(view, _TOAST).astype(np.int16) - _TOAST_BGR).max(axis=2)
    if (distance <= 2).mean() > 0.3:
        return True
    # Compression spreads the colour. Then the box counts with its margins and edges.
    x0, y0, x1, y1 = _TOAST_BOX
    box = view.astype(np.int16)[: y1 + 8, : x1 + 8]
    plain = np.abs(box - _TOAST_BGR).max(axis=2) <= 12
    margins = (plain[y0 + 2 : y0 + 9, x0 + 6 : x1 - 6], plain[y1 - 9 : y1 - 2, x0 + 6 : x1 - 6])
    if min(margin.mean() for margin in margins) < 0.85:
        return False
    below = np.abs(box[y1 - 4, x0 + 6 : x1 - 6] - box[y1 + 4, x0 + 6 : x1 - 6]).max(axis=1)
    beside = np.abs(box[y0 + 6 : y1 - 6, x1 - 4] - box[y0 + 6 : y1 - 6, x1 + 4]).max(axis=1)
    return bool((below > 8).mean() > 0.8 and (beside > 8).mean() > 0.8)


def _is_buy_menu(view: Image) -> bool:
    """The top lines of the players' cards at the left."""
    gray = cv2.cvtColor(view[:, 40:125], cv2.COLOR_BGR2GRAY).astype(int)
    lines = sum(
        bool(gray[top - 1 : top + 2].max(axis=0).mean() - gray[top - 5].mean() > 40)
        for top in _BUY_CARD_TOPS
    )
    return lines >= 3


def _is_agent_page(view: Image) -> bool:
    """No portraits or scores beside the large name in the middle, only the dark sheet."""
    plain = all(np.percentile(_part(view, area), 99) < 75 for area in _AGENT_PAGE_PLAIN)
    return bool(plain and (_part(view, _AGENT_PAGE_TITLE).min(axis=2) > 200).mean() > 0.03)


def _is_buy_phase(view: Image) -> bool:
    """The large words of the buy phase; those of a Round's end are shorter."""
    x0, y0, x1, y1 = _BUY_PHASE_WORDS
    letters = view[y0:y1, x0:x1].min(axis=2) > 190
    return bool(letters[:, :80].mean() > 0.12 and letters[:, -80:].mean() > 0.12)


def _is_scoreboard(view: Image) -> bool:
    """The two thin lines across the table; a bright figure behind it can hide part of one."""
    x0, _, x1, _ = _SCOREBOARD
    gray = cv2.cvtColor(view[:, x0 + 4 : x1 - 4], cv2.COLOR_BGR2GRAY).astype(int)
    seen = [
        float((gray[y - 2 : y + 3].max(axis=0) - gray[y - 6 : y - 3].max(axis=0) > 12).mean())
        for y in _SCOREBOARD_LINES
    ]
    return min(seen) > 0.8 or (min(seen) > 0.6 and max(seen) > 0.95)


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


def _shown_report(view: Image) -> Box:
    """The report without what is above its first line; it ends at the bottom."""
    x0, y0, x1, y1 = _REPORT
    banner = _report_banner(view)
    if banner is not None:
        return (x0 - 10, max(banner[0] - 125, y0), x1 + 10, y1)
    gray = cv2.cvtColor(view[y0 - 4 : y1 + 4, x0 + 5 : x1 - 5], cv2.COLOR_BGR2GRAY).astype(int)
    line = (gray[4:-4] - np.maximum(gray[:-8], gray[8:]) > 6).mean(axis=1) > 0.6
    return (x0 - 10, y0 + max(int(np.argmax(line)) - 4, 0), x1 + 10, y1)


def _report_banner(view: Image) -> tuple[int, int] | None:
    """Top and bottom of the killer's name strip, which has the team's colour."""
    x0, y0, x1, y1 = _REPORT
    hsv = cv2.cvtColor(view[y0:y1, x0 + 90 : x1 - 60], cv2.COLOR_BGR2HSV)
    hue, sat, val = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    team = (((hue < 8) | (hue > 170)) | ((hue >= 70) & (hue <= 100))) & (sat > 100) & (val > 130)
    # The letters of a long name cover much of a row.
    letters = ((sat < 130) & (val > 170)) & (team.mean(axis=1) > 0.5)[:, None]
    rows = np.flatnonzero((team | letters).mean(axis=1) > 0.85)
    # The scene around the report can have the colour too, so each block of rows by itself.
    blocks = [
        block
        for block in np.split(rows, np.flatnonzero(np.diff(rows) > 4) + 1)
        if 14 <= block.size <= 40 and block[-1] - block[0] <= 40
    ]
    if not blocks:
        return None
    strip = min(blocks, key=lambda block: abs(block.size - _REPORT_BANNER_HEIGHT))
    return y0 + int(strip[0]), y0 + int(strip[-1]) + 1


def _report_names(view: Image) -> list[Box]:
    boxes: list[Box] = []
    banner = _report_banner(view)
    if banner is not None:
        boxes.append((_REPORT_BANNER_NAME[0], banner[0], _REPORT_BANNER_NAME[1], banner[1]))
    y0, y1 = _REPORT[1], _REPORT[3]
    lines: list[Box] = []
    # A long name touches the portrait and the figure beside it, so also only between them.
    for x0, x1 in (_REPORT_NAMES, _REPORT_NAME_SPAN):
        gray = np.asarray(cv2.cvtColor(view[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY), np.uint8)
        strokes = _strokes(gray, 28)
        found = _text_lines(strokes)
        # The small letters of a name can touch, and a name can be short, so by its place too.
        # The weapons over the names are pure white and twice as tall.
        joined = cv2.morphologyEx(
            strokes.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((1, 15), np.uint8)
        )
        count, _, stats, _ = cv2.connectedComponentsWithStats(joined, connectivity=8)
        for x, y, w, h, _ in stats[1:count].tolist():
            centred = abs(x0 + x + w / 2 - _REPORT_NAME_CENTRE) <= 6
            weapon = np.percentile(gray[y : y + h, x : x + w], 97) >= 215
            if centred and not weapon and 7 <= h <= 17 and w >= 0.8 * h:
                found.append((x, y, x + w, y + h))
        lines += [(x0 + a, y0 + b, x0 + c, y0 + d) for a, b, c, d in found]
    for line in lines:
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
    follows: dict[int, bool] = {}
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
        follows[row] = _follows(grays, y)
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
    while last + 1 in ends or follows.get(last + 1):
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


def _follows(grays: NDArray[np.float32], y: int) -> bool:
    """Whether another label can stand below the last one, though its left side is not clear.

    The minimap has such edges too. That is harmless: over the map only the letters go.
    """
    x = _VOICE_LABEL_X

    def ratio(outside: tuple[int, int, int, int], inside: tuple[int, int, int, int]) -> float:
        out, own = (
            grays[:, y + top : y + bottom, x + left : x + right].mean(axis=(1, 2))
            for left, top, right, bottom in (outside, inside)
        )
        return float(np.median(out / own))

    left = ratio((-6, -7, -2, 8), (1, -7, 5, 8))
    top = ratio((3, -14, 34, -11), (3, -9, 34, -7))
    below = ratio((3, 12, 34, 15), (3, 7, 34, 9))
    return top > 1.38 or (top > 1.25 and (left > 1.1 or below > 1.2))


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


def _is_speaking(view: Image, label: Box) -> bool:
    x0, y0, _, y1 = label
    gray = cv2.cvtColor(view[y0:y1, x0 : x0 + 40], cv2.COLOR_BGR2GRAY)
    return bool(np.median(gray) < 70 and np.percentile(gray, 95) > 140)


def _voice_box_end(view: Image, label: Box) -> int:
    """The right end of the dark box, with the tag beside the name.

    Letters can reach the rows along the upper or the lower edge, seldom both at once, so a
    column belongs to the box when one of them is dark.
    """
    x0, y0, _, y1 = label
    area = view[y0:y1, x0 + 4 : _VOICE_BOX_MAX_X].max(axis=2)
    dark = (area[3:5].max(axis=0) < 70) | (area[-5:-3].max(axis=0) < 70)
    end = last = 0
    for column in np.flatnonzero(dark).tolist():
        if column - last > 10:
            break
        end = last = column
    # A dark scene goes on beside the box, but the last letter or tag stands near its end.
    text = 0
    for column in np.flatnonzero((area[5:-5] > 120).any(axis=0)).tolist():
        if column - text > _VOICE_TAG_GAP:
            break
        text = column
    return x0 + 4 + min(end + 6, text + 14)


def _with_speakers(label: Box, views: Sequence[Image]) -> Box:
    """The label as wide as the box the same member has while speaking.

    In a dark scene the end of the box cannot be seen, so the middle of the images counts.
    """
    ends = [_voice_box_end(view, label) for view in views if _is_speaking(view, label)]
    ends = [end for end in ends if end < _VOICE_BOX_MAX_X - 10]
    x0, y0, x1, y1 = label
    return (x0, y0, max(x1, int(np.median(ends))) if ends else x1, y1)


def _hide_voice_label(result: Image, view: Image, label: Box, *, whole: bool) -> None:
    """``whole``: the dark menu looks like a speaker's box, and there is no map to spare."""
    x0, y0, x1, y1 = label
    _fill(result, (_VOICE_AVATAR[0], y0 - 5, _VOICE_AVATAR[1], y1 + 5))
    if _is_speaking(view, label):
        end = _voice_box_end(view, label)
        if whole or end >= _VOICE_BOX_MAX_X - 10:
            end = x1  # the scene is as dark as the box
        _fill(result, (x0, y0, max(end, x0 + 42), y1))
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


def _hide_voice_rest(result: Image, label: Box, own: NDArray[np.bool_]) -> None:
    """The letters where a label seems too short or missing, without the map and its markers.

    A label darkens the floor below it, so that floor does not count as the map's own.
    """
    left, top, _, _ = _MINIMAP
    x0, y0, _, y1 = label
    box = _scaled((x0, y0, _VOICE_FAR_X, y1), result)
    size = max(3, round(13 * result.shape[0] / _HEIGHT)) | 1
    area = _part(result, box)
    smooth = cv2.medianBlur(area, size)
    kept: NDArray[Any] = own[y0 - top : y1 - top, x0 - left : _VOICE_FAR_X - left].astype(np.uint8)
    kept = cv2.resize(kept, (area.shape[1], area.shape[0]), interpolation=cv2.INTER_NEAREST)
    area[kept == 0] = smooth[kept == 0]


def _keep_players(result: Image, image: Image, label: Box, players: NDArray[np.bool_]) -> None:
    """A teammate's marker or the player's own is worth more than the letter beside it."""
    left, top, _, _ = _MINIMAP
    x0, y0, x1, y1 = label
    x1 = max(x1, _VOICE_FAR_X)
    box = _scaled((x0, y0, x1, y1), result)
    area = _part(result, box)
    kept: NDArray[Any] = players[y0 - top : y1 - top, x0 - left : x1 - left].astype(np.uint8)
    kept = cv2.resize(kept, (area.shape[1], area.shape[0]), interpolation=cv2.INTER_NEAREST) > 0
    area[kept] = _part(image, box)[kept]


# --- boxes ----------------------------------------------------------------------------


def _part(view: Image, box: Box) -> Image:
    x0, y0, x1, y1 = box
    return view[y0:y1, x0:x1]


def _inside(box: Box, area: Box) -> bool:
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return area[0] <= x <= area[2] and area[1] <= y <= area[3]


def _overlap(one: Box, other: Box) -> bool:
    return one[0] < other[2] and other[0] < one[2] and one[1] < other[3] and other[1] < one[3]


def _beside(box: Box, areas: Sequence[Box]) -> list[Box]:
    """The parts of the box to the left and to the right of the areas in its height."""
    parts = [box]
    for left, top, right, bottom in areas:
        if min(box[3], bottom) - max(box[1], top) > 4:
            parts = [
                part
                for x0, y0, x1, y1 in parts
                for part in ((x0, y0, min(x1, left), y1), (max(x0, right), y0, x1, y1))
                if part[0] < part[2]
            ]
    return parts


def _grown(box: Box, margin: int) -> Box:
    return box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin


def _median_colour(band: Image, team: NDArray[np.bool_] | None = None) -> tuple[int, int, int]:
    pixels = band[team] if team is not None and team.any() else band.reshape(-1, 3)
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
