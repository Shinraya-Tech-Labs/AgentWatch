"""Dynamic swarm interaction graph clustering and livelock ping-pong detector."""

from __future__ import annotations

import math
import re
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field

SWARM_LIVELOCK_PING_PONG = "SWARM_LIVELOCK_PING_PONG"
_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _text_vector(text: str) -> Counter[str]:
    tokens = _TOKEN_RE.findall(text.lower())
    grams: list[str] = list(tokens)
    for token in tokens:
        if len(token) >= 3:
            grams.extend(token[i : i + 3] for i in range(len(token) - 2))
    return Counter(grams)


def semantic_progress_delta(baseline: str, current: str) -> float:
    """Compute semantic cosine distance (1 - cos) in [0.0, 1.0]."""
    v1 = _text_vector(baseline)
    v2 = _text_vector(current)
    if not v1 or not v2:
        return 0.0 if v1 == v2 else 1.0
    dot = sum(v1[k] * v2[k] for k in v1.keys() & v2.keys())
    norm1 = math.sqrt(sum(val * val for val in v1.values()))
    norm2 = math.sqrt(sum(val * val for val in v2.values()))
    if norm1 == 0.0 or norm2 == 0.0:
        return 1.0
    cosine = max(0.0, min(1.0, dot / (norm1 * norm2)))
    return 1.0 - cosine


@dataclass(frozen=True)
class HandoffEdge:
    source: str
    target: str
    payload: str
    timestamp: float


@dataclass(frozen=True)
class LivelockReport:
    livelock_detected: bool
    verdict: str
    reason_code: str | None = None
    cycle_path: list[str] = field(default_factory=list)
    cluster_nodes: list[str] = field(default_factory=list)
    progress_delta: float = 1.0
    reputations_count: int = 0
    requires_hitl: bool = False


class SwarmLivelockDetector:
    """Sliding-window directed multigraph detector for multi-agent livelocks."""

    def __init__(
        self,
        *,
        window_size: int = 40,
        min_cycle_repetitions: int = 2,
        progress_epsilon: float = 0.35,
    ) -> None:
        self.window_size = window_size
        self.min_cycle_repetitions = min_cycle_repetitions
        self.progress_epsilon = progress_epsilon
        self._edges: deque[HandoffEdge] = deque(maxlen=window_size)

    def clear(self) -> None:
        self._edges.clear()

    def record_handoff(
        self,
        source: str,
        target: str,
        payload: str,
        *,
        timestamp: float | None = None,
    ) -> LivelockReport:
        edge = HandoffEdge(
            source=source,
            target=target,
            payload=payload,
            timestamp=time.monotonic() if timestamp is None else timestamp,
        )
        self._edges.append(edge)
        return self._evaluate_latest(edge)

    def _adjacency(self) -> dict[str, set[str]]:
        adj: dict[str, set[str]] = defaultdict(set)
        for edge in self._edges:
            adj[edge.source].add(edge.target)
        return adj

    def _find_cycle_through(self, start: str, adj: dict[str, set[str]]) -> list[str] | None:
        queue: deque[list[str]] = deque([[start]])
        visited: set[str] = set()
        while queue:
            path = queue.popleft()
            tail = path[-1]
            for nxt in adj.get(tail, ()):
                if nxt == start and len(path) >= 2:
                    return [*path, start]
                if nxt not in visited and len(path) < 6:
                    visited.add(nxt)
                    queue.append([*path, nxt])
        return None

    def _cycle_traversals(self, cycle: list[str]) -> list[HandoffEdge]:
        pairs = {(cycle[i], cycle[i + 1]) for i in range(len(cycle) - 1)}
        return [e for e in self._edges if (e.source, e.target) in pairs]

    def detect_thrashing_clusters(self, density_factor: float = 1.5) -> list[list[str]]:
        """Label-propagation community clustering to isolate high-frequency sub-clusters."""
        nodes = sorted({e.source for e in self._edges} | {e.target for e in self._edges})
        if len(nodes) < 2:
            return []

        weights: dict[tuple[str, str], int] = Counter()
        for edge in self._edges:
            pair = tuple(sorted((edge.source, edge.target)))
            weights[(pair[0], pair[1])] += 1

        labels = {node: node for node in nodes}
        for _ in range(4):
            for node in nodes:
                scores: dict[str, int] = defaultdict(int)
                for (u, v), w in weights.items():
                    if u == node:
                        scores[labels[v]] += w
                    elif v == node:
                        scores[labels[u]] += w
                if scores:
                    labels[node] = max(scores.items(), key=lambda kv: (kv[1], kv[0]))[0]

        communities: dict[str, list[str]] = defaultdict(list)
        for node, label in labels.items():
            communities[label].append(node)

        avg_weight = sum(weights.values()) / max(1, len(weights))
        thrashing: list[list[str]] = []
        for members in communities.values():
            if len(members) < 2:
                continue
            member_set = set(members)
            internal = [
                w for (u, v), w in weights.items() if u in member_set and v in member_set
            ]
            if internal and (sum(internal) / len(internal)) >= avg_weight * density_factor:
                thrashing.append(sorted(members))
        return thrashing

    def _evaluate_latest(self, latest: HandoffEdge) -> LivelockReport:
        adj = self._adjacency()
        cycle = self._find_cycle_through(latest.target, adj)
        if not cycle:
            return LivelockReport(livelock_detected=False, verdict="ALLOW")

        cycle_edges = self._cycle_traversals(cycle)
        cycle_len = len(cycle) - 1
        repetitions = len(cycle_edges) // max(1, cycle_len)
        if repetitions < self.min_cycle_repetitions:
            return LivelockReport(
                livelock_detected=False,
                verdict="ALLOW",
                cycle_path=cycle,
                reputations_count=repetitions,
            )

        baseline_payload = cycle_edges[0].payload
        delta = semantic_progress_delta(baseline_payload, latest.payload)
        if delta < self.progress_epsilon:
            clusters = self.detect_thrashing_clusters(density_factor=1.0)
            cluster = next(
                (c for c in clusters if latest.target in c),
                sorted(set(cycle)),
            )
            return LivelockReport(
                livelock_detected=True,
                verdict="BLOCKED",
                reason_code=SWARM_LIVELOCK_PING_PONG,
                cycle_path=cycle,
                cluster_nodes=cluster,
                progress_delta=delta,
                reputations_count=repetitions,
                requires_hitl=True,
            )

        return LivelockReport(
            livelock_detected=False,
            verdict="ALLOW",
            cycle_path=cycle,
            progress_delta=delta,
            reputations_count=repetitions,
        )
