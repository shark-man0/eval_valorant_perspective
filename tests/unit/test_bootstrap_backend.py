from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Event

import pytest

from valorant_ai_coach.bootstrap import build_services
from valorant_ai_coach.resources import executable_path, resource_path
from valorant_ai_coach.rules import MockEvaluator
from valorant_ai_coach.settings import AppSettings, SettingsStore
from valorant_ai_coach.ui.backend import BackendFacade
from valorant_ai_coach.video import AudioTrackMetadata


class MemoryCredentials:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)


def make_store(tmp_path: Path) -> SettingsStore:
    store = SettingsStore(tmp_path / "settings.json", credential_backend=MemoryCredentials())
    store.save(AppSettings.defaults(tmp_path))
    return store


def test_explicit_hud_sidecar_persists_and_binds_production_resume(tmp_path: Path) -> None:
    profile = tmp_path / 'selected.templates.json'
    profile.write_text(json.dumps({'schema_version': '1.0'}), encoding='utf-8')
    settings = AppSettings(data_dir=tmp_path, hud_mode='real',
                           hud_layout_path=str(resource_path('config/hud_layout_1080p_v3.json')),
                           hud_template_profile_path=str(profile))
    store = make_store(tmp_path)
    store.save(settings)
    assert store.load() == settings
    services = build_services(store)
    analyzer = services.pipeline.hud_video_processor.analyzer
    assert analyzer.template_profile_path == profile
    before = services.pipeline._config_fingerprint()
    profile.write_text(json.dumps({'schema_version': '1.0', 'notes': ['changed']}),
                       encoding='utf-8')
    assert services.pipeline._config_fingerprint() != before


