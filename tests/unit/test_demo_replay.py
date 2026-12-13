"""The demonstration preserves the recorded responses of each MAS role in order."""

import json

import pytest

from scripts.replay_demo import build_replay


def test_build_replay_filters_and_preserves_responses(tmp_path):
    trace = tmp_path / "trace.jsonl"
    tool = {"tool_calls": [{"name": "get_test", "arguments": '{"name":"01"}'}]}
    diagnosis = {"content": "The loop excludes the endpoint."}
    events = [
        ("abc223_d", "mas_sequential", "task_start", {}),
        ("abc223_a", "mas_sequential", "llm_call", {"content": "Other task"}),
        ("abc223_d", "workflow", "llm_call", {"content": "Other solver"}),
        ("abc223_d", "mas_sequential", "llm_call", tool),
        ("abc223_d", "mas_sequential", "tool_call", {"content": "Tool output"}),
        ("abc223_d", "mas_sequential", "llm_call", diagnosis),
    ]
    trace.write_text(
        "".join(
            json.dumps({"task_id": task, "solver": solver, "event": event, "result": result}) + "\n"
            for task, solver, event, result in events
        ),
        encoding="utf-8",
    )

    assert build_replay(trace, "abc223_d") == {"mas_sequential": {"abc223_d": [tool, diagnosis]}}
    with pytest.raises(ValueError, match="No recorded MAS responses"):
        build_replay(trace, "unknown")
