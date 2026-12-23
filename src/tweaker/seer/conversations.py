"""Sentry Harness v2 chat adapter over Explorer's persisted blocks and worker."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import string
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import AliasChoices, BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, load_only

from ..db import session_scope
from ..models import SeerChatTurn, SeerRun
from ..services.usage import check_quota
from .assisted import translate_query
from .auth import SeerContext, authenticate
from .engine import execute_chat_run
from .state import append_block
from .state import block as chat_block
from .wire import ChatRequest

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/agents/{agent}")
BASE = "/conversations/"
ITEM = BASE + "{conversation_id}/"


class TextPart(BaseModel):
    type: Literal["text"]
    text: str


class Message(BaseModel):
    content: list[TextPart] = Field(min_length=1)


class Parameters(BaseModel):
    strategy: str = "Traces"
    project_ids: list[int] = Field(
        default_factory=list, validation_alias=AliasChoices("projectIds", "project_ids")
    )
    stats_period: str = Field("14d", validation_alias=AliasChoices("statsPeriod", "stats_period"))


class Create(BaseModel):
    parameters: Parameters = Field(default_factory=Parameters)
    message: Message
    title: str | None = None


@dataclass(frozen=True)
class Viewer:
    org_id: int
    user_id: int
    viewer_header: str | None
    agent: str

    @property
    def kind(self) -> str:
        return "harness_" + self.agent

    def runs(self, mine: bool = False):
        stmt = select(SeerRun).where(SeerRun.org_id == self.org_id, SeerRun.kind == self.kind)
        if mine or self.agent == "assisted_query":
            stmt = stmt.where(SeerRun.run_metadata["owner_user_id"].as_integer() == self.user_id)
        return stmt


def viewer(agent: str, auth: SeerContext = Depends(authenticate)) -> Viewer:
    if agent not in {"chat", "assisted_query"}:
        raise HTTPException(404, "Unknown agent")
    if not auth.org_id or not auth.user_id:
        raise HTTPException(403, "A user viewer context is required")
    return Viewer(auth.org_id, auth.user_id, auth.viewer_header, agent)


def key(idempotency_key: str = Header("", max_length=255)) -> str:
    if not idempotency_key.strip():
        raise HTTPException(400, "The Idempotency-Key header is required.")
    return idempotency_key


def _lock(session: Session) -> None:
    # SQLite ignores SELECT FOR UPDATE. Serialize short queue changes only.
    if session.get_bind().dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))


def _find(session: Session, auth: Viewer, cid: str, *, lock: bool = False) -> SeerRun:
    stmt = auth.runs().where(SeerRun.uuid == cid)
    run = session.scalar(stmt.with_for_update() if lock else stmt)
    if not run:
        raise HTTPException(404, "Conversation not found")
    return run


def _timestamp(value: datetime) -> str:
    # SQLite drops the timezone on persisted UTC timestamps.
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def _conversation(run: SeerRun) -> dict:
    return {
        "id": run.uuid,
        "title": run.title,
        "agent": run.kind.removeprefix("harness_"),
        "dateCreated": _timestamp(run.created_at),
        "dateUpdated": _timestamp(run.updated_at),
    }


def _message(turn: SeerChatTurn) -> dict:
    return {
        "id": f"msg_{turn.id}",
        "role": "user",
        "dateCreated": _timestamp(turn.created_at),
        "status": "queued" if turn.status == "queued" else "stored",
        "actor": {"type": "user", "actorId": turn.user_id},
        "content": [{"type": "text", "text": turn.query}],
    }


def _blocks(blocks: list[dict]) -> list[dict]:
    messages = []
    for block in blocks:
        message = block["message"]
        if message["role"] == "user":
            continue
        base = {"id": block["id"], "dateCreated": block["timestamp"], "status": "stored"}
        parts: list[dict] = []
        if message.get("content"):
            parts.append({"type": "text", "text": message["content"]})
        for call in message.get("tool_calls") or []:
            args = call.get("args") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            parts.append(
                {"type": "tool_call", "id": call["id"], "name": call["function"], "arguments": args}
            )
        if parts:
            messages.append({**base, "role": "assistant", "content": parts})
        results = [
            {
                "type": "tool_result",
                "structuredContent": result.get("structuredContent"),
                "toolCallId": result["tool_call_id"],
                "toolName": result.get("tool_call_function", ""),
                "text": result.get("content", ""),
                "outcome": "failed" if result.get("is_error") else "success",
            }
            for result in block.get("tool_results") or []
        ]
        if results:
            messages.append(
                {**base, "id": block["id"] + "_tools", "role": "tool", "content": results}
            )
    return messages


def _page(name: str, items: list[dict], limit: int, before: str | None, after: str | None) -> dict:
    if before and after:
        raise HTTPException(422, "Specify one cursor")
    ids = [item["id"] for item in items]
    try:
        start = ids.index(after) + 1 if after is not None else 0
        end = ids.index(before) if before is not None else len(items)
    except ValueError:
        raise HTTPException(422, "Invalid cursor") from None
    if before is not None or (name == "messages" and after is None):
        start = max(0, end - limit)
    else:
        end = min(end, start + limit)
    page = items[start:end]
    return {
        name: page,
        "pageInfo": {
            "startCursor": page[0]["id"] if page else None,
            "endCursor": page[-1]["id"] if page else None,
            "hasPreviousPage": start > 0,
            "hasNextPage": end < len(items),
        },
    }


@router.get("/")
def details(auth: Viewer = Depends(viewer)) -> dict:
    return {"name": auth.agent, "billingFeature": auth.agent}


@router.get(BASE)
def conversations(
    auth: Viewer = Depends(viewer),
    mine: bool = False,
    limit: int = Query(50, ge=1, le=200),
    before: str | None = None,
    after: str | None = None,
) -> dict:
    with session_scope() as session:
        stmt = auth.runs(mine)
        runs = session.scalars(
            stmt.order_by(SeerRun.id.desc()).options(
                load_only(SeerRun.uuid, SeerRun.title, SeerRun.created_at, SeerRun.updated_at)
            )
        )
        return _page("conversations", [_conversation(run) for run in runs], limit, before, after)


@router.get(ITEM)
def conversation(conversation_id: str, auth: Viewer = Depends(viewer)) -> dict:
    with session_scope() as session:
        return _conversation(_find(session, auth, conversation_id))


@router.get(ITEM + "messages/")
def messages(
    conversation_id: str,
    auth: Viewer = Depends(viewer),
    limit: int = Query(200, ge=1, le=200),
    before: str | None = None,
    after: str | None = None,
) -> dict:
    with session_scope() as session:
        run = _find(session, auth, conversation_id)
        turns = session.scalars(
            select(SeerChatTurn)
            .where(SeerChatTurn.run_id == run.id, SeerChatTurn.status != "cancel_request")
            .order_by(SeerChatTurn.id)
        )
        stored, queued, events = [], [], []
        for turn in turns:
            events = []
            if turn.status == "queued":
                queued.append(_message(turn))
                continue
            stored.append(_message(turn))
            if turn.status == "running":
                stored.extend(_blocks(run.blocks[turn.start :]))
                continue
            if turn.status == "completed":
                stored.extend(_blocks(run.blocks[turn.start : turn.end]))
            event = {
                "id": f"event_{turn.id}",
                "type": "run_cancelled" if turn.status == "cancelling" else "run_" + turn.status,
            }
            if turn.status == "failed":
                event["errorCode"] = "execution_error"
            events.append(event)
        return {
            **_page("messages", stored, limit, before, after),
            "queuedMessages": queued,
            "events": events,
        }


def _enqueue(
    auth: Viewer,
    cid: str | None,
    token: str,
    message: Message | None,
    title: str | None = None,
    parameters: Parameters | None = None,
) -> tuple[dict, int | None]:
    query = "\n\n".join(part.text for part in message.content) if message else ""
    if message and not query.strip():
        raise HTTPException(422, "Message text is required")
    digest = hashlib.sha256(
        json.dumps([auth.org_id, auth.user_id, auth.agent, cid, bool(message), token]).encode()
    ).hexdigest()
    lookup = select(SeerChatTurn).where(SeerChatTurn.request_key == digest)
    with session_scope() as session:
        _lock(session)
        run = _find(session, auth, cid, lock=True) if cid else None
        turn = session.scalar(lookup)
        if not turn:
            if message:
                allowed, reason = check_quota(str(auth.org_id))
                if not allowed:
                    raise HTTPException(402, reason or "Usage budget exhausted")
            if not run:
                uid = "conv_" + "".join(
                    secrets.choice(string.ascii_letters + string.digits) for _ in range(16)
                )
                run = SeerRun(
                    uuid=uid,
                    kind=auth.kind,
                    org_id=auth.org_id,
                    title=(title or query)[:255],
                    referrer="seer.harness",
                    run_metadata={
                        "owner_user_id": auth.user_id,
                        "parameters": parameters.model_dump() if parameters else {},
                    },
                )
                session.add(run)
                session.flush()
            turn = SeerChatTurn(
                run_id=run.id,
                request_key=digest,
                user_id=auth.user_id,
                query=query,
                viewer=auth.viewer_header if message else None,
                status="queued" if message else "cancel_request",
            )
            session.add(turn)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                turn = session.scalar(lookup)
                if not turn:
                    raise
            else:
                if not message:
                    for pending in session.scalars(
                        select(SeerChatTurn).where(
                            SeerChatTurn.run_id == run.id,
                            SeerChatTurn.status.in_(["queued", "running"]),
                        )
                    ):
                        pending.status = (
                            "cancelling" if pending.status == "running" else "cancelled"
                        )
                        pending.viewer = None
        if query != turn.query:
            raise HTTPException(409, "Idempotency key already used for another message")
        if not message:
            return {}, None
        result = {"message": {**_message(turn), "status": "queued"}}
        if not cid:
            original = session.get(SeerRun, turn.run_id)
            if original.title != (title or query)[:255] or original.run_metadata["parameters"] != (
                parameters.model_dump() if parameters else {}
            ):
                raise HTTPException(409, "Idempotency key already used for another conversation")
            result["conversation"] = _conversation(original)
            result["conversation"]["dateUpdated"] = result["conversation"]["dateCreated"]
        return result, turn.run_id if turn.status == "queued" else None


async def _send(
    auth: Viewer,
    cid: str | None,
    token: str,
    message: Message,
    title: str | None = None,
    parameters: Parameters | None = None,
) -> dict:
    from .endpoints import _schedule

    result, run_id = _enqueue(auth, cid, token, message, title, parameters)
    if run_id is not None:
        await _schedule("execute_conversation_job", run_id)
    return result


@router.post(BASE, status_code=201)
async def create(
    payload: Create, auth: Viewer = Depends(viewer), token: str = Depends(key)
) -> dict:
    return await _send(auth, None, token, payload.message, payload.title, payload.parameters)


@router.post(ITEM + "messages/", status_code=202)
async def send(
    conversation_id: str,
    payload: Message,
    auth: Viewer = Depends(viewer),
    token: str = Depends(key),
) -> dict:
    return await _send(auth, conversation_id, token, payload)


@router.post(ITEM + "cancel/", status_code=202)
def cancel(conversation_id: str, auth: Viewer = Depends(viewer), token: str = Depends(key)) -> dict:
    return _enqueue(auth, conversation_id, token, None)[0]


def _answer_query(run_id: int, question: str, parameters: dict) -> None:
    # Ask Seer applies the translated filter in the current search view. Never
    # broaden its project scope or fetch data on behalf of the search bar.
    translated = translate_query(question, parameters["strategy"])
    item = {
        "query": translated["query"],
        "mode": "samples",
        "group_by": [],
        "sort": "",
        "start": None,
        "end": None,
        "stats_period": parameters["stats_period"],
    }
    result = {"responses": [item], "unsupported_reason": None}
    with session_scope() as session:
        run = session.get(SeerRun, run_id)
        if run is None:
            return
        append_block(
            run,
            chat_block(
                step="chat",
                role="tool_use",
                content="",
                tool_results=[
                    {
                        "tool_call_id": secrets.token_hex(12),
                        "tool_call_function": "assisted_query",
                        "content": item["query"],
                        "structuredContent": {"assisted_query_result": result},
                    }
                ],
            ),
        )
        run.status = "completed"


def execute_conversation(run_id: int) -> None:
    while True:
        with session_scope() as session:
            _lock(session)
            run = session.get(SeerRun, run_id, with_for_update=True)
            if not run or run.kind not in {"harness_chat", "harness_assisted_query"}:
                return
            turn = session.scalar(
                select(SeerChatTurn)
                .where(
                    SeerChatTurn.run_id == run_id,
                    SeerChatTurn.status.in_(["queued", "running", "cancelling"]),
                )
                .order_by(SeerChatTurn.id)
            )
            if not turn or turn.status != "queued":
                return
            turn_id = turn.id
            turn.status = "running"
            turn.start = len(run.blocks)
            run.viewer_context, turn.viewer = turn.viewer, None
            run.payload = ChatRequest(organization_id=run.org_id, query=turn.query).model_dump()
            run.status = "processing"
        try:
            if run.kind == "harness_assisted_query":
                _answer_query(run_id, turn.query, run.run_metadata["parameters"])
            else:
                execute_chat_run(run_id)
        except Exception:
            logger.exception("Conversation worker failed")
        with session_scope() as session:
            _lock(session)
            run = session.get(SeerRun, run_id, with_for_update=True)
            turn = session.get(SeerChatTurn, turn_id)
            if not run or not turn:
                return
            run.viewer_context = None
            if turn.status == "cancelling":
                turn.status = "cancelled"
                run.blocks = run.blocks[: turn.start]
                run.status = "completed"
            else:
                turn.status = "completed" if run.status == "completed" else "failed"
                if turn.status == "failed":
                    run.status = "error"
                    run.blocks = run.blocks[: turn.start]
            turn.end = len(run.blocks)
