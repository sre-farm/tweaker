from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import session_scope
from ..models import CodeIndexEntry, SeerRepositoryIndex
from ..services.code_index import index_stats, index_workspace
from ..services.codebase import RepositoryWorkspace
from .repos import RepoDefinition, RepoManager
from .rpc import SentryRPCClient, SentryRPCError

logger = logging.getLogger(__name__)


def repo_key(repo: RepoDefinition) -> str:
    return f"{repo.provider}:{repo.full_name}"


def _scoped_index_key(org_id: int, key: str) -> str:
    return f"seer-org:{org_id}:{sha256(key.encode()).hexdigest()}"


def read_index_key(session: Session, org_id: int, repo: RepoDefinition) -> str | None:
    key = repo_key(repo)
    state = session.get(SeerRepositoryIndex, (org_id, key))
    if state is None:
        # Legacy rows have no owner. Preserve them for connected organizations.
        return key
    return None if state.offboarded else _scoped_index_key(org_id, key)


def _lock_repo_index(session: Session, org_id: int, key: str, provider: str) -> SeerRepositoryIndex:
    # Serialize indexing and offboarding for this organization and repository.
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else postgres_insert
    statement = insert(SeerRepositoryIndex).values(org_id=org_id, repo_key=key, provider=provider)
    session.execute(statement.on_conflict_do_nothing(index_elements=["org_id", "repo_key"]))
    state = session.get(SeerRepositoryIndex, (org_id, key), with_for_update=True)
    assert state is not None
    return state


def index_seer_workspace(
    org_id: int,
    repo: RepoDefinition,
    workspace: RepositoryWorkspace,
    *,
    full: bool = False,
    reconnect: bool = False,
) -> dict[str, Any]:
    key = repo_key(repo)
    with session_scope() as session:
        state = _lock_repo_index(session, org_id, key, repo.provider)
        if state.offboarded and not reconnect:
            return {"repo_id": key, "indexed": 0, "skipped": 0, "removed": 0}
        state.offboarded = False
        if repo.external_id:
            state.external_id = repo.external_id
        result = index_workspace(
            workspace, _scoped_index_key(org_id, key), full=full, session=session
        )
        result["repo_id"] = key
        return result


def _repo_from_map_key(key: str) -> RepoDefinition | None:
    value = str(key or "").strip()
    if not value:
        return None
    provider = "github"
    if ":" in value and "/" in value.split(":", 1)[1]:
        provider, value = value.split(":", 1)
    if value.count("/") < 1:
        return None
    owner, name = value.rsplit("/", 1)
    if not owner or not name:
        return None
    return RepoDefinition(provider=provider, owner=owner, name=name)


def _demo_repos() -> list[RepoDefinition]:
    try:
        mapping = json.loads(get_settings().repo_map or "{}")
    except json.JSONDecodeError:
        return []
    if not isinstance(mapping, dict):
        return []
    repos: list[RepoDefinition] = []
    seen: set[str] = set()
    for key in mapping:
        repo = _repo_from_map_key(str(key))
        if repo is None or repo_key(repo) in seen:
            continue
        seen.add(repo_key(repo))
        repos.append(repo)
    return repos


def resolve_org_repos(
    org_id: int,
    viewer_context: str | None,
    *,
    project_ids: list[int] | None = None,
) -> list[RepoDefinition]:
    """Resolve the repositories connected to an organization's projects."""
    if get_settings().demo_mode:
        return _demo_repos()
    repos: list[RepoDefinition] = []
    seen: set[str] = set()
    try:
        with SentryRPCClient(viewer_context=viewer_context) as rpc:
            targets = list(project_ids or [])
            if not targets:
                projects = rpc.get_organization_projects(org_id)
                for project in projects.get("projects") or []:
                    if not isinstance(project, dict):
                        continue
                    try:
                        targets.append(int(project.get("id")))
                    except (TypeError, ValueError):
                        continue
            for project_id in targets[:50]:
                preference = rpc.get_project_preferences(org_id, project_id)
                for item in preference.get("repositories") or []:
                    if not isinstance(item, dict):
                        continue
                    repo = RepoDefinition.from_wire(item)
                    key = repo_key(repo)
                    if key not in seen:
                        seen.add(key)
                        repos.append(repo)
    except (SentryRPCError, OSError, ValueError) as exc:
        logger.info("Could not resolve repositories for org %s: %s", org_id, exc)
    return repos


