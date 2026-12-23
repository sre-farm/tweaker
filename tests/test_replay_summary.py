from __future__ import annotations

import time

from test_seer_compat import ORG_ID, _signed
from tweaker.seer import replay_summary
from tweaker.services.llm.base import StructuredResult, Usage


def test_replay_summary_lifecycle(client, monkeypatch):
    route = "/v1/automation/summarize/replay/breadcrumbs/"
    replay = {"organization_id": ORG_ID, "project_id": 6, "replay_id": "a" * 32}

    def post(action, payload):
        body, headers = _signed(payload)
        return client.post(route + action, content=body, headers=headers)

    class Provider:
        name = "test"
        model = "test"

        def complete_structured(self, **kwargs):
            assert "User navigated to" in kwargs["prompt"]
            return StructuredResult(
                replay_summary.Summary(
                    title="Checkout", summary="Opened checkout.", time_ranges=[]
                ),
                Usage(),
            )

    def get_logs(self, project_id, replay_id, num_segments):
        assert (project_id, replay_id, num_segments) == (6, "a" * 32, 2)
        return {"logs": ["User navigated to: /checkout at 1700000000000"]}

    monkeypatch.setattr(replay_summary.SentryRPCClient, "get_replay_summary_logs", get_logs)
    monkeypatch.setattr(replay_summary, "get_provider", Provider)

    assert client.post(route + "state", json=replay).status_code == 401
    assert post("state", {**replay, "organization_id": ORG_ID + 1}).status_code == 403
    assert post("state", replay).json() == {
        "status": "not_started",
        "created_at": None,
        "num_segments": None,
        "data": None,
    }
    start = post("start", {**replay, "num_segments": 2})
    assert start.status_code == 200
    assert start.json() == {}
    deadline = time.monotonic() + 5
    while (state := post("state", replay).json())["status"] == "processing":
        assert time.monotonic() < deadline
        time.sleep(0.03)
    assert state["status"] == "completed"
    assert state["num_segments"] == 2
    assert state["data"]["summary"] == "Opened checkout."
    assert post("state", {**replay, "project_id": 7}).json()["status"] == "not_started"
    assert (
        post(
            "delete", {"organization_id": ORG_ID, "project_id": 6, "replay_ids": ["a" * 32]}
        ).status_code
        == 204
    )
    assert post("state", replay).json()["status"] == "not_started"


def test_superseded_replay_summary_cannot_overwrite_newer_state(client):
    replay = {"organization_id": ORG_ID, "project_id": 6, "replay_id": "b" * 32, "num_segments": 1}
    older = replay_summary.start_summary(replay_summary.ReplayStartRequest(**replay))
    assert older is not None
    assert replay_summary.start_summary(replay_summary.ReplayStartRequest(**replay)) is None
    replay["num_segments"] = 2
    newer = replay_summary.start_summary(replay_summary.ReplayStartRequest(**replay))
    assert newer is not None and newer != older
    replay_summary.finish_summary(older, "completed", {"summary": "out of date"})
    assert (
        replay_summary.get_state(replay_summary.ReplayStateRequest(**replay))["status"]
        == "processing"
    )
    replay_summary.finish_summary(newer, "error")
    assert (
        replay_summary.get_state(replay_summary.ReplayStateRequest(**replay))["status"] == "error"
    )


def test_replay_logs_prefer_internal_sentry_rpc(monkeypatch):
    import httpx

    paths = []

    def post(url, **kwargs):
        path = httpx.URL(url).path
        paths.append(path)
        if path.startswith("/api/0/internal/"):
            return httpx.Response(404)
        return httpx.Response(200, json={"logs": ["test"]})

    with replay_summary.SentryRPCClient(base_url="https://sentry.test") as rpc:
        monkeypatch.setattr(rpc._client, "post", post)
        assert rpc.get_replay_summary_logs(6, "a" * 32, 1) == {"logs": ["test"]}
    assert paths == [
        "/api/0/internal/seer-rpc/get_replay_summary_logs/",
        "/api/0/seer-rpc/get_replay_summary_logs/",
    ]
