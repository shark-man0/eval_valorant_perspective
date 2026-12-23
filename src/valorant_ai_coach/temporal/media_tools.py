"""The FFmpeg tools of the timeline: the ones the application is set to, else PATH."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import threading
import weakref

ENVIRONMENT = {"ffmpeg": "VALORANT_FFMPEG", "ffprobe": "VALORANT_FFPROBE"}
_lock = threading.Lock()
_decoders: weakref.WeakSet[subprocess.Popen[bytes]] = weakref.WeakSet()
_stopped = False


def media_tool(name: str) -> str | None:
    """Full path of ``ffmpeg`` or ``ffprobe``, or ``None`` when there is none."""
    return shutil.which(os.environ.get(ENVIRONMENT[name]) or name)


def track_decoder(child: subprocess.Popen[bytes]) -> None:
    """Remember a started FFmpeg, so a cancel can end it before this process exits."""
    with _lock:
        if _stopped:
            child.kill()
        _decoders.add(child)


def stop_decoders() -> None:
    """End every FFmpeg of this process for good, and wait until its files are released.

    An FFmpeg that outlives its reader holds its log and the recording open for a moment,
    and Windows then refuses to delete the working folder.
    """
    global _stopped
    with _lock:
        _stopped = True
        children = list(_decoders)
    for child in children:
        if child.poll() is None:
            child.kill()
    for child in children:
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=5)
