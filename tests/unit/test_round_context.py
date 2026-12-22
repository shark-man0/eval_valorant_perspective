from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

import numpy as np
import pytest

from valorant_ai_coach.knowledge import load_game_knowledge
from valorant_ai_coach.temporal import round_context as rc

LOTUS = "2fe4ed3a-450a-948b-6d6b-e89a78e680a9"
SCALE = 0.405
# Reference (1024 px) -> minimap ROI, the two placements of one recording.
UPRIGHT = np.array([[SCALE, 0, 21.0], [0, SCALE, 17.0], [0, 0, 1.0]])
TURNED = np.array([[-SCALE, 0, 435.0], [0, -SCALE, 431.0], [0, 0, 1.0]])


def _reading(sec: float, planted: bool | None = False, mode: int | None = 0,
             gold: tuple[tuple[float, ...], ...] = (),
             red: tuple[tuple[float, ...], ...] = ()) -> rc.KeyframeReading:
    fraction = None if planted is None else (0.08 if planted else 0.0)
    return rc.KeyframeReading(sec + 0.03, int((sec + 0.03) * 15360), fraction, mode,
                              tuple(rc.Blob.of(g) for g in gold),
                              tuple(rc.Blob.of(g) for g in red))


def _rows(states: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"source_id": "s", "recording_second": str(i), "round": state,
             "round_number": number} for i, (state, number) in enumerate(states)]


def _site_point(letter: str, matrix: np.ndarray) -> tuple[float, float]:
    game_map = load_game_knowledge().map(LOTUS)
    assert game_map is not None
    x, y = next(c.minimap_xy for c in game_map.callouts
                if c.region == "Site" and c.super_region == letter)
    return rc._to_roi(matrix, (x * 1024 + 30, y * 1024 + 20))


def test_gold_blobs_find_the_spike_colour_only() -> None:
    roi = np.full((60, 60, 3), 128, np.uint8)
    roi[10:16, 10:16] = (0, 200, 240)  # gold (BGR)
    roi[40:46, 40:46] = (240, 200, 0)  # blue
    roi[30, 30] = (0, 200, 240)  # too small
    blobs = rc.gold_blobs(roi)
    assert blobs == ((12.5, 12.5, 36, 6, 6),)
    roi[20:28, 20:24] = (0, 0, 230)  # red marker sized
    assert [b[2:] for b in rc.red_blobs(roi)] == [(32, 4, 8)]


def test_plant_runs_need_two_consecutive_keyframes() -> None:
    readings = [_reading(s, planted=s in (5, 20, 21, 22)) for s in range(30)]
    runs = rc.plant_runs(readings)
    assert len(runs) == 1
    assert runs[0].first_sec == pytest.approx(20.03)
    assert runs[0].after_sec == pytest.approx(19.03)
    assert runs[0].last_sec == pytest.approx(22.03)


def test_red_without_the_icon_shape_is_not_a_plant() -> None:
    effect = (0.6, 0.4)  # red fills the centre box: a screen effect behind the timer
    icon = (0.6, 0.01)
    readings = [rc.KeyframeReading(r.sec, r.pts_tick, r.planted_fraction, r.mode,
                                   icon=(effect if r.sec < 10 else icon) if r.planted else None)
                for r in (_reading(s, planted=s in (5, 6, 20, 21)) for s in range(30))]
    (run,) = rc.plant_runs(readings)
    assert run.first_sec == pytest.approx(20.03)
    unmeasured = [rc.KeyframeReading(r.sec, r.pts_tick, r.planted_fraction, r.mode)
                  for r in readings]
    assert len(rc.plant_runs(unmeasured)) == 2


def test_plant_after_is_unknown_when_the_previous_keyframe_is_missing() -> None:
    readings = [_reading(s, planted=s >= 10) for s in range(13) if s != 9]
    (run,) = rc.plant_runs(readings)
    assert run.after_sec is None and run.first_sec == pytest.approx(10.03)


