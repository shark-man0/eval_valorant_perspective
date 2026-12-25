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
