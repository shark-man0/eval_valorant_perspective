from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


def _module():
    path = (Path(__file__).resolve().parents[2]
            / "scripts/map_canonical/score_human_ground_truth.py")
    spec = importlib.util.spec_from_file_location("score_human_ground_truth", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _frame(i, group, sec, roi=None, zone=None, status=None, window=None, disagreement=None):
    prediction = None if roi is None else {"roi_px": roi, "zone_id": zone,
                                           "zone_status": status}
    return {"id": i, "group": group, "sec": sec, "sample_sha256": f"s{i}", "window": window,
            "metres_per_roi_px": 0.5, "prediction": prediction,
            "method_disagreement_m": disagreement}


def _row(i, role, click=None, site=None):
    return {"index": i, "sample_ref": f"s{i}", "role": role, "center_roi_px": click,
            "site_label": site}


def test_positions_get_explicit_verdicts_and_incomplete_is_never_correct() -> None:
    m = _module()
    key = {"frames": [
        _frame(0, "eligible", 1, [10, 10], "haven_b_plant", "inside", disagreement=0.4),
        _frame(1, "eligible", 2, [10, 10]),        # human click 10 m away
        _frame(2, "eligible", 3, [10, 10]),        # "cannot tell"
        _frame(5, "eligible", 6, [10, 10]),        # SELF without a click
        _frame(6, "eligible", 7, [10, 10]),        # not labeled at all
        _frame(7, "eligible", 8, [10, 10]),        # self not visible
        _frame(3, "no_position", 4),
        _frame(4, "no_position", 5),
    ], "windows": []}
    labels = {"rows": [_row(0, "SELF", [12, 10], "B"), _row(1, "SELF", [30, 10], "OUTSIDE"),
                       _row(2, "UNKNOWN"), _row(5, "SELF", None, "A"),
                       _row(7, "NOT_VISIBLE"), _row(3, "SELF", [5, 5]),
                       _row(4, "NOT_VISIBLE")]}
    result = m.score(labels, key)
    eligible = result["positions"]["eligible"]
    assert (eligible["confirmed"], eligible["refuted"], eligible["incomplete"]) == (1, 2, 3)
    assert eligible["precision_of_decided"] == pytest.approx(1 / 3, abs=1e-4)
    assert eligible["confirmed_share_of_all"] == pytest.approx(1 / 6, abs=1e-4)
    assert eligible["error_vs_human_click"]["n"] == 2
    assert eligible["method_disagreement_same_frames"] == {
        "n": 1, "p50_m": 0.4, "p95_m": 0.4, "max_m": 0.4}
    assert result["callout_zone_vs_human_site"] == {}
    no_position = result["positions"]["no_position"]
    assert (no_position["confirmed"], no_position["refuted"]) == (1, 1)
    assert result["zone_vs_human_site"]["plant_zone_same_site"] == 1


def test_a_hold_with_any_unclicked_second_is_incomplete() -> None:
    m = _module()
    frames = [_frame(i, "hold", 10 + i, [0, 0], window="W0") for i in range(3)]
    frames += [_frame(3 + i, "hold", 20 + i, [0, 0], window="W1") for i in (0, 2)]  # 21 absent
    key = {"frames": frames, "windows": [
        {"window": "W0", "group": "hold", "claim": {"start_sec": 10, "end_sec": 12}},
        {"window": "W1", "group": "hold", "claim": {"start_sec": 20, "end_sec": 22}}]}
    labels = {"rows": [_row(0, "SELF", [0, 0]), _row(1, "NOT_VISIBLE"),
                       _row(2, "SELF", [1, 0]), _row(3, "SELF", [0, 0]),
                       _row(5, "SELF", [0, 0])]}
    result = m.score(labels, key)
    assert [w["verdict"] for w in result["windows"]] == ["INCOMPLETE", "INCOMPLETE"]
    assert result["window_verdicts"]["hold"]["confirmed_share_of_all"] == 0.0
    labels["rows"][1] = _row(1, "SELF", [2, 0])
    assert m.score(labels, key)["windows"][0]["verdict"] == "CONFIRMED"


def test_changes_and_arrivals_use_only_complete_human_answers() -> None:
    m = _module()
    frames = [_frame(i, "change", 10 + i, [0, 0], window="W0") for i in range(3)]
    frames += [_frame(3 + i, "plant_arrival", 20 + i, [0, 0], window="W1") for i in range(2)]
    key = {"frames": frames, "windows": [
        {"window": "W0", "group": "change",
         "claim": {"start_sec": 10, "end_sec": 12, "displacement_m": 8.0}},
        {"window": "W1", "group": "plant_arrival",
         "claim": {"before_sec": 20, "after_sec": 21}}]}
    labels = {"rows": [_row(0, "SELF", [0, 0]), _row(1, "SELF", [4, 0]),
                       _row(2, "SELF", [6, 0]), _row(3, "SELF", [0, 0], "OUTSIDE"),
                       _row(4, "SELF", [9, 0], "A")]}
    change, arrival = m.score(labels, key)["windows"]
    assert (change["human_m"], change["verdict"]) == (3.0, "REFUTED")
    assert arrival["verdict"] == "CONFIRMED"
    labels["rows"][4] = _row(4, "SELF", [9, 0], "UNKNOWN")
    assert m.score(labels, key)["windows"][1]["verdict"] == "INCOMPLETE"


def test_labels_from_another_package_are_refused() -> None:
    m = _module()
    key = {"frames": [_frame(0, "eligible", 1, [1, 1])], "windows": []}
    with pytest.raises(ValueError):
        m.score({"rows": [{"index": 0, "sample_ref": "other", "role": "SELF"}]}, key)


def test_callout_regions_are_checked_against_the_human_site_and_codex_frames_skipped() -> None:
    m = _module()
    frames = [_frame(i, "eligible", i, [0, 0]) for i in range(4)]
    for frame, zone in zip(frames, ["haven_a_site", "haven_a_main", "haven_b_site",
                                    "haven_a_tree"], strict=True):
        frame["prediction"].update({"callout_zone_id": zone, "callout_zone_status": "inside"})
    frames.append({"id": 9, "group": "codex195_control", "source": "codex195",
                   "sample_sha256": "legacy", "window": None})
    key = {"frames": frames, "windows": []}
    labels = {"rows": [_row(0, "SELF", [0, 0], "A"), _row(1, "SELF", [0, 0], "OUTSIDE"),
                       _row(2, "SELF", [0, 0], "A"), _row(3, "SELF", [0, 0], "A"),
                       {"index": 9, "sample_ref": "legacy", "role": "SELF",
                        "center_roi_px": None, "site_label": "B"}]}
    result = m.score(labels, key)
    assert result["callout_zone_vs_human_site"] == {
        "site_region_same_site": 1, "outside_region_human_outside": 1,
        "site_region_refuted": 1, "site_side_region_human_a": 1}
    assert result["positions"]["eligible"]["claims"] == 4
