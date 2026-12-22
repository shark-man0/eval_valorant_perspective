from __future__ import annotations

import json
import math

import numpy as np
import pytest

from valorant_ai_coach.audio.game_audio import (
    HOP,
    SAMPLE_RATE,
    ToneTrack,
    features_from_samples,
    tone_columns,
    track_roles,
)
from valorant_ai_coach.audio.spike_beeps import (
    SCHEDULE,
    beep_onsets,
    beep_probability,
    detect_spike_trains,
    first_beep,
)
from valorant_ai_coach.audio.spike_site import (
    NOT_HEARD_DB,
    UNKNOWN,
    SiteAudioModel,
    SiteObservation,
    level_reference,
    observations,
)


def _beep(n: int, amp: float) -> np.ndarray:
    t = np.arange(n) / SAMPLE_RATE
    parts = ((1998.5, 0.3), (3996.5, 0.6), (7992.5, 1.0))
    tone = sum(a * np.sin(2 * np.pi * f * t) for f, a in parts)
    return (amp * tone * np.hanning(n)).astype(np.float32)


def _signal(seconds: float, beeps: list[float], amp: float = 0.2, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    x = (rng.normal(0, 0.003, (int(seconds * SAMPLE_RATE), 2))).astype(np.float32)
    b = _beep(int(0.1 * SAMPLE_RATE), amp)
    for t in beeps:
        i = int(t * SAMPLE_RATE)
        if i + len(b) <= len(x):
            x[i:i + len(b), 0] += b
            x[i:i + len(b), 1] += 0.5 * b
    return x


def _track(x: np.ndarray) -> ToneTrack:
    return ToneTrack(features=features_from_samples(x), columns=tone_columns())


def test_schedule_matches_the_published_beep_rates() -> None:
    assert SCHEDULE[0] == 0 and SCHEDULE[24] == 24
    assert np.allclose(np.diff(SCHEDULE[25:44]), 0.5)
    assert np.allclose(np.diff(SCHEDULE[44:64]), 0.25)
    assert np.allclose(np.diff(SCHEDULE[64:]), 0.125)
    assert 44 < SCHEDULE[-1] < 45


def test_frame_count_and_columns() -> None:
    x = _signal(2.0, [])
    f = features_from_samples(x)
    assert f.shape == (1 + (len(x) - 2048) // HOP, len(tone_columns()))
    assert features_from_samples(x[:100]).shape[0] == 0


def test_beeps_are_found_and_the_quiet_part_is_silent() -> None:
    tr = _track(_signal(6.0, [1.0, 2.0, 3.0]))
    onsets = beep_onsets(beep_probability(tr), tr.times)
    assert len(onsets) == 3
    assert np.allclose(onsets, [1.0, 2.0, 3.0], atol=0.05)
    # the tone is louder on the left channel
    k = tr.frame_at(2.05)
    assert tr.tone_balance(7992.5)[k] > 3


def test_full_train_is_detected_with_its_start_and_detonation() -> None:
    start = 10.0
    tr = _track(_signal(60.0, list(start + SCHEDULE)))
    trains = detect_spike_trains(tr)
    assert len(trains) == 1
    t = trains[0]
    assert abs(t.first_beep_s - start) < 0.05
    assert t.first_beep_cue == "start"
    assert t.reached_detonation
    assert t.heard >= 60  # eight-a-second beeps merge into one sound


def test_unheard_start_is_recovered_from_the_rate_change() -> None:
    start = 5.0
    heard = [start + s for s in SCHEDULE if s >= 12]  # the first 12 beeps were not heard
    tr = _track(_signal(55.0, heard))
    (t,) = detect_spike_trains(tr)
    assert t.first_beep_cue in ("half_rate", "quarter_rate")
    assert abs(t.first_beep_s - start) < 0.1


def test_defused_train_stops_and_noise_alone_gives_nothing() -> None:
    start = 3.0
    tr = _track(_signal(40.0, [start + s for s in SCHEDULE if s < 20]))
    (t,) = detect_spike_trains(tr)
    assert not t.reached_detonation
    assert abs(t.last_beep_s - (start + 19)) < 0.05
    assert detect_spike_trains(_track(_signal(20.0, []))) == []


def test_first_beep_prefers_a_chain_without_predecessor() -> None:
    ev = np.array([0.4, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0])
    assert first_beep(ev) == (2.0, "start")
    assert first_beep(np.array([1.0, 2.0])) is None


def test_track_roles() -> None:
    rng = np.random.default_rng(1)
    game = rng.normal(0, 1, (4800, 2)).astype(np.float32)
    mic = np.repeat(rng.normal(0, 0.3, (4800, 1)), 2, axis=1).astype(np.float32)
    roles = track_roles(game + mic, game, mic)
    assert roles["mix_vs_game"] > 0.9
    assert roles["mic_vs_mix_minus_game"] > 0.99
    assert roles["mic_left_vs_right"] > 0.99


def test_tone_track_round_trip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    tr = _track(_signal(3.0, [1.0]))
    path = tmp_path / "r.npz"
    ToneTrack(tr.features, tr.columns, source_sha256="ab" * 32).save(path)
    back = ToneTrack.load(path)
    assert back.source_sha256 == "ab" * 32
    assert back.features.shape == tr.features.shape
    assert np.allclose(back.features, tr.features, atol=0.1)


SITES = {"A": (0.0, 0.0), "B": (600.0, 0.0)}  # 100 m apart at 6 px/m


def _model() -> SiteAudioModel:
    # loud near, unheard far
    rows = [(d, 0.0) for d in range(0, 30)] + [(d, NOT_HEARD_DB) for d in range(55, 120)]
    rows += [(d, -18.0) for d in range(30, 55)]
    return SiteAudioModel.fit(rows, min_margin=1.0)


def test_observations_cover_seconds_with_a_position() -> None:
    positions = [(100.0 + i * 0.2, 30.0, 0.0) for i in range(30)]  # 5 m from A for 6 s
    beeps = [(101.0, -5.0), (102.0, -4.0), (103.5, -6.0)]
    obs = observations(beeps, positions, SITES, 6.0, plant_s=100.0, round_end_s=150.0,
                       reference_db=-4.0)
    assert [o.second for o in obs] == [100.0, 101.0, 102.0, 103.0, 104.0, 105.0]
    assert [o.heard for o in obs] == [False, True, True, True, False, False]
    assert obs[1].level_rel_db == pytest.approx(-1.0)
    assert obs[0].level_rel_db == NOT_HEARD_DB
    assert obs[0].distances_m["A"] == pytest.approx(5.0)
    assert obs[0].distances_m["B"] == pytest.approx(95.0)


def test_site_decision_and_abstention() -> None:
    m = _model()
    near_a = [SiteObservation(float(i), True, -1.0, {"A": 10.0, "B": 90.0}) for i in range(8)]
    assert m.classify(near_a).site == "A"
    silent = [SiteObservation(float(i), False, NOT_HEARD_DB, {"A": 10.0, "B": 90.0})
              for i in range(8)]
    assert m.classify(silent).reason == "never_heard"
    assert m.score(silent)["B"] > m.score(silent)["A"]
    far_from_a = silent + [SiteObservation(9.0, True, -18.0, {"A": 40.0, "B": 60.0})]
    assert m.classify(far_from_a).site == "B"
    middle = [SiteObservation(float(i), True, -1.0, {"A": 40.0, "B": 41.0}) for i in range(3)]
    d = m.classify(middle)
    assert d.site == UNKNOWN and d.reason == "low_margin"
    assert m.classify([]).reason == "no_positioned_seconds"
    assert m.classify(near_a[:2]).reason == "too_few_seconds"


def test_model_json_round_trip() -> None:
    m = _model()
    back = SiteAudioModel.from_json(json.loads(m.dumps()))
    assert np.allclose(back.log_prob, m.log_prob)
    assert back.min_margin == m.min_margin
    doc = m.to_json()
    doc["schema"] = "other"
    with pytest.raises(ValueError):
        SiteAudioModel.from_json(doc)


def test_level_reference() -> None:
    assert level_reference([]) is None
    assert level_reference([0.0, -10.0, math.nan, -20.0]) == pytest.approx(-2.0)


def test_failed_margin_selection_abstains_after_model_reload():
    from scripts.audio.spike_audio import choose_margin

    for samples in ([], [("ATTACK", 7.0, False)] * 10):
        margin, table = choose_margin(samples)
        assert margin is None
        model = SiteAudioModel.fit([], min_margin=margin)
        doc = json.loads(model.dumps())
        assert SiteAudioModel.from_json(doc).classify([]).reason == "no_validated_margin"
        doc["min_margin"] = 6.0  # Legacy fallback on a failed search.
        doc["margin_selection"] = {"target_precision": 0.97, "leave_one_recording_out": table}
        assert SiteAudioModel.from_json(doc).classify([]).site == UNKNOWN
        assert SiteAudioModel.from_json(doc).min_margin is None
    assert choose_margin([("ATTACK", 7.0, True)])[0] is not None


def test_fit_ignores_corrupt_holdout(tmp_path):
    from argparse import Namespace

    from scripts.audio import spike_audio

    splits = tmp_path / "splits.tsv"
    splits.write_text("dev\tDEVELOPMENT\nheld\tFINAL_HOLDOUT\n", encoding="utf-8")
    (tmp_path / "held.npz").write_bytes(b"")
    args = Namespace(tones=tmp_path, splits=splits, model=tmp_path / "model.json")
    assert spike_audio.cmd_fit(args) == 0
    assert json.loads(args.model.read_text(encoding="utf-8"))["min_margin"] is None


def test_tone_extraction_reuses_only_matching_video_and_stream(tmp_path, monkeypatch):
    from scripts.audio import extract_tone_features as extract

    video = tmp_path / "video"
    catalog = tmp_path / "sources.tsv"
    catalog.write_text(f"match\t{video}\n", encoding="utf-8")
    args = ["--out", str(tmp_path), "--recordings", str(catalog)]
    calls = []

    def decode(source, *, stream, ffmpeg, source_sha256):
        calls.append((source.read_bytes(), stream))
        return ToneTrack(np.zeros((1, 1), dtype=np.float32), ("test",),
                         source_sha256=source_sha256, stream=stream)

    monkeypatch.setattr(extract, "decode_tone_track", decode)
    video.write_bytes(b"A")
    assert extract.main(args) == extract.main(args) == 0
    video.write_bytes(b"B")
    assert extract.main(args) == 0
    assert extract.main([*args, "--stream", "0:a:0"]) == 0
    assert calls == [(b"A", extract.GAME_AUDIO_STREAM), (b"B", extract.GAME_AUDIO_STREAM),
                     (b"B", "0:a:0")]
    assert ToneTrack.load(tmp_path / "match.npz").source_sha256 == extract.file_sha256(video)
