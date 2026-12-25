from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any, Protocol, cast

from valorant_ai_coach.diagnostics.runtime_timing import timing_stage
from valorant_ai_coach.models import RoleResolver
from valorant_ai_coach.parallel import in_order
from valorant_ai_coach.video import FrameSample, VideoMetadata
from valorant_ai_coach.video.native import NativeSourceFrame
from valorant_ai_coach.video.sampling import HudFrameSampler

from .classifier import HudStateClassifier
from .diagnostics import CalibrationTelemetry
from .global_lifecycle import GlobalLifecycleQualification, global_recognizer_fingerprint
from .identity import live_identity
from .layout import CalibrationResult, HudLayout, NormalizedRoi
from .models import HudObservationV2, accept_hud_value, empty_hud_values
from .native_lifecycle import NativeLifecycleAnalysis, collect_qualified_native_lifecycle
from .native_scene_evidence import collect_native_scene_evidence
from .native_scene_input import observe_native_scene_window
from .native_system_input import (
    bind_native_ui_measurements,
    calibration_prefix_provenance,
    collect_native_system_observations,
)
from .readers import (
    FrameFeatureObservation,
    HudReader,
    OpenCvHudFeatureReader,
    ReaderResult,
    crop_roi,
    load_frame,
)
from .scene_source_binding import SceneSourceBinding
from .semantic_text import CONFIDENCE_KEY as PHASE_TEXT_CONFIDENCE_KEY
from .semantic_text import MATCHER as SEMANTIC_TEXT_MATCHER
from .semantic_text import SemanticPhaseContext
from .source_continuity import CompositeSourceContinuity
from .templates import (
    DEFAULT_DIGIT_OCR_ROIS,
    SIGNAL_CONTEXT,
    HudTemplateProfile,
    NumericFieldsReader,
    TesseractDigitsReader,
    load_profile_readers,
    ocr_failures,
)
from .temporal import HudDirectEventBuilder
from .unedited_input import UneditedInputContract


class HudAnalysisError(RuntimeError):
    pass


class HudNotCalibratedError(HudAnalysisError):
    pass


@dataclass(frozen=True, slots=True)
class HudObservations:
    round_packages: tuple[dict[str, Any], ...]
    analyzer_name: str
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HudFrameAnalysis:
    """Frame-level HUD output before Round Package construction."""

    observations: tuple[dict[str, Any], ...]
    hud_events: tuple[dict[str, Any], ...]
    change_times_sec: tuple[float, ...]
    calibration: CalibrationResult
    feature_observations: tuple[FrameFeatureObservation, ...] = ()
    diagnostics: tuple[str, ...] = ()
    calibration_diagnostics: dict[str, Any] = field(default_factory=dict)
    native_ui_measurements: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class _Geometry:
    """Anchor matches of one frame; they depend on its pixels only."""

    size: tuple[int, int]
    anchors: dict[str, NormalizedRoi]
    scores: dict[str, float]
    messages: tuple[str, ...]
    letterboxed: bool


@dataclass(slots=True)
class _FrameStep:
    """One frame with the calibration that applies to it, before its values are read."""

    frame: Any
    feature: FrameFeatureObservation
    anchors: Mapping[str, Sequence[float] | NormalizedRoi]
    anchor_scores: dict[str, float]
    messages: tuple[str, ...]
    current_calibration: CalibrationResult
    calibration: CalibrationResult
    image: Any = None

    def pixels(self) -> Any:
        if self.image is None:
            self.image = load_frame(self.frame)
        return self.image


@dataclass(slots=True)
class _FrameReadings:
    """Signals and values read from one frame under one calibration."""

    signals: dict[str, Any]
    values: dict[str, Any]
    confidence: dict[str, float]
    diagnostics: list[str]
    semantic: dict[str, Any] | None = None
    raw_accepted: dict[str, Any] | None = None


class HudAnalyzer(Protocol):
    def analyze(
        self,
        frames: Sequence[FrameSample],
        timestamps: Sequence[float] | None = None,
        *,
        video_metadata: VideoMetadata | None = None,
        match_id: str | None = None,
    ) -> HudObservations: ...


