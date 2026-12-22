"""Development-only ally position / site-entry candidate reader.

qualified=False and formal_outputs=0 are invariants of this package.
See docs/ALLY_ENTRY_READER.md for scope, usage and remaining work.
"""

from .crossing import CrossingConfig, find_entries
from .models import (
    Abstention,
    EntryCandidate,
    MarkerObservation,
    OutputBundle,
    Track,
)
from .tracking import TrackingConfig, associate

__all__ = [
    "Abstention",
    "CrossingConfig",
    "EntryCandidate",
    "MarkerObservation",
    "OutputBundle",
    "Track",
    "TrackingConfig",
    "associate",
    "find_entries",
]
