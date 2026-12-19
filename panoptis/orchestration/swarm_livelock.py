"""Bounded multi-agent handoff graph and semantic ping-pong livelock detection.

The detector is deliberately dependency-free: semantic progress is approximated with a
weighted token/character-trigram cosine distance so recording a handoff stays inexpensive.
"""

from __future__ import annotations

import math
import re
import threading
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

ALERT_SWARM_LIVELOCK_PING_PONG = "SWARM_LIVELOCK_PING_PONG"

_TOKEN_RE = re.compile(r"[a-z0-9_]+", re.IGNORECASE)


@dataclass(frozen=True)
class HandoffEdge:
    source: str
    target: str
    timestamp: float
    payload: str = ""
    source_role: str | None = None
    target_role: str | None = None


@dataclass(frozen=True)
class SwarmLivelockReport:
    detected: bool
    alert_code: str | None = None
    cycle: tuple[str, ...] = ()
    cycle_str: str = ""
    repetitions: int = 0
    progress_delta: float = 1.0
    requires_hitl: bool = False
    participating_agents: tuple[str, ...] = ()
    evidence: dict[str, Any] = field(default_factory=dict)


class SwarmLivelockDetector:
    """Detect repeated, low-progress directed handoff cycles in a bounded time window."""

    def __init__(
        self,
        *,
        max_edges: int = 512,
        window_seconds: float = 180.0,
        repeat_threshold: int = 2,
        progress_epsilon: float = 0.18,
        max_cycle_depth: int = 50,
        max_cycle_paths: int = 32,
        min_cluster_edges: int = 3,
        cluster_density_threshold: float = 0.5,
        label_iterations: int = 8,
    ) -> None:
        if max_edges < 1 or window_seconds <= 0 or repeat_threshold < 2:
            raise ValueError("max_edges/window_seconds must be positive and repeat_threshold >= 2")
        if not 0.0 <= progress_epsilon <= 1.0:
            raise ValueError("progress_epsilon must be between 0 and 1")
        self.max_edges = max_edges
        self.window_seconds = window_seconds
        self.repeat_threshold = repeat_threshold
        self.progress_epsilon = progress_epsilon
        self.max_cycle_depth = max_cycle_depth
        self.max_cycle_paths = max_cycle_paths
        self.min_cluster_edges = min_cluster_edges
        self.cluster_density_threshold = cluster_density_threshold
        self.label_iterations = label_iterations
        self._edges: deque[HandoffEdge] = deque(maxlen=max_edges)
        self._cycle_occurrences: dict[tuple[str, ...], deque[tuple[float, str]]] = defaultdict(deque)
        self._lock = threading.RLock()

    def record_handoff(
        self,
        source: str,
        target: str,
        payload: str | None = None,
        *,
        timestamp: float | None = None,
        source_role: str | None = None,
        target_role: str | None = None,
    ) -> SwarmLivelockReport:
        """Record one directed delegation/message and evaluate any cycle it closes."""
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source agent id must be a non-empty string")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("target agent id must be a non-empty string")
        if source == target:
            return SwarmLivelockReport(detected=False)
        now = time.monotonic() if timestamp is None else float(timestamp)
        text = str(payload or "")[:4000]
        edge = HandoffEdge(source.strip(), target.strip(), now, text, source_role, target_role)

        with self._lock:
            self._prune(now)
            paths = self._paths(target.strip(), source.strip())
            for path in paths:
                cycle = self._canonical_cycle((source.strip(), *path[:-1]))
                occurrences = self._cycle_occurrences[cycle]
                previous_completion = occurrences[-1][0] if occurrences else float("-inf")
                if not self._path_is_fresh(path, previous_completion):
                    continue
                previous_payload = occurrences[-1][1] if occurrences else text
                occurrences.append((now, text))
                while occurrences and now - occurrences[0][0] > self.window_seconds:
                    occurrences.popleft()
                repetitions = len(occurrences)
                # Compare adjacent cycle completions, not the first and current payload:
                # a progressive workflow may eventually revisit an earlier representation.
                delta = semantic_progress_delta(previous_payload, text)
                if repetitions >= self.repeat_threshold and delta < self.progress_epsilon:
                    participants = tuple(cycle)
                    return SwarmLivelockReport(
                        detected=True,
                        alert_code=ALERT_SWARM_LIVELOCK_PING_PONG,
                        cycle=(*cycle, cycle[0]),
                        cycle_str=" -> ".join((*cycle, cycle[0])),
                        repetitions=repetitions,
                        progress_delta=round(delta, 4),
                        requires_hitl=True,
                        participating_agents=participants,
                        evidence={
                            "cycle": list((*cycle, cycle[0])),
                            "repetitions": repetitions,
                            "progress_delta": round(delta, 4),
                            "progress_epsilon": self.progress_epsilon,
                            "window_seconds": self.window_seconds,
                            "edge_count": len(self._edges),
                        },
                    )
            self._edges.append(edge)
        return SwarmLivelockReport(detected=False)

    def detect_thrashing_clusters(self) -> list[dict[str, Any]]:
        """Return dense agent communities using deterministic weighted label propagation."""
        with self._lock:
            edges = list(self._edges)
        if not edges:
            return []
        weights: dict[str, Counter[str]] = defaultdict(Counter)
        directed_counts: Counter[tuple[str, str]] = Counter()
        nodes: set[str] = set()
        for edge in edges:
            nodes.update((edge.source, edge.target))
            weights[edge.source][edge.target] += 1
            weights[edge.target][edge.source] += 1
            directed_counts[(edge.source, edge.target)] += 1

        labels = {node: node for node in nodes}
        for _ in range(self.label_iterations):
            changed = False
            for node in sorted(nodes):
                neighbors = weights.get(node)
                if not neighbors:
                    continue
                totals: Counter[str] = Counter()
                for neighbor, weight in neighbors.items():
                    totals[labels[neighbor]] += weight
                best = min(totals, key=lambda label: (-totals[label], label))
                if labels[node] != best:
                    labels[node] = best
                    changed = True
            if not changed:
                break

        groups: dict[str, set[str]] = defaultdict(set)
        for node, label in labels.items():
            groups[label].add(node)

        clusters: list[dict[str, Any]] = []
        for members in groups.values():
            if len(members) < 2:
                continue
            internal = sum(
                count
                for (source, target), count in directed_counts.items()
                if source in members and target in members
            )
            possible = len(members) * (len(members) - 1)
            density = internal / possible if possible else 0.0
            if internal >= self.min_cluster_edges and density >= self.cluster_density_threshold:
                clusters.append(
                    {
                        "agents": sorted(members),
                        "edge_count": internal,
                        "density": round(density, 4),
                    }
                )
        return sorted(clusters, key=lambda item: (-item["density"], -item["edge_count"], item["agents"]))

    def snapshot(self) -> list[HandoffEdge]:
        with self._lock:
            return list(self._edges)

    def clear(self) -> None:
        with self._lock:
            self._edges.clear()
            self._cycle_occurrences.clear()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._edges and self._edges[0].timestamp < cutoff:
            self._edges.popleft()
        for cycle in list(self._cycle_occurrences):
            occurrences = self._cycle_occurrences[cycle]
            while occurrences and occurrences[0][0] < cutoff:
                occurrences.popleft()
            if not occurrences:
                del self._cycle_occurrences[cycle]

    def _path_is_fresh(self, path: tuple[str, ...], after: float) -> bool:
        """A cycle counts again only after every edge in its path was refreshed."""
        latest: dict[tuple[str, str], float] = {}
        for edge in self._edges:
            key = (edge.source, edge.target)
            latest[key] = max(latest.get(key, float("-inf")), edge.timestamp)
        return all(
            latest.get((source, target), float("-inf")) > after
            for source, target in zip(path, path[1:])
        )

    def _paths(self, start: str, goal: str) -> list[tuple[str, ...]]:
        adjacency: dict[str, list[str]] = defaultdict(list)
        for edge in self._edges:
            adjacency[edge.source].append(edge.target)
        for source in adjacency:
            adjacency[source] = sorted(set(adjacency[source]))
        found: list[tuple[str, ...]] = []
        stack: list[tuple[str, tuple[str, ...]]] = [(start, (start,))]
        while stack and len(found) < self.max_cycle_paths:
            node, path = stack.pop()
            if len(path) > self.max_cycle_depth:
                continue
            for neighbor in sorted(adjacency.get(node, ()), reverse=True):
                if neighbor == goal:
                    found.append((*path, goal))
                    if len(found) >= self.max_cycle_paths:
                        break
                elif neighbor not in path:
                    stack.append((neighbor, (*path, neighbor)))
        return found

    @staticmethod
    def _canonical_cycle(nodes: tuple[str, ...]) -> tuple[str, ...]:
        if not nodes:
            return nodes
        rotations = [nodes[i:] + nodes[:i] for i in range(len(nodes))]
        return min(rotations)


