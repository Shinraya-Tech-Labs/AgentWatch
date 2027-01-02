"""Directed handoff cycle and task-delegation deadlock detector."""

from __future__ import annotations

from dataclasses import dataclass, field

ALERT_AGENT_DELEGATION_DEADLOCK = "AGENT_DELEGATION_DEADLOCK"


@dataclass(frozen=True)
class HandoffDeadlockReport:
    """Diagnostic report emitted when directed handoff cycles are evaluated."""

    deadlock_detected: bool
    cycle: list[str] = field(default_factory=list)
    cycle_str: str = ""
    active_tasks: list[str] = field(default_factory=list)
    alert_code: str | None = None


class HandoffGraphTracker:
    """Maintains active task delegation graph and detects cyclical deadlocks using 3-color DFS."""

    WHITE, GRAY, BLACK = 0, 1, 2

    def __init__(self) -> None:
        self._adj: dict[str, list[tuple[str, str]]] = {}
        self._resolved_tasks: set[str] = set()

    def record_delegation(self, src: str, tgt: str, task_id: str = "") -> HandoffDeadlockReport:
        self._adj.setdefault(src, []).append((tgt, task_id))
        return self.detect_cycles()

    def record_progress(self, task_id: str) -> None:
        if task_id:
            self._resolved_tasks.add(task_id)

    def resolve_delegation(self, src: str, tgt: str, task_id: str = "") -> None:
        if src in self._adj:
            self._adj[src] = [
                (t, i)
                for t, i in self._adj[src]
                if not (t == tgt and (not task_id or i == task_id))
            ]
            if not self._adj[src]:
                self._adj.pop(src, None)

    def clear(self) -> None:
        self._adj.clear()
        self._resolved_tasks.clear()

    def detect_cycles(self) -> HandoffDeadlockReport:
        graph: dict[str, list[tuple[str, str]]] = {}
        nodes: set[str] = set()
        for src, edges in self._adj.items():
            active = [(t, i) for t, i in edges if not i or i not in self._resolved_tasks]
            if active:
                graph[src] = active
                nodes.update([src, *(t for t, _ in active)])

        index_counter = 0
        indices: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        stack: list[str] = []
        on_stack: set[str] = set()
        sccs: list[list[str]] = []

        def strongconnect(u: str) -> None:
            nonlocal index_counter
            indices[u] = index_counter
            lowlink[u] = index_counter
            index_counter += 1
            stack.append(u)
            on_stack.add(u)

            for v, _ in graph.get(u, []):
                if v not in indices:
                    strongconnect(v)
                    lowlink[u] = min(lowlink[u], lowlink[v])
                elif v in on_stack:
                    lowlink[u] = min(lowlink[u], indices[v])

            if lowlink[u] == indices[u]:
                comp: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.remove(w)
                    comp.append(w)
                    if w == u:
                        break
                comp.reverse()
                sccs.append(comp)

        for node in sorted(nodes):
            if node not in indices:
                strongconnect(node)

        for comp in sccs:
            comp_set = set(comp)
            has_self_loop = len(comp) == 1 and any(
                t == comp[0] for t, _ in graph.get(comp[0], [])
            )
            if len(comp) <= 1 and not has_self_loop:
                continue

            if has_self_loop:
                cycle = [comp[0], comp[0]]
            else:
                start = comp[0]
                cycle = [start]
                visited = {start}
                curr = start
                while True:
                    next_nodes = [
                        t for t, _ in graph.get(curr, []) if t in comp_set
                    ]
                    chosen = next((t for t in next_nodes if t not in visited), None)
                    if chosen is None:
                        if any(t == start for t in next_nodes):
                            cycle.append(start)
                        break
                    cycle.append(chosen)
                    visited.add(chosen)
                    curr = chosen
                if cycle[-1] != start:
                    cycle = comp + [start]

            tasks = [i for s in cycle[:-1] for _, i in graph.get(s, []) if i]
            return HandoffDeadlockReport(
                deadlock_detected=True,
                cycle=cycle,
                cycle_str=" -> ".join(cycle),
                active_tasks=tasks,
                alert_code=ALERT_AGENT_DELEGATION_DEADLOCK,
            )

        return HandoffDeadlockReport(deadlock_detected=False)
