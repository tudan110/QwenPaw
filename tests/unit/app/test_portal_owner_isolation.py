"""Two synthetic SSO subjects exercise Portal ownership end to end."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
import pytest

from qwenpaw.app.chats import api as chats
from qwenpaw.app.chats.manager import ChatManager
from qwenpaw.app.chats.repo.json_repo import JsonChatRepository
from qwenpaw.app.routers import console, files
from qwenpaw.extensions import runtime_data_paths
from qwenpaw.extensions.api import (
    agent_reports,
    collaboration_access,
    sso_settings_store,
)
from qwenpaw.extensions.api.access_session import (
    AccessIdentity,
    CURRENT_IDENTITY,
)
from qwenpaw.extensions.api.chat_isolation import chat_scope
from qwenpaw.extensions.api.private_artifacts import user_artifact_root
from qwenpaw.extensions.api import traces_backend
from qwenpaw.extensions.security.execution_policy import check_path
from qwenpaw.extensions.traceability import trace_store


@pytest.fixture
async def portal(monkeypatch, tmp_path):
    monkeypatch.setenv("QWENPAW_TRUSTED_CHAT_ISOLATION", "true")
    monkeypatch.setattr(
        sso_settings_store, "get_userinfo_url", lambda: "test-realm"
    )
    monkeypatch.setattr(
        runtime_data_paths, "REPORTS_DATA_DIR", tmp_path / "reports"
    )
    monkeypatch.setattr(files, "_ALLOWED_ROOT", tmp_path)
    monkeypatch.setattr(
        files, "_is_preview_outside_workspace_allowed", lambda: True
    )
    monkeypatch.setattr(console, "_bg_tasks", {})

    async def stream(payload):
        yield 'data: {"type":"response","status":"completed"}\n\n'

    channel = SimpleNamespace(
        media_dir=tmp_path / "media",
        resolve_session_id=lambda sender_id, channel_meta: channel_meta[
            "session_id"
        ],
        stream_one=stream,
    )
    workspace = SimpleNamespace(
        chat_manager=ChatManager(
            repo=JsonChatRepository(tmp_path / "chats.json")
        ),
        channel_manager=SimpleNamespace(
            get_channel=AsyncMock(return_value=channel)
        ),
        session=SimpleNamespace(
            get_session_state_dict=AsyncMock(return_value={})
        ),
        task_tracker=SimpleNamespace(
            get_status=AsyncMock(return_value="idle"),
            request_stop=AsyncMock(return_value=True),
            attach=AsyncMock(return_value=None),
        ),
    )
    monkeypatch.setattr(
        console, "get_agent_for_request", AsyncMock(return_value=workspace)
    )
    from qwenpaw.app import agent_context

    monkeypatch.setattr(
        agent_context,
        "get_agent_for_request",
        AsyncMock(return_value=workspace),
    )

    app = FastAPI()
    app.include_router(chats.router)
    app.include_router(console.router)
    app.include_router(files.router)
    app.include_router(agent_reports.router)
    app.include_router(traces_backend.router)
    users = {
        "alice": AccessIdentity(
            user={"userId": 100, "username": "alice"}, inoe_token=""
        ),
        "bob": AccessIdentity(
            user={"userId": 200, "username": "bob"}, inoe_token=""
        ),
        "job": AccessIdentity(
            user={"job_id": "synthetic-job"},
            inoe_token="",
            source=collaboration_access.SOURCE,
        ),
    }

    @app.middleware("http")
    async def mock_verified_subject(request: Request, call_next):
        token = CURRENT_IDENTITY.set(
            users.get(request.headers.get("X-Test-Subject"))
        )
        try:
            return await call_next(request)
        finally:
            CURRENT_IDENTITY.reset(token)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, workspace, users


ALICE = {"X-Test-Subject": "alice"}
BOB = {"X-Test-Subject": "bob"}
JOB = {"X-Test-Subject": "job"}


async def _new_chat(client, headers):
    response = await client.post(
        "/chats",
        json={
            "name": "Test chat",
            "session_id": "shared-client-key",
            "user_id": "untrusted",
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_chat_history_isolation_and_legacy_rollback(portal, monkeypatch):
    client, workspace, _ = portal
    alice = await _new_chat(client, ALICE)
    bob = await _new_chat(client, BOB)
    assert (await _new_chat(client, ALICE))["id"] == alice["id"]
    assert alice["session_id"] != bob["session_id"]
    assert alice["user_id"] != "untrusted"
    listing = await client.get(
        "/chats", params={"user_id": alice["user_id"]}, headers=BOB
    )
    assert [row["id"] for row in listing.json()] == [bob["id"]]
    path = f"/chats/{alice['id']}"
    assert (await client.get(path, headers=ALICE)).status_code == 200
    assert (await client.get(path, headers=BOB)).status_code == 404
    assert (
        await client.put(path, json={"name": "new"}, headers=BOB)
    ).status_code == 404
    assert (await client.delete(path, headers=BOB)).status_code == 404
    assert (
        await client.post(
            "/chats/batch-delete", json=[alice["id"], bob["id"]], headers=BOB
        )
    ).status_code == 404
    assert await workspace.chat_manager.get_chat(bob["id"]) is not None
    assert (await client.get(path)).status_code == 401
    monkeypatch.setenv("QWENPAW_TRUSTED_CHAT_ISOLATION", "false")
    assert (await client.get(path, headers=ALICE)).status_code == 404
    assert (await client.get("/chats", headers=ALICE)).json() == []


async def test_stop_and_reconnect_are_owner_bound(portal):
    client, workspace, _ = portal
    alice = await _new_chat(client, ALICE)
    params = {"chat_id": alice["id"]}
    assert (
        await client.post("/console/chat/stop", params=params, headers=BOB)
    ).status_code == 404
    workspace.task_tracker.request_stop.assert_not_awaited()
    assert (
        await client.post("/console/chat/stop", params=params, headers=ALICE)
    ).json() == {"stopped": True}
    reconnect = {
        "session_id": alice["session_id"],
        "input": [],
        "reconnect": True,
    }
    assert (
        await client.post("/console/chat", json=reconnect, headers=BOB)
    ).status_code == 404
    assert (
        await client.post("/console/chat", json=reconnect, headers=ALICE)
    ).content == b""
    assert (
        await client.post(
            "/console/chat",
            json={**reconnect, "session_id": "new"},
            headers=ALICE,
        )
    ).status_code == 404
    assert len(await workspace.chat_manager.list_chats()) == 1


async def test_collaboration_tasks_keep_their_own_namespace(portal):
    client, _, _ = portal
    response = await client.post(
        "/console/chat/task",
        json={"session_id": "job-key", "input": []},
        headers=JOB,
    )
    assert response.status_code == 200, response.text
    task = f"/console/chat/task/{response.json()['task_id']}"
    assert (await client.get(task, headers=JOB)).status_code == 200
    assert (await client.get(task, headers=ALICE)).status_code == 404


async def test_owner_only_attachment_and_report(portal, monkeypatch):
    client, _, users = portal
    upload = await client.post(
        "/console/upload",
        files={"file": ("fixture.txt", b"synthetic text")},
        headers=ALICE,
    )
    assert upload.status_code == 200, upload.text
    attachment = upload.json()["url"]

    token = CURRENT_IDENTITY.set(users["alice"])
    try:
        check_path(attachment)
        assert files._check_path(Path(attachment)) is None
        report_dir = (
            user_artifact_root(runtime_data_paths.REPORTS_DATA_DIR) / "gateway"
        )
        report_dir.mkdir(parents=True)
        (report_dir / "sample.md").write_text(
            "synthetic report", encoding="utf-8"
        )
    finally:
        CURRENT_IDENTITY.reset(token)

    token = CURRENT_IDENTITY.set(users["bob"])
    try:
        with pytest.raises(PermissionError):
            check_path(attachment)
        assert files._check_path(Path(attachment)) == "SENSITIVE_FILE_BLOCKED"
    finally:
        CURRENT_IDENTITY.reset(token)

    reports = "/agents/gateway/reports"
    assert (
        await client.get(reports + "/sample.md", headers=ALICE)
    ).text == "synthetic report"
    assert (await client.get(reports, headers=BOB)).json()["reports"] == []
    assert (
        await client.get(reports + "/sample.md", headers=BOB)
    ).status_code == 404
    monkeypatch.setenv("QWENPAW_TRUSTED_CHAT_ISOLATION", "false")
    assert files._check_path(Path(attachment)) == "SENSITIVE_FILE_BLOCKED"
    assert (
        await client.get(reports + "/sample.md", headers=ALICE)
    ).status_code == 404


async def test_trace_stats_and_aggregation_exclude_other_accounts(
    portal, monkeypatch
):
    client, _, users = portal
    index = {}
    for name in ("alice", "bob"):
        token = CURRENT_IDENTITY.set(users[name])
        try:
            session_id = chat_scope().session_id("trace")
        finally:
            CURRENT_IDENTITY.reset(token)
        index[name] = session_id
    entries = {
        item: {"session_id": item, "event_count": 1} for item in index.values()
    }
    monkeypatch.setattr(
        trace_store, "_read_index", lambda: {"sessions": entries}
    )
    path = "/api/portal/traces/sessions"
    result = await client.get(path, headers=ALICE)
    assert [item["session_id"] for item in result.json()["items"]] == [
        index["alice"]
    ]
    assert (
        await client.get(f"{path}/{index['bob']}", headers=ALICE)
    ).status_code == 404
    spans = await client.get("/api/portal/traces/spans", headers=ALICE)
    assert spans.json()["scannedSessions"] == 1
