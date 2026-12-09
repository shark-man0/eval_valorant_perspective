"""Decode the game-audio track and summarise it as per-frame tone features.

A frame is a 2048-sample Hann window at 48 kHz, every 480 samples (10 ms). For each
tone in :data:`TONES_HZ` the frame keeps the magnitude around the tone for the left and
right channels and the median magnitude of the neighbouring bins (mono), all in dB.
The broadband RMS per channel is kept too. A whole match is about 200 000 frames.
"""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

SCHEMA = "development_game_audio_tone_features_v1"
GAME_AUDIO_STREAM = "0:a:1"
SAMPLE_RATE = 48_000
FRAME = 2048
HOP = 480
TONES_HZ: tuple[float, ...] = (1998.5, 3496.0, 3996.5, 6992.0, 7992.5)
_ON_HALF_WIDTH = 1  # bins either side of the tone bin
_NEIGHBOUR = (4, 15)  # neighbouring bins on each side, [lo, hi)
_EPS = 1e-9


def tone_columns(tones: Sequence[float] = TONES_HZ) -> tuple[str, ...]:
    cols = [f"{kind}_{tone:g}" for tone in tones for kind in ("L", "R", "ref")]
    return (*cols, "rms_L", "rms_R")


def _tone_bins(tones: Sequence[float]) -> list[int]:
    freqs = np.fft.rfftfreq(FRAME, 1 / SAMPLE_RATE)
    return [int(np.argmin(np.abs(freqs - tone))) for tone in tones]


def frame_features(frames: NDArray[np.float32], tones: Sequence[float] = TONES_HZ
                   ) -> NDArray[np.float32]:
    """Features (dB) of windowed stereo frames shaped ``(n, FRAME, 2)``."""
    if frames.ndim != 3 or frames.shape[1:] != (FRAME, 2):
        raise ValueError("Frames must be shaped (n, FRAME, 2)")
    window = np.hanning(FRAME).astype(np.float32)
    spectrum = np.abs(np.fft.rfft(frames * window[None, :, None], axis=1))
    mono = spectrum.mean(axis=2)
    lo, hi = _NEIGHBOUR
    out: list[NDArray[np.floating]] = []
    for c in _tone_bins(tones):
        on = spectrum[:, c - _ON_HALF_WIDTH:c + _ON_HALF_WIDTH + 1, :].max(axis=1)
        left, right = mono[:, c - hi + 1:c - lo + 1], mono[:, c + lo:c + hi]
        neighbours = np.concatenate([left, right], axis=1)
        out += [on[:, 0], on[:, 1], np.median(neighbours, axis=1)]
    rms = np.sqrt((frames.astype(np.float64) ** 2).mean(axis=1)) * np.sqrt(FRAME)
    out += [rms[:, 0], rms[:, 1]]
    return (20 * np.log10(np.stack(out, axis=1) + _EPS)).astype(np.float32)


def features_from_samples(samples: NDArray[np.float32],
                          tones: Sequence[float] = TONES_HZ) -> NDArray[np.float32]:
    """Features of a whole stereo signal ``(n_samples, 2)`` at :data:`SAMPLE_RATE`."""
    if len(samples) < FRAME:
        return np.zeros((0, len(tone_columns(tones))), np.float32)
    n = 1 + (len(samples) - FRAME) // HOP
    index = np.arange(FRAME)[None, :] + HOP * np.arange(n)[:, None]
    return frame_features(samples[index], tones)


