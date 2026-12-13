from debugmas.experiment.tracing import null_tracer
from debugmas.llm.fake import FakeLLM
from debugmas.runtime.agent import Runtime
from debugmas.runtime.budget import Budget


def test_repeated_reproducer_feedback_resets_after_edit():
    import json
    from types import SimpleNamespace

    from debugmas.contracts.repository import ToolResult

    check = {"tool_calls": [{"name": "run_reproducer", "arguments": {"code": "check()"}}]}
    edit = {"tool_calls": [{"name": "apply_patch", "arguments": {"diff": "fix"}}]}
    model = FakeLLM([check, check, check, edit, check])
    workspace = SimpleNamespace(
        run_reproducer=lambda code: ToolResult(True, "same", "ok"),
        apply_patch=lambda diff: ToolResult(True, "edited", "ok"),
    )
    result = Runtime(model, Budget(100000, 5, 60), null_tracer()).run(
        role="developer",
        prompt="Repair.",
        instruction="Fix.",
        workspace=workspace,
        tools=("run_reproducer", "apply_patch"),
        max_calls=5,
    )
    results = [json.loads(m["content"]) for m in result.history if m["role"] == "tool"]
    assert ["feedback" in r for r in results] == [False, False, True, False, False]


def test_roles_share_budget_and_cannot_call_unlisted_tools():
    budget = Budget(10_000, 2, 60)
    model = FakeLLM(
        [
            {"tool_calls": [{"name": "apply_patch", "arguments": {"diff": "forbidden"}}]},
            {"content": "Finished."},
        ]
    )
    runtime = Runtime(model, budget, null_tracer())

    first = runtime.run(
        role="reviewer",
        prompt="Review.",
        instruction="Check the patch.",
        workspace=object(),
        tools=(),
        max_calls=1,
    )
    assert first.history[-1]["role"] == "tool"
    assert "unavailable" in first.history[-1]["content"]
    second = runtime.run(
        role="developer",
        prompt="Repair.",
        instruction="Fix the bug.",
        workspace=object(),
        tools=(),
        max_calls=1,
    )
    assert second.content == "Finished."
    assert budget.exhausted()
    assert budget.usage.calls == 2
    assert model.calls[1]["messages"][0]["content"] == "Repair."


def test_preserve_provider_continuation_metadata():
    from types import SimpleNamespace

    from debugmas.llm.client import LLMClient

    client = LLMClient("unit-test", "http://example.invalid", "fake")
    message = SimpleNamespace(
        content=None,
        reasoning_details=[{"id": "test-block"}],
        tool_calls=[{"id": "one", "function": {"name": "search", "arguments": "{}"}}],
    )
    raw = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")])
    parsed = client._parse(raw, 0)
    restored = client._from_cache({"response": parsed.to_cache()})
    assert parsed.assistant_message() == restored.assistant_message()
    assert parsed.assistant_message()["reasoning_details"] == [{"id": "test-block"}]
