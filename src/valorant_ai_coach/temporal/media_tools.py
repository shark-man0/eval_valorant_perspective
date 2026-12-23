"""The FFmpeg tools of the timeline: the ones the application is set to, else PATH."""

from __future__ import annotations

import os
import shutil

ENVIRONMENT = {"ffmpeg": "VALORANT_FFMPEG", "ffprobe": "VALORANT_FFPROBE"}


def media_tool(name: str) -> str | None:
    """Full path of ``ffmpeg`` or ``ffprobe``, or ``None`` when there is none."""
    return shutil.which(os.environ.get(ENVIRONMENT[name]) or name)
