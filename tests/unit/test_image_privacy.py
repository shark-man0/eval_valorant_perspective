"""The images sent to the remote AI: names hidden, what a judgement needs kept."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from valorant_ai_coach.ai.image_privacy import (
    IMAGE_PRIVACY_VERSION,
    NameHidingTransport,
    UnsendableImage,
    can_hide_names,
    hide_names,
    remote_images,
)

FRAMES = (
    Path(__file__).resolve().parents[2]
    / "ValorantData/valorant_e2e_validation_pack_v3/assets/reference_frames"
)
Box = tuple[int, int, int, int]


def frame(name: str) -> np.ndarray:
    image = cv2.imread(str(FRAMES / name))
    assert image is not None
    return image


def part(image: np.ndarray, box: Box) -> np.ndarray:
    x0, y0, x1, y1 = box
    return image[y0:y1, x0:x1].astype(int)


def is_plain(image: np.ndarray, box: Box) -> bool:
    """One colour only: nothing of a name is left."""
    return bool(np.ptp(part(image, box), axis=(0, 1)).max() == 0)


def is_same(left: np.ndarray, right: np.ndarray, box: Box) -> bool:
    return np.array_equal(part(left, box), part(right, box))


def test_kill_feed_keeps_portraits_weapon_and_own_frame() -> None:
    before = frame("r2_death_ui_148.000s.jpg")
    after = hide_names([before])[0]

    assert is_plain(after, (1572, 103, 1640, 123))  # killer's name
    assert is_plain(after, (1761, 103, 1835, 123))  # own name
    # Killer's portrait, weapon with the headshot icon, own portrait with its frame.
    for kept in ((1505, 98, 1560, 128), (1646, 98, 1747, 128), (1845, 98, 1900, 128)):
        assert is_same(before, after, kept)
    # The halves keep the colours of the teams (red, then green).
    red = part(after, (1600, 110, 1601, 111))[0, 0]
    green = part(after, (1800, 110, 1801, 111))[0, 0]
    assert red[2] > red[1] + 50 and green[1] > green[2] + 30


def test_fading_kill_feed_entry_is_hidden_too() -> None:
    before = frame("r2_hp80_143.000s.jpg")
    after = hide_names([before])[0]

    for name in ((1455, 102, 1512, 120), (1675, 102, 1815, 120)):
        assert part(before, name).std() > 10
        # The band's own gradient stays, the letters do not.
        assert np.abs(np.diff(part(after, name), axis=1)).max() < 12
    assert is_same(before, after, (1535, 98, 1610, 118))  # weapon


def draw_feed_entry(image: np.ndarray, background: tuple[int, int, int]) -> None:
    """An own kill whose band lets the background through at the killer's end."""
    x0, x1, top = 1480, 1900, 96
    green, red = np.array((172, 209, 111)), np.array((87, 80, 224))
    for x in range(x0, x1):
        clear = np.clip((1700 - x) / 220, 0, 0.9) if x < 1764 else 0
        colour = green if x < 1764 else red
        image[top : top + 34, x] = colour * (1 - clear) + np.array(background) * clear
    portraits = np.random.default_rng(1).integers(0, 255, (34, 58, 3), np.uint8)
    image[top : top + 34, x0 : x0 + 58] = portraits
    image[top : top + 34, 1842:1900] = portraits
    white = (250, 250, 250)
    cv2.putText(image, "somebody", (1550, 119), 0, 0.55, white, 1, cv2.LINE_AA)
    cv2.putText(image, "other", (1785, 119), 0, 0.5, white, 1, cv2.LINE_AA)
    cv2.rectangle(image, (1646, 104), (1722, 114), white, -1)  # weapon
    cv2.rectangle(image, (1650, 114), (1662, 124), white, -1)


@pytest.mark.parametrize("background", [(110, 0, 60), (110, 160, 150), (40, 20, 190), (60, 60, 60)])
def test_kill_feed_does_not_depend_on_the_background(background: tuple[int, int, int]) -> None:
    """The band is translucent: a purple, pale green or red scene shows through it."""
    before = np.full((1080, 1920, 3), background, np.uint8)
    draw_feed_entry(before, background)
    after = hide_names([before])[0]

    assert is_plain(after, (1548, 102, 1640, 124))
    assert is_plain(after, (1780, 102, 1840, 124))
    # The portraits, and the weapon up to the boundary.
    for kept in ((1480, 96, 1532, 130), (1644, 96, 1762, 130), (1843, 96, 1900, 130)):
        assert is_same(before, after, kept)
    assert is_same(before, after, (300, 140, 1900, 1000))


