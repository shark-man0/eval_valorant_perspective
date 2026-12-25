"""Check what the configuration files chosen in the settings would start.

Reading configurations name program parts: an OCR program (``executable``) and a reader
class (``parent_observer``). Such a file may come from someone else, so the application
accepts only Tesseract and its own readers. The check runs before anything is loaded. It
is kept out of the readers because their fingerprints cover their own source code.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Listed by name: the readers cannot be imported here, because some of them need the
# ``scripts`` package, which only the timeline process can find in the packaged application.
OWN_READERS = frozenset(f"valorant_ai_coach.temporal.{name}" for name in (
    "composite_view:CompositeViewObserver",
    "credits_provider:CreditsSupplementObserver",
    "expanded_observer:ExpandedDevelopmentObserver",
    "generic_map_provider:GenericMapObserver",
    "match_observer:ProfileHudObserver",
    "menu_geometry:MenuGeometrySupplementObserver",
    "public_map_pixels:PublicMapSupplementObserver",
    "screen_cues:ScreenCueObserver",
    "value_provider:ValueSupplementObserver",
    "view_readers.purchase_view:PurchaseViewObserver",
    "view_readers.round_shape_view:RoundShapeObserver",
    "view_readers.shared_view:SharedViewObserver",
))


class UntrustedConfigurationError(ValueError):
    """A configuration names a program part the application does not start; for users."""


def _is_tesseract(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    folder, _, name = value.replace("\\", "/").rpartition("/")
    if name.lower() not in {"tesseract", "tesseract.exe"}:
        return False
    # A relative or network folder could be supplied together with the configuration.
    return name == value or (Path(value).is_absolute() and not folder.startswith("//"))


def _entries(value: Any) -> Iterator[tuple[str, Any]]:
    """Every key with its value, and every list item with an empty key."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield key, child
            yield from _entries(child)
    elif isinstance(value, list):
        for child in value:
            yield "", child
            yield from _entries(child)


def _read_json(path: Path) -> Any:
    """The JSON content whatever the file is called; None for models and images."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None


def check_reading_configuration(path: Path) -> None:
    """Raise when ``path`` or a JSON file it leads to names another program or class."""
    waiting, seen = [Path(path)], set()
    while waiting:
        current = waiting.pop()
        identity = current.resolve()
        if identity in seen:
            continue
        seen.add(identity)
        for key, value in _entries(_read_json(current)):
            if key == "executable" and not _is_tesseract(value):
                raise UntrustedConfigurationError(
                    "設定ファイルに書かれたプログラムは起動できません。"
                    "使えるのは tesseract だけで、場所を書くときは、"
                    f"このPCの絶対パスにしてください: {current}")
            if key == "parent_observer" and value not in OWN_READERS:
                raise UntrustedConfigurationError(
                    "設定ファイルに書かれた読み取り器は使えません。"
                    f"アプリに入っている読み取り器を指定してください: {current}")
            if isinstance(value, str) and value:
                # Readers open these relative to the working folder or to the file.
                for candidate in (Path(value).expanduser(), current.parent / value):
                    try:
                        if candidate.is_file():
                            waiting.append(candidate)
                    except (OSError, ValueError):
                        continue
