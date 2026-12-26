from __future__ import annotations

import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from valorant_ai_coach.knowledge import label_reader, load_game_knowledge
from valorant_ai_coach.knowledge.label_reader import (
    LOCATION_ROI,
    WEAPON_ROI,
    LabelReaders,
    LocationLabelReader,
    WeaponLabelReader,
    common_maps,
)
from valorant_ai_coach.resources import resource_path

FRAMES = Path("ValorantData/valorant_e2e_validation_pack_v3/assets/reference_frames")
# What the frames show, read by eye (AI visual, one match). Frames that are not listed
# show no readable name: a banner, a menu that blurs the HUD, or no equipped weapon.
LOCATIONS = {
    "A ロビー": "r1_buy_location_a_lobby_003.500s",
    "A メイン": """r1_astral1_after_012.500s r1_astral1_first_absent_012.200s
        r1_astral1_first_present_010.200s r1_astral1_last_absent_010.100s
        r1_astral1_last_present_012.100s r1_astral2_after_028.500s r1_astral2_before_016.500s
        r1_astral2_core_017.000s r1_astral2_core_028.000s r1_astral2_first_absent_028.500s
        r1_astral2_first_present_016.500s r1_astral2_last_absent_016.400s
        r1_astral2_last_present_028.400s r1_astral_core_010.500s r1_round_start_after_004.150s
        r1_round_start_before_004.100s""",
    "中央 ファウンテン": """r1_muzzle_1_073.950s r1_muzzle_3_074.380s r1_nonself_killfeed_047.500s
        r1_post_smoke_070.500s r1_pre_smoke_058.500s r1_reload_072.800s
        r1_reload_before_complete_073.300s r1_reload_complete_073.400s r1_shot_alive_074.250s
        r1_smoke_core_059.500s r1_smoke_core_070.000s r1_smoke_first_absent_070.300s
        r1_smoke_first_present_059.500s r1_smoke_last_absent_059.400s
        r1_smoke_last_present_070.200s r2_spectator_chamber_151.000s""",
    "B ロビー": """r2_astral1_first_absent_112.500s r2_astral1_first_present_111.300s
        r2_astral1_last_absent_111.100s r2_astral1_last_present_112.400s
        r2_buy2_first_absent_110.850s r2_buy2_last_absent_107.950s r2_buy_menu_108.000s
        r2_post_astral1_112.600s r2_round_start_after_111.450s r2_round_start_before_111.400s""",
    "B メイン": """r2_astral2_after_120.500s r2_astral2_before_115.500s r2_astral2_core_116.000s
        r2_astral2_core_119.500s r2_astral2_first_absent_120.200s
        r2_astral2_first_present_115.600s r2_astral2_last_absent_115.500s
        r2_astral2_last_present_120.100s r2_damaged_hp22_147.600s r2_hp80_143.000s
        r2_predeath_hp80_147.500s r2_spectator_trigger_firing_170.000s""",
    "アタック側 スポーン": """r2_buy1_first_absent_091.450s r2_buy1_last_absent_083.250s
        r2_buy_live_105.000s r2_buy_phase_082.000s""",
}
# Three Vandals and Classics with skins, a Guardian with another, a plain Warden: the
# client prints the base weapon's name for all of them. The melee name of the buy
# location frame is fading out.
WEAPONS = {
    "クラシック": """r1_astral1_after_012.500s r1_astral2_before_016.500s
        r1_astral2_last_absent_016.400s r1_muzzle_1_073.950s r1_muzzle_3_074.380s
        r1_nonself_killfeed_047.500s r1_post_smoke_070.500s r1_pre_smoke_058.500s
        r1_reload_072.800s r1_reload_before_complete_073.300s r1_reload_complete_073.400s
        r1_shot_alive_074.250s r1_smoke_core_070.000s r1_smoke_first_absent_070.300s
        r1_smoke_last_present_070.200s r2_astral1_last_absent_111.100s
        r2_buy1_last_absent_083.250s r2_buy_phase_082.000s""",
    "近接武器": """r1_astral1_last_absent_010.100s r1_buy_location_a_lobby_003.500s
        r1_round_start_after_004.150s r1_round_start_before_004.100s""",
    "ガーディアン": """r2_astral2_after_120.500s r2_astral2_before_115.500s
        r2_astral2_last_absent_115.500s r2_buy2_first_absent_110.850s
        r2_damaged_hp22_147.600s r2_hp80_143.000s r2_predeath_hp80_147.500s""",
    "ウォーデン": """r2_buy1_first_absent_091.450s r2_buy2_last_absent_107.950s
        r2_buy_live_105.000s r2_buy_menu_108.000s""",
    "ヴァンダル": """r2_spectator_chamber_151.000s r2_spectator_map_150.500s
        r2_spectator_trigger_firing_170.000s""",
}


