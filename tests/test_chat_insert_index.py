from types import SimpleNamespace

import pytest

from tweaker.db import session_scope
from tweaker.models import SeerRun
from tweaker.seer import agent_loop, engine
from tweaker.seer.rpc import SentryRPCClient
from tweaker.seer.state import block
from tweaker.services.llm.base import StructuredResult, ToolTurn, Usage
from tweaker.services.llm.schema import AskAnswer


@pytest.mark.parametrize("with_tools", [True, False], ids=["agent", "fallback"])
@pytest.mark.parametrize("insert_index", [0, 3, 6], ids=["first-turn", "later-turn", "append"])
def test_chat_replaces_transcript_at_insert_index(client, monkeypatch, with_tools, insert_index):
    prefix = [
        block(step="chat", role="user", content="Keep this question"),
        block(step="chat", role="tool_use", content="Prior tool output"),
        block(step="chat", content="Keep this reply"),
    ]
    old_tail = [
        block(step="chat", role="user", content="Superseded question"),
        block(step="chat", content="Superseded reply"),
        block(step="chat", role="user", content="Superseded follow-up"),
    ]
    original = prefix + old_tail
    prompts = []

    def complete_with_tools(*, messages, **kwargs):
        prompts.extend(message["content"] for message in messages)
        return ToolTurn(content="New reply")

    def complete_structured(*, prompt, **kwargs):
        prompts.append(prompt)
        return StructuredResult(AskAnswer(answer="New reply"), Usage())

    provider = SimpleNamespace(
        name="test",
        complete_with_tools=complete_with_tools,
        complete_structured=complete_structured,
    )
    monkeypatch.setattr(engine.get_settings(), "agent_tool_loop", with_tools)
    monkeypatch.setattr(engine, "get_provider", lambda: provider)
    monkeypatch.setattr(agent_loop, "get_provider", lambda: provider)
    monkeypatch.setattr(SentryRPCClient, "call", lambda *args, **kwargs: None)

    with session_scope() as session:
        run = SeerRun(
            org_id=4242,
            kind="explorer",
            status="completed",
            blocks=original,
            run_metadata={"pending_user_input": {"data": {"question": "Old follow-up"}}},
            payload={"query": "New question", "insert_index": insert_index},
        )
        session.add(run)
        session.flush()
        run_id = run.id

    engine.execute_chat_run(run_id)

    with session_scope() as session:
        stored = session.get(SeerRun, run_id)
        assert stored.status == "completed"
        assert stored.blocks[:insert_index] == original[:insert_index]
        assert [
            (item["message"]["role"], item["message"]["content"])
            for item in stored.blocks[insert_index:]
        ] == [
            ("user", "New question"),
            ("assistant", "New reply"),
        ]
        assert stored.payload.get("insert_index") is None
        if insert_index < len(original):
            assert stored.run_metadata.get("pending_user_input") is None

    prompt = "\n".join(prompts)
    assert "New question" in prompt
    assert ("Keep this question" in prompt) == (insert_index > 0)
    assert ("Superseded reply" in prompt) == (insert_index == len(original))
    assert "Prior tool output" not in prompt
    if insert_index < len(original):
        assert "Old follow-up" not in prompt
