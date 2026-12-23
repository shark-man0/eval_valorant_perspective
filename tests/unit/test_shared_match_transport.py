"""Real tiny native transport with a nonzero PTS origin and no identity seed."""

import csv
import hashlib
import json
import os
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np
import pytest

from valorant_ai_coach.temporal import match as module
from valorant_ai_coach.video.service import VideoProbeError


@pytest.fixture
def native_case(tmp_path, request):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Optional development FFmpeg transport unavailable")
    video = tmp_path / "synthetic.mp4"
    video_filter = "setpts=PTS+5/TB"
    if getattr(request, "param", None) == "off_grid_red":
        video_filter = "drawbox=x=0:y=0:w=96:h=64:color=red:t=fill:enable='eq(n,1)',setpts=PTS+5/TB"
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=96x64:r=2:d=2",
            "-vf",
            video_filter,
            "-copyts",
            "-c:v",
            "mpeg4",
            "-threads",
            "1",
            str(video),
        ],
        check=True,
        timeout=20,
    )
    source_sha = hashlib.sha256(video.read_bytes()).hexdigest()
    manifest, allocation, policy, config = (
        tmp_path / name
        for name in ("manifest.json", "allocation.json", "policy.json", "config.json")
    )
    manifest.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "video_id": "registered-synthetic",
                        "source_sha256": source_sha,
                        "managed_path": str(video),
                        "physical_match_id": "synthetic",
                        "status": "accepted",
                        "split": "DEVELOPMENT",
                        "exposure": "DEVELOPMENT",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    allocation.write_text("{}", encoding="utf-8")
    policy.write_text(
        json.dumps(
            {
                "manifest": str(manifest),
                "allocation": str(allocation),
                "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
                "allocation_sha256": hashlib.sha256(allocation.read_bytes()).hexdigest(),
                "allowed_source_sha256s": [source_sha],
            }
        ),
        encoding="utf-8",
    )
    config.write_text("{}", encoding="utf-8")

    return policy, config