def test_rounds_follow_the_timeline_phases() -> None:
    states = ([("UNKNOWN", "UNKNOWN")] * 2 + [("BUY", "1")] * 3 + [("ACTIVE", "UNKNOWN")] * 4
              + [("ENDED", "UNKNOWN")] * 2 + [("UNKNOWN", "UNKNOWN")]
              + [("BUY", "2")] * 2 + [("ACTIVE", "2")] * 3 + [("ENDED", "UNKNOWN")]
              + [("ACTIVE", "3")] * 2 + [("INTERMISSION", "UNKNOWN")] * 2)
    spans = rc.segment_rounds(_rows(states))
    assert [(s.start, s.end, s.number) for s in spans] == [(2, 11, 1), (12, 18, 2), (18, 20, 3)]


def test_round_number_is_unknown_when_readings_disagree() -> None:
    spans = rc.segment_rounds(_rows([("BUY", "4"), ("ACTIVE", "5"), ("ENDED", "UNKNOWN")]))
    assert spans[0].number is None and spans[0].number_candidates == (4, 5)


def test_placement_side_puts_the_own_spawn_at_the_bottom() -> None:
    game_map = load_game_knowledge().map(LOTUS)
    assert game_map is not None
    sides = rc.placement_sides([UPRIGHT, TURNED], game_map, (1024, 1024))
    # Lotus: the attacker spawn is at the bottom of the official image.
    assert [s.side for s in sides] == [rc.ATTACK, rc.DEFENSE]


def test_site_needs_a_held_icon_near_one_site() -> None:
    game_map = load_game_knowledge().map(LOTUS)
    x, y = _site_point("C", UPRIGHT)
    held = [_reading(s, planted=True, gold=((x, y, 30),)) for s in range(3)]
    result = rc.locate_site(held, [UPRIGHT], game_map, (1024, 1024))
    assert result.site == "C" and result.seconds == 3
    short = rc.locate_site(held[:2], [UPRIGHT], game_map, (1024, 1024))
    assert short.site == rc.UNKNOWN and short.reason == "icon_not_held"
    moving = [_reading(s, planted=True, gold=((x + 20 * s, y, 30),)) for s in range(3)]
    assert rc.locate_site(moving, [UPRIGHT], game_map, (1024, 1024)).site == rc.UNKNOWN


def test_site_uses_each_keyframes_own_placement() -> None:
    game_map = load_game_knowledge().map(LOTUS)
    x, y = _site_point("A", TURNED)
    held = [_reading(s, planted=True, mode=1, gold=((x, y, 30),)) for s in range(4)]
    assert rc.locate_site(held, [UPRIGHT, TURNED], game_map, (1024, 1024)).site == "A"
    wrong = [_reading(s, planted=True, mode=0, gold=((x, y, 30),)) for s in range(4)]
    assert rc.locate_site(wrong, [UPRIGHT, TURNED], game_map, (1024, 1024)).site != "A"


def _features(readings: list[rc.KeyframeReading]) -> rc.MinimapFeatures:
    return rc.MinimapFeatures("s", "a" * 64, LOTUS, (1024, 1024), (UPRIGHT, TURNED), 0,
                              "1/15360", tuple(readings))


def _match() -> tuple[list[dict[str, str]], list[rc.KeyframeReading]]:
    """Two rounds: attack with a plant on B, then defense without one."""
    states = ([("BUY", "1")] * 12 + [("ACTIVE", "1")] * 20 + [("ENDED", "UNKNOWN")] * 3
              + [("BUY", "13")] * 12 + [("ACTIVE", "13")] * 10 + [("ENDED", "UNKNOWN")] * 3)
    bx, by = _site_point("B", UPRIGHT)
    readings = []
    for second, (state, number) in enumerate(states):
        attack = number == "1" or (number == "UNKNOWN" and second < 35)
        planted = attack and 20 <= second < 32
        gold: tuple[tuple[float, ...], ...] = ()
        if planted:
            gold = ((bx, by, 30),)
        elif attack and state == "BUY":
            gold = ((200.0, 380.0, 20),)  # the carried spike in the attackers' spawn
        readings.append(_reading(second, planted=planted, mode=0 if attack else 1, gold=gold))
    return _rows(states), readings


