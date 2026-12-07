"""Spike beeps: detect the armed Spike's beeping in the game audio.

Each beep is a short tone at about 2, 4 and 8 kHz (measured: 1998, 3996, 7992 Hz). The
spike beeps once a second for its first 25 beeps, then twice a second, four times a
second from 34 s after the first beep and eight times a second from 39 s, and detonates
45 s after it was planted. Beeps stop when the spike is defused or detonates.

A train is found with a comb of ten once-a-second beeps. Its first beep comes from the
earliest beep that starts a once-a-second chain, or from the change to twice / four times
a second when the start was not heard. The result says which cue gave the time.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from numpy.typing import NDArray

from .game_audio import ToneTrack

TONE_8K = 7992.5
TONE_4K = 3996.5
SAL_8K_MID, SAL_4K_MID, SAL_SLOPE = 11.0, 5.0, 2.0
PEAK_TOLERANCE_FRAMES = 3
ONSET_THRESHOLD = 0.5
ONSET_MIN_GAP_S = 0.06
CHAIN_TOLERANCE_S = 0.05
COMB_BEATS = 10
COMB_THRESHOLD = 0.6
TRAIN_SPAN_S = 45.0
HALF_RATE_AT_S = 24.0  # the beep at +24 s is followed by one at +24.5 s
QUARTER_RATE_AT_S = 34.0
DETONATION_AFTER_FIRST_S = 43.5  # the last scheduled beeps end about 44.5 s after the first


def spike_schedule() -> NDArray[np.float64]:
    """Beep times relative to the first beep."""
    once = [float(k) for k in range(25)]
    twice = [24.5 + 0.5 * j for j in range(19)]
    four = [34.0 + 0.25 * j for j in range(20)]
    eight = [39.0 + 0.125 * j for j in range(44)]
    return np.array(once + twice + four + eight)


SCHEDULE = spike_schedule()


def beep_probability(track: ToneTrack) -> NDArray[np.float64]:
    """Per-frame probability-like score that a beep sounds within ±30 ms."""
    s8 = track.tone_salience(TONE_8K).astype(np.float64)
    s4 = track.tone_salience(TONE_4K).astype(np.float64)
    p8 = 1 / (1 + np.exp(-(s8 - SAL_8K_MID) / SAL_SLOPE))
    p4 = 1 / (1 + np.exp(-(s4 - SAL_4K_MID) / SAL_SLOPE))
    p: NDArray[np.float64] = p8 * p4
    k = PEAK_TOLERANCE_FRAMES
    if len(p) == 0:
        return p
    padded = np.pad(p, k, mode="edge")
    peak: NDArray[np.float64] = sliding_window_view(padded, 2 * k + 1).max(axis=1)
    return peak


def beep_onsets(prob: NDArray[np.float64], times: NDArray[np.float64]) -> NDArray[np.float64]:
    """Start times of beeps: rising edges of ``prob > ONSET_THRESHOLD``."""
    above = prob > ONSET_THRESHOLD
    rising = np.flatnonzero(above & ~np.r_[False, above[:-1]])
    out: list[float] = []
    for i in rising:
        if not out or times[i] - out[-1] > ONSET_MIN_GAP_S:
            out.append(float(times[i]))
    return np.array(out)


@dataclass(frozen=True)
class Beep:
    second: float
    level_db: float  # 8 kHz tone magnitude, mono, dB (uncalibrated)
    balance_db: float  # left minus right at the loudest frame
    on_schedule: bool


@dataclass(frozen=True)
class SpikeTrain:
    first_beep_s: float
    first_beep_cue: str  # start / half_rate / quarter_rate / comb
    last_beep_s: float  # onset of the last beep on the schedule
    comb_score: float
    last_sound_s: float  # end of the last beep; eight-a-second beeps merge into one sound
    beeps: tuple[Beep, ...] = field(default=(), repr=False)

    @property
    def heard(self) -> int:
        return sum(b.on_schedule for b in self.beeps)

    @property
    def reached_detonation(self) -> bool:
        return self.last_sound_s - self.first_beep_s >= DETONATION_AFTER_FIRST_S

    def to_dict(self) -> dict[str, object]:
        return {"first_beep_s": round(self.first_beep_s, 3), "first_beep_cue": self.first_beep_cue,
                "last_beep_s": round(self.last_beep_s, 3),
                "last_sound_s": round(self.last_sound_s, 3),
                "comb_score": round(self.comb_score, 3),
                "beeps_on_schedule": self.heard, "reached_detonation": self.reached_detonation}


def _comb(prob: NDArray[np.float64], hop_s: float) -> NDArray[np.float64]:
    offsets = (np.arange(COMB_BEATS) / hop_s).round().astype(int)
    valid = len(prob) - offsets[-1]
    out = np.zeros(len(prob))
    if valid <= 0:
        return out
    for o in offsets:
        out[:valid] += prob[o:o + valid]
    return out / COMB_BEATS


def _near(ev: NDArray[np.float64], t: float, tol: float = CHAIN_TOLERANCE_S) -> bool:
    return bool(np.any(np.abs(ev - t) < tol))


def _chain(ev: NDArray[np.float64], start: float, period: float, max_gap: int) -> int:
    n, last = 1, start
    while True:
        for gap in range(1, max_gap + 2):
            hit = ev[np.abs(ev - (last + gap * period)) < CHAIN_TOLERANCE_S]
            if len(hit):
                last, n = float(hit[0]), n + 1
                break
        else:
            return n


def first_beep(ev: NDArray[np.float64], latest_start: float = np.inf
               ) -> tuple[float, str] | None:
    """First beep of the train whose beeps are ``ev`` (already windowed).

    A once-a-second start must be no later than ``latest_start``."""
    starts: list[float] = []
    phase: list[tuple[int, float, str]] = []
    for e in ev:
        before_1 = _near(ev, e - 1.0) or _near(ev, e - 2.0)
        before_05 = _near(ev, e - 0.5)
        if (e <= latest_start and not before_1 and not before_05
                and _chain(ev, e, 1.0, 1) >= 6):
            starts.append(float(e))
        half = _chain(ev, e, 0.5, 0)
        if half >= 5 and before_1 and not before_05:
            phase.append((half, float(e) - HALF_RATE_AT_S, "half_rate"))
        quarter = _chain(ev, e, 0.25, 0)
        if quarter >= 6 and before_05 and not _near(ev, e - 0.25):
            phase.append((quarter + 100, float(e) - QUARTER_RATE_AT_S, "quarter_rate"))
    start = min(starts) if starts else None
    if phase:
        _, t, cue = max(phase)
        if start is None or (t < start and abs(t - start) > 0.6):
            return t, cue
    return (start, "start") if start is not None else None


def detect_spike_trains(track: ToneTrack) -> list[SpikeTrain]:
    """All spike beep trains in a recording, in time order."""
    times = track.times
    prob = beep_probability(track)
    if len(prob) == 0:
        return []
    comb = _comb(prob, track.hop_sec)
    ev = beep_onsets(prob, times)
    level = track.tone_level(TONE_8K)
    balance = track.tone_balance(TONE_8K)
    taken = np.zeros(len(comb), bool)
    span = int(round(TRAIN_SPAN_S / track.hop_sec))
    peaks: list[int] = []
    for i in np.argsort(-comb):
        if comb[i] < COMB_THRESHOLD:
            break
        if taken[i]:
            continue
        taken[max(0, i - span):i + span] = True
        peaks.append(int(i))
    trains: list[SpikeTrain] = []
    for i in sorted(peaks):
        centre = float(times[i])
        window = ev[(ev > centre - TRAIN_SPAN_S - 1) & (ev < centre + TRAIN_SPAN_S + 1)]
        fb = first_beep(window, latest_start=centre + CHAIN_TOLERANCE_S)
        if fb is None:
            fb = (centre, "comb")
        f0, cue = fb
        mine = window[(window >= f0 - 0.5) & (window <= f0 + TRAIN_SPAN_S)]
        sched = f0 + SCHEDULE
        beeps: list[Beep] = []
        for e in mine:
            k = track.frame_at(float(e))
            lo, hi = max(0, k - 2), min(len(level), k + 6)
            j = lo + int(np.argmax(level[lo:hi]))
            beeps.append(Beep(float(e), float(level[j]), float(balance[j]),
                              bool(np.min(np.abs(sched - e)) < 0.06)))
        on = [b.second for b in beeps if b.on_schedule]
        last = max(on) if on else f0
        k = track.frame_at(last)
        stop = min(len(prob), track.frame_at(f0 + TRAIN_SPAN_S))
        while k + 1 < stop and prob[k + 1] > ONSET_THRESHOLD:
            k += 1
        end = float(times[min(k, len(times) - 1)])
        trains.append(SpikeTrain(f0, cue, last, float(comb[i]), end, tuple(beeps)))
    return trains


def trains_in(trains: Sequence[SpikeTrain], start_s: float, end_s: float) -> list[SpikeTrain]:
    return [t for t in trains if start_s <= t.first_beep_s <= end_s]