class MockHudAnalyzer:
    """Return fixture Round Packages through the same HUD boundary as production."""

    def __init__(self, packages: Sequence[dict[str, Any]] | Path) -> None:
        if isinstance(packages, Path):
            import json

            raw = json.loads(packages.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and "round_packages" in raw:
                raw = raw["round_packages"]
            elif isinstance(raw, dict):
                raw = [raw]
            if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
                raise ValueError("Mock HUD JSONはRound Packageまたはその配列で指定してください")
            self._packages = tuple(raw)
        else:
            self._packages = tuple(deepcopy(list(packages)))
        if not self._packages:
            raise ValueError("Mock HUDには1件以上のRound Packageが必要です")

    def analyze(
        self,
        frames: Sequence[FrameSample],
        timestamps: Sequence[float] | None = None,
        *,
        video_metadata: VideoMetadata | None = None,
        match_id: str | None = None,
    ) -> HudObservations:
        del frames, timestamps
        packages = deepcopy(self._packages)
        diagnostics: list[str] = ["Mock Round Packageを使用しています"]
        for package in packages:
            if match_id:
                package["match_id"] = match_id
            if video_metadata is not None:
                latest_observation = self._latest_observation_sec(package)
                if latest_observation > video_metadata.duration_sec + 0.05:
                    raise HudAnalysisError(
                        "選択動画がMock Round Packageの観測時刻より短いです"
                        f"（{latest_observation:.1f}秒以上が必要）"
                    )
                package["round_window"]["end_sec"] = min(
                    float(package["round_window"]["end_sec"]),
                    video_metadata.duration_sec,
                )
                package["source_video"] = {
                    "path": str(video_metadata.path),
                    "fps": video_metadata.fps,
                    "width": video_metadata.width,
                    "height": video_metadata.height,
                    "duration_sec": video_metadata.duration_sec,
                }
        return HudObservations(tuple(packages), "mock", tuple(diagnostics))

    @staticmethod
    def _latest_observation_sec(package: dict[str, Any]) -> float:
        values = [float(package["round_window"]["start_sec"])]
        for collection in ("events", "state_snapshots", "frames"):
            values.extend(
                float(item["time_sec"])
                for item in package.get(collection, [])
                if item.get("time_sec") is not None
            )
        for fact in package.get("deterministic_facts", []):
            if fact.get("time_sec") is not None:
                values.append(float(fact["time_sec"]))
            if fact.get("time_range") is not None:
                values.append(float(fact["time_range"]["end_sec"]))
        return max(values)


class RealHudAnalyzer:
    """Config-driven boundary reserved for screenshot-based calibration.

    The class deliberately refuses uncalibrated layouts. No guessed VALORANT HUD
    coordinates are embedded in source code.
    """

    supports_native_source_breaks = True

    def __init__(
        self,
        layout_path: Path,
        ocr_reader: Any | None = None,
        role_resolver: RoleResolver | None = None,
        *,
        readers: Mapping[str, HudReader[Any]] | None = None,
        template_profile_path: Path | None = None,
        diagnostic_sink: Callable[[dict[str, Any]], None] | None = None,
        lifecycle_diagnostic_sink: Callable[[dict[str, Any]], None] | None = None,
        global_qualification_path: Path | None = None,
        scene_reference_profile_path: Path | None = None,
        frame_workers: int = 1,
    ) -> None:
        """``frame_workers`` above 1 reads saved frames in that many threads."""
        self.frame_workers = frame_workers
        self._kept: dict[tuple[Any, ...], Any] | None = None
        self.layout_path = Path(layout_path)
        self.layout = HudLayout.load(self.layout_path)
        self.ocr_reader = ocr_reader
        self._native_profile_readers = not readers and ocr_reader is None
        self.role_resolver = role_resolver or RoleResolver()
        auto_profile = self.layout_path.with_name(f"{self.layout_path.stem}.templates.json")
        self.template_profile_path = (
            Path(template_profile_path) if template_profile_path else auto_profile
        )
        self.template_profile: HudTemplateProfile | None = None
        self._report_profile_fingerprint: str | None = None
        self.profile_diagnostics: list[str] = []
        try:
            self.template_profile, profile_readers = load_profile_readers(
                self.template_profile_path
            )
        except ValueError as exc:
            profile_readers = {}
            self.profile_diagnostics.append(f"template profile: {exc}")
        if self.template_profile is not None:
            self.profile_diagnostics.extend(self.template_profile.reader_diagnostics)
        self.readers = {**profile_readers, **dict(readers or {})}
        self.digit_ocr_reader = self.ocr_reader or TesseractDigitsReader()
        self.ocr_fallback_rois = (
            self.template_profile.ocr_fallback_rois
            if self.template_profile is not None
            else DEFAULT_DIGIT_OCR_ROIS
        )
        self.feature_reader = OpenCvHudFeatureReader(self.layout)
        self.state_classifier = HudStateClassifier()
        self.diagnostic_sink = diagnostic_sink
        self.lifecycle_diagnostic_sink = lifecycle_diagnostic_sink
        self.scene_source_binding = (
            SceneSourceBinding.load(Path(scene_reference_profile_path))
            if scene_reference_profile_path is not None else None
        )
        self.global_qualification_path = global_qualification_path or self.layout_path.with_name(
            f"{self.layout_path.stem}.global_qualification.json"
        )
        self.global_qualification: GlobalLifecycleQualification | None = None
        if self.global_qualification_path.exists():
            try:
                if readers or ocr_reader is not None:
                    raise ValueError("Injected readers cannot inherit profile qualification")
                self.global_qualification = GlobalLifecycleQualification.load(
                    self.global_qualification_path, self._base_fingerprint()
                )
                if {"scene_continuity", "ui_transition"} <= self.global_qualification.components:
                    self.profile_diagnostics.append(
                        "global lifecycle: paired scene/UI qualification loaded, but the "
                        "sampled runtime scene/UI evidence producer is not installed; "
                        "use the explicit qualified native lifecycle entrance"
                    )
            except (OSError, ValueError) as exc:
                self.profile_diagnostics.append(f"global lifecycle qualification: {exc}")
        # Native input must not label cached readers/layout with a later profile.
        self._native_loaded_base_fingerprint = self._base_fingerprint()

    def fingerprint(self) -> str:
        """Hash the layout, selected profile, and all referenced template bytes."""

        base = self._base_fingerprint()
        path = getattr(self, "global_qualification_path", None)
        if path is None or not path.exists():
            return base
        digest = hashlib.sha256(base.encode("ascii"))
        digest.update(path.read_bytes())
        return digest.hexdigest()

    def _base_fingerprint(self) -> str:

        if self.template_profile is not None:
            base = self.template_profile.fingerprint(self.layout_path)
        else:
            base_digest = hashlib.sha256(self.layout_path.read_bytes())
            if self.template_profile_path.exists():
                base_digest.update(self.template_profile_path.read_bytes())
            base = base_digest.hexdigest()
        binding = getattr(self, "scene_source_binding", None)
        if binding is not None:
            digest = hashlib.sha256(base.encode("ascii"))
            digest.update(b"\nscene-source-binding-v1\n")
            digest.update(binding.fingerprint().encode("ascii"))
            base = digest.hexdigest()
        return base

    def analyze(
        self,
        frames: Sequence[FrameSample],
        timestamps: Sequence[float] | None = None,
        *,
        video_metadata: VideoMetadata | None = None,
        match_id: str | None = None,
    ) -> HudObservations:
        del timestamps, video_metadata, match_id
        if not self.layout.calibrated:
            raise HudNotCalibratedError(
                "HUD ROIは未校正です。実スクリーンショットからhud_layout.jsonを作成してください"
            )
        if not frames:
            return HudObservations((), "real", ("HUD frameがありません",))
        raise HudAnalysisError(
            "実動画解析にはHudVideoProcessor経由でobserve_framesを使用してください"
        )

    def inspect_native_source_window(
        self,
        frames: Sequence[NativeSourceFrame],
        *,
        native_step_ticks: int,
        deferred_initialization: bool = False,
    ) -> tuple[dict[str, Any], ...]:
        """Inspect decoder-owned source frames without releasing lifecycle facts."""
        if self.scene_source_binding is None:
            raise HudAnalysisError('explicit scene reference profile required')
        return observe_native_scene_window(
            frames, self.scene_source_binding, native_step_ticks=native_step_ticks,
            deferred_initialization=deferred_initialization,
        )

    def collect_qualified_native_scene_window(
        self,
        frames: Sequence[NativeSourceFrame],
        *,
        native_step_ticks: int,
        deferred_initialization: bool = False,
    ) -> tuple[dict[str, Any], ...]:
        """Collect qualified system scene inputs; no UI or player facts/events."""
        if self.scene_source_binding is None or self.global_qualification is None:
            raise HudAnalysisError('bound scene assets and global qualification required')
        return collect_native_scene_evidence(
            frames, self.scene_source_binding,
            qualification_path=self.global_qualification_path,
            profile_fingerprint=self._base_fingerprint(),
            native_step_ticks=native_step_ticks,
            deferred_initialization=deferred_initialization,
        )

    def observe_native_system_frames(
        self,
        frames: Sequence[NativeSourceFrame],
        *,
        native_step_ticks: int,
        video_metadata: VideoMetadata | None = None,
        calibration_prefix: NativeSourceFrame | None = None,
        input_contract_path: Path | None = None,
        include_ui_measurements: bool = False,
    ) -> tuple[dict[str, Any], ...]:
        """Measure native global inputs without events or player-owned output.

        No scene/UI qualification is implied. A qualified continuity/UI producer
        must separately bind proofs to these exact native PTS/pixel identities.
        This explicit entrance leaves the default full sampler unchanged.
        An optional earlier decoder-owned image may initialize geometry under
        explicit source assurance. It never enters the window's value, feature,
        phase or event stream, and cannot override contradictory current geometry.
        Opt-in UI measurements preserve the existing producer's scan results in
        a separate unqualified namespace, never as system_evidence or events.
        """
        if type(include_ui_measurements) is not bool:
            raise ValueError('include_ui_measurements must be a boolean')
        scans: list[dict[str, Any]] = []
        initialization: dict[str, Any] | None = None
        contract: UneditedInputContract | None = None
        if calibration_prefix is not None:
            if (not frames or input_contract_path is None or not self._native_profile_readers
                    or self.template_profile is None or self.layout.layout_format != 'v3'):
                raise ValueError(
                    'calibration prefix requires configured v3 profile and source contract'
                )
            initialization = calibration_prefix_provenance(calibration_prefix, frames[0])
            contract = UneditedInputContract.load(
                input_contract_path, source_video_sha256=frames[0].source_video_sha256,
            )
            initialization['input_contract_sha256'] = contract.fingerprint
        elif input_contract_path is not None:
            raise ValueError('initialization contract requires an explicit calibration prefix')

        def native_fingerprint() -> str:
            if self._base_fingerprint() != self._native_loaded_base_fingerprint:
                raise HudAnalysisError('native analyzer profile changed; reload analyzer')
            context = ''
            if initialization is not None:
                assert calibration_prefix is not None and input_contract_path is not None
                calibration_prefix.read_image()
                if hashlib.sha256(input_contract_path.read_bytes()).hexdigest() != (
                    initialization['input_contract_sha256']
                ):
                    raise HudAnalysisError('native initialization contract changed')
                context = json.dumps(initialization, sort_keys=True, separators=(',', ':'))
            if include_ui_measurements:
                context += ':unqualified_native_ui_measurements_v1'
            return hashlib.sha256(
                (self.fingerprint() + global_recognizer_fingerprint() + context).encode()
            ).hexdigest()

        def observe(source: Sequence[NativeSourceFrame]) -> Sequence[dict[str, Any]]:
            options: dict[str, Any] = {} if calibration_prefix is None else {
                '_native_calibration_prefix': calibration_prefix,
                '_native_input_contract': contract,
            }
            measured = self.observe_frames(
                source, video_metadata, _build_events=False, **options,
            )
            if include_ui_measurements:
                scans.extend(deepcopy(measured.native_ui_measurements))
            return measured.observations

        rows = collect_native_system_observations(
            frames, native_step_ticks=native_step_ticks, observe=observe,
            fingerprint=native_fingerprint,
        )
        return bind_native_ui_measurements(rows, scans) if include_ui_measurements else rows

    def observe_qualified_unedited_native_start_frames(
        self, frames: Sequence[NativeSourceFrame], *, native_step_ticks: int,
        input_contract_path: Path, video_metadata: VideoMetadata | None = None,
    ) -> NativeLifecycleAnalysis:
        from .native_assured_start import collect_qualified_assured_start

        return collect_qualified_assured_start(
            self, frames, native_step_ticks=native_step_ticks,
            input_contract_path=input_contract_path, video_metadata=video_metadata,
        )

    def observe_qualified_native_lifecycle_frames(
        self,
        frames: Sequence[NativeSourceFrame],
        *,
        native_step_ticks: int,
        deferred_initialization: bool = False,
        video_metadata: VideoMetadata | None = None,
    ) -> NativeLifecycleAnalysis:
        """Join source-owned system readers, scene and positive UI measurements.

        The explicit native path requires paired qualification and configured
        scene assets. Default full HUD sampling/event behavior is unchanged.
        """
        return collect_qualified_native_lifecycle(
            self, frames, native_step_ticks=native_step_ticks,
            deferred_initialization=deferred_initialization, video_metadata=video_metadata,
        )

    @contextmanager
    def keep_readings(self) -> Iterator[None]:
        """Read a saved frame once here, even if several ``observe_frames`` contain it.

        What one frame shows does not depend on the frames around it. Everything that
        does (flash, feed changes, debouncing, events) is computed again in every call.
        """
        self._kept = {}
        try:
            yield
        finally:
            self._kept = None

    def _reads_ahead(self, frames: Sequence[Any]) -> bool:
        """Whether frames may be read out of turn: saved images and stateless readers."""
        return (
            (self.frame_workers > 1 or self._kept is not None)
            and self._native_profile_readers
            and self.diagnostic_sink is None
            and type(self.template_profile) is HudTemplateProfile
            and type(self.feature_reader) is OpenCvHudFeatureReader
            and all(type(frame) is FrameSample for frame in frames)
        )

    def _once[R](self, frame: Any, key: tuple[Any, ...], read: Callable[[], R]) -> R:
        """``read()``, or its earlier result for the same image file and ``key``."""
        kept = self._kept
        if kept is None or getattr(frame, "source_image_sha256", None) is None:
            return read()
        entry = (frame, *key)
        if entry in kept:
            return cast(R, kept[entry])
        failed = ocr_failures()
        result = read()
        if ocr_failures() == failed:  # a failed OCR call is tried again next time
            kept[entry] = result
        return result

    def _geometry(self, image: Any) -> _Geometry:
        assert self.template_profile is not None
        with timing_stage("hud_geometry"):
            anchors, scores, messages = self.template_profile.detect_anchors(image, self.layout)
            return _Geometry(
                (image.shape[1], image.shape[0]), anchors, scores, tuple(messages),
                _detect_letterbox(image),
            )

    def _measure_saved(self, frame: FrameSample) -> tuple[FrameFeatureObservation, _Geometry]:
        def read() -> tuple[FrameFeatureObservation, _Geometry]:
            image = load_frame(frame)
            with timing_stage("hud_geometry"):
                feature = self.feature_reader.observe(image, time_sec=_frame_time(frame, 0))
            return feature, self._geometry(image)

        return self._once(frame, ("geometry",), read)

    def _read_step(self, step: _FrameStep) -> tuple[_FrameStep, _FrameReadings]:
        context = step.feature.signals
        obscured = tuple(bool(context.get(name)) for name in SIGNAL_CONTEXT)
        return step, self._once(
            step.frame, ("values", step.calibration, obscured), lambda: self._read_frame(step)
        )

    def _read_frame(self, step: _FrameStep) -> _FrameReadings:
        sink = self.diagnostic_sink is not None
        readings = _FrameReadings(
            {}, empty_hud_values(), {}, [], {} if sink else None, {} if sink else None
        )
        if not step.calibration.calibrated:
            return readings
        if self.template_profile is not None:
            options: dict[str, Any] = (
                {} if readings.semantic is None else {"semantic_diagnostics": readings.semantic}
            )
            readings.signals = self.template_profile.detect_signals(
                step.pixels(), self.layout, context=step.feature.signals, **options
            )
        with timing_stage("hud_numeric_ocr"):
            self._read_values(
                step.pixels(), readings.values, readings.confidence, step.calibration,
                readings.diagnostics, readings.raw_accepted,
            )
        return readings

    def observe_frames(
        self,
        frames: Sequence[Any],
        video_metadata: VideoMetadata | None = None,
        *,
        anchor_detections: Mapping[str, Sequence[float] | NormalizedRoi]
        | Sequence[Mapping[str, Sequence[float] | NormalizedRoi]]
        | None = None,
        letterboxed: bool | None = None,
        crop_applied: bool | None = None,
        additional_signals: Sequence[Mapping[str, Any]] | None = None,
        cancel_event: Event | None = None,
        _build_events: bool = True,
        _native_calibration_prefix: NativeSourceFrame | None = None,
        _native_input_contract: UneditedInputContract | None = None,
    ) -> HudFrameAnalysis:
        """Observe sampled frames and return HUD facts before package building.

        The built-in reader always measures configured ROI pixels. V3 observation
        values are released only after geometry and anchor calibration succeeds;
        tests or production template detectors can supply normalized anchor boxes.
        """

        if additional_signals is not None and len(additional_signals) != len(frames):
            raise ValueError("additional_signalsの件数はframesと一致する必要があります")
        prefix_provenance: dict[str, Any] | None = None
        if _native_calibration_prefix is not None:
            if (_build_events or not frames or anchor_detections is not None
                    or additional_signals is not None or self.template_profile is None
                    or letterboxed is not None or crop_applied is not None
                    or _native_input_contract is None
                    or _native_input_contract.source_video_sha256 != frames[0].source_video_sha256):
                raise ValueError('native calibration prefix is measurement-only without overrides')
            prefix_provenance = calibration_prefix_provenance(
                _native_calibration_prefix, frames[0],
            )
            prefix_provenance['input_contract_sha256'] = _native_input_contract.fingerprint
        if self.scene_source_binding is not None:
            self.scene_source_binding.verify()
        telemetry = CalibrationTelemetry(self.template_profile, self.layout)
        global_continuity = (
            CompositeSourceContinuity(self.global_qualification)
            if self.global_qualification is not None else None
        )
        self.last_calibration_diagnostics = telemetry.snapshot()
        if not frames:
            calibration = CalibrationResult(
                False, ("no_frames", "calibration_required"), 0, None, None
            )
            return HudFrameAnalysis((), (), (), calibration, (), ("HUD frameがありません",))

        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("HUD frame analysis was cancelled")

        first_image = load_frame(frames[0])
        first_height, first_width = first_image.shape[:2]
        detected_anchors = _first_anchor_set(anchor_detections)
        anchor_scores: dict[str, float] = {}
        if detected_anchors is not None:
            anchor_scores = {name: 1.0 for name in detected_anchors}
        anchor_diagnostics: tuple[str, ...] = ()
        if detected_anchors is None and self.template_profile is not None:
            with timing_stage("hud_geometry"):
                detected_anchors, anchor_scores, anchor_diagnostics = (
                    self.template_profile.detect_anchors(
                        first_image,
                        self.layout,
                    )
                )
        letterbox_seen = (
            _detect_letterbox(first_image) if letterboxed is None else bool(letterboxed)
        )
        del first_image
        crop_state = crop_applied
        if crop_state is None:
            if video_metadata is not None:
                metadata_aspect = video_metadata.width / video_metadata.height
                frame_aspect = first_width / first_height
                crop_state = abs(metadata_aspect - frame_aspect) > 0.005
            elif self.layout.reference_resolution == (first_width, first_height):
                crop_state = False

        times = [_frame_time(frame, index) for index, frame in enumerate(frames)]
        measured: list[tuple[FrameFeatureObservation, _Geometry]] | None = None
        if self._reads_ahead(frames):
            measured = []
            for item in in_order(self._measure_saved, frames, self.frame_workers):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("HUD frame analysis was cancelled")
                measured.append(item)
            features = self.feature_reader.observe_sequence(
                frames, times=times, measured=[feature for feature, _ in measured],
            )
        else:
            with timing_stage("hud_geometry"):
                features = self.feature_reader.observe_sequence(
                    frames, times=times, cancel_event=cancel_event,
                )
        dimensions_match = all(
            feature.signals.get("frame_width") == first_width
            and feature.signals.get("frame_height") == first_height
            for feature in features
        )

        if self.layout.layout_format == "v3":
            with timing_stage("hud_geometry"):
                calibration = self.layout.validate_calibration(
                    first_width,
                    first_height,
                    detected_anchors=detected_anchors,
                    letterboxed=letterbox_seen,
                    crop_applied=crop_state,
                )
        elif (
            self.layout.calibrated
            and dimensions_match
            and crop_state is False
            and not letterbox_seen
        ):
            calibration = CalibrationResult(True, (), 0, 0.0, 0.0)
        else:
            reasons = []
            if not self.layout.calibrated:
                reasons.append("layout_uncalibrated")
            if not dimensions_match:
                reasons.append("frame_resolution_changed")
            if letterbox_seen:
                reasons.append("letterbox_present")
            if crop_state is not False:
                reasons.append("crop_unknown_or_present")
            calibration = CalibrationResult(
                False, tuple(reasons or ["calibration_required"]), 0, None, None
            )
        if not dimensions_match:
            calibration = CalibrationResult(False, ("frame_resolution_changed",), 0, None, None)

        first_current_calibration = calibration
        if prefix_provenance is not None:
            assert _native_calibration_prefix is not None and self.template_profile is not None
            prefix_image = _native_calibration_prefix.read_image()
            with timing_stage('hud_geometry'):
                prefix_anchors, prefix_scores, prefix_messages = (
                    self.template_profile.detect_anchors(prefix_image, self.layout)
                )
                prefix_calibration = self.layout.validate_calibration(
                    prefix_image.shape[1], prefix_image.shape[0],
                    detected_anchors=prefix_anchors, letterboxed=_detect_letterbox(prefix_image),
                    crop_applied=crop_state,
                )
            if not prefix_calibration.calibrated:
                raise HudNotCalibratedError('native calibration prefix lacks accepted anchors')
            # Preserve the ordinary retention rule: missing anchors alone may
            # retain a measured reference; geometry contradictions cannot.
            if not calibration.calibrated and calibration.reasons == ('insufficient_anchors',):
                calibration = prefix_calibration
            prefix_provenance.update(
                anchor_scores=prefix_scores, diagnostics=list(prefix_messages),
                source_time_sec=_native_calibration_prefix.time_sec,
                age_at_window_start_sec=(
                    _frame_time(frames[0], 0)-_native_calibration_prefix.time_sec
                ),
            )
            del prefix_image

        observations: list[dict[str, Any]] = []
        native_ui_measurements: list[dict[str, Any]] = []
        semantic_phase = SemanticPhaseContext()
        evidence_by_frame: dict[int, Mapping[str, Any]] = {}
        diagnostics: list[str] = [*self.profile_diagnostics, *anchor_diagnostics]
        if not calibration.calibrated:
            diagnostics.append("calibration_required: " + ", ".join(calibration.reasons))

        roster_cut_indices = frozenset(
            position for position, feature in enumerate(features)
            if any(
                feature.signals.get(marker) is True
                or (
                    additional_signals is not None
                    and additional_signals[position].get(marker) is True
                )
                for marker in ("content_jump", "discontinuity")
            )
        )

        def steps() -> Iterator[_FrameStep]:
            current_anchors = detected_anchors or {}
            scores = anchor_scores
            current = first_current_calibration
            applied = calibration
            for index, (frame, feature) in enumerate(zip(frames, features, strict=True)):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("HUD frame analysis was cancelled")
                image = None
                messages: tuple[str, ...] = ()
                if index > 0 and dimensions_match and self.template_profile is not None:
                    if measured is not None:
                        geometry = measured[index][1]
                    else:
                        image = load_frame(frame)
                        geometry = self._geometry(image)
                    current_anchors, scores = geometry.anchors, geometry.scores
                    messages = geometry.messages
                    with timing_stage("hud_geometry"):
                        current = self.layout.validate_calibration(
                            *geometry.size,
                            detected_anchors=current_anchors,
                            letterboxed=geometry.letterboxed,
                            crop_applied=crop_state,
                        )
                    # Overlays can hide anchors. Never reuse old anchor scores to
                    # classify those frames as live. A later clear frame can calibrate
                    # a recording that began with a buy menu or transition.
                    # Missing anchors alone may be an overlay. A measured geometry
                    # violation must invalidate the previous calibration even when
                    # that violation also hides most anchors (e.g. letterboxing).
                    geometry_invalid = any(
                        reason != "insufficient_anchors" for reason in current.reasons
                    )
                    if current.calibrated or geometry_invalid:
                        applied = current
                yield _FrameStep(
                    frame, feature, current_anchors, scores, messages, current, applied, image
                )

        readings_in_order = in_order(
            self._read_step, steps(), self.frame_workers if measured is not None else 1
        )
        for index, (step, readings) in enumerate(readings_in_order):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("HUD frame analysis was cancelled")
            feature, calibration = step.feature, step.calibration
            time_sec = times[index]
            diagnostics.extend(step.messages)
            signals = {**feature.signals, **readings.signals}
            signals["template_anchor_scores"] = dict(step.anchor_scores)
            supplemental = {} if additional_signals is None else dict(additional_signals[index])
            if self.global_qualification is not None:
                # Qualification binds the profile's source producers. External
                # diagnostics may report cuts, but cannot replace qualified
                # phase/result measurements or supply their provenance.
                supplemental = {
                    key: value for key, value in supplemental.items()
                    if not key.startswith((
                        "global_", "semantic_buy_phase_", "buy_phase_template",
                        "round_end_template",
                    ))
                }
            signals.update(supplemental)
            signals.update(
                semantic_phase.advance(
                    time_sec, signals, geometry_valid=calibration.calibrated
                )
            )
            values = deepcopy(readings.values)  # the readings may be used again
            reader_confidence = dict(readings.confidence)
            diagnostics.extend(readings.diagnostics)
            identity_count = 0
            if calibration.calibrated:
                for side, key in (("ally", "ally_alive"), ("enemy", "enemy_alive")):
                    debounced = _debounced_roster_count(
                        features, index, side, source_cut_indices=roster_cut_indices
                    )
                    if debounced is not None and f"{side}_roster" not in self.readers:
                        values[key], confidence = debounced
                        reader_confidence[f"{side}_roster"] = confidence
                _enrich_temporal_evidence(
                    signals, values, observations[-1] if observations else None
                )
            with timing_stage("hud_identity"):
                identity = live_identity(signals, geometry_valid=calibration.calibrated)
            identity_count = identity.positive_count
            signals["live_first_person"] = identity.live
            if calibration.calibrated:
                classified = self.state_classifier.classify(signals)
            else:
                classified = self.state_classifier.classify({})

            if self.diagnostic_sink is not None:
                self.diagnostic_sink(
                    deepcopy(
                        {
                            "frame_index": index,
                            "source_pts_sec": time_sec,
                            "source_pixel_sha256": hashlib.sha256(
                                step.pixels().tobytes()
                            ).hexdigest(),
                            "semantic_text_measurements": readings.semantic,
                            "signals": signals,
                            "raw_accepted_reader_values": readings.raw_accepted or {},
                            "reader_confidence": reader_confidence,
                            "geometry_calibrated": calibration.calibrated,
                            "identity": {
                                "live": identity.live,
                                "positive_count": identity.positive_count,
                                "reason": identity.reason,
                            },
                            "classified_state": {
                                "primary_state": classified.primary_state,
                                "state_flags": classified.state_flags,
                                "remote_view_type": classified.remote_view_type,
                                "player_specific_hud_valid": (
                                    classified.player_specific_hud_valid
                                ),
                                "is_player_world_view_trustworthy": (
                                    classified.is_player_world_view_trustworthy
                                ),
                                "confidence": classified.confidence,
                                "flag_confidence": classified.flag_confidence,
                                "sensitive_visual_readers_suspended": (
                                    classified.sensitive_visual_readers_suspended
                                ),
                            },
                        }
                    )
                )

            telemetry.record(
                step.anchors,
                step.anchor_scores,
                step.current_calibration,
                calibration,
                classified.primary_state,
                identity_count,
            )
            telemetry.identity_reasons[identity.reason] += 1
            telemetry.spectator_checks[
                signals.get("spectator_detector_reason", "not_evaluated")
            ] += 1
            for key in ("hp_hud_structure", "ability_bar_structure", "weapon_ammo_structure"):
                score = signals.get(key + "_confidence", 0)
                if (
                    signals.get(key) is not True
                    or not isinstance(score, (int, float))
                    or isinstance(score, bool)
                    or not 0.90 <= score <= 1
                ):
                    telemetry.identity_missing[key] += 1

            values["player_specific_hud_valid"] = (
                classified.player_specific_hud_valid if calibration.calibrated else False
            )
            values["combat_report_visible"] = "combat_report_visible" in classified.state_flags
            values["buy_phase_visible"] = "buy_phase_banner" in classified.state_flags
            # Explicit report field configuration records source observations,
            # never player-owned damage or a qualified death event.
            report_reader = self.readers.get("combat_report")
            if (
                calibration.calibrated and values["combat_report_visible"]
                and isinstance(report_reader, NumericFieldsReader)
            ):
                with timing_stage("hud_numeric_ocr"):
                    try:
                        image = step.pixels()
                        crop = crop_roi(
                            image, self.layout, "combat_report", calibration=calibration,
                        )
                        candidates = report_reader.read_candidates(crop)
                        if candidates:
                            if (
                                self._report_profile_fingerprint is None
                                and self.template_profile is not None
                            ):
                                self._report_profile_fingerprint = (
                                    self.template_profile.fingerprint(self.layout_path)
                                )
                            values["combat_report_readings"] = {
                                "status": "candidate",
                                "reader": "combat_report",
                                "source_pts_sec": time_sec,
                                "source_pixel_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
                                "profile_fingerprint": self._report_profile_fingerprint,
                                "fields": candidates,
                            }
                    except (AttributeError, TypeError, ValueError, KeyError) as exc:
                        diagnostics.append(f"reader combat_report: {exc}")
            # Readers describe HUD inputs only. Player values are cleared when
            # their identity is not attributable to the recording player.
            if not values["player_specific_hud_valid"]:
                for key in ("hp", "armor", "ammo_current", "ammo_reserve", "weapon_text"):
                    values[key] = None
                values["ability_slots"] = []
            # This is value-reader provenance, distinct from feature/ROI geometry
            # confidence. It is nonzero only for a current, accepted, owned HP value.
            hp_value_confidence = reader_confidence.get("player_hp_armor", 0.0)
            if (
                not calibration.calibrated
                or values["player_specific_hud_valid"] is not True
                or type(values.get("hp")) is not int
                or not 0 <= values["hp"] <= 100
                or isinstance(hp_value_confidence, bool)
                or not isinstance(hp_value_confidence, (int, float))
                or not math.isfinite(float(hp_value_confidence))
            ):
                hp_value_confidence = 0.0
            else:
                hp_value_confidence = min(1.0, max(0.0, float(hp_value_confidence)))
            quality: dict[str, Any] = {
                "hud_confidence": min([classified.confidence, *reader_confidence.values()])
                if calibration.calibrated
                else 0.0,
                "visual_confidence": 0.0,
                "occluded_rois": [
                    name
                    for name in ("center_crosshair_area",)
                    if "vision_obscured_smoke" in classified.state_flags
                    or "vision_obscured_flash" in classified.state_flags
                ],
                "notes": (
                    ["low_detail_scene_unresolved"]
                    if signals.get("smoke_ambiguous")
                    and not classified.is_player_world_view_trustworthy
                    and classified.primary_state == "live_first_person"
                    and "vision_obscured_smoke" not in classified.state_flags
                    else []
                )
                if calibration.calibrated
                else ["calibration_required"],
                "state_confidence": classified.confidence if calibration.calibrated else 0.0,
                "roi_confidence": {
                    **feature.roi_confidence,
                    **reader_confidence,
                    # Reserved value provenance, independent of generic ROI/geometry
                    # quality. Never authorize shared facts from feature confidence.
                    "round_timer_value": reader_confidence.get("round_timer", 0.0)
                    if values["round_time_remaining_sec"] is not None
                    else 0.0,
                    # These are current accepted shared-value provenance, not
                    # player identity or a qualified lifecycle confidence.
                    # Do not substitute generic ROI/geometry feature scores.
                    **{
                        f"{target}_value": reader_confidence.get(region, 0.0)
                        if type(values.get(target)) is int and values[target] >= 0
                        and calibration.calibrated else 0.0
                        for region, target in (
                            ("ally_score", "score_ally"), ("enemy_score", "score_enemy")
                        )
                    },
                    "hp_value": hp_value_confidence,
                },
            }
            if (
                signals.get("semantic_buy_phase_confirmed") is True
                and "buy_phase_banner" in classified.state_flags
            ):
                # Global phase confidence is distinct from player HUD identity.
                # The existing extensible ROI map preserves the source contract.
                quality["roi_confidence"][PHASE_TEXT_CONFIDENCE_KEY] = signals[
                    "semantic_buy_phase_confidence"
                ]
            if self.global_qualification is not None:
                for side in ("ally", "enemy"):
                    quality["roi_confidence"][f"{side}_score_value"] = reader_confidence.get(
                        f"{side}_score", 0.0
                    ) if type(values.get(f"score_{side}")) is int else 0.0
            observation = HudObservationV2(
                time_sec=time_sec,
                frame_index=index,
                primary_state=classified.primary_state if calibration.calibrated else "unknown",
                state_flags=classified.state_flags if calibration.calibrated else (),
                values=values,
                quality=quality,
                remote_view_type=(
                    classified.remote_view_type
                    if calibration.calibrated and classified.primary_state == "remote_control_view"
                    else "none"
                ),
                is_player_world_view_trustworthy=(
                    classified.is_player_world_view_trustworthy and calibration.calibrated
                ),
            )
            observations.append(observation.to_dict())
            native_ui_measurements.append({
                # Source assurance excludes user edits, not recording breaks.
                "content_jump": signals.get("content_jump") is True,
                "discontinuity": signals.get("discontinuity") is True,
                "phase_scan_valid": (
                    calibration.calibrated
                    and signals.get("buy_phase_template_scan_valid") is True
                ),
                # Preserve current-frame text independently of the debounced
                # state flag. Missing temporal support is not phase disappearance.
                "phase_present": (
                    calibration.calibrated
                    and signals.get("buy_phase_template") is True
                    and signals.get("buy_phase_template_matcher") == SEMANTIC_TEXT_MATCHER
                ),
                "phase_confidence": signals.get("buy_phase_template_confidence", 0.0),
                "phase_absence_matched": (
                    calibration.calibrated
                    and signals.get("phase_absence_template") is True
                    and signals.get("phase_absence_template_matcher") == SEMANTIC_TEXT_MATCHER
                ),
                "confidence": signals.get("phase_absence_template_confidence", 0.0),
                "round_result_matched": (
                    calibration.calibrated and signals.get("round_end_template") is True
                    and signals.get("round_end_template_matcher") == SEMANTIC_TEXT_MATCHER
                ),
                "round_result_confidence": signals.get("round_end_template_confidence", 0.0),
            })
            row_evidence = {
                **signals,
                "reader_confidence": reader_confidence,
                "ally_alive": values["ally_alive"],
                "enemy_alive": values["enemy_alive"],
                "ally_alive_confidence": reader_confidence.get("ally_roster", 0.0),
                "enemy_alive_confidence": reader_confidence.get("enemy_roster", 0.0),
                "player_specific_hud_valid": values["player_specific_hud_valid"],
            }
            if self.global_qualification is not None:
                # External signal tokens cannot attest source continuity. This
                # opt-in producer uses actual camera pixels and accepted inputs.
                assert global_continuity is not None
                row_evidence["global_continuity"] = global_continuity.advance(
                    step.pixels(), observations[-1], row_evidence,
                    geometry_valid=calibration.calibrated,
                )
                row_evidence["global_round_result_present"] = signals.get(
                    "round_end_template"
                ) is True
                row_evidence["global_round_result_confidence"] = signals.get(
                    "round_end_template_confidence", 0.0
                )
            if classified.primary_state == "spectator_first_person":
                row_evidence["spectator_transition"] = (
                    index > 0 and observations[index - 1]["primary_state"] == "live_first_person"
                )
            for flag, effect in (
                ("vision_obscured_flash", "flash"),
                ("vision_obscured_smoke", "smoke"),
            ):
                if flag in classified.state_flags:
                    row_evidence.update(
                        confirmed_status_effect=effect,
                        affected_side="player",
                        status_confidence=classified.flag_confidence[flag],
                        status_cross_checked=True,
                    )
            # In the qualified route, all allowed supplemental signals already
            # entered signals above. Reapplying them here would overwrite the
            # source continuity proof and measured reader confidence.
            evidence_by_frame[index] = (
                row_evidence if self.global_qualification is not None
                else {**row_evidence, **supplemental}
            )

        hud_events: tuple[dict[str, Any], ...] = ()
        if _build_events:
            with timing_stage("hud_event_detection"):
                hud_events = HudDirectEventBuilder().build(
                    observations, evidence_by_frame=evidence_by_frame,
                    lifecycle_sink=self.lifecycle_diagnostic_sink,
                    global_qualification=self.global_qualification,
                )
        change_times = set(_observation_change_times(observations, evidence_by_frame))
        change_times.update(float(event["time_sec"]) for event in hud_events)
        self.last_calibration_diagnostics = telemetry.snapshot()
        if prefix_provenance is not None:
            assert _native_calibration_prefix is not None
            _native_calibration_prefix.read_image()
            self.last_calibration_diagnostics['native_calibration_prefix'] = prefix_provenance
        return HudFrameAnalysis(
            observations=tuple(observations),
            hud_events=hud_events,
            change_times_sec=tuple(sorted(change_times)),
            calibration=calibration,
            feature_observations=features,
            diagnostics=tuple(dict.fromkeys(diagnostics)),
            calibration_diagnostics=self.last_calibration_diagnostics,
            native_ui_measurements=tuple(native_ui_measurements),
        )

    def _read_values(
        self,
        image: Any,
        values: dict[str, Any],
        reader_confidence: dict[str, float],
        calibration: CalibrationResult,
        diagnostics: list[str],
        raw_accepted: dict[str, Any] | None = None,
    ) -> None:
        bindings = {
            "round_timer": ("round_time_remaining_sec", "timer"),
            "ally_score": ("score_ally", "int"),
            "enemy_score": ("score_enemy", "int"),
            "ally_roster": ("ally_alive", "int"),
            "enemy_roster": ("enemy_alive", "int"),
            "location_label": ("location_text", "text"),
            "kill_feed": ("kill_feed_rows", "list"),
            "spike_top_center": ("spike_state", "spike"),
            "spike_carrier_indicator": ("spike_state", "spike"),
            "abilities": ("ability_slots", "list"),
        }
        for region_name, (target, value_kind) in bindings.items():
            reader = self.readers.get(region_name)
            if reader is None and region_name in self.ocr_fallback_rois:
                reader = self.digit_ocr_reader
            if reader is None or region_name not in self.layout.regions:
                continue
            try:
                crop = crop_roi(image, self.layout, region_name, calibration=calibration)
                result = reader.read(image, crop)
                if not isinstance(result, ReaderResult):
                    result = _coerce_reader_result(result)
                accepted = accept_hud_value(
                    result.value,
                    result.confidence,
                    cross_checked=result.cross_checked,
                )
                if accepted is None:
                    continue
                if raw_accepted is not None:
                    raw_accepted[region_name] = deepcopy(accepted)
                normalized = _normalize_reader_value(target, value_kind, accepted)
                if normalized is not None:
                    if target == "spike_state" and values[target] not in {"unknown", normalized}:
                        values[target] = "unknown"
                        diagnostics.append("spike readers disagree; state left unknown")
                        continue
                    values[target] = normalized
                    reader_confidence[region_name] = min(1.0, max(0.0, result.confidence))
                    if (
                        value_kind == "timer" and isinstance(accepted, str) and result.sources
                        and all(
                            isinstance(source, str) and source.strip() for source in result.sources
                        )
                    ):
                        values["round_time_remaining_display"] = accepted.strip()
                        values["round_time_remaining_display_provenance"] = {
                            "reader": region_name,
                            "sources": list(result.sources),
                            "confidence": result.confidence,
                            "cross_checked": result.cross_checked,
                        }
            except (AttributeError, TypeError, ValueError, KeyError) as exc:
                diagnostics.append(f"reader {region_name}: {exc}")

        for region_name, target_keys in {
            "player_hp_armor": ("hp", "armor"),
            "ammo_current_weapon": ("ammo_current", "ammo_reserve", "weapon_text"),
            "weapon_inventory": ("weapon_text",),
        }.items():
            reader = self.readers.get(region_name)
            if reader is None or region_name not in self.layout.regions:
                continue
            try:
                result = reader.read(
                    image,
                    crop_roi(image, self.layout, region_name, calibration=calibration),
                )
                if not isinstance(result, ReaderResult):
                    result = _coerce_reader_result(result)
                accepted = accept_hud_value(
                    result.value,
                    result.confidence,
                    cross_checked=result.cross_checked,
                )
                if isinstance(accepted, dict):
                    if raw_accepted is not None:
                        raw_accepted[region_name] = deepcopy(accepted)
                    for key in target_keys:
                        if key in accepted:
                            normalized = _normalize_reader_value(
                                key, "text" if key == "weapon_text" else "int", accepted[key]
                            )
                            if normalized is not None:
                                values[key] = normalized
                    reader_confidence[region_name] = result.confidence
            except (AttributeError, TypeError, ValueError, KeyError) as exc:
                diagnostics.append(f"reader {region_name}: {exc}")


def _first_anchor_set(
    source: Mapping[str, Sequence[float] | NormalizedRoi]
    | Sequence[Mapping[str, Sequence[float] | NormalizedRoi]]
    | None,
) -> Mapping[str, Sequence[float] | NormalizedRoi] | None:
    if source is None or isinstance(source, Mapping):
        return source
    return source[0] if source else None


def _enrich_temporal_evidence(
    signals: dict[str, Any], values: dict[str, Any], previous: Mapping[str, Any] | None
) -> None:
    prior = previous.get("values", {}) if previous is not None else {}
    for side in ("ally", "enemy"):
        signals[f"{side}_alive_before"] = prior.get(f"{side}_alive")
    score_pairs = [(prior.get(key), values.get(key)) for key in ("score_ally", "score_enemy")]
    scores_known = all(type(before) is int and type(after) is int for before, after in score_pairs)
    if scores_known:
        signals["score_changed"] = any(before != after for before, after in score_pairs)
        signals["score_stable"] = not signals["score_changed"]
        if signals["score_changed"]:
            signals["score_changed_within_sec"] = 0.0
    semantic_phase = signals.get("semantic_buy_phase_confirmed") is True
    if (
        signals.get("buy_phase_template") and signals.get("score_stable")
        or semantic_phase and signals.get("score_changed") is not True
    ):
        signals["banner_confidence"] = (
            signals["semantic_buy_phase_confidence"]
            if semantic_phase
            else signals.get("buy_phase_template_confidence", 0.9)
        )
        signals.update(
            shared_banner=True,
            pre_round_context=True,
            pre_round_timer_context=values.get("round_time_remaining_sec") is not None,
        )
    if signals.get("round_end_template"):
        signals["shared_banner"] = True
        signals["banner_confidence"] = signals.get("round_end_template_confidence", 0.9)
    if signals.get("self_hud_identity_lost"):
        signals["self_hud_identity_trustworthy"] = False

    # A pixel row insertion plus a unique roster decrease is enough to observe
    # an anonymous kill. Names and killer side remain unknown without evidence.
    if not values["kill_feed_rows"] and signals.get("kill_feed_row_added"):
        from .temporal import resolve_kill_sides

        sides = resolve_kill_sides(
            kill_feed_row_added=True,
            ally_alive_before=prior.get("ally_alive"),
            ally_alive_after=values["ally_alive"],
            enemy_alive_before=prior.get("enemy_alive"),
            enemy_alive_after=values["enemy_alive"],
        )
        if sides.victim_side != "unknown":
            values["kill_feed_rows"] = [{"raw_text": None, "confidence": 0.75}]
            signals["kill_feed_added_rows"] = [0]


def _detect_letterbox(image: Any) -> bool:
    """Detect clear black edge bars without confusing an all-dark frame for bars."""

    import cv2
    import numpy as np

    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    height, width = gray.shape[:2]
    row_count = max(1, round(height * 0.025))
    col_count = max(1, round(width * 0.025))
    center = gray[height // 4 : (height * 3) // 4, width // 4 : (width * 3) // 4]
    if center.size == 0 or float(center.mean()) < 18:
        return False
    top_bottom = (
        float(np.mean(gray[:row_count] <= 8)) >= 0.98
        and float(np.mean(gray[-row_count:] <= 8)) >= 0.98
    )
    left_right = (
        float(np.mean(gray[:, :col_count] <= 8)) >= 0.98
        and float(np.mean(gray[:, -col_count:] <= 8)) >= 0.98
    )
    return top_bottom or left_right


def _frame_time(frame: Any, fallback_index: int) -> float:
    try:
        value = float(getattr(frame, "time_sec", fallback_index))
    except (TypeError, ValueError):
        value = float(fallback_index)
    return max(0.0, value)


def _coerce_reader_result(value: Any) -> ReaderResult[Any]:
    if isinstance(value, ReaderResult):
        return value
    if isinstance(value, Mapping) and "confidence" in value:
        return ReaderResult(
            value=value.get("value"),
            confidence=float(value.get("confidence", 0.0)),
            sources=tuple(str(item) for item in value.get("sources", ())),
            cross_checked=bool(value.get("cross_checked", False)),
        )
    # Bare reader outputs have no evidence score and are therefore not accepted.
    return ReaderResult(value=value, confidence=0.0)


def _normalize_reader_value(target: str, kind: str, value: Any) -> Any:
    if kind == "timer":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value) if math.isfinite(value) and value >= 0 else None
        if isinstance(value, str):
            match = re.fullmatch(r"\s*([0-9]{1,2}):([0-5][0-9])\s*", value)
            if match:
                minutes, seconds = (int(part) for part in match.groups())
                if seconds < 60:
                    return float(minutes * 60 + seconds)
        return None
    if kind == "int":
        if isinstance(value, bool):
            return None
        if isinstance(value, str) and value.strip().isdecimal():
            value = int(value.strip())
        maxima = {"hp": 100, "armor": 50, "ally_alive": 5, "enemy_alive": 5}
        if isinstance(value, int) and 0 <= value <= maxima.get(target, value):
            return value
        return None
    if kind == "text":
        return value.strip() if isinstance(value, str) and value.strip() else None
    if kind == "spike":
        supported = {
            "not_carried",
            "carried_by_player",
            "carried_by_ally",
            "dropped",
            "planted",
            "defusing",
            "resolved",
            "unknown",
        }
        return value if isinstance(value, str) and value in supported else None
    if kind == "list" and isinstance(value, list):
        if target == "ability_slots":
            return [item for item in value if isinstance(item, dict)][:4]
        if target == "kill_feed_rows":
            rows: list[dict[str, Any]] = []
            for item in value:
                if not isinstance(item, Mapping):
                    continue
                row = {
                    key: item[key]
                    for key in (
                        "raw_text",
                        "killer_text",
                        "victim_text",
                        "confidence",
                        "killer_side",
                        "victim_side",
                        "weapon_text",
                        "row_added",
                        "color_agrees",
                        "normal_kill_confirmed",
                    )
                    if key in item
                }
                # Internal row timing/side evidence is consumed before schema shaping.
                row.pop("row_added", None)
                row.pop("color_agrees", None)
                row.pop("normal_kill_confirmed", None)
                row.setdefault("raw_text", None)
                row.setdefault("confidence", 0.0)
                if set(row) <= {
                    "raw_text",
                    "killer_text",
                    "victim_text",
                    "confidence",
                    "killer_side",
                    "victim_side",
                    "weapon_text",
                }:
                    rows.append(row)
            return rows
    del target
    return None


def _observation_change_times(
    observations: Sequence[Mapping[str, Any]], evidence: Mapping[int, Mapping[str, Any]]
) -> tuple[float, ...]:
    changed = set(HudFrameSampler.change_times([dict(item) for item in observations]))
    for index, item in enumerate(observations):
        if evidence.get(index, {}).get("kill_feed_row_added"):
            changed.add(float(item["time_sec"]))
    return tuple(sorted(changed))


def _debounced_roster_count(
    features: Sequence[FrameFeatureObservation], index: int, side: str,
    *, source_cut_indices: frozenset[int] = frozenset(),
) -> tuple[int, float] | None:
    """Require two adjacent agreeing roster reads; ambiguity stays unknown."""

    def candidate(position: int) -> tuple[int, float] | None:
        slots = features[position].signals.get(f"{side}_liveness_candidates", [])
        if len(slots) != 5 or any(type(slot.get("alive_candidate")) is not bool for slot in slots):
            return None
        confidence = min(float(slot.get("confidence", 0.0)) for slot in slots)
        if confidence < 0.65:
            return None
        return sum(slot["alive_candidate"] for slot in slots), confidence

    current = candidate(index)
    if current is None:
        return None
    for neighbor in (index - 1, index + 1):
        if not 0 <= neighbor < len(features):
            continue
        earlier, later = sorted((index, neighbor))
        first_time, second_time = features[earlier].time_sec, features[later].time_sec
        if (
            first_time is None or second_time is None
            or type(first_time) not in (int, float) or type(second_time) not in (int, float)
            or not math.isfinite(first_time) or not math.isfinite(second_time)
            or not 0 < second_time - first_time <= 1.0
            or later in source_cut_indices
            or any(features[later].signals.get(marker) is True
                   for marker in ("content_jump", "discontinuity"))
        ):
            continue
        other = candidate(neighbor)
        if other is not None and other[0] == current[0]:
            return current[0], min(current[1], other[1])
    return None
