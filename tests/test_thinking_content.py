from types import SimpleNamespace

from anthropic.types import TextBlock, ThinkingBlock

from tweaker.db import session_scope
from tweaker.models import SeerRun
from tweaker.seer import agent_loop, engine
from tweaker.seer.rpc import SentryRPCClient
from tweaker.seer.state import wire_state
from tweaker.services.llm.anthropic_provider import AnthropicProvider
from tweaker.services.llm.base import ToolCall, ToolTurn


def test_anthropic_collects_returned_thinking_blocks(monkeypatch):
    response = SimpleNamespace(
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=3, output_tokens=5),
        content=[
            ThinkingBlock(type="thinking", signature="first", thinking="First thought. "),
            ThinkingBlock(type="thinking", signature="second", thinking="Second thought."),
            TextBlock(type="text", text="Answer"),
        ],
    )
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kwargs: response))
    monkeypatch.setattr(AnthropicProvider, "_get_client", lambda self: client)

    provider = AnthropicProvider(api_key="test", model="claude-sonnet-4-6")
    turn = provider.complete_with_tools(system="Test", messages=[], tools=[])

    assert turn.content == "Answer"
    assert turn.thinking_content == "First thought. Second thought."
    assert [item["signature"] for item in turn.raw_content[:2]] == ["first", "second"]


def test_agent_chat_stores_thinking_for_tool_call_and_final_answer(client, monkeypatch):
    turns = iter(
        [
            ToolTurn(
                content="",
                thinking_content="Check the checkout team.",
                tool_calls=[
                    ToolCall(id="owner-1", name="lookup_owner", arguments={"team": "checkout"})
                ],
            ),
            ToolTurn(content="The checkout team owns it.", thinking_content="Owner confirmed."),
        ]
    )
    provider = SimpleNamespace(name="test", complete_with_tools=lambda **kwargs: next(turns))
    monkeypatch.setattr(agent_loop, "get_provider", lambda: provider)
    monkeypatch.setattr(
        SentryRPCClient,
        "call",
        lambda self, method, args: (
            {"content": "Checkout team"} if method == "call_custom_tool" else None
        ),
    )

    with session_scope() as session:
        run = SeerRun(
            org_id=4242,
            kind="explorer",
            payload={
                "query": "Who owns checkout?",
                "custom_tools": [
                    {
                        "name": "lookup_owner",
                        "module_path": "sentry.custom.OwnerLookup",
                        "description": "Look up a team owner",
                        "param_schema": {"type": "object", "properties": {}},
                    }
                ],
            },
        )
        session.add(run)
        session.flush()
        run_id = run.id

    engine._execute_agent_chat(run_id)

    with session_scope() as session:
        stored = session.get(SeerRun, run_id)
        assert stored.status == "completed"
        messages = [item["message"] for item in wire_state(stored)["session"]["blocks"]]

    assert "thinking_content" not in messages[0]
    assistant_messages = [message for message in messages if message["role"] == "assistant"]
    assert [message["thinking_content"] for message in assistant_messages] == [
        "Check the checkout team.",
        "Owner confirmed.",
    ]
    assert assistant_messages[-1]["content"] == "The checkout team owns it."
