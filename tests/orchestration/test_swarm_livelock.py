"""Unit tests for dynamic swarm interaction graph clustering and livelock ping-pong detection."""

from __future__ import annotations

import time
import unittest

from panoptis.orchestration import (
    SWARM_LIVELOCK_PING_PONG,
    SwarmLivelockDetector,
)


class TestSwarmLivelockDetector(unittest.TestCase):
    def test_triangular_ping_pong_livelock_blocked_within_three_cycles(self) -> None:
        detector = SwarmLivelockDetector(min_cycle_repetitions=2, progress_epsilon=0.35)
        prompts = [
            ("Coder", "Reviewer", "Review auth diff for dependency constraints"),
            ("Reviewer", "Architect", "Clarify dependency constraints for auth diff"),
            ("Architect", "Coder", "Re-check auth diff dependency constraints"),
            ("Coder", "Reviewer", "Review auth diff dependency constraints again"),
            ("Reviewer", "Architect", "Clarify auth diff dependency constraints again"),
            ("Architect", "Coder", "Re-check auth diff for dependency constraints"),
        ]

        reports = [detector.record_handoff(src, dst, text) for src, dst, text in prompts]
        blocked = [r for r in reports if r.livelock_detected]

        self.assertTrue(blocked)
        last = blocked[-1]
        self.assertEqual(last.verdict, "BLOCKED")
        self.assertEqual(last.reason_code, SWARM_LIVELOCK_PING_PONG)
        self.assertTrue(last.requires_hitl)
        self.assertEqual(set(last.cycle_path), {"Coder", "Reviewer", "Architect"})

    def test_progressive_pipeline_produces_zero_false_positives(self) -> None:
        detector = SwarmLivelockDetector(min_cycle_repetitions=2, progress_epsilon=0.35)
        stages = [
            ("Planner", "Coder", "Draft PostgreSQL migration script for user_sessions table"),
            (
                "Coder",
                "Tester",
                "Execute pytest integration suite against ephemeral docker postgres",
            ),
            (
                "Tester",
                "Planner",
                "All 42 unit tests passed; prepare production canary rollout checklist",
            ),
            ("Planner", "Coder", "Add Prometheus latency histogram buckets for billing webhook"),
            ("Coder", "Tester", "Benchmark p99 throughput under 500 concurrent websocket clients"),
            ("Tester", "Planner", "Publish signed SBOM artifact and release tag v2.4.0"),
        ]

        reports = [detector.record_handoff(src, dst, text) for src, dst, text in stages]
        self.assertFalse(any(r.livelock_detected for r in reports))

    def test_thrashing_community_clustering_isolates_dense_subgraph(self) -> None:
        detector = SwarmLivelockDetector(window_size=30)
        for _ in range(4):
            detector.record_handoff("AgentA", "AgentB", "Ping dependency check")
            detector.record_handoff("AgentB", "AgentA", "Pong dependency check")
        detector.record_handoff("Coordinator", "Reporter", "Summarize daily metrics")

        clusters = detector.detect_thrashing_clusters(density_factor=1.2)
        self.assertTrue(any({"AgentA", "AgentB"}.issubset(set(c)) for c in clusters))

    def test_fifty_agent_swarm_overhead_under_two_milliseconds_per_event(self) -> None:
        detector = SwarmLivelockDetector(window_size=40)
        start = time.perf_counter()
        for idx in range(50):
            src = f"agent_{idx}"
            dst = f"agent_{(idx + 1) % 50}"
            detector.record_handoff(src, dst, f"Execute stage {idx} payload verification")
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        avg_ms = elapsed_ms / 50.0
        self.assertLess(avg_ms, 2.0)


if __name__ == "__main__":
    unittest.main()
