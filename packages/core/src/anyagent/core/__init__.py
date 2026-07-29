"""Anyagent core: domain models, ports and configuration.

The dependency floor of the platform. This package imports nothing else under
``anyagent`` — a rule enforced by the ``core-is-independent`` contract in
``.importlinter``, because the moment a port imports an implementation, the plugin
architecture stops being real.

Layout:

* ``ids``     — typed identifiers and time-ordered UUIDv7 generation
* ``errors``  — the error hierarchy, with retryability and failure signatures
* ``enums``   — domain enumerations and their legal state transitions
* ``config``  — typed, validated settings
* ``models``  — domain models, all immutable
* ``ports``   — protocols every adapter implements
"""

from anyagent.core import config, enums, errors, ids, models, ports
from anyagent.core.config import Settings, get_settings
from anyagent.core.errors import AnyagentError

__all__ = [
    "AnyagentError",
    "Settings",
    "config",
    "enums",
    "errors",
    "get_settings",
    "ids",
    "models",
    "ports",
]
