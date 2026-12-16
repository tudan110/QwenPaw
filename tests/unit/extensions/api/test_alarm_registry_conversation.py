from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agentscope.message import Msg, TextBlock
from agentscope.state import AgentState
from fastapi import FastAPI
from fastapi.testclient import TestClient

from qwenpaw.app.chats import api as chats_api
from qwenpaw.app.chats.models import ChatSpec
from qwenpaw.extensions.api import portal_backend
from qwenpaw.extensions.api.chat_isolation import PortalChatScope


@pytest.mark.parametrize("legacy", [False, True])
def test_registry_reads_system_alarm_but_personal_history_denies_it(
    monkeypatch, legacy,
):
    chat = ChatSpec(
        id="alarm-chat",
        session_id="portal-fault-alarm-alarm-1",
        user_id="default",
        channel="console",
    )
    messages = [
        Msg(name="user", content=[TextBlock(text="进程端口异常")], role="user"),
        Msg(
            name="assistant",
            content=[TextBlock(text="自动分析结论")],
            role="assistant",
        ),
    ]
    snapshot = (
        {"memory": {"content": [[message.to_dict(), []] for message in messages]}}
        if legacy
        else {"state": AgentState(context=messages).model_dump()}
    )
    workspace = SimpleNamespace(
        chat_manager=SimpleNamespace(get_chat=AsyncMock(return_value=chat)),
        session=SimpleNamespace(
            get_session_state_dict=AsyncMock(return_value={"agent": snapshot}),
        ),
        task_tracker=SimpleNamespace(get_status=AsyncMock(return_value="idle")),
    )
    scope = PortalChatScope("1" * 32)
    monkeypatch.setattr(portal_backend, "chat_scope", lambda: scope)
    monkeypatch.setattr(
        portal_backend, "_get_portal_employee_workspace",
        AsyncMock(return_value=workspace),
    )
    monkeypatch.setattr(
        portal_backend, "get_alarm_record",
        lambda _: {"chatId": chat.id, "sessionId": chat.session_id},
    )
    monkeypatch.setattr(
        portal_backend,
        "_load_cards_for_chat_from_db",
        lambda _: {
            "message-id": {
                "source": {
                    "chatId": chat.id,
                    "messageId": "message-id",
                    "contentHash": "hash",
                },
                "summary": {},
                "rootCause": {},
                "impact": {},
                "topology": {},
                "rawReportMarkdown": "## 已保存的分析报告",
            },
        },
    )

    monkeypatch.setattr(chats_api, "chat_scope", lambda: scope)
    app = FastAPI()
    app.include_router(chats_api.router)
    app.include_router(portal_backend.router)
    app.dependency_overrides[chats_api.get_workspace] = lambda: workspace
    app.dependency_overrides[chats_api.get_chat_manager] = (
        lambda: workspace.chat_manager
    )
    app.dependency_overrides[chats_api.get_session] = lambda: workspace.session
    client = TestClient(app)

    response = client.get("/api/portal/alarm-registry/records/alarm-1/conversation")
    assert response.status_code == 200
    history = response.json()
    assert history["readOnly"] is True
    assert history["chatId"] == chat.id
    assert [message["role"] for message in history["messages"]] == [
        "user", "assistant",
    ]
    assert [message["content"][0]["text"] for message in history["messages"]] == [
        "进程端口异常", "自动分析结论",
    ]
    assert history["cards"][0]["rawReportMarkdown"] == "## 已保存的分析报告"
    workspace.session.get_session_state_dict.assert_awaited_once_with(
        chat.session_id, "default", "console",
    )

    assert client.get("/chats/alarm-chat").status_code == 404
    assert client.get(
        "/api/portal/alarm-registry/records/alarm-2/conversation",
    ).status_code == 404
    workspace.session.get_session_state_dict.assert_awaited_once()


def test_registry_does_not_expose_another_users_chat(monkeypatch):
    other_user = PortalChatScope("2" * 32)
    chat = ChatSpec(
        id="personal-chat",
        session_id=other_user.session_id("test"),
        user_id=other_user.owner,
        channel="console",
    )
    workspace = SimpleNamespace(
        chat_manager=SimpleNamespace(get_chat=AsyncMock(return_value=chat)),
        session=SimpleNamespace(get_session_state_dict=AsyncMock()),
    )
    monkeypatch.setattr(
        portal_backend, "chat_scope", lambda: PortalChatScope("1" * 32),
    )
    monkeypatch.setattr(
        portal_backend, "_get_portal_employee_workspace",
        AsyncMock(return_value=workspace),
    )
    monkeypatch.setattr(
        portal_backend, "get_alarm_record",
        lambda _: {"chatId": chat.id, "sessionId": chat.session_id},
    )

    response = TestClient(portal_backend.app).get(
        "/api/portal/alarm-registry/records/alarm-1/conversation",
    )
    assert response.status_code == 404
    workspace.session.get_session_state_dict.assert_not_awaited()
