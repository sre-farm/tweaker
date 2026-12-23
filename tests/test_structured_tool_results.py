import json
from types import SimpleNamespace

import pytest

from tweaker.db import session_scope
from tweaker.models import SeerRun
from tweaker.seer import agent_loop, engine
from tweaker.seer.rpc import SentryRPCClient
from tweaker.services.llm.base import ToolCall, ToolTurn


@pytest.mark.parametrize(
    ("artifact_size", "keeps_structure"),
    [
        pytest.param(16, True, id="small"),
        pytest.param(agent_loop.MAX_TOOL_RESULT_CHARS // 2, False, id="combined-budget"),
        pytest.param(agent_loop.MAX_TOOL_RESULT_CHARS * 2, False, id="oversized"),
    ],
)
def test_persisted_structured_tool_results_respect_budget(
    client, monkeypatch, artifact_size, keeps_structure
):
    structured = {"artifacts": [{"key": "owner", "data": "x" * artifact_size}]}
    turns = iter(
        [
            ToolTurn(
                content="", tool_calls=[ToolCall(id="owner-1", name="lookup_owner", arguments={})]
            ),
            ToolTurn(content="Done."),
        ]
    )
    provider = SimpleNamespace(name="test", complete_with_tools=lambda **kwargs: next(turns))
    monkeypatch.setattr(agent_loop, "get_provider", lambda: provider)
    monkeypatch.setattr(
        SentryRPCClient,
        "call",
        lambda self, method, args: (
            {"content": "Checkout team", "structuredContent": structured}
            if method == "call_custom_tool"
            else None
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
        tool_block = next(item for item in stored.blocks if item["message"]["role"] == "tool_use")
        result = tool_block["tool_results"][0]

    assert result["tool_call_id"] == "owner-1"
    assert "Checkout team" in result["content"]
    size = len(result["content"])
    if keeps_structure:
        assert result["structuredContent"] == structured
        size += len(json.dumps(result["structuredContent"]))
    else:
        assert "structuredContent" not in result
    assert size <= agent_loop.MAX_TOOL_RESULT_CHARS
    if artifact_size > agent_loop.MAX_TOOL_RESULT_CHARS:
        assert result["content"].endswith("… [truncated]")