def test_build_gives_side_plant_and_site() -> None:
    rows, readings = _match()
    result = rc.build(rows, _features(readings))
    assert result["side_check"] == "agrees"
    first, second = result["contexts"]
    assert (first.side, first.plant_site) == (rc.ATTACK, "B")
    assert first.plant_after_sec == pytest.approx(19.03)
    assert first.plant_by_sec == pytest.approx(20.03)
    assert (second.side, second.plant) == (rc.DEFENSE, None)
    rows_out = rc.round_rows(result, "s")
    assert [r["half_structure"] for r in rows_out] == ["agrees", "agrees"]
    seconds = rc.second_values(result)
    assert seconds[10]["spike"] == rc.NOT_PLANTED
    assert seconds[25] == {"side": rc.ATTACK, "side_reason": "minimap_placement",
                           "spike": rc.PLANTED, "plant_site": "B"}
    assert seconds[40]["side"] == rc.DEFENSE


def test_side_is_withheld_when_spike_visibility_contradicts_the_spawns() -> None:
    rows, readings = _match()
    swapped = [rc.KeyframeReading(r.sec, r.pts_tick, r.planted_fraction,
                                  None if r.mode is None else 1 - r.mode, r.gold)
               for r in readings]
    result = rc.build(rows, rc.MinimapFeatures(
        "s", "a" * 64, LOTUS, (1024, 1024), (UPRIGHT, TURNED), 0, "1/15360", tuple(swapped)))
    assert result["side_check"] == "contradicts"
    assert {c.side for c in result["contexts"]} == {rc.UNKNOWN}


def test_round_is_unknown_when_placements_are_mixed() -> None:
    rows, readings = _match()
    mixed = [rc.KeyframeReading(r.sec, r.pts_tick, r.planted_fraction,
                                (int(r.sec) % 2) if r.sec < 35 else r.mode, r.gold)
             for r in readings]
    result = rc.build(rows, _features(mixed))
    assert result["contexts"][0].side_reason == "placements_mixed"


def test_files_round_trip(tmp_path: Path) -> None:
    rows, readings = _match()
    header = {"schema": rc.FEATURES_SCHEMA, "source_id": "s", "source_sha256": "a" * 64,
              "start_pts_tick": 1000, "time_base": "1/15360", "map_id": LOTUS,
              "reference_size": [1024, 1024], "modes": [UPRIGHT.tolist(), TURNED.tolist()]}
    path = tmp_path / "s.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write(json.dumps(header) + "\n")
        for r in readings:
            handle.write(json.dumps({"pts": 1000 + r.pts_tick, "planted_fraction":
                                     r.planted_fraction, "mode": r.mode,
                                     "gold": [[g.x, g.y, g.area] for g in r.gold]}) + "\n")
    timeline = tmp_path / "timeline_1s_PRIVATE.csv"
    with timeline.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    assert rc.main(["--timeline", str(timeline), "--features", str(path),
                    "--output", str(tmp_path / "out")]) == 0
    out = tmp_path / "out"
    table = list(csv.DictReader((out / "round_context_PRIVATE.csv").open(encoding="utf-8")))
    assert [(r["side"], r["plant_site"]) for r in table] == [("attack", "B"),
                                                             ("defense", "UNKNOWN")]
    seconds = list(csv.DictReader(
        (out / "timeline_1s_context_PRIVATE.csv").open(encoding="utf-8")))
    assert len(seconds) == len(rows)
    assert list(seconds[0]) == [*rc.TIMELINE_COLUMNS, *rc.SECOND_COLUMNS]
    assert seconds[0]["round_number"] == "1" and seconds[0]["life"] == rc.UNKNOWN


def test_binding_refuses_other_sources() -> None:
    rows, readings = _match()
    features = _features(readings)
    with pytest.raises(ValueError):
        rc.check_binding(features, {"source_sha256": "b" * 64, "native_start_pts_tick": 0}, rows)
    with pytest.raises(ValueError):
        rc.check_binding(features, {"source_sha256": "a" * 64, "native_start_pts_tick": 5}, rows)
    rc.check_binding(features, {"source_sha256": "a" * 64, "native_start_pts_tick": 0}, rows)


