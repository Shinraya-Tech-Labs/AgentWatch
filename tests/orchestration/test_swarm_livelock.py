"""Tests for bounded swarm handoff livelock detection and clustering."""

from __future__ import annotations

import asyncio
import time
import unittest

from panoptis.orchestration import (
    MessageType,
    OrchestrationEngine,
    SwarmLivelockDetected,
)
from panoptis.orchestration.swarm_livelock import (
    ALERT_SWARM_LIVELOCK_PING_PONG,
    SwarmLivelockDetector,
    semantic_progress_delta,
)
from panoptis.protect import ProtectionConfig, ProtectionPipeline, ToolAction, Verdict


class TestSwarmLivelockDetector(unittest.TestCase):
    def test_three_agent_ping_pong_with_rephrased_handoffs_is_detected(self) -> None:
        detector = SwarmLivelockDetector(repeat_threshold=2, progress_epsilon=0.2)
        payload = "Review the dependency constraints and return the same implementation decision."
        report = None
        for _ in range(3):
            detector.record_handoff("coder", "reviewer", payload)
            detector.record_handoff("reviewer", "architect", payload)
            report = detector.record_handoff("architect", "coder", payload)

        self.assertIsNotNone(report)
        self.assertTrue(report.detected)
        self.assertEqual(report.alert_code, ALERT_SWARM_LIVELOCK_PING_PONG)
        self.assertEqual(set(report.participating_agents), {"coder", "reviewer", "architect"})
        self.assertTrue(report.requires_hitl)
        self.assertLess(report.progress_delta, 0.2)

    def test_progressive_pipeline_does_not_trigger(self) -> None:
        detector = SwarmLivelockDetector(repeat_threshold=2, progress_epsilon=0.18)
        payloads = [
            "Collect the raw customer records from the source database.",
            "Normalize postal addresses and validate each customer email.",
            "Calculate monthly retention cohorts from the cleaned customer table.",
        ]
        report = None
        for index in range(5):
            detector.record_handoff("planner", "worker", payloads[index % len(payloads)])
            detector.record_handoff("worker", "reviewer", payloads[index % len(payloads)])
            report = detector.record_handoff(
                "reviewer", "planner", payloads[index % len(payloads)]
            )
        self.assertIsNotNone(report)
        self.assertFalse(report.detected)

    def test_semantic_distance_identical_and_different_text(self) -> None:
        self.assertAlmostEqual(
            semantic_progress_delta("review the code carefully", "review the code carefully"),
            0.0,
        )
        self.assertGreater(
            semantic_progress_delta(
                "review the code carefully",
                "prepare a completely unrelated weather forecast",
            ),
            0.18,
        )

    def test_expired_edges_are_removed_from_sliding_window(self) -> None:
        detector = SwarmLivelockDetector(window_seconds=5, repeat_threshold=2)
        detector.record_handoff("A", "B", "same objective", timestamp=10)
        detector.record_handoff("B", "C", "same objective", timestamp=10)
        detector.record_handoff("C", "A", "same objective", timestamp=10)
        detector.record_handoff("A", "B", "same objective", timestamp=30)
        self.assertEqual(len(detector.snapshot()), 1)

    def test_label_propagation_finds_dense_cluster(self) -> None:
        detector = SwarmLivelockDetector(
            min_cluster_edges=3,
            cluster_density_threshold=0.5,
        )
        for source, target in (
            ("A", "B"),
            ("B", "C"),
            ("C", "A"),
            ("A", "C"),
            ("C", "B"),
        ):
            detector.record_handoff(source, target, "shared work")
        clusters = detector.detect_thrashing_clusters()
        self.assertTrue(clusters)
        self.assertEqual(set(clusters[0]["agents"]), {"A", "B", "C"})

    def test_clear_resets_graph_and_cycle_history(self) -> None:
        detector = SwarmLivelockDetector()
        detector.record_handoff("A", "B", "same")
        detector.record_handoff("B", "A", "same")
        detector.clear()
        self.assertEqual(detector.snapshot(), [])
        self.assertEqual(detector.detect_thrashing_clusters(), [])

    def test_orchestration_engine_blocks_detected_message(self) -> None:
        async def exercise() -> None:
            engine = OrchestrationEngine(enable_swarm_livelock=True)
            payload = {"task_description": "review the same dependency constraints"}
            for _ in range(2):
                await engine.send_message("coder", "reviewer", MessageType.QUERY, payload)
                await engine.send_message("reviewer", "architect", MessageType.QUERY, payload)
                try:
                    await engine.send_message(
                        "architect", "coder", MessageType.QUERY, payload
                    )
                except SwarmLivelockDetected:
                    break
            self.assertTrue(engine.last_livelock_report.detected)

        asyncio.run(exercise())

    def test_protection_pipeline_maps_detected_handoff_to_hitl_finding(self) -> None:
        pipeline = ProtectionPipeline(
            config=ProtectionConfig(enable_swarm_livelock=True, swarm_livelock_repeat_threshold=2)
        )
        payload = "Review the dependency constraints and return the same implementation decision."
        findings = []
        for _ in range(2):
            for source, target in (
                ("coder", "reviewer"),
                ("reviewer", "architect"),
                ("architect", "coder"),
            ):
                action = ToolAction(
                    agent_id=source,
                    session_id="swarm-session",
                    tool="delegate_task",
                    arguments={"to_agent": target, "task_description": payload},
                    objective=payload,
                )
                findings = pipeline._check_swarm_livelock(action)

        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].code, ALERT_SWARM_LIVELOCK_PING_PONG)
        self.assertEqual(findings[0].recommends, Verdict.ESCALATE_HITL)
        self.assertTrue(findings[0].evidence["requires_hitl"])
        self.assertEqual(
            set(findings[0].evidence["participating_agents"]),
            {"coder", "reviewer", "architect"},
        )

    def test_fifty_agent_handoff_recording_benchmark(self) -> None:
        detector = SwarmLivelockDetector(max_edges=1024)
        start = time.perf_counter()
        for index in range(500):
            source = f"agent-{index % 50}"
            target = f"agent-{(index + 1) % 50}"
            detector.record_handoff(source, target, f"task step {index}")
        elapsed_ms = (time.perf_counter() - start) * 1000
        average_ms = elapsed_ms / 500
        self.assertLess(average_ms, 2.0, f"average handoff cost was {average_ms:.3f} ms")


if __name__ == "__main__":
    unittest.main()