def test_scoreboard_hides_the_names_and_keeps_the_numbers() -> None:
    before = np.full((1080, 1920, 3), 90, np.uint8)
    before[312:760, 572:1348] = 50
    before[340:510, 572:1348] = (90, 110, 60)
    before[570:738, 572:1348] = (60, 50, 110)
    for y in (338, 739):
        before[y : y + 1, 572:1348] = 170
    rows = [*range(357, 510, 34), *range(587, 738, 34)]
    for y in rows:
        for x, text in ((643, "somebody"), (858, "4 / 7"), (1225, "3,150")):
            cv2.putText(before, text, (x, y + 6), 0, 0.55, (250, 250, 250), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    for y in rows:
        assert is_plain(after, (642, y - 12, 836, y + 12))
        assert is_same(before, after, (842, y - 12, 1340, y + 12))


def test_combat_report_keeps_the_damage() -> None:
    before = frame("r2_death_ui_148.000s.jpg")
    after = hide_names([before])[0]

    assert is_plain(after, (1515, 460, 1790, 480))  # killer's name on the strip
    assert is_plain(after, (1706, 555, 1754, 570))  # name under the weapon
    for kept in ((1520, 520, 1670, 575), (1690, 525, 1768, 550), (1800, 520, 1895, 575)):
        assert is_same(before, after, kept)


def test_combat_report_hides_a_short_name_whose_letters_touch() -> None:
    before = np.full((1080, 1920, 3), 45, np.uint8)
    before[:, :1505] = before[:, 1905:] = 90  # the scene is lighter than the report
    for top, name in ((460, (1708, 1751)), (520, (1722, 1738))):
        cv2.rectangle(before, (1690, top), (1768, top + 26), (255, 255, 255), -1)  # weapon
        cv2.rectangle(before, (name[0], top + 32), (name[1], top + 42), (165, 165, 165), 2)
        cv2.putText(before, "85", (1520, top + 30), 0, 0.9, (250, 250, 250), 2, cv2.LINE_AA)
    after = hide_names([before])[0]

    for top, name in ((460, (1708, 1751)), (520, (1722, 1738))):
        assert is_plain(after, (name[0], top + 31, name[1], top + 44))
        assert is_same(before, after, (1515, top, 1570, top + 40))  # damage
        assert is_same(before, after, (1690, top, 1768, top + 22))  # weapon


def test_killers_name_is_hidden_when_the_scene_has_the_strips_colour() -> None:
    before = np.full((1080, 1920, 3), 45, np.uint8)
    before[:, :1505] = before[:, 1905:] = 90
    before[326:332] = (90, 50, 240)  # a red flash above the report
    before[460:484, 1512:1898] = (90, 50, 240)
    cv2.putText(before, "somebody", (1518, 479), 0, 0.6, (250, 250, 250), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (1514, 461, 1790, 483))


def test_chat_voice_and_spectated_name_are_hidden() -> None:
    spectating = hide_names([frame("r2_spectator_chamber_151.000s.jpg")])[0]
    assert is_plain(spectating, (122, 826, 400, 846))
    assert is_plain(spectating, (38, 988, 430, 1022))

    dead_teammate = hide_names([frame("r2_predeath_hp80_147.500s.jpg")])[0]
    assert is_plain(dead_teammate, (62, 687, 202, 701))


def test_buy_menu_hides_the_name_on_every_card_and_the_notification() -> None:
    before = frame("r2_buy_menu_090.000s.jpg")
    after = hide_names([before])[0]

    for top in (120, 368, 511, 654, 797):
        assert is_plain(after, (190, top + 8, 380, top + 32))
    assert is_plain(after, (20, 15, 305, 65))  # Discord notification
    for kept in ((130, 410, 380, 500), (422, 100, 1500, 960)):  # a card's weapons, the shop
        assert is_same(before, after, kept)


def test_names_over_teammates_are_hidden_and_the_scene_is_kept() -> None:
    before = frame("r1_astral1_first_absent_012.200s.jpg")
    after = hide_names([before])[0]
    assert is_plain(after, (900, 703, 1135, 728))

    fight = frame("r1_muzzle_3_074.380s.jpg")
    hidden = hide_names([fight])[0]
    assert is_same(fight, hidden, (560, 340, 1440, 1080))  # enemy, weapon, HP, ammo
    assert is_same(fight, hidden, (395, 0, 1530, 90))  # portraits, scores, timer


NAME_COLOUR = (150, 190, 150)  # the light green of teammates' names


def buy_phase(background: np.ndarray) -> np.ndarray:
    """A scene of the buy phase: only the banner's large white words matter here."""
    image = background.copy()
    cv2.putText(image, "BUY PHASE", (775, 232), 0, 1.95, (255, 255, 255), 9, cv2.LINE_AA)
    return image


def busy_scene() -> np.ndarray:
    """Soft light and dark patches, with contrast like that of a wall or of leaves."""
    noise = np.random.default_rng(3).integers(60, 150, (27, 48, 3), np.uint8)
    return cv2.resize(noise, (1920, 1080), interpolation=cv2.INTER_CUBIC)


def draw_card(image: np.ndarray, x: int, y: int, name: str = "somebody") -> Box:
    """A teammate's card with its portrait at (x, y); returns where the name is."""
    left, right = x + 64, x + 320
    card = image[y : y + 65, left:right]
    card[:] = (card * 0.75).astype(np.uint8)
    for line in (y, y + 32, y + 64):
        image[line, left:right] = np.minimum(image[line, left:right].astype(int) + 32, 255)
    image[y : y + 64, x:left] = (70, 50, 40)
    cv2.circle(image, (x + 32, y + 32), 22, (110, 130, 170), -1, cv2.LINE_AA)
    cv2.putText(image, name, (left + 12, y + 23), 0, 0.6, NAME_COLOUR, 1, cv2.LINE_AA)
    return (left + 10, y + 6, left + 100, y + 28)


@pytest.mark.parametrize(
    "place",
    [
        (1300, 420),  # in the scene
        (150, 300),  # over the minimap
        (560, 60),  # under the scores
        (1380, 500),  # partly under the combat report's place
    ],
)
def test_names_on_buy_phase_cards_are_hidden(place: tuple[int, int]) -> None:
    before = buy_phase(busy_scene())
    name = draw_card(before, *place)
    assert part(before, name).std() > 8
    after = hide_names([before])[0]

    assert is_plain(after, name)
    x, y = place
    assert is_same(before, after, (x, y + 4, x + 50, y + 60))  # portrait


def test_faint_green_name_without_the_lines_of_its_card_is_hidden() -> None:
    before = buy_phase(np.full((1080, 1920, 3), (120, 128, 124), np.uint8))
    cv2.putText(before, "somebody", (1000, 620), 0, 0.6, (118, 150, 122), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (998, 604, 1090, 626))


def test_place_and_time_stay_when_a_card_is_behind_them() -> None:
    before = buy_phase(busy_scene())
    name = draw_card(before, 760, 30)
    cv2.rectangle(before, (915, 30), (1005, 70), (90, 90, 90), -1)
    cv2.putText(before, "0:21", (925, 58), 0, 0.9, (250, 250, 250), 2, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (name[0], name[1], 895, name[3]))
    assert is_same(before, after, (900, 25, 1020, 75))


def test_name_shining_through_the_scoreboard_is_hidden_and_the_numbers_stay() -> None:
    before = np.full((1080, 1920, 3), 90, np.uint8)
    before[312:760, 572:1348] = 50
    before[340:510, 572:1348] = (90, 110, 60)
    before[570:738, 572:1348] = (60, 50, 110)
    for y in (338, 739):
        before[y : y + 1, 572:1348] = 170
    cv2.putText(before, "somebody", (930, 415), 0, 0.6, (125, 165, 110), 1, cv2.LINE_AA)
    cv2.putText(before, "3,150", (1225, 363), 0, 0.55, (250, 250, 250), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (928, 400, 1020, 420))
    assert is_same(before, after, (1220, 345, 1290, 370))


def test_cards_are_looked_for_only_in_the_buy_phase() -> None:
    """In a fight, lines and green things in the scene must stay visible."""
    before = busy_scene()
    draw_card(before, 1300, 420, name="")
    cv2.putText(before, "leaf", (1000, 620), 0, 0.6, (90, 140, 95), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_same(before, after, (560, 340, 1440, 900))


def test_faint_voice_names_are_smoothed_away_and_the_map_stays() -> None:
    before = frame("r1_nonself_killfeed_047.500s.jpg")
    after = hide_names([before, frame("r2_hp80_143.000s.jpg")])[0]

    assert is_plain(after, (80, 111, 115, 129))  # speaking
    label = (80, 148, 180, 168)  # not speaking: thin strokes over the minimap
    edges = [
        np.abs(np.diff(part(image, label).mean(axis=2), axis=1)).mean() for image in (before, after)
    ]
    assert edges[1] < edges[0] / 3
    assert is_same(before, after, (60, 215, 475, 505))


def scoreboard(scene: tuple[int, int, int] = (90, 90, 90)) -> np.ndarray:
    image = np.full((1080, 1920, 3), scene, np.uint8)
    image[312:760, 572:1348] = 50
    image[340:510, 572:1348] = (90, 110, 60)
    image[570:738, 572:1348] = (60, 50, 110)
    for y in (338, 739):
        image[y : y + 1, 572:1348] = 170
    return image


def test_name_behind_the_numbers_goes_and_the_numbers_stay() -> None:
    clean = scoreboard()
    cv2.putText(clean, "3,150", (1225, 363), 0, 0.55, (250, 250, 250), 1, cv2.LINE_AA)
    before = scoreboard()
    cv2.putText(before, "somebody", (1190, 366), 0, 0.6, (110, 140, 90), 1, cv2.LINE_AA)
    cv2.putText(before, "3,150", (1225, 363), 0, 0.55, (250, 250, 250), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_same(clean, after, (1188, 345, 1220, 375))  # the name outside the number
    number = (1225, 348, 1280, 366)
    white = part(clean, number).min(axis=2) > 200
    assert np.abs(part(clean, number) - part(after, number))[white].max() < 12


@pytest.mark.parametrize("own_row", [False, True])
def test_grey_numbers_in_the_row_of_a_dead_player_stay(own_row: bool) -> None:
    before = scoreboard()
    before[374:408, 572:1348] = (50, 58, 40)
    if own_row:
        cv2.rectangle(before, (572, 374), (1347, 407), (120, 230, 220), 2)
    cv2.putText(before, "4 / 7", (858, 397), 0, 0.55, (150, 150, 150), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    text = part(before, (855, 380, 910, 402)).min(axis=2) >= 140
    changed = np.abs(part(before, (855, 380, 910, 402)) - part(after, (855, 380, 910, 402)))
    assert text.any() and changed[text].max() == 0


def test_revival_hides_both_names_and_keeps_the_ring_and_portraits() -> None:
    before = np.full((1080, 1920, 3), 100, np.uint8)
    before[96:130, 1560:1900] = (87, 80, 224)
    portrait = np.random.default_rng(1).integers(0, 255, (34, 58, 3), np.uint8)
    before[96:130, 1560:1618] = before[96:130, 1842:1900] = portrait
    white = (250, 250, 250)
    cv2.putText(before, "one", (1640, 119), 0, 0.5, white, 1, cv2.LINE_AA)
    cv2.putText(before, "other", (1760, 119), 0, 0.5, white, 1, cv2.LINE_AA)
    cv2.circle(before, (1715, 113), 20, white, 3, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (1636, 102, 1685, 124))
    assert is_plain(after, (1758, 102, 1835, 124))
    for kept in ((1560, 96, 1612, 130), (1693, 100, 1737, 126), (1843, 96, 1900, 130)):
        assert is_same(before, after, kept)


def test_first_feed_entry_fading_away_has_no_letters_left() -> None:
    before = np.full((1080, 1920, 3), (110, 120, 70), np.uint8)
    entry = np.zeros_like(before)
    draw_feed_entry(entry, (110, 120, 70))
    before[136:170, 1480:1900] = entry[96:130, 1480:1900]  # the next one, still whole
    faint = before[96:130, 1480:1900].astype(int) * 0.8 + entry[96:130, 1480:1900] * 0.2
    before[96:130, 1480:1900] = faint.astype(np.uint8)
    name = (1550, 104, 1640, 122)
    assert np.abs(np.diff(part(before, name), axis=1)).max() > 15
    after = hide_names([before])[0]

    assert np.abs(np.diff(part(after, name), axis=1)).max() < 8


def test_agents_page_hides_the_players_name_only() -> None:
    before = np.full((1080, 1920, 3), (34, 26, 18), np.uint8)
    cv2.putText(before, "AGENT", (850, 80), 0, 1.9, (255, 255, 255), 8, cv2.LINE_AA)
    cv2.putText(before, "somebody", (912, 113), 0, 0.6, (130, 125, 120), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (905, 95, 1015, 120))
    assert is_same(before, after, (800, 20, 1130, 90))


def test_long_name_between_portrait_and_figure_in_the_report_is_hidden() -> None:
    before = np.full((1080, 1920, 3), 45, np.uint8)
    before[:, :1505] = before[:, 1905:] = 90
    cv2.rectangle(before, (1690, 460), (1768, 486), (255, 255, 255), -1)  # weapon
    cv2.rectangle(before, (1620, 455), (1669, 508), (150, 110, 170), -1)  # portrait
    cv2.rectangle(before, (1790, 455), (1812, 508), (240, 240, 240), -1)  # figure
    cv2.putText(before, "longsomebody", (1670, 503), 0, 0.52, (170, 170, 170), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (1672, 492, 1786, 507))
    assert is_same(before, after, (1690, 460, 1768, 484))


@pytest.mark.parametrize("scene", [(150, 150, 150), (30, 20, 25)])
def test_speaking_members_tag_is_hidden_as_far_as_its_box(scene: tuple[int, int, int]) -> None:
    """In a dark scene the end of the box cannot be seen; another image shows it."""
    images = []
    for colour in ((150, 150, 150), scene):
        image = np.full((1080, 1920, 3), colour, np.uint8)
        cv2.circle(image, (47, 82), 15, (200, 150, 220), -1, cv2.LINE_AA)
        cv2.rectangle(image, (78, 72), (310, 93), (30, 28, 28), -1)
        cv2.putText(image, "somebody with a tag", (84, 88), 0, 0.5, (250, 250, 250), 1, cv2.LINE_AA)
        cv2.putText(image, "TAGS", (262, 88), 0, 0.5, (250, 250, 250), 1, cv2.LINE_AA)
        images.append(image)
    after = hide_names(images)[1]

    assert is_plain(after, (84, 75, 305, 90))
    assert is_same(images[1], after, (330, 60, 480, 500))


def test_message_fading_from_the_chat_is_hidden() -> None:
    before = np.full((1080, 1920, 3), (70, 62, 55), np.uint8)
    cv2.putText(
        before, "(Team) somebody: hello", (39, 1018), 0, 0.5, (110, 100, 95), 1, cv2.LINE_AA
    )
    after = hide_names([before])[0]

    assert is_plain(after, (36, 1002, 300, 1022))


def test_card_left_over_after_the_buy_phase_is_hidden() -> None:
    before = np.full((1080, 1920, 3), (120, 128, 124), np.uint8)
    name = draw_card(before, 1000, 420)
    after = hide_names([before])[0]

    assert is_plain(after, name)
    assert is_same(before, after, (1000, 424, 1050, 480))


def test_smaller_images_are_hidden_at_the_same_places() -> None:
    small = cv2.resize(frame("r2_death_ui_148.000s.jpg"), (1600, 900), interpolation=cv2.INTER_AREA)
    after = hide_names([small])[0]

    assert after.shape == small.shape
    assert is_plain(after, (1312, 88, 1365, 102))
    assert is_plain(after, (1470, 88, 1528, 102))


def test_image_whose_names_cannot_be_hidden_is_not_sendable() -> None:
    square = cv2.imencode(".png", np.zeros((600, 800, 3), np.uint8))[1].tobytes()
    for data in (b"", b"not an image", square):
        assert not can_hide_names(data)
        with pytest.raises(UnsendableImage):
            remote_images([data])


class RecordingTransport:
    model = "vision-model"

    def __init__(self) -> None:
        self.content: list[dict[str, Any]] = []

    def __call__(self, content: list[dict[str, Any]], schema: dict[str, Any]) -> dict[str, Any]:
        self.content = content
        return {"ok": True}


def test_semantic_vision_gets_hidden_copies() -> None:
    data = (FRAMES / "r2_death_ui_148.000s.jpg").read_bytes()
    original = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
    inner = RecordingTransport()
    transport = NameHidingTransport(inner)
    content = [
        {"type": "input_text", "text": "instructions"},
        {"type": "input_image", "image_url": original},
    ]

    assert transport(content, {}) == {"ok": True}

    assert IMAGE_PRIVACY_VERSION in transport.model  # answers about other copies are not reused
    images = [item for item in inner.content if item["type"] == "input_image"]
    assert len(images) == 1 and images[0]["image_url"] != original
    sent = cv2.imdecode(
        np.frombuffer(base64.b64decode(images[0]["image_url"].split(",")[1]), np.uint8), 1
    )
    assert part(sent, (1764, 106, 1830, 120)).std(axis=(0, 1)).max() < 4
    assert content[1]["image_url"] == original


def test_semantic_vision_sends_nothing_when_an_image_cannot_be_hidden() -> None:
    inner = RecordingTransport()
    content = [{"type": "input_image", "image_url": "data:image/jpeg;base64,AAAA"}]
    with pytest.raises(UnsendableImage):
        NameHidingTransport(inner)(content, {})
    assert inner.content == []


def test_feed_entry_whose_victims_half_is_still_pale_is_hidden() -> None:
    background = (150, 150, 150)
    before = np.full((1080, 1920, 3), background, np.uint8)
    draw_feed_entry(before, background)
    pale = before[96:130, 1764:1842] * 0.15 + np.array(background) * 0.85
    before[96:130, 1764:1842] = pale.astype(np.uint8)
    after = hide_names([before])[0]

    assert is_plain(after, (1548, 102, 1640, 124))
    for kept in ((1480, 96, 1532, 130), (1646, 96, 1755, 130), (1843, 96, 1900, 130)):
        assert is_same(before, after, kept)


def test_letters_before_a_bar_that_slides_in_are_hidden() -> None:
    before = np.full((1080, 1920, 3), (60, 60, 60), np.uint8)
    portrait = np.random.default_rng(1).integers(0, 255, (34, 58, 3), np.uint8)
    before[96:130, 1440:1498] = before[96:130, 1842:1900] = portrait
    before[96:130, 1498:1842] = (87, 80, 224)
    before[96:130, 1498:1590] = (70, 66, 90)  # the bar is not here yet, the name is
    cv2.putText(before, "somebody", (1506, 119), 0, 0.55, (250, 250, 250), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (1504, 102, 1840, 124))
    assert is_same(before, after, (1440, 96, 1496, 130))


def test_entry_that_moves_up_while_it_fades_has_no_letters_left() -> None:
    background = (110, 60, 90)
    before = np.full((1080, 1920, 3), background, np.uint8)
    entry = np.full_like(before, background)
    draw_feed_entry(entry, background)
    faint = np.full(3, background) * 0.8 + entry[96:130, 1480:1900] * 0.2
    before[90:124, 1480:1900] = faint.astype(np.uint8)
    names = ((1550, 98, 1640, 116), (1784, 98, 1836, 116))
    after = hide_names([before])[0]

    for name in names:
        assert np.abs(np.diff(part(before, name), axis=1)).max() > 15
        assert np.abs(np.diff(part(after, name), axis=1)).max() < 8


def test_red_hair_on_a_revival_is_not_the_boundary_of_the_teams() -> None:
    before = np.full((1080, 1920, 3), 100, np.uint8)
    before[96:130, 1580:1900] = (172, 209, 111)
    portrait = np.full((34, 58, 3), (150, 170, 200), np.uint8)
    portrait[:, 30:] = (60, 50, 200)  # red up to the band
    before[96:130, 1580:1638] = portrait
    before[96:130, 1842:1900] = portrait
    white = (250, 250, 250)
    cv2.putText(before, "one", (1648, 119), 0, 0.5, white, 1, cv2.LINE_AA)
    cv2.putText(before, "other", (1762, 119), 0, 0.5, white, 1, cv2.LINE_AA)
    cv2.circle(before, (1722, 113), 20, white, 3, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (1646, 102, 1690, 124))
    assert is_plain(after, (1760, 102, 1836, 124))
    for kept in ((1300, 90, 1625, 134), (1700, 100, 1744, 126), (1843, 96, 1900, 130)):
        assert is_same(before, after, kept)


def test_name_behind_the_minimap_goes_and_the_map_stays() -> None:
    before = buy_phase(np.full((1080, 1920, 3), (80, 82, 90), np.uint8))
    draw_card(before, 60, 300)
    floor = [(40, 140, 200, 290), (190, 200, 260, 420), (260, 300, 420, 380)]
    for x0, y0, x1, y1 in floor:
        cv2.rectangle(before, (x0, y0), (x1, y1), (118, 118, 118), -1)
    cv2.circle(before, (330, 340), 12, (190, 230, 60), -1, cv2.LINE_AA)  # a teammate
    shown = (134, 306, 186, 326)  # the first letters, left of the floor
    after = hide_names([before])[0]

    assert np.abs(np.diff(part(before, shown), axis=1)).max() > 40
    assert np.abs(np.diff(part(after, shown), axis=1)).max() < 15
    for x0, y0, x1, y1 in floor:
        assert is_same(before, after, (x0, y0, x1, y1))


def test_green_name_with_its_letters_run_together_is_hidden() -> None:
    before = buy_phase(np.full((1080, 1920, 3), (96, 100, 104), np.uint8))
    cv2.putText(before, "somebody", (700, 620), 0, 0.6, (118, 150, 115), 2, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (702, 606, 780, 624))


def test_notification_is_hidden_when_compression_spreads_its_colour() -> None:
    scene = np.full((1080, 1920, 3), (20, 30, 34), np.uint8)
    before = scene.copy()
    cv2.rectangle(before, (10, 10), (309, 76), (53, 48, 47), -1)
    cv2.putText(before, "somebody", (76, 38), 0, 0.6, (240, 240, 240), 1, cv2.LINE_AA)
    noise = np.random.default_rng(5).integers(-5, 6, (1080, 1920, 3))
    before = np.clip(before + noise, 0, 255).astype(np.uint8)
    after = hide_names([before])[0]
    assert is_plain(after, (12, 12, 308, 75))

    # A dark wall of the same colour has no edges there.
    wall = np.clip(np.full_like(before, (53, 48, 47)) + noise, 0, 255).astype(np.uint8)
    assert is_same(wall, hide_names([wall])[0], (60, 12, 440, 48))


def test_white_names_that_touch_each_other_are_hidden_in_the_buy_phase() -> None:
    before = buy_phase(np.full((1080, 1920, 3), (90, 100, 95), np.uint8))
    for name, place in (("ooooooo", (900, 600)), ("HH", (900, 610))):
        cv2.putText(before, name, place, 0, 0.45, (255, 255, 255), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (900, 592, 965, 610))


def test_rest_of_a_white_name_behind_a_marker_is_hidden_in_the_buy_phase() -> None:
    before = buy_phase(np.full((1080, 1920, 3), (90, 100, 95), np.uint8))
    cv2.putText(before, "somebody", (850, 600), 0, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
    cv2.putText(before, "else", (985, 600), 0, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
    cv2.putText(before, "nn", (950, 600), 0, 0.55, (90, 220, 200), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_plain(after, (850, 588, 1020, 602))


def test_white_hat_on_the_killers_portrait_is_not_the_weapon() -> None:
    before = np.full((1080, 1920, 3), 60, np.uint8)
    draw_feed_entry(before, (60, 60, 60))
    # A pistol instead of the rifle, and a hat at the upper edge of the portrait.
    before[96:130, 1540:1700] = before[96:130, 1480:1640].copy()
    before[96:130, 1480:1540] = 60
    before[96:130, 1698:1726] = before[96:130, 1730:1731]
    cv2.rectangle(before, (1722, 103), (1749, 122), (250, 250, 250), -1)
    cv2.rectangle(before, (1546, 96), (1592, 114), (250, 250, 250), -1)
    after = hide_names([before])[0]

    assert is_plain(after, (1608, 102, 1690, 124))
    assert is_same(before, after, (1200, 90, 1588, 135))


def test_markers_on_the_minimap_stay_when_cards_are_behind_them() -> None:
    before = buy_phase(np.full((1080, 1920, 3), (80, 82, 90), np.uint8))
    draw_card(before, 60, 300)
    cv2.rectangle(before, (120, 332), (420, 460), (118, 118, 118), -1)
    markers = {
        (150, 316): (60, 60, 125),  # an enemy
        (182, 316): (190, 130, 110),  # the cross of a dead teammate
        (214, 316): (20, 20, 20),  # an ability, with its white sign
    }
    for centre, colour in markers.items():
        cv2.circle(before, centre, 11, colour, -1, cv2.LINE_AA)
    cv2.rectangle(before, (210, 311), (218, 321), (250, 250, 250), -1)
    after = hide_names([before])[0]

    for x, y in markers:
        assert is_same(before, after, (x - 12, y - 12, x + 13, y + 13))


def test_card_beside_the_report_does_not_cover_the_damage() -> None:
    before = buy_phase(np.full((1080, 1920, 3), 90, np.uint8))
    before[380:700, 1510:1900] = 45
    cv2.putText(before, "BATTLE REPORT", (1620, 400), 0, 0.6, (240, 240, 240), 2, cv2.LINE_AA)
    draw_card(before, 1350, 430, "somebody els")
    before[430:495, 1510:1900] = 45
    cv2.putText(before, "159", (1520, 455), 0, 0.9, (255, 255, 255), 2, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_same(before, after, (1518, 430, 1580, 458))
    assert is_plain(after, (1426, 436, 1508, 458))


def test_crosshair_stays_in_the_buy_phase() -> None:
    before = buy_phase(np.full((1080, 1920, 3), (90, 100, 95), np.uint8))
    cv2.putText(before, "somebodyelse", (900, 546), 0, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_same(before, after, (947, 527, 973, 553))
    assert is_plain(after, (902, 534, 944, 548))


def draw_voice_label(image: np.ndarray, row: int, end: int = 200) -> Box:
    """A member of the Discord overlay who is not speaking; returns where the name is."""
    y = 82 + 38 * row
    for box in ((32, y - 15, 62, y + 15), (78, y - 10, end, y + 11)):
        x0, y0, x1, y1 = box
        image[y0:y1, x0:x1] = (image[y0:y1, x0:x1] * 0.62).astype(np.uint8)
    place = (84, y - 8, end - 6, y + 9)
    cv2.putText(image, "somebody", (84, y + 5), 0, 0.5, (135, 135, 135), 1, cv2.LINE_AA)
    return place


def steps(image: np.ndarray, box: Box) -> int:
    return int(np.abs(np.diff(part(image, box), axis=1)).max())


def test_voice_row_whose_left_side_is_unclear_is_hidden() -> None:
    before = np.full((1080, 1920, 3), 150, np.uint8)
    draw_voice_label(before, 0)
    # The floor of the minimap ends where the second label starts.
    before[106:134, 60:78] = 92
    name = draw_voice_label(before, 1)
    after = hide_names([before])[0]

    assert steps(before, name) > 12
    assert steps(after, name) < 6
    assert is_same(before, after, (60, 180, 480, 500))  # no third row


def test_voice_row_that_seems_too_short_is_hidden_to_its_end() -> None:
    before = np.full((1080, 1920, 3), 150, np.uint8)
    name = draw_voice_label(before, 0, end=280)
    cv2.putText(before, "tag", (240, 87), 0, 0.5, (135, 135, 135), 1, cv2.LINE_AA)
    # Behind its right half the scene is dark, as if the box ended there.
    before[60:72, 160:300] = before[93:104, 160:300].mean(axis=(0, 1)) * 0.6
    before[93:104, 160:300] = before[60, 160]
    after = hide_names([before])[0]

    assert steps(before, name) > 12
    assert steps(after, (84, 78, 274, 90)) < 8


FLOOR = (116, 118, 117)


def draw_player(image: np.ndarray, centre: tuple[int, int], ring: tuple[int, int, int]) -> None:
    cv2.circle(image, centre, 9, (70, 80, 110), -1, cv2.LINE_AA)
    cv2.circle(image, centre, 9, ring, 2, cv2.LINE_AA)


def around(centre: tuple[int, int], radius: int = 11) -> Box:
    x, y = centre
    return (x - radius, y - radius, x + radius + 1, y + radius + 1)


@pytest.mark.parametrize("ring", [(120, 175, 175), (150, 175, 135), (75, 75, 140)])
def test_pale_ring_of_a_player_stays_when_a_card_is_behind_it(ring: tuple[int, int, int]) -> None:
    before = buy_phase(np.full((1080, 1920, 3), (80, 82, 90), np.uint8))
    draw_card(before, 60, 300)
    cv2.rectangle(before, (120, 328), (420, 460), FLOOR, -1)
    centre = (160, 318)
    draw_player(before, centre, ring)
    after = hide_names([before])[0]

    assert is_same(before, after, around(centre))


@pytest.mark.parametrize("ring", [(120, 200, 200), (170, 220, 90)])
def test_player_on_the_minimap_stays_under_a_voice_row(ring: tuple[int, int, int]) -> None:
    before = np.full((1080, 1920, 3), 150, np.uint8)
    cv2.rectangle(before, (60, 100), (420, 460), FLOOR, -1)
    draw_voice_label(before, 0)
    name = draw_voice_label(before, 1)
    centre = (180, 120)
    draw_player(before, centre, ring)
    after = hide_names([before])[0]

    assert is_same(before, after, around(centre))
    x0, y0, _, y1 = name
    assert steps(before, (x0, y0, 150, y1)) > 12
    assert steps(after, (x0, y0, 150, y1)) < 8


def test_cross_of_a_dead_player_stays_under_a_voice_row() -> None:
    before = np.full((1080, 1920, 3), 150, np.uint8)
    cv2.rectangle(before, (60, 100), (420, 460), FLOOR, -1)
    draw_voice_label(before, 0)
    draw_voice_label(before, 1)
    for a, b in (((174, 114), (186, 126)), ((174, 126), (186, 114))):
        cv2.line(before, a, b, (220, 130, 30), 3, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_same(before, after, around((180, 120), 8))


def test_wide_red_badge_does_not_bring_back_the_letters_beside_it() -> None:
    before = np.full((1080, 1920, 3), 150, np.uint8)
    cv2.rectangle(before, (60, 100), (420, 460), FLOOR, -1)
    draw_voice_label(before, 0)
    name = draw_voice_label(before, 1)
    cv2.rectangle(before, (204, 111), (244, 129), (60, 30, 200), -1)
    after = hide_names([before])[0]

    assert steps(before, name) > 12
    assert steps(after, (name[0], name[1], 190, name[3])) < 8


def test_writing_of_the_scene_around_the_crosshair_is_not_a_card() -> None:
    before = buy_phase(np.full((1080, 1920, 3), (60, 60, 120), np.uint8))
    cv2.putText(before, "SAFELY", (960, 572), 0, 0.55, (120, 160, 130), 2, cv2.LINE_AA)
    after = hide_names([before])[0]

    assert is_same(before, after, (924, 504, 996, 576))