@pytest.mark.parametrize("report_view_bridge", [False, True])
@pytest.mark.parametrize("buy_clock_expiry", [False, True])
@pytest.mark.parametrize("provisional_map_roles", [False, True])
@pytest.mark.parametrize("active_clock_bridge", [False, True])
def test_full_file_native_origin_and_recording_second_grid(
    tmp_path,
    monkeypatch,
    native_case,
    report_view_bridge,
    buy_clock_expiry,
    provisional_map_roles,
    active_clock_bridge,
):
    policy, config = native_case

    class PixelObserver:
        def __init__(self, config_path: Path):
            self.fingerprint, self.bindings = "a" * 64, {}

        def inspect(self, image):
            assert image.shape == (64, 96, 3)
            return {"signals": [], "context": {}, "raw": {}, "map_candidates": []}

    monkeypatch.setattr(module, "ProfileHudObserver", PixelObserver)
    output = tmp_path / "run"
    receipt = module.run_match(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        output=output,
        max_refinement_windows=0,
        report_view_bridge=report_view_bridge,
        buy_clock_expiry=buy_clock_expiry,
        provisional_map_roles=provisional_map_roles,
        active_clock_bridge=active_clock_bridge,
    )
    assert bool(receipt["shared_engine_configuration"].get("provisional_map_roles")) is (
        provisional_map_roles
    )
    assert receipt["whole_file_completed"] is True
    assert bool(receipt["shared_engine_configuration"].get("active_clock_bridge")) is (
        active_clock_bridge
    )
    assert receipt["source_bytes_verified_before_and_after"] is True
    assert receipt["native_start_pts_tick"] > 0
    timeline = json.loads((output / "timeline_PRIVATE.json").read_text(encoding="utf-8"))
    assert receipt["shared_engine_configuration"] == timeline["configuration"]
    assert ("report_view_bridge" in timeline["configuration"]) == report_view_bridge
    assert ("buy_clock_expiry" in timeline["configuration"]) == buy_clock_expiry
    assert all(
        f["sample"]["native_pts_tick"] >= receipt["native_start_pts_tick"]
        for f in timeline["frames"]
    )
    with (output / "timeline_1s_PRIVATE.csv").open(encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert [r["recording_second"] for r in rows] == ["0", "1"]
    assert all(r["round"] == r["life"] == r["camera"] == "UNKNOWN" for r in rows)
    assert all(r["round_number"] == r["round_number_candidates"] == "UNKNOWN" for r in rows)
    assert timeline["qualified_events"] == timeline["qualified_facts"] == []


def test_reconstruction_fingerprint_binds_mode_but_not_acquisition_epoch(
    tmp_path, monkeypatch, native_case
):
    policy, config = native_case

    class Pixels:
        def __init__(self, config_path):
            self.fingerprint, self.bindings = "a" * 64, {}

        def inspect(self, image):
            return {"signals": [], "context": {}, "raw": {}, "map_candidates": []}

    monkeypatch.setattr(module, "ProfileHudObserver", Pixels)
    receipts = [
        module.run_match(
            policy_path=policy,
            source_id="registered-synthetic",
            reader_config=config,
            output=tmp_path / ("fingerprint_run" + str(i)),
            max_refinement_windows=0,
            report_view_bridge=flag,
        )
        for i, flag in enumerate([False, False, True])
    ]
    assert len({r["epoch"] for r in receipts}) == 3
    assert len({r["reader_fingerprint"] for r in receipts}) == 1
    assert (
        receipts[0]["state_reconstruction_fingerprint"]
        == receipts[1]["state_reconstruction_fingerprint"]
    )
    assert (
        receipts[0]["state_reconstruction_fingerprint"]
        != receipts[2]["state_reconstruction_fingerprint"]
    )


def _ffv1_policy(policy_path):
    """Replace the fixture transport with a tiny real, lossless native stream."""
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    manifest_path = Path(policy["manifest"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    source = manifest["records"][0]
    video = policy_path.parent / "checkpoint_ffv1.avi"
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-v",
            "error",
            "-y",
            "-i",
            source["managed_path"],
            "-c:v",
            "ffv1",
            str(video),
        ],
        check=True,
        timeout=30,
    )
    source["managed_path"] = str(video)
    source["source_sha256"] = hashlib.sha256(video.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    policy["manifest_sha256"] = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    policy["allowed_source_sha256s"] = [source["source_sha256"]]
    policy_path.write_text(json.dumps(policy), encoding="utf-8")


def test_checkpoint_recovers_interrupted_ffv1_coarse_pass_and_replays_same_engine(
    tmp_path, monkeypatch, native_case
):
    policy, config = native_case
    _ffv1_policy(policy)
    monkeypatch.setattr(module, "CHECKPOINT_FLUSH_POINTS", 2)
    calls = 0
    interrupt = False

    class Pixels:
        def __init__(self, path):
            self.fingerprint, self.bindings = "a" * 64, {}

        def inspect(self, image):
            nonlocal calls
            calls += 1
            if interrupt and calls == 4:
                raise RuntimeError("simulated interruption")
            return {"signals": [], "context": {}, "raw": {}, "map_candidates": []}

    kwargs = dict(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        max_refinement_windows=0,
        observer_factory=Pixels,
        coarse_seconds=Fraction(1, 2),
        dense_seconds=Fraction(1, 5),
    )
    fresh = module.run_match(**kwargs, output=tmp_path / "fresh")
    fresh_rows = json.loads(
        (tmp_path / "fresh" / "observations_PRIVATE.json").read_text(encoding="utf-8")
    )
    calls, interrupt = 0, True
    checkpoint = tmp_path / "checkpoint_PRIVATE"
    with pytest.raises(RuntimeError, match="simulated interruption"):
        module.run_match(**kwargs, output=tmp_path / "interrupted", checkpoint_dir=checkpoint)
    saved = json.loads(next(checkpoint.glob("coarse.*_PRIVATE.json")).read_text(encoding="utf-8"))
    assert saved["complete"] is False and len(saved["records"]) == 2
    calls, interrupt = 0, False
    resumed = module.run_match(**kwargs, output=tmp_path / "resumed", checkpoint_dir=checkpoint)
    resumed_rows = json.loads(
        (tmp_path / "resumed" / "observations_PRIVATE.json").read_text(encoding="utf-8")
    )
    assert resumed["checkpoint"]["reused_unique_native_points"] == 2
    assert resumed["checkpoint"]["new_unique_native_points"] == 2
    assert resumed["checkpoint"]["storage_bytes"] > 0
    assert calls < fresh["observed_native_points"]
    assert [
        (r["sample"]["native_pts_tick"], r["sample"]["native_pixel_sha256"])
        for r in resumed_rows["records"]
    ] == [
        (r["sample"]["native_pts_tick"], r["sample"]["native_pixel_sha256"])
        for r in fresh_rows["records"]
    ]
    fresh_timeline = json.loads(
        (tmp_path / "fresh" / "timeline_PRIVATE.json").read_text(encoding="utf-8")
    )
    resumed_timeline = json.loads(
        (tmp_path / "resumed" / "timeline_PRIVATE.json").read_text(encoding="utf-8")
    )
    assert [r["round"]["value"] for r in fresh_timeline["frames"]] == [
        r["round"]["value"] for r in resumed_timeline["frames"]
    ]
    assert resumed_timeline["qualified_facts"] == resumed_timeline["qualified_events"] == []


def test_checkpoint_rejects_changed_settings_and_truncated_payload(tmp_path, native_case):
    policy, config = native_case
    _ffv1_policy(policy)

    class Pixels:
        def __init__(self, path):
            self.fingerprint, self.bindings = "a" * 64, {}

        def inspect(self, image):
            return {"signals": [], "context": {}, "raw": {}, "map_candidates": []}

    kwargs = dict(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        max_refinement_windows=0,
        observer_factory=Pixels,
        checkpoint_dir=tmp_path / "checkpoint_PRIVATE",
    )
    module.run_match(**kwargs, output=tmp_path / "first")
    with pytest.raises(ValueError, match="binding mismatch"):
        module.run_match(**kwargs, output=tmp_path / "changed", report_view_bridge=True)
    payload = next((tmp_path / "checkpoint_PRIVATE").glob("coarse.*_PRIVATE.json"))
    payload.write_bytes(payload.read_bytes()[:-8])
    with pytest.raises(ValueError, match="checksum mismatch"):
        module.run_match(**kwargs, output=tmp_path / "truncated")


class CompositePixels:
    def __init__(self, config_path):
        self.fingerprint = "a" * 64
        self.bindings = {
            "baseline_producer_fingerprints": ["b" * 64],
            "supplier_producer_fingerprints": ["b" * 64, "c" * 64],
        }

    def inspect(self, image):
        assert image.shape == (64, 96, 3)  # no Source/time/roster argument
        return {
            "signals": ["buy", "owner_hud"],
            "context": {},
            "raw": {},
            "map_candidates": [],
            "supplier_observations": [
                {
                    "producer_fingerprint": "b" * 64,
                    "signals": ["buy"],
                    "raw": {},
                    "context": {"stream_kind": "base", "score": [2, 1]},
                },
                {
                    "producer_fingerprint": "c" * 64,
                    "signals": ["owner_hud"],
                    "raw": {},
                    "context": {"stream_kind": "view", "unqualified_view_model": True},
                },
            ],
        }


def test_source_blind_factory_keeps_separate_suppliers_and_same_native_baseline(
    tmp_path, native_case
):
    policy, config = native_case
    output = tmp_path / "composite"
    receipt = module.run_match(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        output=output,
        max_refinement_windows=0,
        observer_factory=CompositePixels,
    )
    actual = json.loads((output / "timeline_PRIVATE.json").read_text(encoding="utf-8"))
    baseline = json.loads((output / "baseline_timeline_PRIVATE.json").read_text(encoding="utf-8"))
    assert [r["sample"] for r in actual["frames"]] == [r["sample"] for r in baseline["frames"]]
    assert all(r["camera"]["value"] == "UNKNOWN" for r in baseline["frames"])
    assert all(
        r["camera"]["hypotheses"] == ["REMOTE", "SELF", "UNKNOWN"]
        and r["map"]["current_recorder_view_evidence_ids"] == []
        for r in actual["frames"]
    )
    assert all(len(r["observation_ids"]) == 2 for r in actual["frames"])
    assert all(r["round_number"]["value"] == 4 for r in actual["frames"])
    with (output / "timeline_1s_PRIVATE.csv").open(encoding="utf-8") as stream:
        csv_rows = list(csv.DictReader(stream))
    assert all(r["round_number"] == r["round_number_candidates"] == "4" for r in csv_rows)
    assert all(r["qualification"] == "development_only" for r in csv_rows)
    assert (
        receipt["artifact_sha256s"]["baseline_timeline_PRIVATE.json"]
        == hashlib.sha256((output / "baseline_timeline_PRIVATE.json").read_bytes()).hexdigest()
    )
    assert actual["qualified_facts"] == actual["qualified_events"] == []


def test_native_audit_adds_exact_off_grid_frame_and_preserves_reference_epoch(
    tmp_path, native_case
):
    from fractions import Fraction

    policy, config = native_case
    original = tmp_path / "original"
    module.run_match(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        output=original,
        max_refinement_windows=0,
        coarse_seconds=Fraction(1, 2),
        observer_factory=CompositePixels,
    )
    samples = json.loads((original / "observations_PRIVATE.json").read_text(encoding="utf-8"))
    reference = samples["records"][1]["sample"]
    plan = tmp_path / "audit.json"
    plan.write_text(
        json.dumps({"schema": "development_native_audit_v1", "samples": [reference]}),
        encoding="utf-8",
    )
    output = tmp_path / "audited"
    receipt = module.run_match(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        output=output,
        max_refinement_windows=0,
        observer_factory=CompositePixels,
        audit_sample_plan=plan,
    )
    assert receipt["native_audit"]["additional_native_points"] == 1
    alias = json.loads((output / "native_audit_aliases_PRIVATE.json").read_text(encoding="utf-8"))[
        "records"
    ][0]
    assert alias["reference_sample"] == reference
    assert alias["observed_sample"]["native_epoch"] != reference["native_epoch"]
    assert all(
        alias["observed_sample"][k] == reference[k]
        for k in [
            "source_sha256",
            "native_pts_tick",
            "native_time_base",
            "frame_size_px",
            "native_pixel_sha256",
        ]
    )
    assert alias["independent_confirmation"] is False


@pytest.mark.parametrize("native_case", ["off_grid_red"], indirect=True)
@pytest.mark.parametrize("reuse_measurement", [False, True])
def test_audit_contrary_pixels_cannot_change_automatic_timeline(
    tmp_path, native_case, reuse_measurement
):
    from fractions import Fraction

    policy, config = native_case

    class CurrentPixels(CompositePixels):
        def inspect(self, image):
            value = super().inspect(image)
            if image[:, :, 2].mean() > image[:, :, 0].mean():
                value["signals"] = ["active", "death", "spectator"]
                value["supplier_observations"][0]["signals"] = value["signals"]
                value["supplier_observations"][1]["signals"] = ["spectator"]
            if reuse_measurement:
                if not hasattr(self, "current"):
                    self.current = {}
                self.current.clear()
                self.current.update(value)
                return self.current
            return value

    reference_run = tmp_path / "reference_grid"
    module.run_match(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        output=reference_run,
        coarse_seconds=Fraction(1, 2),
        max_refinement_windows=0,
        observer_factory=CurrentPixels,
    )
    reference_archive = json.loads(
        (reference_run / "observations_PRIVATE.json").read_text(encoding="utf-8")
    )
    reference = reference_archive["records"][1]["sample"]
    assert "death" in reference_archive["records"][1]["measurement"]["signals"]
    audit = tmp_path / "audit_reference.json"
    audit.write_text(
        json.dumps({"schema": "development_native_audit_v1", "samples": [reference]}),
        encoding="utf-8",
    )
    outputs = [tmp_path / "automatic", tmp_path / "with_audit"]
    receipts = [
        module.run_match(
            policy_path=policy,
            source_id="registered-synthetic",
            reader_config=config,
            output=output,
            max_refinement_windows=0,
            observer_factory=CurrentPixels,
            audit_sample_plan=audit if index else None,
        )
        for index, output in enumerate(outputs)
    ]
    timelines = [
        json.loads((output / "timeline_PRIVATE.json").read_text(encoding="utf-8"))
        for output in outputs
    ]

    def selected_frames(data):
        return [
            (
                f["sample"]["native_pts_tick"],
                f["sample"]["native_pixel_sha256"],
                *(f[d]["value"] for d in ["round", "life", "camera"]),
            )
            for f in data["frames"]
        ]

    assert selected_frames(timelines[0]) == selected_frames(timelines[1])
    assert len(timelines[1]["frames"]) == 2
    assert [t["kind"] for t in timelines[0]["transitions"]] == [
        t["kind"] for t in timelines[1]["transitions"]
    ]
    assert receipts[1]["observed_native_points"] == 2
    assert receipts[1]["audit_only_native_points"] == 1
    assert receipts[1]["total_decoded_native_points"] == 3
    assert receipts[1]["native_audit"]["recognition_or_initialization_input"] is False
    sidecar = json.loads(
        (outputs[1] / "audit_observations_PRIVATE.json").read_text(encoding="utf-8")
    )
    assert len(sidecar["records"]) == 1
    assert "death" in sidecar["records"][0]["measurement"]["signals"]
    assert sidecar["records"][0]["sample"]["native_pts_tick"] == reference["native_pts_tick"]
    archive = json.loads((outputs[1] / "observations_PRIVATE.json").read_text(encoding="utf-8"))
    assert len(archive["records"]) == 2
    assert all(not r["pass"].startswith("audit_") for r in archive["records"])
    assert all(not d["qualified_facts"] and not d["qualified_events"] for d in timelines)


def test_missing_baseline_supplier_never_writes_completion(tmp_path, native_case):
    policy, config = native_case

    class MissingBase(CompositePixels):
        def inspect(self, image):
            result = super().inspect(image)
            result["supplier_observations"] = result["supplier_observations"][1:]
            return result

    output = tmp_path / "missing_base"
    with pytest.raises(ValueError, match="Baseline supplier missing"):
        module.run_match(
            policy_path=policy,
            source_id="registered-synthetic",
            reader_config=config,
            output=output,
            max_refinement_windows=0,
            observer_factory=MissingBase,
        )
    assert not (output / "completion_PRIVATE.json").exists()


def test_changed_observer_binding_never_writes_completion(tmp_path, native_case):
    policy, config = native_case
    count = 0

    def factory(path):
        nonlocal count
        count += 1
        instance = CompositePixels(path)
        instance.fingerprint = hashlib.sha256(str(count).encode("utf-8")).hexdigest()
        return instance

    output = tmp_path / "drift"
    with pytest.raises(ValueError, match="bindings changed"):
        module.run_match(
            policy_path=policy,
            source_id="registered-synthetic",
            reader_config=config,
            output=output,
            max_refinement_windows=0,
            observer_factory=factory,
        )
    assert not (output / "completion_PRIVATE.json").exists()


def test_pilot_limit_is_exclusive_in_native_and_display_clocks(tmp_path, native_case):
    from fractions import Fraction

    policy, config = native_case
    output = tmp_path / "one_second"
    receipt = module.run_match(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        output=output,
        observer_factory=CompositePixels,
        stop_after=1,
        max_refinement_windows=0,
    )
    assert receipt["whole_file_completed"] is False
    data = json.loads((output / "timeline_PRIVATE.json").read_text(encoding="utf-8"))
    origin = receipt["native_start_pts_tick"] * Fraction(
        data["frames"][0]["sample"]["native_time_base"]
    )
    assert all(
        0 <= r["sample"]["native_pts_tick"] * Fraction(r["sample"]["native_time_base"]) - origin < 1
        for r in data["frames"]
    )
    assert len(data["seconds"]) == 1


def test_unbound_supplier_never_writes_completion(tmp_path, native_case):
    policy, config = native_case

    class Unbound(CompositePixels):
        def inspect(self, image):
            result = super().inspect(image)
            result["supplier_observations"][1]["producer_fingerprint"] = "f" * 64
            return result

    output = tmp_path / "unbound"
    with pytest.raises(ValueError, match="Unbound supplier"):
        module.run_match(
            policy_path=policy,
            source_id="registered-synthetic",
            reader_config=config,
            output=output,
            observer_factory=Unbound,
            max_refinement_windows=0,
        )
    assert not (output / "completion_PRIVATE.json").exists()


@pytest.mark.parametrize("fault", ["pixels", "missing_tick"])
def test_changed_or_missing_native_audit_point_never_writes_completion(
    tmp_path, native_case, fault
):
    from fractions import Fraction

    from valorant_ai_coach.temporal.evidence import freeze_native_sample

    policy, config = native_case
    original = tmp_path / "audit_reference"
    module.run_match(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        output=original,
        max_refinement_windows=0,
        coarse_seconds=Fraction(1, 2),
        observer_factory=CompositePixels,
    )
    data = json.loads((original / "observations_PRIVATE.json").read_text(encoding="utf-8"))
    reference = dict(data["records"][1]["sample"])
    del reference["sample_sha256"]
    if fault == "pixels":
        reference["native_pixel_sha256"] = "f" * 64
    else:
        reference["native_pts_tick"] += 1
    reference = freeze_native_sample(reference)
    plan = tmp_path / "bad_audit.json"
    plan.write_text(
        json.dumps({"schema": "development_native_audit_v1", "samples": [reference]}),
        encoding="utf-8",
    )
    output = tmp_path / "bad_audit"
    with pytest.raises((ValueError, VideoProbeError)):
        module.run_match(
            policy_path=policy,
            source_id="registered-synthetic",
            reader_config=config,
            output=output,
            max_refinement_windows=0,
            observer_factory=CompositePixels,
            audit_sample_plan=plan,
        )
    assert not (output / "completion_PRIVATE.json").exists()


def test_native_identity_precedes_supplier_in_place_preprocessing(tmp_path, native_case):
    policy, config = native_case
    original = tmp_path / "native_original"
    module.run_match(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        output=original,
        observer_factory=CompositePixels,
        max_refinement_windows=0,
    )

    class Preprocessed(CompositePixels):
        def inspect(self, image):
            image[:] = 0
            return super().inspect(image)

    processed = tmp_path / "preprocessed"
    module.run_match(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        output=processed,
        observer_factory=Preprocessed,
        max_refinement_windows=0,
    )
    before = json.loads((original / "observations_PRIVATE.json").read_text(encoding="utf-8"))
    after = json.loads((processed / "observations_PRIVATE.json").read_text(encoding="utf-8"))
    assert [r["sample"]["native_pixel_sha256"] for r in before["records"]] == [
        r["sample"]["native_pixel_sha256"] for r in after["records"]
    ]


@pytest.mark.parametrize("provisional_map_roles", [False, True])
@pytest.mark.parametrize("hud_value_sidecar", [False, True])
def test_native_application_export_and_original_video_http(
    tmp_path, native_case, monkeypatch, provisional_map_roles, hud_value_sidecar
):
    import threading
    import urllib.error
    import urllib.request

    from valorant_ai_coach.temporal import viewer
    from valorant_ai_coach.temporal.application import export_application
    from valorant_ai_coach.temporal.viewer import make_server

    policy, config = native_case

    class Pixels:
        def __init__(self, config_path):
            self.fingerprint, self.bindings = "a" * 64, {}

        def inspect(self, image):
            return {
                "signals": ["owner_hud", "buy"],
                "context": {"score": [0, 0]},
                "raw": {"view_hp": {"display": "100", "confidence": 0.95}},
                "map_candidates": [],
            }

    acquisition, output = tmp_path / "acquisition", tmp_path / "application"
    module.run_match(
        policy_path=policy,
        source_id="registered-synthetic",
        reader_config=config,
        output=acquisition,
        max_refinement_windows=0,
        observer_factory=Pixels,
    )
    value_paths = []
    if hud_value_sidecar:
        from valorant_ai_coach.temporal.evidence import freeze_native_sample
        from valorant_ai_coach.temporal.game import observation

        sample = json.loads((acquisition / "timeline_PRIVATE.json").read_text(encoding="utf-8"))[
            "frames"
        ][0]["sample"]
        sample = {k: v for k, v in sample.items() if k != "sample_sha256"}
        sample.update(acquisition_id="value-only", native_epoch="value-only")
        row = observation(
            sample=freeze_native_sample(sample),
            producer="d" * 64,
            signals=[],
            context={"stream_kind": "hud_values"},
            raw={
                "schema": "development_configured_hud_values_v1",
                "formal_outputs": 0,
                "ownership": "UNKNOWN",
                "hud_value_measurements": [
                    {"name": "armor", "value": 25, "confidence": 0.95, "status": "CANDIDATE"}
                ],
            },
        )
        sidecar = tmp_path / "HUD-values.json"
        sidecar.write_text(json.dumps({"observations": [row]}), encoding="utf-8")
        value_paths.append(sidecar)
    export_application(
        timeline_path=acquisition / "timeline_PRIVATE.json",
        receipt_path=acquisition / "completion_PRIVATE.json",
        policy_path=policy,
        output=output,
        provisional_map_roles=provisional_map_roles,
        hud_values=value_paths,
    )
    with (output / "timeline_1s_PRIVATE.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [r["timestamp"] for r in rows] == ["0", "1"]
    assert json.loads(rows[0]["hud_observations"])["hp"]["candidates"]
    server = make_server(output / "timeline_PRIVATE.json", policy)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        base = server.viewer_url
        with urllib.request.urlopen(base + "api/second?n=0", timeout=5) as response:
            row = json.load(response)
        assert row["native_start_seconds"] == "5"
        assert row["life_state"]["value"] == "ALIVE"
        if hud_value_sidecar:
            assert row["hud_observations"]["armor"]["candidates"][0]["value"] == 25
            assert len(row["HUD_value_sample_refs"]) == 1
        assert ("provisional_recorder_position_hypotheses" in row["map_observations"]) is (
            provisional_map_roles
        )
        request = urllib.request.Request(base + "video", headers={"Range": "bytes=0-31"})
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 206
            assert response.read() == (tmp_path / "synthetic.mp4").read_bytes()[:32]
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/video", timeout=5)
        assert denied.value.code == 404
        with urllib.request.urlopen(base + "api/evaluation", timeout=5) as response:
            evaluation = json.load(response)
            assert evaluation["formal_outputs"] == 0

        csv_path, evaluation_path = (
            output / name for name in ("timeline_1s_PRIVATE.csv", "evaluation_PRIVATE.json")
        )
        sealed_csv = csv_path.read_bytes()
        with urllib.request.urlopen(base + "download.csv", timeout=5) as response:
            assert response.read() == sealed_csv

        def refused(route):
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(base + route, timeout=5)
            return error.value.code

        # Changed or removed while the viewer runs: refused, never served as the result.
        # The refusal is sent with the file closed, or Windows could not remove it.
        checked, still_open = [], []
        handler, check = server.RequestHandlerClass, viewer.stream_sha
        send_error = handler.send_error
        monkeypatch.setattr(
            viewer, "stream_sha", lambda stream: checked.append(stream) or check(stream)
        )
        monkeypatch.setattr(handler, "send_error", lambda self, *args: (
            still_open.extend(s for s in checked if not s.closed), send_error(self, *args)
        ))
        csv_path.write_bytes(sealed_csv.replace(b"ALIVE", b"DEAD "))
        assert refused("download.csv") == 409
        assert checked and still_open == []
        csv_path.unlink()
        assert refused("download.csv") == 409
        bundle_path = output / "timeline_PRIVATE.json"
        sealed_bundle = bundle_path.read_bytes()
        bundle_path.write_bytes(sealed_bundle + b" ")
        assert refused("download.json") == 409
        sealed_evaluation = evaluation_path.read_bytes()
        evaluation_path.write_text('{"formal_outputs": 9}', encoding="utf-8")
        with urllib.request.urlopen(base + "api/evaluation", timeout=5) as response:
            assert json.load(response) == evaluation
        video = tmp_path / "synthetic.mp4"
        video.write_bytes(video.read_bytes() + b"x")
        assert refused("video") == 409
        video.write_bytes(video.read_bytes()[:-1])
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)

    # And a changed or missing file is refused before the viewer opens.
    bundle_path.write_bytes(sealed_bundle)
    evaluation_path.write_bytes(sealed_evaluation)
    with pytest.raises(ValueError, match="CSV is missing or changed"):
        make_server(bundle_path, policy)
    csv_path.write_bytes(sealed_csv)
    make_server(bundle_path, policy).server_close()
    evaluation_path.write_bytes(sealed_evaluation + b" ")
    with pytest.raises(ValueError, match="evaluation_PRIVATE.json changed"):
        make_server(bundle_path, policy)
    evaluation_path.unlink()
    with pytest.raises(ValueError, match="evaluation_PRIVATE.json is missing"):
        make_server(bundle_path, policy)


def test_video_ranges_do_not_hash_the_recording_again(tmp_path, native_case, monkeypatch):
    import threading
    import urllib.request

    from valorant_ai_coach.temporal import viewer
    from valorant_ai_coach.temporal.application import export_application

    policy, config = native_case

    class Pixels:
        def __init__(self, config_path):
            self.fingerprint, self.bindings = "a" * 64, {}

        def inspect(self, image):
            return {"signals": [], "context": {}, "raw": {}, "map_candidates": []}

    acquisition, output = tmp_path / "acquisition", tmp_path / "application"
    module.run_match(
        policy_path=policy, source_id="registered-synthetic", reader_config=config,
        output=acquisition, max_refinement_windows=0, observer_factory=Pixels,
    )
    export_application(
        timeline_path=acquisition / "timeline_PRIVATE.json",
        receipt_path=acquisition / "completion_PRIVATE.json",
        policy_path=policy, output=output,
    )
    server = viewer.make_server(output / "timeline_PRIVATE.json", policy)
    hashed = []
    monkeypatch.setattr(viewer, "stream_sha", lambda stream: hashed.append(stream))
    monkeypatch.setattr(viewer, "file_sha", lambda path: hashed.append(path))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        for start in (0, 8, 16):
            request = urllib.request.Request(
                server.viewer_url + "video", headers={"Range": f"bytes={start}-{start + 7}"}
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                assert response.status == 206 and len(response.read()) == 8
        assert hashed == []
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


class RandomPixels:
    """Uses OpenCV's random numbers, as the map matcher does."""

    def __init__(self, config_path):
        self.fingerprint, self.bindings = "a" * 64, {}
        self.fail = json.loads(config_path.read_text(encoding="utf-8")).get("fail", False)

    def inspect(self, image):
        if self.fail:
            raise RuntimeError("reader stopped")
        drawn = cv2.randu(np.zeros((1, 4), np.uint8), 0, 256)
        return {"signals": [], "context": {}, "map_candidates": [],
                "raw": {"random": drawn.tolist(), "process": os.getpid()}}


def test_reader_processes_give_the_result_of_one_process(tmp_path, native_case):
    policy, config = native_case
    kwargs = dict(policy_path=policy, source_id="registered-synthetic", reader_config=config,
                  max_refinement_windows=0, observer_factory=RandomPixels,
                  coarse_seconds=Fraction(1, 2), dense_seconds=Fraction(1, 5))
    measured = {}
    for workers in (1, 3):
        output = tmp_path / f"workers_{workers}"
        receipt = module.run_match(**kwargs, output=output, workers=workers)
        assert receipt["reader_processes"] == workers and receipt["failed_ocr_calls"] == 0
        records = json.loads((output / "observations_PRIVATE.json").read_text(
            encoding="utf-8"))["records"]
        measured[workers] = [
            (r["sample"]["native_pts_tick"], r["sample"]["native_pixel_sha256"],
             r["sample"]["acquired_frame_sha256"], r["measurement"]["raw"]["random"])
            for r in records]
        in_this_process = {r["measurement"]["raw"]["process"] == os.getpid() for r in records}
        assert in_this_process == {workers == 1}
    assert len(measured[1]) == 4 and measured[1] == measured[3]


def test_an_error_in_a_reader_process_stops_the_run(tmp_path, native_case):
    policy, config = native_case
    config.write_text(json.dumps({"fail": True}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="reader stopped"):
        module.run_match(policy_path=policy, source_id="registered-synthetic",
                         reader_config=config, max_refinement_windows=0,
                         observer_factory=RandomPixels, output=tmp_path / "out", workers=2)
    assert not (tmp_path / "out" / "completion_PRIVATE.json").exists()
