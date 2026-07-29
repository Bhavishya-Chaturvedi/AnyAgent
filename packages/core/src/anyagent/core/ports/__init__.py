"""Ports — the interfaces every adapter implements.

Nothing here has an implementation. Concrete adapters live in the outer packages
and are wired by the composition root in ``apps/``.
"""

from anyagent.core.ports.clock import CancellationToken, Clock
from anyagent.core.ports.llm import LLMProvider
from anyagent.core.ports.storage import Checkpoint, Checkpointer, EventStream, Lease, WorkQueue
from anyagent.core.ports.tool import (
    ApprovalRequired,
    Tool,
    ToolContext,
    ToolRegistryPort,
    ToolResult,
    ToolSpec,
)

__all__ = [
    "ApprovalRequired",
    "CancellationToken",
    "Checkpoint",
    "Checkpointer",
    "Clock",
    "EventStream",
    "LLMProvider",
    "Lease",
    "Tool",
    "ToolContext",
    "ToolRegistryPort",
    "ToolResult",
    "ToolSpec",
    "WorkQueue",
]
