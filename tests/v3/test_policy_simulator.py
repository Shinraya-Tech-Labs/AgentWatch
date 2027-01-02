"""Tests for the read-only counterfactual policy simulator CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from panoptis.cli.main import app
from panoptis.evidence.model import ObservationDraft, SensorRef
from panoptis.query.workspace import Workspace
from panoptis.runtime.engine import Engine


def _record_run(
    tmp_path: Path, calls: list[dict[str, Any]], *, tenant: str = "default"
) -> tuple[str, str]:
    store_url = f"sqlite:///{(tmp_path / 'simulator.db').as_posix()}"
    engine = Engine(store_url)
    session_id = "simulator-test-session"
    drafts = []
    for index, call in enumerate(calls):
        payload = {
            "event_type": "tool.call",
            "session_id": session_id,
            "agent_id": "simulator-test-agent",
            "tool_call": {
                "tool_name": call["tool_name"],
                "arguments": call.get("arguments", {}),
                **({"raw_command": call["raw_command"]} if call.get("raw_command") else {}),
            },
        }
        if "decision" in call:
            payload["decision"] = call["decision"]
        if "safety" in call:
            payload["safety"] = call["safety"]
        if "confidence" in call:
            payload["confidence"] = call["confidence"]
        drafts.append(
            ObservationDraft(
                sensor=SensorRef("test", "1", "policy-simulator"),
                source_kind="legacy.agent_event",
                payload=payload,
                source_seq=index,
                declared_ids={"session_id": session_id, "tool_id": f"tool-{index}"},
                tenant_id=tenant,
            )
        )
    if not calls:
        drafts.append(
            ObservationDraft(
                sensor=SensorRef("test", "1", "policy-simulator"),
                source_kind="legacy.agent_event",
                payload={
                    "event_type": "agent.start",
                    "session_id": session_id,
                    "agent_id": "simulator-test-agent",
                },
                source_seq=0,
                declared_ids={"session_id": session_id},
                tenant_id=tenant,
            )
        )
    engine.ingest(drafts)
    engine.process(tenant_id=tenant)
    run_id = Workspace(engine, tenant_id=tenant, process=False).runs()[0]["run_id"]
    engine.store.close()
    return store_url, run_id


def _write_policy(tmp_path: Path, rules: str) -> Path:
    policy = tmp_path / "policy.yml"
    policy.write_text(f"rules:\n{rules}", encoding="utf-8")
    return policy


def _run(store_url: str, run_id: str, policy: Path, *args: str):
    return CliRunner().invoke(
        app,
        [
            "policy-simulate",
            run_id,
            "--policy",
            str(policy),
            "--store",
            store_url,
            *args,
        ],
    )


def test_policy_simulator_reports_decisions_rules_and_summary(tmp_path: Path) -> None:
    store_url, run_id = _record_run(
        tmp_path,
        [
            {"tool_name": "lookup", "decision": "allow"},
            {"tool_name": "delete", "arguments": {"target": "production"}, "decision": "allow"},
            {"tool_name": "publish", "safety": {"blocked": False, "requires_approval": True}},
        ],
    )
    policy = _write_policy(
        tmp_path,
        '  - if: tool == "lookup"\n    then: allow\n    label: permit-lookup\n'
        '  - if: tool == "delete" and args.target == "production"\n    then: block\n    label: block-delete\n'
        '  - if: tool == "publish"\n    then: require_approval\n    label: review-publish\n',
    )

    result = _run(store_url, run_id, policy, "--json")

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["summary"] == {
        "total_tool_calls": 3,
        "allowed": 1,
        "blocked": 1,
        "approval": 1,
        "changed": 1,
        "uncompared": 0,
    }
    by_tool = {entry["tool_name"]: entry for entry in report["events"]}
    assert by_tool["lookup"]["simulated_decision"] == "allow"
    assert by_tool["lookup"]["matched_rule"] == "permit-lookup"
    assert by_tool["lookup"]["changed"] is False
    assert by_tool["delete"]["simulated_decision"] == "block"
    assert by_tool["delete"]["matched_rule"] == "block-delete"
    assert by_tool["delete"]["changed"] is True
    assert by_tool["publish"]["simulated_decision"] == "approval"
    assert by_tool["publish"]["matched_rule"] == "review-publish"
    assert by_tool["publish"]["changed"] is False

    human = _run(store_url, run_id, policy)
    assert human.exit_code == 0, human.output
    assert "3 tool calls" in human.output and "block-delete" in human.output


def test_policy_simulator_handles_missing_original_decision(tmp_path: Path) -> None:
    store_url, run_id = _record_run(tmp_path, [{"tool_name": "lookup"}])
    policy = _write_policy(tmp_path, '  - if: tool == "lookup"\n    then: allow\n')

    result = _run(store_url, run_id, policy, "--json")

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["events"][0]["original_decision"] is None
    assert report["events"][0]["changed"] is None
    assert report["summary"]["uncompared"] == 1
    assert report["summary"]["changed"] == 0


def test_policy_simulator_uses_recorded_risk_and_confidence(tmp_path: Path) -> None:
    store_url, run_id = _record_run(
        tmp_path,
        [
            {
                "tool_name": "deploy",
                "safety": {"risk_level": "high", "risk_score": 0.9},
                "confidence": {"overall_score": 0.3},
                "decision": "allow",
            }
        ],
    )
    policy = _write_policy(
        tmp_path,
        "  - if: risk > 0.8 and confidence < 0.5\n    then: block\n    label: high-risk-deploy\n",
    )

    result = _run(store_url, run_id, policy, "--json")

    assert result.exit_code == 0, result.output
    event = json.loads(result.output)["events"][0]
    assert event["simulated_decision"] == "block"
    assert event["matched_rule"] == "high-risk-deploy"


def test_policy_simulator_handles_a_run_without_tool_calls(tmp_path: Path) -> None:
    store_url, run_id = _record_run(tmp_path, [])
    policy = _write_policy(tmp_path, '  - if: tool == "anything"\n    then: block\n')

    result = _run(store_url, run_id, policy, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "run_id": run_id,
        "summary": {
            "total_tool_calls": 0,
            "allowed": 0,
            "blocked": 0,
            "approval": 0,
            "changed": 0,
            "uncompared": 0,
        },
        "events": [],
    }


@pytest.mark.parametrize(
    ("policy_contents", "expected_message"),
    [
        (None, "does not exist"),
        ("rules: [not valid", "invalid policy"),
        ("unexpected: true\n", "Invalid safety policy"),
    ],
)
def test_policy_simulator_rejects_missing_or_invalid_policy(
    tmp_path: Path, policy_contents: str | None, expected_message: str
) -> None:
    store_url, run_id = _record_run(tmp_path, [{"tool_name": "lookup"}])
    policy = tmp_path / "missing.yml"
    if policy_contents is not None:
        policy.write_text(policy_contents, encoding="utf-8")

    result = _run(store_url, run_id, policy)

    assert result.exit_code != 0
    assert expected_message.lower() in result.output.lower()


def test_policy_simulator_leaves_evidence_unchanged(tmp_path: Path) -> None:
    store_url, run_id = _record_run(
        tmp_path,
        [{"tool_name": "delete", "arguments": {"target": "sample"}, "decision": "allow"}],
    )
    policy = _write_policy(tmp_path, '  - if: tool == "delete"\n    then: block\n')
    before_ws = Workspace(Engine(store_url), process=False)
    before = {
        "observations": [obs.to_dict() for obs in before_ws.store.observations("default")],
        "events": before_ws.events(run_id),
    }
    before_ws.store.close()

    result = _run(store_url, run_id, policy, "--json")

    assert result.exit_code == 0, result.output
    after_ws = Workspace(Engine(store_url), process=False)
    after = {
        "observations": [obs.to_dict() for obs in after_ws.store.observations("default")],
        "events": after_ws.events(run_id),
    }
    after_ws.store.close()
    assert after == before


def test_policy_simulator_scopes_run_lookup_to_tenant(tmp_path: Path) -> None:
    store_url, run_id = _record_run(
        tmp_path,
        [{"tool_name": "lookup"}],
        tenant="acme",
    )
    policy = _write_policy(tmp_path, '  - if: tool == "lookup"\n    then: block\n')

    result = _run(store_url, run_id, policy, "--tenant", "acme", "--json")
    hidden = _run(store_url, run_id, policy, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["summary"]["blocked"] == 1
    assert hidden.exit_code != 0
