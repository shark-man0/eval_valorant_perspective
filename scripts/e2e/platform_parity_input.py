"""Make the one input bundle that every operating system analyses (Issue #36).

The bundle is made once and handed to each runner, so a difference between two results
never comes from the encoder or from a reference picture drawn differently.

``stills.mp4`` shows public reference frames of the Validation Pack for one second each,
with the scene sliding under a fixed HUD. ``hud.mp4`` draws a HUD whose timer, scores, HP
and phase banners walk through one whole Round and the start of the next one, so that the
application pipeline has something to read. Neither says anything about accuracy.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.hud.calibrate import create_anchor_profile
from valorant_ai_coach.hud.layout import HudLayout
from valorant_ai_coach.hud.spectator import panel_components
from valorant_ai_coach.hud.timer_glyphs import StrictTimerGlyphReader
from valorant_ai_coach.knowledge import ammo_reader, score_reader
from valorant_ai_coach.knowledge.second_features import TOP_BAR_ROI, crop
from valorant_ai_coach.resources import resource_path

ImageU8 = NDArray[np.uint8]
ROOT = Path(__file__).resolve().parents[2]
FRAMES = ROOT / "ValorantData/valorant_e2e_validation_pack_v3/assets/reference_frames"
SIZE = (1920, 1080)
FONT = cv2.FONT_HERSHEY_SIMPLEX
# The part of a still that moves: nothing of the HUD lies in it.
SCENE = (640, 480, 1420, 850)
STILL_FPS, HUD_FPS = 60, 30
HUD_SECONDS = 6
MANIFEST = "manifest.json"

# Reference frame -> what its HUD shows: timer, magazine, reserve (None: not shown).
# Read by eye from the public frames; used only to cut digit templates out of them.
STILLS: dict[str, tuple[str | None, str | None, str | None]] = {
    "r1_buy_location_a_lobby_003.500s": ("0:00", None, None),
    "r1_round_start_after_004.150s": ("1:39", None, None),
    "r1_astral_core_010.500s": ("1:33", None, None),
    "r1_astral1_after_012.500s": ("1:31", "12", "36"),
    "r1_nonself_killfeed_047.500s": ("0:56", None, "36"),
    "r1_smoke_core_059.500s": ("0:44", None, None),
    "r1_reload_072.800s": ("0:31", "9", "36"),
    "r1_shot_alive_074.250s": ("0:29", "10", "33"),
    "r1_death_first_visible_074.400s": ("0:29", None, None),
    "r1_round_end_ui_080.000s": ("0:01", None, None),
    "r2_buy1_last_absent_083.250s": ("0:28", None, None),
    "r2_buy_menu_084.000s": ("0:27", None, None),
    "r2_buy1_first_absent_091.450s": ("0:19", "18", "36"),
    "r2_buy2_last_absent_107.950s": ("0:03", "14", "36"),
    "r2_hp80_143.000s": ("1:08", "12", "31"),
    "r2_damaged_hp22_147.600s": ("1:03", "12", "31"),
    "r2_death_ui_148.000s": ("1:03", None, None),
    "r2_expanded_map_149.000s": ("1:02", None, None),
    "r2_spectator_chamber_151.000s": ("1:00", "21", "50"),
    "r2_spectator_trigger_firing_170.000s": ("0:41", "22", "31"),
}

# One buy phase, one living player, one dead player and one spectated player.
PICTURES = ("r2_buy1_first_absent_091.450s", "r2_hp80_143.000s", "r2_death_ui_148.000s",
            "r2_spectator_trigger_firing_170.000s")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _still(name: str) -> ImageU8:
    image = cv2.imread(str(FRAMES / f"{name}.jpg"))
    if image is None or image.shape != (SIZE[1], SIZE[0], 3):
        raise ValueError(f"Reference frame unavailable: {name}")
    return np.asarray(image, np.uint8)


def _write_png(path: Path, image: ImageU8) -> None:
    if not cv2.imwrite(str(path), image):
        raise OSError(f"Could not write {path}")


def _encode(path: Path, frames: Iterator[ImageU8], fps: int, ffmpeg: str) -> None:
    """H.264 as a recorder writes it: 4:2:0, B-frames, one keyframe a second."""
    command = [
        ffmpeg, "-v", "error", "-nostdin", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{SIZE[0]}x{SIZE[1]}", "-r", str(fps), "-i", "pipe:0", "-an",
        "-c:v", "libx264", "-preset", "superfast", "-bf", "2", "-crf", "18",
        "-g", str(fps), "-sc_threshold", "0", "-pix_fmt", "yuv420p",
        "-video_track_timescale", "15360", str(path),
    ]
    child = subprocess.Popen(command, stdin=subprocess.PIPE)
    assert child.stdin is not None
    with child.stdin as pipe:
        for frame in frames:
            pipe.write(np.ascontiguousarray(frame).tobytes())
    if child.wait(timeout=600) != 0:
        raise RuntimeError(f"Encoding {path.name} failed")


def _still_frames() -> Iterator[ImageU8]:
    x0, y0, x1, y1 = SCENE
    for name in STILLS:
        image = _still(name)
        scene = image[y0:y1, x0:x1].copy()
        for index in range(STILL_FPS):
            image[y0:y1, x0:x1] = np.roll(scene, 2 * index, axis=1)
            yield image


def write_pictures(folder: Path) -> None:
    """Decoded frames of a few scenes, so that readers can be compared on equal pixels."""
    folder.mkdir()
    x0, y0, x1, y1 = SCENE
    for name in PICTURES:
        image = _still(name)
        scene = image[y0:y1, x0:x1].copy()
        for index in range(3):
            image[y0:y1, x0:x1] = np.roll(scene, 12 * index, axis=1)
            _write_png(folder / f"{name}_{index}.png", image)


def _drawn_digit(digit: str, scale: float, thickness: int) -> ImageU8:
    canvas = np.zeros((120, 120), np.uint8)
    cv2.putText(canvas, digit, (20, 90), FONT, scale, 255, thickness, cv2.LINE_8)
    x, y, w, h = cv2.boundingRect(canvas)
    return np.asarray(canvas[y:y + h, x:x + w], np.uint8)


def _digit_templates(cut: dict[str, list[NDArray[Any]]], normalise: Any) -> NDArray[np.float32]:
    """The mean of the cut glyphs; a digit that no frame shows is drawn instead."""
    result = []
    for digit in "0123456789":
        glyphs = cut.get(digit)
        if not glyphs:
            drawn = _drawn_digit(digit, 1.2, 3)
            glyphs = [normalise(drawn, (0, 0, drawn.shape[1], drawn.shape[0]))]
        result.append(np.mean(glyphs, axis=0))
    return np.asarray(result, np.float32)


def _timer_glyphs(window: ImageU8) -> tuple[ImageU8, list[score_reader.Box]]:
    """The digit strokes that ``ScoreReader.read_timer_scored`` looks at."""
    gray = np.asarray(cv2.cvtColor(window, cv2.COLOR_BGR2GRAY), np.uint8)
    tophat = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, np.ones((5, 5), np.uint8))
    mask = cv2.dilate(((tophat > 40) & (gray > 150)).astype(np.uint8), np.ones((3, 1), np.uint8))
    _, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    return gray, sorted(
        (int(x), int(y), int(w), int(h)) for x, y, w, h, _ in stats[1:]
        if score_reader.TIMER_MIN_HEIGHT <= h <= score_reader.TIMER_MAX_HEIGHT and w <= 10)


def write_digit_templates(path: Path) -> None:
    """Stand-ins for the private digit templates of the score and ammo readers."""
    cut: dict[str, dict[str, list[NDArray[Any]]]] = {"timer": {}, "magazine": {}, "reserve": {}}
    for name, (timer, magazine, reserve) in STILLS.items():
        image = _still(name)
        if timer is not None:
            bar = crop(image, TOP_BAR_ROI, 0.5)
            x0, y0, x1, y1 = score_reader.TIMER_WINDOW
            window, boxes = _timer_glyphs(bar[y0:y1, x0:x1])
            if len(boxes) == 3:
                for digit, box in zip(timer.replace(":", "")[1:], boxes[1:], strict=True):
                    cut["timer"].setdefault(digit, []).append(
                        score_reader.normalise_glyph(window, box))
        ammo = crop(image, ammo_reader.AMMO_ROI)
        for kind, text, find in (("magazine", magazine, ammo_reader.magazine_glyphs),
                                 ("reserve", reserve, ammo_reader.reserve_glyphs)):
            if text is None:
                continue
            window, boxes = find(ammo)
            if len(boxes) == len(text):
                for digit, box in zip(text, boxes, strict=True):
                    cut[kind].setdefault(digit, []).append(ammo_reader.normalise(window, box))
    np.savez(path, timer=_digit_templates(cut["timer"], score_reader.normalise_glyph),
             magazine=_digit_templates(cut["magazine"], ammo_reader.normalise),
             reserve=_digit_templates(cut["reserve"], ammo_reader.normalise))


def write_panel_references(folder: Path) -> None:
    """Pictures of the sizes that the timeline's panel measurements expect."""
    image = cv2.cvtColor(_still("r2_spectator_chamber_151.000s"), cv2.COLOR_BGR2GRAY)
    for name, (x, y, width, height) in {
        "label_reference": (112, 852, 158, 28), "remote_hint": (860, 990, 200, 60),
        "remote_duration": (940, 30, 40, 30), "camera_hint": (860, 1000, 200, 50),
    }.items():
        _write_png(folder / f"{name}.png",
                   np.asarray(image[y:y + height, x:x + width], np.uint8))