def _by_frame(truth: dict[str, str]) -> dict[str, str]:
    return {name: text for text, names in truth.items() for name in names.split()}


@pytest.fixture(scope="module")
def location() -> LocationLabelReader:
    return LocationLabelReader()


@pytest.fixture(scope="module")
def weapon() -> WeaponLabelReader:
    return WeaponLabelReader()


def _frame(name: str) -> np.ndarray:
    image = cv2.imread(str(FRAMES / f"{name}.jpg"))
    assert image is not None
    return image


def test_reads_the_names_on_every_repository_frame(location, weapon) -> None:
    places, weapons = _by_frame(LOCATIONS), _by_frame(WEAPONS)
    names = sorted(path.stem for path in FRAMES.glob("*.jpg"))
    assert len(names) == 75 and {*places, *weapons} <= set(names)
    wrong = []
    for name in names:
        image = _frame(name)
        read = location.read(image).text, location.read(image, "Summit").text
        if read != (places.get(name), places.get(name)):
            wrong.append((name, read))
        if weapon.read(image).text != weapons.get(name):
            wrong.append((name, weapon.read(image)))
    assert wrong == []


def test_readings_carry_the_canonical_names(location, weapon) -> None:
    image = _frame("r2_spectator_trigger_firing_170.000s")
    place, held = location.read(image), weapon.read(image)
    assert (place.name, place.super_region, place.region) == ("B Main", "B", "Main")
    assert "Summit" in place.maps and "Haven" not in place.maps
    assert (held.name, held.slot) == ("Vandal", "primary")
    x0, y0, x1, y1 = LOCATION_ROI
    assert location.read(image[y0:y1, x0:x1]) == place
    x0, y0, x1, y1 = WEAPON_ROI
    assert weapon.read(image[y0:y1, x0:x1]) == held
    row = LabelReaders().read(image, [])
    assert row["location"]["name"] == "B Main" and row["weapon"]["name"] == "Vandal"
    json.dumps(row)


def _printed(reader, texts: list[tuple[str, float, float]], roi, seed: int) -> np.ndarray:
    """The words' own templates over a smooth, coloured background."""
    rng = np.random.default_rng(seed)
    x0, y0, x1, y1 = roi
    noise = rng.integers(20, 190, (4, 8, 3)).astype(np.uint8)
    image = cv2.resize(noise, (x1 - x0, y1 - y0), interpolation=cv2.INTER_CUBIC)
    for text, x, y in texts:
        word = reader.words[text]
        height, width = word.strokes.shape
        left, top = round(x) + word.offset[0] - x0, round(y) + word.offset[1] - y0
        assert left >= 0 and top >= 0
        part = image[top:top + height, left:left + width]
        assert part.shape[:2] == word.strokes.shape
        ink = word.strokes[:, :, None] / 255.0
        part[:] = (part * (1 - ink) + 240 * ink).astype(np.uint8)
    return image


def test_every_region_name_of_every_map_is_told_apart(location) -> None:
    # Split's vent and the bend of Abyss and Summit differ in two small dots: too close
    # to call unless the map is known.
    close = {"中央 ベント", "中央 ベンド"}
    wrong = []
    for seed, (text, in_maps) in enumerate(location.labels.items()):
        first, second = text.split(" ", 1)
        a, b = location.words[first].advance, location.words[second].advance
        x = label_reader.LOCATION_CENTER_X - (a + label_reader.WORD_GAP + b) / 2
        image = _printed(location, [
            (first, x, label_reader.LOCATION_Y),
            (second, x + a + label_reader.WORD_GAP, label_reader.LOCATION_Y),
        ], LOCATION_ROI, seed)
        if location.read(image).text != (None if text in close else text):
            wrong.append((text, location.read(image)))
        wrong += [(text, name) for name in in_maps if location.read(image, name).text != text]
        if text in close:
            found = location.read(image).by_map
            wrong += [(text, name) for name in in_maps if found.get(name) != text]
    assert len(location.labels) == 151 and wrong == []


