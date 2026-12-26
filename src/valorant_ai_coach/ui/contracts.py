from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from valorant_ai_coach.video import AudioTrackMetadata


@dataclass(frozen=True, slots=True)
class UiSettings:
    data_dir: str
    ffmpeg_path: str
    ffprobe_path: str
    model_id: str
    mock_ai: bool
    hud_mode: str
    hud_layout_path: str
    mock_case_id: str
    delete_temp_frames: bool
    debug_logging: bool
    preferred_audio_track_index: int | None = None
    visual_profile_path: str = ""
    manual_map_id: str = ""
    map_client_build: str = ""
    visual_semantic_enabled: bool = False
    visual_semantic_model: str = ""
    round_boundary_mode: str = "strict"
    unedited_input_contract_path: str = ""
    native_png_budget_mb: int = 8192
    hud_template_profile_path: str = ""
    timeline_assets_path: str = ""
    ai_provider: str = "openai_api"
    codex_path: str = "codex"
    codex_model_id: str = ""

    @property
    def ai_label(self) -> str:
        """Who judges when Mock AI is off."""
        if self.ai_provider == "codex_cli":
            return f"Codex CLI: {self.codex_model_id}"
        return f"OpenAI: {self.model_id}"


@dataclass(frozen=True, slots=True)
class VideoMetadataView:
    duration_sec: float
    width: int
    height: int
    fps: float
    video_codec: str
    has_audio: bool
    file_size: int
    audio_tracks: tuple[AudioTrackMetadata, ...] = ()
    container_start_sec: float = 0.0


@dataclass(frozen=True, slots=True)
class SourceJump:
    """A stored time of the source recording, in container seconds, and its button text."""

    text: str
    time_sec: float


@dataclass(frozen=True, slots=True)
class EvaluationView:
    evaluation_id: str
    label: str
    title: str
    rule_id: str
    related_rule_ids: tuple[str, ...]
    situation: str
    evidence: tuple[str, ...]
    missing_information: tuple[str, ...]
    reason: str
    improvement: str | None
    # None for a Match verdict: its scenes keep their own confidence, none is averaged.
    confidence: float | None
    category: str
    round_no: int | None
    requires_round_context: bool
    decision_source: str
    clip_path: str | None
    needs_review: bool
    unscored_reason_code: str | None
    fact_refs: tuple[str, ...] = ()
    time_range: tuple[float, float] | None = None
    # Clips of the example scenes of a Match verdict: (button text, path).
    example_clips: tuple[tuple[str, str], ...] = ()
    fact_names: tuple[str, ...] = ()
    source_jumps: tuple[SourceJump, ...] = ()


@dataclass(frozen=True, slots=True)
class RoundObservationView:
    time_sec: float
    timer_display: str | None
    hp: float | None
    score_ally: int | None
    score_enemy: int | None


@dataclass(frozen=True, slots=True)
class RoundPartitionView:
    round_no: int
    start_sec: float
    end_sec: float
    start_status: str
    end_status: str
    observations: tuple[RoundObservationView, ...]
    is_practical: bool = False


@dataclass(frozen=True, slots=True)
class MatchResultView:
    match_id: str
    source_video_path: str
    status: str
    evaluations: tuple[EvaluationView, ...]
    good_count: int
    improve_count: int
    unscored_count: int
    map_name: str | None = None
    player_agent: str | None = None
    diagnostics: tuple[str, ...] = ()
    round_partitions: tuple[RoundPartitionView, ...] = ()
    # Complete stored set remains in evaluations; UI cards use only this sample.
    display_evaluations: tuple[EvaluationView, ...] | None = None
    match_aggregation: dict[str, Any] | None = None
    match_aggregation_error: str | None = None
    # Made by the shared-timeline analysis, whose results are not independently confirmed.
    experimental: bool = False


__all__ = [
    "EvaluationView",
    "MatchResultView",
    "SourceJump",
    "UiSettings",
    "VideoMetadataView",
]
