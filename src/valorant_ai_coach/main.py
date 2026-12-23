from __future__ import annotations

import logging
import multiprocessing
import sys

from PySide6.QtWidgets import QApplication, QMessageBox

from valorant_ai_coach.logging_setup import configure_logging
from valorant_ai_coach.settings import SettingsStore, default_data_dir
from valorant_ai_coach.ui.backend import BackendFacade
from valorant_ai_coach.ui.lifecycle import release_qobject_tree
from valorant_ai_coach.ui.main_window import MainWindow

LOGGER = logging.getLogger(__name__)


def main() -> int:
    # In the packaged application the timeline processes start this program again.
    multiprocessing.freeze_support()
    smoke_test = "--smoke-test" in sys.argv
    map_smoke_test = "--map-smoke-test" in sys.argv
    timeline_smoke_test = "--timeline-smoke-test" in sys.argv
    qt_arguments = [argument for argument in sys.argv
                    if argument not in {"--smoke-test", "--map-smoke-test",
                                        "--timeline-smoke-test"}]
    app = QApplication(qt_arguments)
    app.setApplicationName("VALORANT AI Coach")
    app.setOrganizationName("ValorantAICoach")
    store = SettingsStore(default_data_dir() / "settings.json")
    window: MainWindow | None = None
    try:
        try:
            settings = store.load()
            configure_logging(
                settings.data_dir / "logs",
                level=logging.DEBUG if settings.debug_logging else logging.INFO,
            )
            backend = BackendFacade(store)
            window = MainWindow(backend)
            if map_smoke_test:
                from valorant_ai_coach.ui.map_desktop_smoke import run_map_desktop_smoke

                run_map_desktop_smoke(app)
                window.close()
                app.processEvents()
                return 0
            if timeline_smoke_test:
                from valorant_ai_coach.application.timeline_smoke import run_timeline_smoke

                run_timeline_smoke(settings.data_dir / "timeline-smoke")
                window.close()
                app.processEvents()
                return 0
            if smoke_test:
                from valorant_ai_coach.build_identity import build_identity
                from valorant_ai_coach.hud.global_lifecycle import (
                    global_recognizer_fingerprint,
                )
                from valorant_ai_coach.maps.registry import MapRegistry

                # Every analysis needs this identity, so a bundle that lacks its
                # version or sources must fail here and not on the first video.
                LOGGER.info("Packaged build identity: %s", build_identity())
                # Practical Mode reads the recognition sources in the same way.
                LOGGER.info("Recognizer fingerprint: %s", global_recognizer_fingerprint())
                registry = MapRegistry()
                for map_id, entry in registry.data["maps"].items():
                    if entry.get("production", False):
                        registry.load(map_id)
                # Exercise the packaged composition root and widget construction without
                # leaving a GUI process running in Windows CI.
                window.close()
                app.processEvents()
                return 0
            window.show()
        except Exception as exc:
            LOGGER.exception("Application startup failed")
            if smoke_test or map_smoke_test or timeline_smoke_test:
                return 1
            QMessageBox.critical(
                None,
                "起動できません",
                f"アプリの初期化に失敗しました。\n\n{exc}",
            )
            return 1
        return app.exec()
    finally:
        # MainWindow is kept alive by its own signal closures, so it would otherwise be
        # deleted by PySide6 while the interpreter finalises, which corrupts the heap.
        # Delete it here, while the QApplication is still running.
        if window is not None:
            release_qobject_tree(window)


if __name__ == "__main__":
    raise SystemExit(main())