def test_timeline_bundle_is_read_as_a_stream(tmp_path: Path) -> None:
    import io
    import tarfile

    rows, _ = _match()
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=[*rows[0], "round_hypotheses"])
    writer.writeheader()
    writer.writerows({**r, "round_hypotheses": "BUY|ACTIVE"} for r in rows)
    bundle = tmp_path / "timeline.tgz"
    with bundle.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb") as zipped, \
            tarfile.TarFile(fileobj=zipped, mode="w") as archive:
        for name, data in (("timeline/timeline_1s_PRIVATE.csv", text.getvalue()),
                           ("timeline/completion_PRIVATE.json",
                            json.dumps({"source_sha256": "a" * 64}))):
            raw = data.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            archive.addfile(info, io.BytesIO(raw))
    read, receipt = rc.read_timeline_rows(bundle)
    assert receipt == {"source_sha256": "a" * 64}
    assert len(read) == len(rows) and set(read[0]) == set(rc.TIMELINE_COLUMNS)


def test_application_export_rows_are_normalized() -> None:
    export = [{"timestamp": "7", "native_start_seconds": "7",
               "round_state": json.dumps({"value": "ACTIVE", "hypotheses": ["ACTIVE"]}),
               "round_number": json.dumps({"contract": "x", "value": 3, "candidates": [3]}),
               "life_state": json.dumps({"value": "ALIVE"}),
               "camera_state": json.dumps({"value": "SELF"})},
              {"timestamp": "8", "native_start_seconds": "8",
               "round_state": json.dumps({"value": "UNKNOWN"}),
               "round_number": json.dumps({"value": None}),
               "life_state": "", "camera_state": json.dumps({"value": "SPECTATOR"})}]
    rows = rc._keep(export, "s")
    assert {k: rows[0][k] for k in rc.TIMELINE_COLUMNS} == {
        "source_id": "s", "recording_second": "7", "round": "ACTIVE", "round_number": "3",
        "life": "ALIVE", "camera": "SELF"}
    assert (rows[1]["round_number"], rows[1]["life"]) == (rc.UNKNOWN, rc.UNKNOWN)
    features = rc.MinimapFeatures("s", "a" * 64, None, (1024, 1024), (), 0, "1/15360", ())
    rc.check_binding(features, None, rows)
    shifted = rc.MinimapFeatures("s", "a" * 64, None, (1024, 1024), (), 15360, "1/15360", ())
    with pytest.raises(ValueError):
        rc.check_binding(shifted, None, rows)


def test_icons_off_the_map_floor_are_ignored() -> None:
    game_map = load_game_knowledge().map(LOTUS)
    x, y = _site_point("C", UPRIGHT)
    off = [_reading(s, planted=True, gold=((x, y, 30, 10, 10, 40.0),)) for s in range(4)]
    assert rc.locate_site(off, [UPRIGHT], game_map, (1024, 1024)).site == rc.UNKNOWN
    on = [_reading(s, planted=True, gold=((x, y, 30, 10, 10, 3.0),)) for s in range(4)]
    assert rc.locate_site(on, [UPRIGHT], game_map, (1024, 1024)).site == "C"


def test_defender_marker_must_be_marker_shaped_and_alone() -> None:
    game_map = load_game_knowledge().map(LOTUS)
    x, y = _site_point("B", TURNED)

    def site(red: tuple[float, ...], seconds: tuple[int, ...] = (30, 31)) -> rc.SiteResult:
        held = [_reading(s, planted=True, mode=1, red=(red,)) for s in seconds]
        return rc.locate_site(held, [UPRIGHT, TURNED], game_map, (1024, 1024))

    result = site((x, y, 28, 6, 8, 2.0, 0.05, 2))
    assert (result.site, result.reason) == ("B", "defender_marker")
    assert site((x, y, 28, 6, 8, 2.0, 0.05, 2), seconds=(30,)).site == rc.UNKNOWN
    assert site((x, y, 24, 8, 8, 2.0, 0.05, 2)).site == rc.UNKNOWN  # a kill cross
    assert site((x, y, 28, 6, 8, 2.0, 0.6, 2)).site == rc.UNKNOWN  # inside an icon
    assert site((x, y, 28, 6, 8, 2.0, 0.05, 45)).site == rc.UNKNOWN  # a red portrait


