from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from valorant_ai_coach.audio.spike_beeps import Beep, SpikeTrain


def _script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "audio" / "spike_audio.py"
    spec = importlib.util.spec_from_file_location("spike_audio_script", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


S = _script()


def _train(cue: str, heard: int) -> SpikeTrain:
    beeps = tuple(Beep(100.0 + k, -10.0, 0.0, True) for k in range(heard))
    return SpikeTrain(100.0, cue, 100.0 + heard - 1, 1.0, 100.0 + heard, beeps)


def test_plant_check_needs_a_heard_start_without_the_top_bar() -> None:
    planted = {"plant_by_sec": "99.5"}
    none = {"plant_by_sec": "UNKNOWN"}
    assert S.plant_check(planted, _train("comb", 2)) == "both"
    assert S.plant_check(planted, None) == "top_bar_only"
    assert S.plant_check(none, None) == "neither"
    assert S.plant_check(none, _train("start", 10)) == "audio_only"
    # the low-time warning also beeps once a second; it is found by the comb with few beeps
    assert S.plant_check(none, _train("comb", 10)) == "audio_only_weak"
    assert S.plant_check(none, _train("start", 4)) == "audio_only_weak"


def test_merged_site_order_and_conflict() -> None:
    assert S.merged_site({"plant_site": "A", "plant_site_reason": "gold_icon"}, "B") == (
        "A", "gold_icon")
    assert S.merged_site({"plant_site": "B", "plant_site_reason": "defender_marker"}, "A") == (
        "B", "defender_marker")
    assert S.merged_site({"plant_site": "UNKNOWN", "plant_site_reason": "icon_not_held"},
                         "A") == ("A", "audio_beeps")
    assert S.merged_site({"plant_site": "A", "plant_site_reason": "recorder_on_site"},
                         "A") == ("A", "audio_beeps")
    assert S.merged_site({"plant_site": "A", "plant_site_reason": "recorder_on_site"},
                         "B") == ("UNKNOWN", "audio_recorder_conflict")
    assert S.merged_site({"plant_site": "A", "plant_site_reason": "recorder_on_site"},
                         "UNKNOWN") == ("A", "recorder_on_site")
    assert S.merged_site({"plant_site": "UNKNOWN", "plant_site_reason": "far_from_sites"},
                         "UNKNOWN") == ("UNKNOWN", "far_from_sites")
