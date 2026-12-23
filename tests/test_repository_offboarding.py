from sqlalchemy import select

from test_seer_compat import ORG_ID, _signed
from tweaker.db import session_scope
from tweaker.models import CodeIndexEntry
from tweaker.seer import indexing
from tweaker.seer.repos import RepoDefinition, RepoManager
from tweaker.services.code_index import index_workspace

OTHER_ORG_ID = ORG_ID + 1
REPO = RepoDefinition(provider="github", owner="acme", name="store", external_id="42")
REPO_WIRE = {"provider": "github", "owner": "acme", "name": "store"}


def post_offboarding(client, payload, *, include_viewer=True):
    body, headers = _signed(payload)
    if not include_viewer:
        del headers["X-Viewer-Context"]
    return client.post("/v1/offboarding/repository", content=body, headers=headers)


def seed_legacy_index():
    workspace = RepoManager().ensure(REPO)
    return index_workspace(workspace, indexing.repo_key(REPO), full=True)["indexed"]


def test_offboarding_removes_only_callers_index_for_shared_repo(client):
    for org_id in (ORG_ID, OTHER_ORG_ID):
        assert indexing.index_org_repos(org_id, None, repos=[REPO], full=True)["indexed"] > 0
    other_before = indexing.export_org_indexes(OTHER_ORG_ID, None)
    assert other_before["file_count"] > 0
    response = post_offboarding(
        client, {"data": {"repo": {"provider": "github", "external_id": "42"}}}
    )
    assert response.status_code == 200
    assert response.json()["deleted"] > 0
    assert indexing.export_org_indexes(ORG_ID, None)["file_count"] == 0
    assert indexing.export_org_indexes(OTHER_ORG_ID, None)["tables"] == other_before["tables"]
    second = post_offboarding(client, {"repo": REPO_WIRE})
    assert second.json()["deleted"] == 0

    workspace = RepoManager().ensure(REPO)
    assert indexing.index_seer_workspace(ORG_ID, REPO, workspace)["indexed"] == 0
    assert indexing.export_org_indexes(ORG_ID, None)["file_count"] == 0
    assert indexing.index_org_repos(ORG_ID, None, repos=[REPO])["indexed"] > 0
    assert indexing.export_org_indexes(ORG_ID, None)["file_count"] > 0


def test_legacy_shared_rows_survive_offboarding(client):
    legacy_org_id, other_legacy_org_id = ORG_ID + 20, ORG_ID + 21
    assert seed_legacy_index() > 0
    other_before = indexing.export_org_indexes(other_legacy_org_id, None)
    assert other_before["file_count"] > 0

    response = post_offboarding(
        client, {"organization_id": legacy_org_id, "repo": REPO_WIRE}, include_viewer=False
    )
    assert response.status_code == 200
    assert response.json()["deleted"] == 0
    assert indexing.export_org_indexes(legacy_org_id, None)["file_count"] == 0
    assert (
        indexing.export_org_indexes(other_legacy_org_id, None)["tables"] == other_before["tables"]
    )

    with session_scope() as session:
        assert (
            session.scalar(
                select(CodeIndexEntry.id).where(CodeIndexEntry.repo_id == indexing.repo_key(REPO))
            )
            is not None
        )


def test_offboarding_rejects_a_conflicting_viewer_and_body_org(client):
    response = post_offboarding(
        client, {"data": {"organization_id": OTHER_ORG_ID, "repo": REPO_WIRE}}
    )
    assert response.status_code == 403


def test_offboarding_requires_an_org(client):
    response = post_offboarding(client, {"repo": REPO_WIRE}, include_viewer=False)
    assert response.status_code == 400
