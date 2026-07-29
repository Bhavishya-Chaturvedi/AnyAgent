"""Graph definition.

Nodes plus the edge each takes on success, and optionally a **router**: a function
of run state that chooses the next node. Routing is what makes a multi-agent graph
useful rather than a fixed pipeline — a task that only needs reading should not
pay for an agent whose job is writing.

Node handlers receive run state and a services bundle, and return new state. They
never mutate: the engine checkpoints whatever comes back, and a handler that
mutated in place would leave the checkpoint and the live object disagreeing after
a crash.

The orchestrator reaches the model and the tools through ports in ``core``. It
does not know which provider or which connector is behind them, and the
``orchestrator-is-generic`` contract in ``.importlinter`` keeps it that way.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from anyagent.core.errors import ValidationError
from anyagent.core.ids import NodeId  # noqa: TC001 — used in runtime dataclass fields

if TYPE_CHECKING:
    from anyagent.core.models.run import RunState
    from anyagent.orchestrator.services import NodeServices

NodeHandler = Callable[["RunState", "NodeServices"], Awaitable["RunState"]]
#: Chooses the next node from state. Returning ``None`` ends the run.
NodeRouter = Callable[["RunState"], "NodeId | None"]


@dataclass(frozen=True, slots=True)
class Node:
    """One agent in the graph.

    ``role`` and ``description`` are not decoration — they are what the dashboard
    renders and what the agent registry stores, so an operator can tell what each
    agent is for without reading the prompt.
    """

    id: NodeId
    label: str
    handler: NodeHandler
    #: Static successor. ``None`` means terminal, unless ``router`` overrides.
    next_id: NodeId | None = None
    #: Dynamic successor, consulted first. Lets the graph skip agents whose work
    #: a given task does not need.
    router: NodeRouter | None = None
    role: str = ""
    description: str = ""
    #: Tools this agent may call. The containment boundary: a research agent with
    #: no write tools cannot be talked into sending anything, however persuasive
    #: the content it reads.
    tools: frozenset[str] = field(default_factory=frozenset)

    def successor(self, state: RunState) -> NodeId | None:
        """Where to go next, given the state this node produced."""
        return self.router(state) if self.router is not None else self.next_id


@dataclass(frozen=True, slots=True)
class Graph:
    """A validated agent graph.

    Validated at construction rather than at execution: a dangling edge or an
    unreachable node should fail when the graph is defined, not three agents into
    a run at two in the morning.
    """

    nodes: tuple[Node, ...]
    entrypoint: NodeId

    def __post_init__(self) -> None:
        ids = [n.id for n in self.nodes]
        if duplicates := {i for i in ids if ids.count(i) > 1}:
            raise ValidationError(f"duplicate node ids: {sorted(duplicates)}")
        if self.entrypoint not in ids:
            raise ValidationError(f"entrypoint {self.entrypoint!r} is not a node in this graph")

        known = set(ids)
        for node in self.nodes:
            if node.next_id is not None and node.next_id not in known:
                raise ValidationError(f"node {node.id!r} points at unknown node {node.next_id!r}")

        # A routed node may legitimately have no static successor, so terminality
        # is judged on "no static edge and no router".
        if not any(n.next_id is None and n.router is None for n in self.nodes):
            raise ValidationError(
                "graph has no terminal node; every run must have a way to finish, "
                "or it can only ever end by failing"
            )

        # Reachability follows static edges only — a router's targets cannot be
        # known without running it, so routed nodes are treated as reaching
        # everything downstream of them.
        if any(n.router is not None for n in self.nodes):
            return
        reachable: set[NodeId] = set()
        cursor: NodeId | None = self.entrypoint
        while cursor is not None and cursor not in reachable:
            reachable.add(cursor)
            cursor = self.get(cursor).next_id
        if orphans := known - reachable:
            raise ValidationError(f"unreachable nodes: {sorted(orphans)}")

    def get(self, node_id: NodeId) -> Node:
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise ValidationError(f"no such node: {node_id!r}")

    @property
    def node_ids(self) -> tuple[NodeId, ...]:
        return tuple(n.id for n in self.nodes)

    def describe(self) -> list[dict[str, object]]:
        """The shape the dashboard renders, sent once so the graph can be drawn
        before anything has run."""
        return [
            {
                "id": str(n.id),
                "label": n.label,
                "role": n.role,
                "description": n.description,
                "next": str(n.next_id) if n.next_id else None,
                "conditional": n.router is not None,
                "tools": sorted(n.tools),
            }
            for n in self.nodes
        ]
