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
@pytest.mark.parametrize(
    "insert_index", [0, 3, 6, None], ids=["first-turn", "later-turn", "append", "no-index"]
)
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
    kept_count = len(original) if insert_index is None else insert_index
    expected_history = [
        {"role": message["role"], "content": message["content"]}
        for item in original[:kept_count]
        if (message := item["message"])["role"] in {"user", "assistant"}
    ]
    payload: dict[str, str | int] = {"query": "New question"}
    if insert_index is not None:
        payload["insert_index"] = insert_index
    prompts = []
    tool_messages = []

    def complete_with_tools(*, messages, **kwargs):
        tool_messages.extend(messages)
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
            payload=payload,
        )
        session.add(run)
        session.flush()
        run_id = run.id

    engine.execute_chat_run(run_id)

    with session_scope() as session:
        stored = session.get(SeerRun, run_id)
        assert stored.status == "completed"
        assert stored.blocks[:kept_count] == original[:kept_count]
        assert [
            (item["message"]["role"], item["message"]["content"])
            for item in stored.blocks[kept_count:]
        ] == [
            ("user", "New question"),
            ("assistant", "New reply"),
        ]
        assert stored.payload.get("insert_index") is None
        if kept_count < len(original):
            assert stored.run_metadata.get("pending_user_input") is None

    prompt = "\n".join(prompts)
    assert "New question" in prompt
    if kept_count < len(original):
        assert "Old follow-up" not in prompt

    if with_tools:
        assert tool_messages[:-1] == expected_history
        assert tool_messages[-1]["role"] == "user"
    else:
        history = prompt.split("<conversation>\n", 1)[1].split("\n</conversation>", 1)[0]
        assert history.splitlines() == (
            [f"{message['role']}: {message['content']}" for message in expected_history]
            or ["(new conversation)"]
        )