def semantic_progress_delta(first: str, current: str) -> float:
    """Return 1 - cosine similarity over token and character-trigram features."""
    left = _semantic_features(first)
    right = _semantic_features(current)
    if not left and not right:
        return 0.0
    if not left or not right:
        return 1.0
    dot = sum(value * right.get(key, 0.0) for key, value in left.items())
    left_norm = math.sqrt(sum(value * value for value in left.values()))
    right_norm = math.sqrt(sum(value * value for value in right.values()))
    if not left_norm or not right_norm:
        return 1.0
    return max(0.0, min(1.0, 1.0 - dot / (left_norm * right_norm)))


def _semantic_features(text: str) -> dict[str, float]:
    normalized = " ".join(_TOKEN_RE.findall(text.lower()))
    tokens = _TOKEN_RE.findall(normalized)
    features: Counter[str] = Counter()
    features.update({f"w:{token}": 2 for token in tokens})
    compact = f"  {normalized}  "
    features.update(f"c:{compact[index:index + 3]}" for index in range(max(0, len(compact) - 2)))
    return dict(features)


__all__ = [
    "ALERT_SWARM_LIVELOCK_PING_PONG",
    "HandoffEdge",
    "SwarmLivelockDetector",
    "SwarmLivelockReport",
    "semantic_progress_delta",
]
