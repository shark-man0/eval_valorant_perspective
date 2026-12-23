"""Pixel-only view readers behind a private reader configuration.

``purchase_view.PurchaseViewObserver`` is the entry point a configuration names as its
``parent_observer``. Every reader sees one image and no source, time, roster or previous
state. Models, templates and OCR data stay outside the repository and are passed by path.
All claims are unqualified development hypotheses; the shared game engine owns the state.
"""