def test_ring_features_tell_a_lone_marker_from_a_portrait() -> None:
    roi = np.full((60, 60, 3), 128, np.uint8)
    roi[26:34, 28:32] = (0, 0, 230)
    saturation, red = rc.ring_features(roi, 30, 30)
    assert saturation < rc.RED_RING_MAX_SATURATION and red < rc.RED_RING_MAX_RED
    roi[18:42, 18:42] = (40, 40, 220)  # coloured surroundings
    saturation, red = rc.ring_features(roi, 30, 30)
    assert saturation >= rc.RED_RING_MAX_SATURATION


def test_recorder_site_needs_a_clear_majority() -> None:
    assert rc.recorder_site({10: "A", 11: "A", 12: "B", 13: "B"}, 10, 20) is None
    result = rc.recorder_site({10: "A", 11: "A", 12: "A", 13: "B"}, 10, 20)
    assert result is not None and (result.site, result.reason) == ("A", "recorder_on_site")
    assert rc.recorder_site({10: "A"}, 10, 20) is None
    assert rc.recorder_site({5: "A", 6: "A"}, 10, 20) is None


@pytest.mark.parametrize("schema", sorted(rc.MAP_POSITION_SCHEMAS))
def test_build_falls_back_to_the_recorders_site(tmp_path: Path, schema: str) -> None:
    rows, readings = _match()
    no_icon = [rc.KeyframeReading(r.sec, r.pts_tick, r.planted_fraction, r.mode, ())
               for r in readings]
    candidates = tmp_path / "candidates.json"
    candidates.write_text(json.dumps({
        "schema": schema, "map_id": LOTUS,
        "timeline_sha256": "a" * 64,
        "positions": [{"sec": s, "eligible": True, "area_role": "site", "area_site": "A"}
                      for s in (22, 23, 24)] + [
            {"sec": 25, "eligible": False, "area_role": "site", "area_site": "C"}]}),
        encoding="utf-8")
    positions = rc.load_map_positions(candidates, LOTUS, "a" * 64)
    assert positions == {22: "A", 23: "A", 24: "A"}
    result = rc.build(rows, _features(no_icon), positions=positions)
    first = result["contexts"][0]
    assert (first.plant_site, first.plant_site_reason) == ("A", "recorder_on_site")
    with pytest.raises(ValueError):
        rc.load_map_positions(candidates, "another-map", "a" * 64)
    with pytest.raises(ValueError, match="timeline"):
        rc.load_map_positions(candidates, LOTUS, "b" * 64)


def test_round_context_reads_the_candidates_the_promoter_writes() -> None:
    from valorant_ai_coach.facts.map_position_promotion import SCHEMA

    assert SCHEMA in rc.MAP_POSITION_SCHEMAS


def test_map_candidate_hash_uses_canonical_json_for_bundle_and_verified_csv(tmp_path):
    timeline = b'{"seconds":[]}'
    expected = hashlib.sha256(timeline).hexdigest()
    bundle = tmp_path / "timeline.tgz"
    with bundle.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb") as zipped, \
            tarfile.TarFile(fileobj=zipped, mode="w") as archive:
        member = tarfile.TarInfo("timeline/timeline_PRIVATE.json")
        member.size = len(timeline)
        archive.addfile(member, io.BytesIO(timeline))
    assert rc.candidate_timeline_sha256(bundle) == expected
    csv_path = tmp_path / "timeline_1s_PRIVATE.csv"
    csv_path.write_bytes(b"original")
    receipt = {"output_sha256s": {"timeline_PRIVATE.json": expected,
                                  csv_path.name: hashlib.sha256(b"original").hexdigest()}}
    (tmp_path / "completion_PRIVATE.json").write_text(json.dumps(receipt), encoding="utf-8")
    assert rc.candidate_timeline_sha256(csv_path) == expected
    csv_path.write_bytes(b"another match")
    with pytest.raises(ValueError, match="receipt"):
        rc.candidate_timeline_sha256(csv_path)