@pytest.mark.parametrize('content', [None, '{"schema_version":"invalid"}'])
def test_invalid_explicit_sidecar_does_not_fall_back(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / 'explicit.json'
    if content is not None:
        path.write_text(content, encoding='utf-8')
    settings = AppSettings(data_dir=tmp_path, hud_mode='real',
                           hud_layout_path=str(resource_path('config/hud_layout_1080p_v3.json')),
                           hud_template_profile_path=str(path))
    with pytest.raises(ValueError, match='HUD参照画像設定'):
        build_services(make_store(tmp_path), settings=settings)


def test_composition_root_uses_canonical_rules_and_mock_boundaries(tmp_path: Path) -> None:
    store = make_store(tmp_path)

    services = build_services(store)

    assert services.settings.mock_ai is True
    assert services.pipeline.data_dir == tmp_path.resolve()
    assert len(services.rules_by_id) == 44
    assert services.role_resolver.resolve("future agent") == "unknown"
    assert services.repository.path == (tmp_path / "app.db").resolve()


def test_invalid_real_hud_path_is_rejected_and_settings_are_rolled_back(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    backend = BackendFacade(store)
    before = store.load()

    with pytest.raises(RuntimeError, match="hud_layout"):
        backend.update_settings(
            {
                "hud_mode": "real",
                "hud_layout_path": str(tmp_path / "missing.json"),
            }
        )

    assert store.load() == before
    assert backend.get_settings().hud_mode == "mock"


def test_gui_key_read_failure_leaves_previous_key_and_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    credentials = MemoryCredentials()
    store = SettingsStore(tmp_path / "settings.json", credential_backend=credentials)
    store.set_api_key("previous")
    store.save(AppSettings.defaults(tmp_path))
    facade = BackendFacade(store)
    initial_services = facade.services
    original = store.path.read_bytes()
    get_password = credentials.get_password
    reads = 0

    def fail_first_read(service: str, username: str) -> str | None:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise RuntimeError("store temporarily locked")
        return get_password(service, username)

    monkeypatch.setattr(credentials, "get_password", fail_first_read)
    with pytest.raises(RuntimeError, match="資格情報"):
        facade.update_settings({"hud_mode": "real", "hud_layout_path": "missing"}, "replacement")
    assert get_password(store.service_name, store.key_username) == "previous"
    assert store.path.read_bytes() == original
    assert facade.services is initial_services


def test_gui_mock_settings_without_key_do_not_require_credential_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = make_store(tmp_path)
    facade = BackendFacade(store)
    monkeypatch.setattr(store, "get_stored_api_key", lambda: pytest.fail("unexpected key lookup"))
    facade.update_settings({"debug_logging": True}, api_key=" ")
    assert store.load().debug_logging


def test_backend_maps_saved_schema_output_to_ui_views(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    backend = BackendFacade(store)
    repository = backend.services.repository
    package = json.loads(resource_path("tests/cases/TC-029/input.json").read_text(encoding="utf-8"))
    package["match_id"] = "M-UI"
    package["source_video"]["path"] = str(tmp_path / "match.mp4")
    repository.create_match(
        "M-UI", package["source_video"]["path"], {"duration_sec": 120}, "completed"
    )
    repository.save_round_package(package)
    repository.save_analysis_result(MockEvaluator().evaluate(package))

    result = backend.get_match_result("M-UI")

    assert result.map_name == "Ascent"
    assert result.player_agent == "MOCK_AGENT"
    assert result.good_count == 1
    assert result.improve_count == 1
    assert {item.rule_id for item in result.evaluations} == {"AIM-02", "DEC-01"}
    assert all(item.clip_path is None for item in result.evaluations)


def test_backend_audio_preference_does_not_rebuild_services(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    backend = BackendFacade(store)
    services = backend.services

    backend.set_preferred_audio_track_index(2)

    assert backend.services is services
    assert backend.get_settings().preferred_audio_track_index == 2


def test_bundled_ffmpeg_is_resolved_but_custom_path_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "bin" / "ffmpeg.exe"
    bundled.parent.mkdir()
    bundled.write_bytes(b"exe")
    monkeypatch.setattr("valorant_ai_coach.resources.sys._MEIPASS", str(tmp_path), raising=False)

    assert executable_path("ffmpeg", "ffmpeg") == str(bundled)
    assert executable_path("D:/tools/ffmpeg.exe", "ffmpeg") == "D:/tools/ffmpeg.exe"


def test_backend_only_offers_resume_for_fingerprinted_jobs(tmp_path: Path) -> None:
    backend = BackendFacade(make_store(tmp_path))
    repository = backend.services.repository
    repository.create_match("M-RESUME-GATE", tmp_path / "match.mp4", status="cancelled")
    repository.save_job_checkpoint("M-RESUME-GATE", "cancelled", {})

    assert backend.can_resume("M-RESUME-GATE") is False

    repository.save_job_checkpoint(
        "M-RESUME-GATE",
        "cancelled",
        {"source_fingerprint": "source", "config_fingerprint": "config"},
    )
    assert backend.can_resume("M-RESUME-GATE") is True


def test_backend_forwards_video_probe_cancellation(tmp_path: Path) -> None:
    backend = BackendFacade(make_store(tmp_path))
    cancel = Event()
    observed: list[Event | None] = []
    metadata = type(
        "Metadata",
        (),
        {
            "duration_sec": 10.0,
            "width": 1920,
            "height": 1080,
            "fps": 60.0,
            "video_codec": "h264",
            "has_audio": True,
            "file_size": 123,
            "audio_tracks": (AudioTrackMetadata(1, "aac", "jpn", "Japanese", True),),
            "container_start_sec": 2.977,
        },
    )()

    def probe(_path: Path, *, cancel_event: Event | None = None) -> object:
        observed.append(cancel_event)
        return metadata

    backend.services.video.probe = probe  # type: ignore[method-assign]
    result = backend.probe_video(tmp_path / "match.mp4", cancel_event=cancel)

    assert observed == [cancel]
    assert result.duration_sec == 10.0
    assert result.audio_tracks == (AudioTrackMetadata(1, "aac", "jpn", "Japanese", True),)
    assert result.container_start_sec == 2.977


def test_windows_tool_behind_symbolic_link_resolves_to_its_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # WinGet exposes ffprobe as a symbolic link; starting it through the link can
    # fail with WinError 448, so the real executable is used instead.
    # On Windows "ffprobe" is found as ffprobe.exe through PATHEXT.
    file_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    package = tmp_path / "Packages" / "ffmpeg" / "bin"
    package.mkdir(parents=True)
    real = package / file_name
    real.write_bytes(b"exe")
    real.chmod(0o755)
    links = tmp_path / "Links"
    links.mkdir()
    link = links / file_name
    try:
        link.symlink_to(real)
    except OSError as exc:  # Windows without the symlink privilege
        pytest.skip(f"cannot create a symbolic link: {exc}")
    monkeypatch.delattr("valorant_ai_coach.resources.sys._MEIPASS", raising=False)
    monkeypatch.setenv("PATH", str(links))

    assert executable_path("ffprobe", "ffprobe", platform="nt") == str(real)
    assert executable_path(str(link), "ffprobe", platform="nt") == str(real)
    assert executable_path("ffprobe", "ffprobe", platform="posix") == "ffprobe"
    assert executable_path("D:/tools/ffprobe.exe", "ffprobe", platform="nt") == (
        "D:/tools/ffprobe.exe"
    )


def test_windows_link_is_found_even_when_following_it_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On the reporting machine Windows refused to follow the WinGet link at all
    # (WinError 448), so os.stat on the link fails and shutil.which skipped it.
    file_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    real = tmp_path / "Packages" / file_name
    real.parent.mkdir()
    real.write_bytes(b"exe")
    real.chmod(0o755)
    link = tmp_path / "Links" / file_name
    link.parent.mkdir()
    try:
        link.symlink_to(real)
    except OSError as exc:  # Windows without the symlink privilege
        pytest.skip(f"cannot create a symbolic link: {exc}")
    monkeypatch.delattr("valorant_ai_coach.resources.sys._MEIPASS", raising=False)
    monkeypatch.setenv("PATH", str(link.parent))
    original_stat = os.stat

    def refuse_link(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if os.fspath(path) == str(link) and kwargs.get("follow_symlinks", True):  # type: ignore[arg-type]
            raise OSError(448, "untrusted mount point")
        return original_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "stat", refuse_link)

    assert executable_path("ffprobe", "ffprobe", platform="nt") == str(real)


def test_windows_tool_not_on_path_keeps_the_configured_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr("valorant_ai_coach.resources.sys._MEIPASS", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))

    assert executable_path("ffprobe", "ffprobe", platform="nt") == "ffprobe"