def test_every_weapon_name_is_told_apart_and_only_in_its_own_row(weapon) -> None:
    for seed, (text, slot) in enumerate(weapon.slots.items()):
        x = label_reader.WEAPON_RIGHT_X - weapon.words[text].advance
        for row, y in label_reader.WEAPON_ROWS.items():
            read = weapon.read(_printed(weapon, [(text, x, y)], WEAPON_ROI, seed))
            assert read.text == (text if row == slot else None), (text, row, read)


@pytest.mark.parametrize(("slide", "rise"), [(0, 7), (0, 11), (0, 14), (5, 0), (5, 11)])
def test_a_weapon_name_may_be_pushed_up_or_still_sliding_in(weapon, slide, rise) -> None:
    # A wrapped skin name pushes it up; a weapon just drawn lies further left.
    for seed, (text, slot) in enumerate(weapon.slots.items()):
        x = label_reader.WEAPON_RIGHT_X - weapon.words[text].advance - slide
        y = label_reader.WEAPON_ROWS[slot] - rise
        assert weapon.read(_printed(weapon, [(text, x, y)], WEAPON_ROI, seed)).text == text


def test_one_printed_name_can_mean_two_regions(location) -> None:
    text = "A スロープ"
    a, b = (location.words[part].advance for part in text.split(" "))
    x = label_reader.LOCATION_CENTER_X - (a + label_reader.WORD_GAP + b) / 2
    image = _printed(location, [("A", x, label_reader.LOCATION_Y),
                                ("スロープ", x + a + label_reader.WORD_GAP,
                                 label_reader.LOCATION_Y)], LOCATION_ROI, 0)
    unknown = location.read(image)
    assert (unknown.text, unknown.name, unknown.maps) == (text, None, ("Split", "Breeze"))
    assert location.read(image, "Split").name == "A Ramps"
    assert location.read(image, "Breeze").name == "A Ramp"
    assert location.read(image, "Haven").text is None


def test_names_seen_narrow_the_map_down(location) -> None:
    readings = [location.read(_frame(names.split()[0])) for names in LOCATIONS.values()]
    assert common_maps(readings) == ("Summit",)
    unread = location.read(np.zeros((1080, 1920, 3), np.uint8))
    assert unread.text is None and common_maps([unread]) == ()
    assert common_maps([*readings, unread]) == ("Summit",)


def test_other_frame_sizes(location, weapon) -> None:
    image = _frame("r2_buy_live_105.000s")
    larger = cv2.resize(image, (2560, 1440), interpolation=cv2.INTER_CUBIC)
    assert location.read(larger).name == "Attacker Side Spawn"
    assert weapon.read(larger).name == "Warden"
    with pytest.raises(ValueError, match="16:9"):
        location.read(image[:, :1440])
    with pytest.raises(ValueError, match="Unknown map"):
        location.read(image, "Nowhere")


def test_templates_cover_the_committed_vocabulary(location, weapon) -> None:
    path = resource_path(label_reader.template_path())
    data = json.loads(path.read_text(encoding="utf-8"))
    knowledge = load_game_knowledge()
    source = resource_path(data["words_from"]).read_bytes()
    assert hashlib.sha256(source).hexdigest() == data["words_sha256"]
    assert set(weapon.words) == {w.names["ja-JP"] for w in knowledge.weapons}
    assert set(location.words) == {
        part for m in knowledge.maps for c in m.callouts for part in c.names["ja-JP"]}
    ledger = json.loads(
        resource_path("config/game_knowledge/source_ledger_v1.json").read_text("utf-8"))
    entry = next(s for s in ledger["sources"] if s["id"] == data["source_id"])
    assert entry["committed_files"] == {
        label_reader.template_path(): hashlib.sha256(path.read_bytes()).hexdigest()}
    for style in data["styles"].values():
        assert entry["font_files"][style["font"]] == style["font_sha256"]
