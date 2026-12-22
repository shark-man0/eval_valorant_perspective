import cv2
import numpy as np

from tests.unit.test_shared_game_timeline import obs
from valorant_ai_coach.knowledge.top_bar import CENTRE_BOX
from valorant_ai_coach.temporal import decimal_timer as dt

WHITE = (255, 255, 255)
GREY, RED, TINTED = (110, 110, 110), (30, 30, 190), (110, 90, 150)


def frame(form="dd.dd", pill=GREY, digits="070L"):
    image = np.full((1080, 1920, 3), 60, np.uint8)
    x0, y0, _, _ = CENTRE_BOX
    cv2.rectangle(image, (x0 + 18, y0 + 24), (x0 + 130, y0 + 62), pill, -1)

    def glyph(centre, kind):  # strokes of a "0", "7" or "L"
        left, top = x0 + centre - 6, y0 + 31
        right, bottom = left + 11, top + 22
        for shown, a, b in (("07", (left, top), (right, top)),
                            ("07", (right, top), (right, bottom)),
                            ("0L", (left, top), (left, bottom)),
                            ("0L", (left, bottom), (right, bottom))):
            if kind in shown:
                cv2.line(image, a, b, WHITE, 2)

    def dot(x, y):
        cv2.rectangle(image, (x0 + x, y0 + y), (x0 + x + 3, y0 + y + 3), WHITE, -1)

    if form == "dd.dd":
        for centre, kind in zip(dt.DIGIT_CENTRES, digits, strict=True):
            glyph(centre, kind)
        dot(72, 51)
    elif form == "m:ss":
        for centre, kind in zip((53, 79, 95), digits, strict=False):
            glyph(centre, kind)
        dot(63, 37)
        dot(63, 51)
    return image


def sample(i):
    return obs(i * 10)["sample"]


def read(frames):
    return dt.decimal_rows([(sample(i), dt.measure_frame(f)) for i, f in frames.items()])


def signals(frames):
    return [row["signals"] for row in read(frames)["observations"]]


def test_only_the_decimal_form_is_measured():
    assert dt.measure_frame(frame())["digits"] is not None
    assert dt.measure_frame(frame("m:ss"))["digits"] is None
    assert dt.measure_frame(frame("", RED))["digits"] is None


def test_colour_decides_a_single_sample_unless_it_is_unclear():
    frames = {0: frame(pill=RED), 10: frame(), 20: frame(pill=TINTED), 30: frame("m:ss")}
    result = read(frames)
    assert [row["signals"] for row in result["observations"]] == [["active"], ["result"]]
    assert all(row["context"]["unqualified_round_model"] is True
               for row in result["observations"])
    assert result["counts"] == {"measured": 4, "running": 1, "stopped": 1, "unclear": 1}
    assert result["qualified"] is False and result["formal_outputs"] == 0


def test_changing_digits_run_whatever_the_light_on_the_pill():
    assert signals({0: frame(pill=RED, digits="070L"), 1: frame(digits="0L0L"),
                    2: frame(pill=RED, digits="070L")}) == [["active"]] * 3


def test_unchanged_digits_stand_still_whatever_the_light_on_the_pill():
    assert signals({0: frame(), 1: frame(pill=RED), 2: frame(pill=TINTED)}) == [["result"]] * 3


def test_digits_that_stay_and_change_claim_nothing():
    result = read({0: frame(), 1: frame(), 2: frame(digits="0L0L")})
    assert [r["signals"] for r in result["observations"]] == [["result"], ["active"]]
    assert result["counts"]["unclear"] == 1
