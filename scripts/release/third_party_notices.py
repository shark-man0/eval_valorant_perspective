"""Collect the licence texts of everything the packaged application contains.

The PyInstaller specification calls this with the modules it collected, so each build
carries the notices of the very packages and versions it contains. A bundled package
without a licence text stops the build.
"""

from __future__ import annotations

import importlib.metadata as metadata
import re
import sys
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEXTS = ROOT / "installer" / "licenses"
APPLICATION = "valorant-ai-coach"
# Its boot loader is part of the program file, although no module of it is collected.
BOOT_LOADER = "pyinstaller"
_LICENCE_FILE = re.compile(r"(?i)^(licen[cs]e|copying|notice|authors)([._-].*)?$")
# The Qt wheels name their licence but do not contain its text.
QT_PACKAGES = {"pyside6", "pyside6-essentials", "pyside6-addons", "shiboken6"}
QT_TEXTS = ("LGPL-3.txt", "GPL-3.txt")
HEADER = """\
VALORANT AI Coach - third-party software notices

This application contains the software listed below. Each part stays under its own licence.

Qt, PySide6 and Shiboken6 are used under the GNU Lesser General Public License version 3.
FFmpeg (in Qt Multimedia and in OpenCV) and GEOS (in Shapely) are used under the GNU Lesser
General Public License version 2.1 or later. They are separate DLL files in the "_internal"
folder. You may replace them with your own compatible builds, and you may modify them and
reverse engineer this application for debugging such modifications.

Source code of these libraries:
  Qt for Python {qt}: https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-{qt}-src/
  Qt {qt}: https://download.qt.io/official_releases/qt/{qt_series}/{qt}/
  FFmpeg: https://ffmpeg.org/releases/
  FFmpeg as built for OpenCV: https://github.com/opencv/opencv_3rdparty
  GEOS: https://github.com/libgeos/geos
Third-party code inside Qt: https://doc.qt.io/qt-6/licenses-used-in-qt.html
"""


def _key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def bundled_distributions(modules: Iterable[str]) -> list[metadata.Distribution]:
    """The installed packages that the collected ``modules`` come from."""
    owners = metadata.packages_distributions()
    names = {_key(name) for module in modules for name in owners.get(module.split(".")[0], ())}
    return [metadata.distribution(name)
            for name in sorted(names - {APPLICATION} | {BOOT_LOADER})]


def licence_texts(distribution: metadata.Distribution) -> list[tuple[str, str]]:
    texts = [
        (file.as_posix(), Path(str(file.locate())).read_text(encoding="utf-8", errors="replace"))
        for file in sorted(distribution.files or (), key=lambda item: item.as_posix())
        if ".dist-info/" in file.as_posix() and _LICENCE_FILE.match(file.name)
    ]
    if _key(distribution.metadata["Name"]) in QT_PACKAGES:
        texts += [(name, "The full text is at the end of this file.\n") for name in QT_TEXTS]
    if not texts:
        raise ValueError(f"No licence text for {distribution.metadata['Name']}")
    return texts


def python_licence() -> str:
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    for path in (Path(sys.base_prefix) / "LICENSE.txt",
                 Path(sys.base_prefix) / "lib" / version / "LICENSE.txt",
                 Path("/usr/share/doc") / version / "copyright"):
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    raise ValueError("No licence text for Python")


def build_notices(modules: Iterable[str]) -> str:
    qt = metadata.version("PySide6")
    line = "=" * 78
    parts = [HEADER.format(qt=qt, qt_series=qt.rpartition(".")[0]),
             f"{line}\nPython {sys.version.split()[0]}\n{line}\n{python_licence()}"]
    for distribution in bundled_distributions(modules):
        info = distribution.metadata
        licence = info.get("License-Expression") or (info.get("License") or "").partition("\n")[0]
        title = f"{info['Name']} {distribution.version}" + (f" ({licence})" if licence else "")
        parts.append(f"{line}\n{title}\n{line}\n" + "\n".join(
            f"--- {name}\n{text}" for name, text in licence_texts(distribution)))
    parts += [f"{line}\n{path.stem}\n{line}\n{path.read_text(encoding='utf-8')}"
              for path in sorted(TEXTS.glob("*.txt"))]
    return "\n".join(part.rstrip() + "\n" for part in parts)


def write_notices(output: Path, modules: Iterable[str]) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(build_notices(modules), encoding="utf-8", newline="\n")
    return output