def index_repo_definitions(
    repos: list[RepoDefinition],
    *,
    org_id: int,
    viewer_context: str | None = None,
    full: bool = False,
) -> list[dict[str, Any]]:
    manager = RepoManager(viewer_context=viewer_context)
    results: list[dict[str, Any]] = []
    for repo in repos:
        key = repo_key(repo)
        try:
            workspace = manager.ensure(repo)
            result = index_seer_workspace(org_id, repo, workspace, full=full, reconnect=True)
            result["repo"] = repo.full_name
            result["provider"] = repo.provider
            results.append(result)
        except Exception as exc:
            logger.warning("Could not index %s: %s", key, exc)
            results.append(
                {
                    "repo_id": key,
                    "repo": repo.full_name,
                    "provider": repo.provider,
                    "error": str(exc)[:1000],
                }
            )
    return results


def index_org_repos(
    org_id: int,
    viewer_context: str | None,
    *,
    project_ids: list[int] | None = None,
    repos: list[RepoDefinition] | None = None,
    full: bool = False,
) -> dict[str, Any]:
    targets = repos or resolve_org_repos(org_id, viewer_context, project_ids=project_ids)
    results = index_repo_definitions(
        targets, org_id=org_id, viewer_context=viewer_context, full=full
    )
    return {
        "org_id": org_id,
        "repositories": results,
        "indexed": sum(int(item.get("indexed") or 0) for item in results),
        "failed": sum(1 for item in results if item.get("error")),
    }


def offboarding_repositories(payload: dict[str, Any]) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    candidates: list[dict[str, Any]] = []
    for container in (data, payload):
        repo = container.get("repo") if isinstance(container.get("repo"), dict) else None
        if repo:
            candidates.append(repo)
        for key in ("repos", "repositories"):
            items = container.get(key)
            if isinstance(items, list):
                candidates.extend(item for item in items if isinstance(item, dict))
    if not candidates:
        candidates.extend(
            entry
            for entry in (data, payload)
            if any(key in entry for key in ("owner", "name", "external_id"))
        )
    return candidates


def offboard_repository(payload: dict[str, Any], org_id: int) -> dict[str, Any]:
    """Remove an organization's index and block stale access to shared legacy rows."""
    targets: dict[str, str] = {}
    deleted = 0
    with session_scope() as session:
        for entry in offboarding_repositories(payload):
            provider = str(entry.get("provider") or "").strip()
            owner = str(entry.get("owner") or "").strip()
            name = str(entry.get("name") or "").strip()
            external_id = str(entry.get("external_id") or "").strip()
            if owner and name:
                for item in (provider,) if provider else ("github", "gitlab"):
                    targets[f"{item}:{owner}/{name}"] = item
            if external_id:
                query = select(SeerRepositoryIndex).where(
                    SeerRepositoryIndex.org_id == org_id,
                    SeerRepositoryIndex.external_id == external_id,
                )
                if provider:
                    query = query.where(SeerRepositoryIndex.provider == provider)
                for state in session.scalars(query):
                    targets[state.repo_key] = state.provider

        for key, provider in sorted(targets.items()):
            state = _lock_repo_index(session, org_id, key, provider)
            state.offboarded = True
            result = session.execute(
                delete(CodeIndexEntry).where(
                    CodeIndexEntry.repo_id == _scoped_index_key(org_id, key)
                )
            )
            deleted += int(result.rowcount or 0)

    return {"status": "ok", "deleted": deleted, "repos": sorted(targets)}


def export_org_indexes(
    org_id: int,
    viewer_context: str | None,
    *,
    project_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Export the local code index for the org's connected repositories."""
    repos = resolve_org_repos(org_id, viewer_context, project_ids=project_ids)
    tables: dict[str, Any] = {}
    total_files = 0
    remaining = 3000
    for repo in repos:
        if remaining <= 0:
            break
        key = repo_key(repo)
        with session_scope() as session:
            index_key = read_index_key(session, org_id, repo)
            if index_key is None:
                continue
            rows = list(
                session.scalars(
                    select(CodeIndexEntry)
                    .where(CodeIndexEntry.repo_id == index_key)
                    .order_by(CodeIndexEntry.path)
                    .limit(min(2000, remaining))
                )
            )
            stats = index_stats(session, index_key)
        files = [
            {
                "path": row.path,
                "language": row.language,
                "symbols": (row.symbols or "").split()[:100],
                "line_count": row.line_count,
                "mtime": row.mtime,
                "content": (row.content or "")[:8_000],
            }
            for row in rows
        ]
        total_files += len(files)
        remaining -= len(files)
        tables[key] = {
            "repo_name": repo.full_name,
            "provider": repo.provider,
            "files": files,
            "stats": stats,
        }
    return {
        "org_id": org_id,
        "version": 1,
        "tables": tables,
        "repos": [
            {"repo_id": repo_key(repo), "repo_name": repo.full_name, "provider": repo.provider}
            for repo in repos
        ],
        "file_count": total_files,
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