class DrawnHud:
    """A HUD of noise plates and drawn digits, and the reading profile that fits it."""

    # Fields inside their ROI, in pixels (x, y, width, height).
    TIMER_FIELD = (22, 18, 84, 48)
    SCORE_FIELD = (20, 14, 76, 48)
    HP_FIELD = (70, 50, 78, 48)

    def __init__(self, folder: Path) -> None:
        source = resource_path("config/hud_layout_1080p_v3.json")
        self.layout = HudLayout.load(source)
        rng = np.random.default_rng(36)
        self.plate = _still("r1_reload_before_complete_073.300s")
        # Plain enough for the reader to see that no spectated player's panel is there.
        x0, y0, x1, y1 = self.bounds("spectated_player_panel")
        self.plate[y0:y1, x0:x1] = np.linspace(25, 100, x1 - x0, dtype=np.uint8)[None, :, None]
        cv2.circle(self.plate, (x0 + 460, y0 + 60), 24, (230, 230, 230), 3)
        for name in ("top_match_bar", "player_hp_armor", "abilities", "ammo_current_weapon"):
            x0, y0, x1, y1 = self.bounds(name)
            noise = rng.integers(30, 150, (y1 - y0, x1 - x0), dtype=np.uint8)
            # Blurred so that 4:2:0 H.264 keeps it recognisable.
            self.plate[y0:y1, x0:x1] = cv2.GaussianBlur(noise, (0, 0), 1.5)[:, :, None]
        self.fields = {
            name: self._field(name, box) for name, box in (
                ("round_timer", self.TIMER_FIELD), ("ally_score", self.SCORE_FIELD),
                ("enemy_score", self.SCORE_FIELD), ("player_hp_armor", self.HP_FIELD))
        }
        for x, y, width, height in self.fields.values():
            self.plate[y:y + height, x:x + width] = 0
        self.glyphs = {
            digit: StrictTimerGlyphReader._normalize_known_white(_drawn_digit(digit, 1.0, 2))
            for digit in "0123456789"
        }
        self.banners = {
            "buy_phase_template": self._banner("center_phase_banner", "BUY PHASE"),
            "round_end_template": self._banner("round_end_banner", "ROUND WON"),
        }
        self._write_profile(folder, source)

    def bounds(self, name: str) -> tuple[int, int, int, int]:
        return self.layout.normalized_roi(name).pixel_bounds(*SIZE)

    def _field(self, name: str, box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        x0, y0, _, _ = self.bounds(name)
        return x0 + box[0], y0 + box[1], box[2], box[3]

    def _banner(self, roi: str, text: str) -> tuple[int, int, ImageU8]:
        x0, y0, x1, y1 = self.bounds(roi)
        width, height = min(400, x1 - x0 - 20), min(80, y1 - y0 - 20)
        image = np.full((height, width, 3), 40, np.uint8)
        cv2.putText(image, text, (20, height - 25), FONT, 1.6, (240, 240, 240), 3, cv2.LINE_8)
        return x0 + 10, y0 + 10, image

    def _write_profile(self, folder: Path, source: Path) -> None:
        screenshot = folder.with_name("hud_reference_frame.png")
        _write_png(screenshot, self.draw("1:23", 0, 0, 100, None, 0))
        width, height = SIZE

        def inside(roi: str, x: int, y: int, w: int, h: int) -> list[float]:
            x0, y0, x1, y1 = self.bounds(roi)
            return [(x - x0) / (x1 - x0), (y - y0) / (y1 - y0),
                    (x + w - x0) / (x1 - x0), (y + h - y0) / (y1 - y0)]

        # Anchors are matched where no digit is drawn.
        x0, y0, x1, y1 = self.bounds("round_timer")
        profile = create_anchor_profile(source, screenshot, folder, anchor_regions={
            "round_timer": [[0, 0, 0.2, 1], [0.8, 0, 1, 1]],
            "top_match_bar": [[0, 0, 0.3, 1], [0.7, 0, 1, 1]],
            "player_hp_armor": [[0, 0, 0.3, 1], [0.7, 0, 1, 1]],
        })
        screenshot.unlink()
        sidecar = profile.with_suffix(".templates.json")
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        for digit, glyph in self.glyphs.items():
            _write_png(folder / f"digit_{digit}.png", glyph)
        digits = {digit: f"digit_{digit}.png" for digit in self.glyphs}
        common = {"templates": digits, "glyph_threshold": 0.90, "glyph_margin": 0.04}
        data["readers"] = {
            "round_timer": {"kind": "strict_timer_glyphs", **common},
            "ally_score": {"kind": "strict_score_glyphs", **common},
            "enemy_score": {"kind": "strict_score_glyphs", **common},
            "player_hp_armor": {"kind": "strict_hp_glyphs", **common, "geometry": {
                "center_offset_norm": [-3 / 156, 3 / 156], "gap_ratio_bounds": [0.05, 0.3],
                "tolerance_norm": 2 / 156}},
        }
        for name, spec in data["readers"].items():
            spec["subregion_norm"] = inside(name, *self.fields[name])
        signals: dict[str, Any] = {}
        for signal, roi in (("hp_hud_structure", "player_hp_armor"),
                            ("ability_bar_structure", "abilities"),
                            ("weapon_ammo_structure", "ammo_current_weapon")):
            x, y, _, _ = self.bounds(roi)
            _write_png(folder / f"{signal}.png", self.plate[y + 4:y + 40, x + 4:x + 60])
            signals[signal] = {"roi": roi, "template": f"{signal}.png", "threshold": 0.9}
        for signal, roi in (("buy_phase_template", "center_phase_banner"),
                            ("round_end_template", "round_end_banner")):
            _write_png(folder / f"{signal}.png", self.banners[signal][2])
            signals[signal] = {"roi": roi, "template": f"{signal}.png", "threshold": 0.9}
        # What a spectated player's panel looks like; it is never shown here.
        x0, y0, x1, y1 = self.bounds("spectated_player_panel")
        panel = np.full((126, 160), 60, np.uint8)
        cv2.line(panel, (5, 8), (155, 8), 230, 2)
        cv2.rectangle(panel, (10, 30), (45, 85), 200, 2)
        cv2.putText(panel, "AAA", (55, 65), FONT, 0.5, 230, 1)
        components = panel_components(np.asarray(
            cv2.resize(panel, (x1 - x0, y1 - y0), interpolation=cv2.INTER_NEAREST), np.uint8))
        if components is None:
            raise ValueError("The drawn spectator panel has no components")
        _write_png(folder / "panel.components.png", np.asarray(components, np.uint8))
        data["spectator_panel_detector"] = {"version": 1, "template": "panel.components.png"}
        data["signals"] = signals
        sidecar.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")

    def _digits(self, image: ImageU8, field: str, places: list[tuple[str, int]]) -> None:
        x0, y0, _, height = self.fields[field]
        for digit, x in places:
            gx, gy, gw, gh = cv2.boundingRect(self.glyphs[digit])
            glyph = self.glyphs[digit][gy:gy + gh, gx:gx + gw]
            top = y0 + (height - gh) // 2
            image[top:top + gh, x0 + x:x0 + x + gw] = glyph[:, :, None]

    def draw(self, timer: str, ally: int, enemy: int, hp: int, banner: str | None,
             shift: int) -> ImageU8:
        image = self.plate.copy()
        x0, y0, x1, y1 = SCENE
        image[y0:y1, x0:x1] = np.roll(image[y0:y1, x0:x1], shift, axis=1)
        self._digits(image, "round_timer", list(zip(timer.replace(":", ""), (4, 35, 59),
                                                    strict=True)))
        x, y, _, _ = self.fields["round_timer"]
        for dot in (17, 27):
            cv2.rectangle(image, (x + 27, y + dot), (x + 29, y + dot + 2), (255, 255, 255), -1)
        self._digits(image, "ally_score", [(str(ally), 28)])
        self._digits(image, "enemy_score", [(str(enemy), 28)])
        text = str(hp)
        widths = [cv2.boundingRect(self.glyphs[digit])[2] for digit in text]
        left = (self.HP_FIELD[2] - sum(widths) - 4 * (len(text) - 1)) // 2
        self._digits(image, "player_hp_armor", [
            (digit, left + sum(widths[:index]) + 4 * index) for index, digit in enumerate(text)])
        if banner is not None:
            x, y, picture = self.banners[banner]
            image[y:y + picture.shape[0], x:x + picture.shape[1]] = picture
        return image

    def frames(self) -> Iterator[ImageU8]:
        for index in range(HUD_SECONDS * HUD_FPS):
            time = index / HUD_FPS
            ally, hp, banner = int(time >= 3.5), 100, None
            if time < 1:
                timer, banner = 5, "buy_phase_template"
            elif time < 3.5:
                timer, hp = 100 - int(time), 100 if time < 2 else 80 if time < 2.8 else 48
            elif time < 4.3:
                timer, hp, banner = 10 - int(time), 48, "round_end_template"
            elif time < 5:
                timer, banner = 3, "buy_phase_template"
            else:
                timer = 99
            yield self.draw(f"{timer // 60}:{timer % 60:02d}", ally, 0, hp, banner, 3 * index)


def make(output: Path, ffmpeg: str) -> dict[str, str]:
    output.mkdir(parents=True)
    _encode(output / "stills.mp4", _still_frames(), STILL_FPS, ffmpeg)
    hud = DrawnHud(output / "hud_profile")
    _encode(output / "hud.mp4", hud.frames(), HUD_FPS, ffmpeg)
    write_digit_templates(output / "digits.npz")
    write_panel_references(output)
    write_pictures(output / "pictures")
    files = {path.relative_to(output).as_posix(): sha256(path)
             for path in sorted(output.rglob("*")) if path.is_file()}
    (output / MANIFEST).write_text(json.dumps(files, indent=1) + "\n", encoding="utf-8")
    return files


def verify(folder: Path) -> dict[str, str]:
    """The manifest, after checking that every file still has the listed content."""
    files: dict[str, str] = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    changed = [name for name, digest in files.items() if sha256(folder / name) != digest]
    if changed or not files:
        raise ValueError(f"The input bundle is not the one that was made: {changed}")
    return files


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new folder")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    args = parser.parse_args()
    print(json.dumps(make(args.output, args.ffmpeg), indent=1))


if __name__ == "__main__":
    main()
