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


def _editing_role(actions, *, max_calls=None, tokens=50_000):
    from types import SimpleNamespace

    from debugmas.contracts.repository import PatchSnapshot, ToolResult

    def apply_patch(diff):
        space.diff = diff
        return ToolResult(True, "edited", "ok")

    def snapshot():
        if not space.diff:
            raise ValueError("empty")
        return PatchSnapshot(space.diff, space.diff, "", 0)

    space = SimpleNamespace(apply_patch=apply_patch, submit=snapshot, diff="")
    model = FakeLLM(actions)
    runtime = Runtime(model, Budget(tokens, 20, 60), null_tracer())
    return runtime.run(
        role="author",
        prompt="Repair.",
        instruction="Fix.",
        workspace=space,
        tools=("apply_patch", "submit"),
        max_calls=max_calls or len(actions),
    )


def _edit(text):
    return {"tool_calls": [{"name": "apply_patch", "arguments": {"diff": text}}]}


def test_limit_recovers_only_the_last_nonempty_edit():
    import json

    result = _editing_role([_edit("first"), _edit("second")])
    assert result.status == "call_limit"
    assert [(p.diff, p.step) for p in result.submissions] == [("second", 2)]
    remaining = json.loads(result.history[-1]["content"])["remaining"]
    assert remaining["episode_calls"] == 18
    assert remaining["role_calls"] == 0
    assert remaining["available_tokens"] == 49700
    assert not _editing_role([_edit("first"), _edit("")]).submissions
    assert not _editing_role([_edit("first"), {"content": "abandon"}]).submissions


def test_recovery_respects_an_explicit_submission_and_model_failures():
    result = _editing_role(
        [_edit("first"), {"tool_calls": [{"name": "submit"}]}, _edit("unfinished")]
    )
    assert [p.diff for p in result.submissions] == ["first"]
    assert not _editing_role([_edit("first"), {"error": "unavailable"}]).submissions


def test_token_limit_recovers_a_completed_edit():
    action = {**_edit("first"), "usage": {"input": 49900, "output": 100}}
    result = _editing_role([action], max_calls=4)
    assert result.status == "budget_limit"
    assert [p.diff for p in result.submissions] == ["first"]


def test_warn_after_six_different_reads_without_an_edit():
    import json
    from types import SimpleNamespace

    from debugmas.contracts.repository import ToolResult

    calls = [
        {"tool_calls": [{"name": "read_file", "arguments": {"path": str(i)}}]} for i in range(6)
    ]
    result = Runtime(FakeLLM(calls), Budget(50_000, 20, 60), null_tracer()).run(
        role="author",
        prompt="Repair.",
        instruction="Fix.",
        workspace=SimpleNamespace(read_file=lambda path: ToolResult(True, path, "ok")),
        tools=("read_file", "replace_text"),
        max_calls=10,
    )
    observations = [json.loads(m["content"]) for m in result.history if m["role"] == "tool"]
    assert ["feedback" in r for r in observations] == [False] * 5 + [True]


def test_reminder_follows_all_tool_replies_without_an_extra_call():
    from types import SimpleNamespace

    from debugmas.contracts.repository import ToolResult

    call = {"name": "read_file", "arguments": {"path": "pkg.py"}}
    chat = FakeLLM([{"tool_calls": [call] * 4}, {"content": "done"}])
    runtime = Runtime(chat, Budget(50000, 2, 60), null_tracer())
    result = runtime.run(
        role="reviewer",
        prompt="Review.",
        instruction="Check.",
        tools=("read_file",),
        workspace=SimpleNamespace(read_file=lambda path: ToolResult(True, path, "ok")),
        max_calls=2,
    )
    assert result.usage.calls == 2
    messages = chat.calls[-1]["messages"]
    assert [m["role"] for m in messages[-5:]] == ["tool"] * 4 + ["user"]
    assert "repeated observations" in messages[-1]["content"]