@dataclass(frozen=True)
class ToneTrack:
    """Per-frame tone features of one recording's game audio."""

    features: NDArray[np.float32]
    columns: tuple[str, ...]
    first_center_sec: float = FRAME / 2 / SAMPLE_RATE
    hop_sec: float = HOP / SAMPLE_RATE
    stream: str = GAME_AUDIO_STREAM
    source_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.features.ndim != 2 or self.features.shape[1] != len(self.columns):
            raise ValueError("Feature columns do not match")

    def __len__(self) -> int:
        return int(self.features.shape[0])

    @property
    def times(self) -> NDArray[np.float64]:
        return (self.first_center_sec + np.arange(len(self)) * self.hop_sec).astype(np.float64)

    def column(self, name: str) -> NDArray[np.float32]:
        return self.features[:, self.columns.index(name)].astype(np.float32)

    def tone_level(self, tone: float) -> NDArray[np.float32]:
        """Mono magnitude of a tone in dB (mean of the two channels' magnitudes)."""
        left = 10 ** (self.column(f"L_{tone:g}") / 20)
        right = 10 ** (self.column(f"R_{tone:g}") / 20)
        return (20 * np.log10((left + right) / 2 + _EPS)).astype(np.float32)

    def tone_salience(self, tone: float) -> NDArray[np.float32]:
        """Tone level above its neighbouring bins, in dB."""
        return self.tone_level(tone) - self.column(f"ref_{tone:g}")

    def tone_balance(self, tone: float) -> NDArray[np.float32]:
        """Left minus right magnitude of a tone, in dB."""
        return self.column(f"L_{tone:g}") - self.column(f"R_{tone:g}")

    def frame_at(self, second: float) -> int:
        return int(round((second - self.first_center_sec) / self.hop_sec))

    def save(self, path: Path) -> None:
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            tmp = Path(folder) / "track.npz"
            np.savez_compressed(
                tmp, schema=SCHEMA, features=self.features.astype(np.float16),
                columns=np.array(self.columns), first_center_sec=self.first_center_sec,
                hop_sec=self.hop_sec, stream=self.stream, sr=SAMPLE_RATE, n=FRAME, hop=HOP,
                source_sha256=self.source_sha256 or "")
            tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> ToneTrack:
        with np.load(path, allow_pickle=False) as data:
            if int(data["sr"]) != SAMPLE_RATE or int(data["n"]) != FRAME or int(data["hop"]) != HOP:
                raise ValueError(f"Unexpected framing in {path}")
            sha = str(data["source_sha256"]) if "source_sha256" in data.files else ""
            return cls(features=data["features"].astype(np.float32),
                       columns=tuple(str(c) for c in data["columns"]),
                       first_center_sec=float(data["first_center_sec"]),
                       hop_sec=HOP / SAMPLE_RATE, stream=str(data["stream"]),
                       source_sha256=sha or None)


def _ffmpeg_pcm(video: Path, stream: str, ffmpeg: str) -> list[str]:
    return [ffmpeg, "-nostdin", "-v", "error", "-i", str(video), "-map", stream,
            "-ac", "2", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"]


def _pcm_chunks(video: Path, stream: str, ffmpeg: str, chunk_seconds: float
                ) -> Iterator[NDArray[np.float32]]:
    size = int(SAMPLE_RATE * chunk_seconds) * 2 * 4
    with subprocess.Popen(_ffmpeg_pcm(video, stream, ffmpeg), stdout=subprocess.PIPE) as proc:
        assert proc.stdout is not None
        while raw := proc.stdout.read(size):
            yield np.frombuffer(raw, np.float32).reshape(-1, 2)
        if proc.wait() != 0:
            raise RuntimeError(f"ffmpeg failed on {video}")


def decode_tone_track(video: Path, *, stream: str = GAME_AUDIO_STREAM, ffmpeg: str = "ffmpeg",
                      chunk_seconds: float = 20.0, source_sha256: str | None = None) -> ToneTrack:
    """Stream the audio through ffmpeg and keep only the tone features."""
    buf = np.zeros((0, 2), np.float32)
    parts: list[NDArray[np.float32]] = []
    for chunk in _pcm_chunks(video, stream, ffmpeg, chunk_seconds):
        buf = np.concatenate([buf, chunk])
        if len(buf) >= FRAME:
            n = 1 + (len(buf) - FRAME) // HOP
            parts.append(features_from_samples(buf[:(n - 1) * HOP + FRAME]))
            buf = buf[n * HOP:]
    feats = np.concatenate(parts) if parts else np.zeros((0, len(tone_columns())), np.float32)
    return ToneTrack(features=feats, columns=tone_columns(), stream=stream,
                     source_sha256=source_sha256)


def file_sha256(path: Path, block: int = 8 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while data := handle.read(block):
            digest.update(data)
    return digest.hexdigest()


def track_roles(mix: NDArray[np.float32], game: NDArray[np.float32], mic: NDArray[np.float32]
                ) -> dict[str, float]:
    """Check the expected layout on a short excerpt of the three tracks (stereo arrays).

    The game track should follow the mix closely, the microphone should explain what the
    mix has beyond the game, and the microphone should be the same on both channels.
    """
    n = min(len(mix), len(game), len(mic))
    m, g, v = mix[:n].mean(1), game[:n].mean(1), mic[:n].mean(1)
    rest = m - g

    def corr(a: NDArray[np.floating], b: NDArray[np.floating]) -> float:
        if a.std() == 0 or b.std() == 0:
            return 0.0
        return float(np.corrcoef(a, b)[0, 1])

    return {"mix_vs_game": corr(m, g), "mic_vs_mix_minus_game": corr(v, rest),
            "mic_left_vs_right": corr(mic[:n, 0], mic[:n, 1])}
