# -*- coding: utf-8 -*-
"""Console APIs: push messages, chat, and file upload for chat."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, Optional, Union

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from pydantic import BaseModel
from starlette.responses import StreamingResponse

from qwenpaw.schemas import (
    AgentRequest,
    _coerce_content_item,
)
from ...extensions.api.chat_isolation import (
    authorize_chat_payload,
    chat_scope,
    is_reserved_session,
    require_monitor_admin,
    require_owned_chat,
)
from ...extensions.api.private_artifacts import user_artifact_root
from ...utils.logging import LOG_FILE_PATH
from ..agent_context import get_agent_for_request
from ..approvals.display import approval_display_fields
from ..chats.title_generator import generate_and_update_title
from ..utils import check_upload_size


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/console", tags=["console"])


# ── Background task store ──


@dataclass
class _BackgroundTask:
    """In-memory state for a background chat task."""

    owner: str | None = None
    status: str = "submitted"
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    result: Optional[Dict[str, Any]] = None
    asyncio_task: Optional[asyncio.Task] = None


_bg_tasks: Dict[str, _BackgroundTask] = {}
_bg_lock = asyncio.Lock()


class MarkInboxReadRequest(BaseModel):
    event_ids: list[str] = []
    all: bool = False


MAX_DEBUG_LOG_LINES = 1000


def _safe_filename(name: str) -> str:
    """Safe basename, alphanumeric/./-/_, max 200 chars."""
    base = Path(name).name if name else "file"
    return re.sub(r"[^\w.\-]", "_", base)[:200] or "file"


def _extract_placeholder_name(content_parts: list) -> tuple[str, str]:
    """Return ``(placeholder_name, first_user_text)`` for a new chat.

    The placeholder name shows up in the session drawer immediately while a
    background task asks the model for a real title. Content shapes match
    ``channels/base.py::_extract_chat_name``: dict blocks like
    ``{"type": "text", "text": "..."}``, raw strings, and objects with a
    ``.text`` attribute. Anything else (audio/image/file blocks) is treated
    as media and gets the generic "Media Message" placeholder.
    """
    if not content_parts:
        return "New Chat", ""
    content = content_parts[0]
    if not content:
        return "Media Message", ""
    if isinstance(content, str):
        first_text = content
    elif isinstance(content, dict):
        text = content.get("text", "")
        first_text = text if isinstance(text, str) else ""
    elif hasattr(content, "text"):
        first_text = content.text or ""
    else:
        first_text = ""
    if not first_text:
        return "Media Message", ""
    return first_text[:10], first_text


def _extract_session_and_payload(request_data: Union[AgentRequest, dict]):
    """Extract run_key (ChatSpec.id), session_id, and native payload.

    run_key must be ChatSpec.id (chat_id) so it matches list_chats/get_chat.
    """
    if isinstance(request_data, AgentRequest):
        channel_id = getattr(request_data, "channel", None) or "console"
        sender_id = request_data.user_id or "default"
        session_id = request_data.session_id or "default"
        content_parts = (
            list(request_data.input[0].content) if request_data.input else []
        )
    else:
        channel_id = request_data.get("channel", "console")
        sender_id = request_data.get("user_id", "default")
        session_id = request_data.get("session_id", "default")
        input_data = request_data.get("input", [])
        content_parts = []
        for content_part in input_data:
            if hasattr(content_part, "content"):
                content_parts.extend(list(content_part.content or []))
            elif isinstance(content_part, dict) and "content" in content_part:
                # Coerce raw dicts to typed Content models so downstream
                # getattr checks (e.g. _content_has_text) see real attrs.
                content_parts.extend(
                    _coerce_content_item(c)
                    for c in (content_part["content"] or [])
                )

    meta: dict = {
        "session_id": session_id,
        "user_id": sender_id,
    }

    # Preserve request_context (e.g. session-level approval_level)
    if isinstance(request_data, AgentRequest):
        rc = getattr(request_data, "request_context", None)
    else:
        rc = request_data.get("request_context")
    if isinstance(rc, dict) and rc:
        meta["request_context"] = rc

    native_payload = {
        "channel_id": channel_id,
        "sender_id": sender_id,
        "content_parts": content_parts,
        "meta": meta,
    }
    return native_payload


def _tail_text_file(
    path: Path,
    *,
    lines: int = 200,
    max_bytes: int = 512 * 1024,
) -> str:
    """Read the last N lines from a text file with bounded memory."""
    path = Path(path)
    if not path.exists() or not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        if size == 0:
            return ""
        with open(path, "rb") as f:
            if size <= max_bytes:
                data = f.read()
            else:
                f.seek(max(size - max_bytes, 0))
                data = f.read()
        text = data.decode("utf-8", errors="replace")
        return "\n".join(text.splitlines()[-lines:])
    except Exception:
        logger.exception("Failed to read backend debug log file")
        return ""


@router.post(
    "/chat",
    status_code=200,
    summary="Chat with console (streaming response)",
    description="Agent API Request Format. See runtime.agentscope.io. "
    "Use body.reconnect=true to attach to a running stream.",
)
async def post_console_chat(
    request_data: Union[AgentRequest, dict],
    request: Request,
) -> StreamingResponse:
    """Stream agent response. Run continues in background after disconnect.
    Stop via POST /console/chat/stop. Reconnect with body.reconnect=true.
    """
    workspace = await get_agent_for_request(request)
    console_channel = await workspace.channel_manager.get_channel("console")
    if console_channel is None:
        raise HTTPException(
            status_code=503,
            detail="Channel Console not found",
        )
    try:
        native_payload = _extract_session_and_payload(request_data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    scope = chat_scope()
    authorize_chat_payload(native_payload, scope)
    session_id = console_channel.resolve_session_id(
        sender_id=native_payload["sender_id"],
        channel_meta=native_payload["meta"],
    )
    name, first_text = _extract_placeholder_name(
        native_payload["content_parts"],
    )
    tracker = workspace.task_tracker
    manager = workspace.chat_manager
    is_reconnect = (
        request_data.get("reconnect") if isinstance(request_data, dict)
        else getattr(request_data, "reconnect", None)
    ) is True
    if is_reconnect and scope is not None:
        existing_id = await manager.get_chat_id_by_session(
            session_id=session_id, channel="console",
        )
        if existing_id is None:
            raise HTTPException(404, "会话不存在")
        chat = await require_owned_chat(manager, existing_id, scope)
    else:
        chat = await manager.get_or_create_chat(
            session_id,
            native_payload["sender_id"],
            native_payload["channel_id"],
            name=name,
        )

    # Kick off an LLM-backed title generation in the background when the chat
    # was just created with the truncated placeholder. This runs detached so
    # the streaming response is never blocked by title generation latency.
    if not is_reconnect and first_text and chat.name == name:
        asyncio.create_task(
            generate_and_update_title(
                workspace=workspace,
                chat_id=chat.id,
                user_message=first_text,
                placeholder_name=name,
            ),
        )

    if is_reconnect:
        queue = await tracker.attach(chat.id)
        if queue is None:
            return StreamingResponse(iter(()), media_type="text/event-stream")
    else:
        queue, _ = await tracker.attach_or_start(
            chat.id,
            native_payload,
            console_channel.stream_one,
        )

    async def event_generator() -> AsyncGenerator[str, None]:
        # Hold iterator so finally can aclose(); guarantees stream_from_queue's
        # finally (detach_subscriber) on client abort / generator teardown.
        stream_it = tracker.stream_from_queue(queue, chat.id)
        try:
            try:
                async for event_data in stream_it:
                    yield event_data
            except Exception:
                logger.exception("Console chat stream error")
                # Never surface raw exception text to the client; the full
                # detail is captured in the server log above.
                yield (
                    "data: "
                    + json.dumps(
                        {"error": "服务暂时遇到点问题，请稍后重试。"},
                        ensure_ascii=False,
                    )
                    + "\n\n"
                )
        finally:
            await stream_it.aclose()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


@router.post(
    "/chat/stop",
    status_code=200,
    summary="Stop running console chat",
)
async def post_console_chat_stop(
    request: Request,
    chat_id: str = Query(..., description="Chat id (ChatSpec.id) to stop"),
) -> dict:
    """Stop the running chat. Only stops when called."""
    logger.debug("[STOP API] Received stop request for chat_id=%s", chat_id)
    workspace = await get_agent_for_request(request)

    scope = chat_scope()
    manager = workspace.chat_manager
    if scope is not None:
        await require_owned_chat(manager, chat_id, scope)
        return {"stopped": await workspace.task_tracker.request_stop(chat_id)}
    if is_reserved_session(chat_id):
        raise HTTPException(404, "会话不存在")
    existing = await manager.get_chat(chat_id) if manager is not None else None
    if existing is not None:
        await require_owned_chat(manager, chat_id, None)

    # Try a verified legacy chat UUID first, then a legacy session ID.
    logger.debug(
        "[STOP API] Got workspace, calling task_tracker.request_stop...",
    )
    stopped = bool(existing) and await workspace.task_tracker.request_stop(chat_id)

    # If not found, the chat_id might be a session_id (timestamp)
    # Try to resolve it to the actual chat UUID
    if not stopped:
        logger.debug(
            "[STOP API] chat_id not found in tracker, trying to resolve "
            "from session_id...",
        )
        chat_manager = workspace.chat_manager
        if chat_manager:
            resolved_chat_id = await chat_manager.get_chat_id_by_session(
                session_id=chat_id,
                channel="console",
            )
            if resolved_chat_id:
                await require_owned_chat(chat_manager, resolved_chat_id, None)
                logger.debug(
                    "[STOP API] Resolved session_id=%s to chat_id=%s",
                    chat_id[:12] if len(chat_id) >= 12 else chat_id,
                    resolved_chat_id,
                )
                stopped = await workspace.task_tracker.request_stop(
                    resolved_chat_id,
                )

    logger.debug(
        "[STOP API] task_tracker.request_stop returned: stopped=%s",
        stopped,
    )
    return {"stopped": stopped}


@router.post("/upload", response_model=dict, summary="Upload file for chat")
async def post_console_upload(
    request: Request,
    file: UploadFile = File(..., description="File to attach"),
) -> dict:
    """Save to console channel media_dir."""

    workspace = await get_agent_for_request(request)
    console_channel = await workspace.channel_manager.get_channel("console")
    if console_channel is None:
        raise HTTPException(
            status_code=503,
            detail="Channel Console not found",
        )
    scope = chat_scope()
    if scope is not None and not scope.human:
        raise HTTPException(403, "协同任务不能上传个人附件")
    try:
        media_dir = user_artifact_root(console_channel.media_dir)
        media_dir.mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        raise HTTPException(403, "附件目录不可用") from exc
    data = await file.read()
    check_upload_size(data)
    safe_name = _safe_filename(file.filename or "file")
    stored_name = f"{uuid.uuid4().hex}_{safe_name}"

    path = media_dir.resolve() / stored_name
    with path.open("xb") as upload:
        upload.write(data)
    return {
        "url": path,
        "file_name": safe_name,
        "size": len(data),
    }


@router.get(
    "/debug/backend-logs",
    response_model=dict,
    summary="Read backend daemon logs for debug page",
    dependencies=[Depends(require_monitor_admin)],
)
async def get_backend_debug_logs(
    lines: int = Query(
        200,
        ge=20,
        le=MAX_DEBUG_LOG_LINES,
        description="Number of trailing log lines to return",
    ),
) -> dict:
    """Return the tail of the project log file for the debug UI."""
    log_path = LOG_FILE_PATH.resolve()
    try:
        st = log_path.stat()
        return {
            "path": str(log_path),
            "exists": True,
            "lines": lines,
            "updated_at": st.st_mtime,
            "size": st.st_size,
            "content": _tail_text_file(log_path, lines=lines),
        }
    except FileNotFoundError:
        return {
            "path": str(log_path),
            "exists": False,
            "lines": lines,
            "updated_at": None,
            "size": 0,
            "content": "",
        }


@router.get("/push-messages")
async def get_push_messages(
    session_id: str | None = Query(None, description="Optional session id"),
):
    """
    Return push messages and approval requests within the caller's scope.

    A scoped caller does not receive global push messages. A legacy caller
    does not receive any namespaced messages or approvals.
    """
    from ..console_push_store import get_recent, take
    from ..approvals import get_approval_service

    scope = chat_scope()
    if session_id:
        if scope is not None:
            session_id = scope.session_id(session_id)
        elif is_reserved_session(session_id):
            raise HTTPException(404, "会话不存在")
        messages = await take(session_id)
    elif scope is not None:
        messages = []
    else:
        messages = await get_recent(exclude_reserved_sessions=True)

    # Snapshot before filtering by verified root session.
    approval_svc = get_approval_service()
    # pylint: disable=protected-access
    async with approval_svc._lock:
        all_pending = list(approval_svc._pending.values())

    # Serialize approval data with root_session_id for frontend filtering
    approvals_data = [
        {
            "request_id": p.request_id,
            "session_id": p.session_id,
            "root_session_id": p.root_session_id,
            "owner_agent_id": p.owner_agent_id,
            "agent_id": p.agent_id,
            "tool_name": p.tool_name,
            **approval_display_fields(p),
            "severity": p.severity,
            "findings_count": p.findings_count,
            "findings_summary": p.result_summary,
            "tool_params": p.extra.get("tool_call", {}).get("input", {}),
            "source_type": p.extra.get("source_type", "tool_guard"),
            "driver": p.extra.get("driver"),
            "created_at": p.created_at,
            "timeout_seconds": p.timeout_seconds,
        }
        for p in all_pending
        if (
            scope.owns_session(p.root_session_id) if scope is not None
            else not is_reserved_session(p.root_session_id)
        )
    ]

    return {"messages": messages, "pending_approvals": approvals_data}


@router.get("/inbox/events", dependencies=[Depends(require_monitor_admin)])
async def get_inbox_events(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    source_type: str | None = Query(None),
    status: str | None = Query(None),
    agent_id: str | None = Query(None),
    unread_only: bool = Query(False),
):
    from ..inbox_store import list_events

    events = await list_events(
        limit=limit,
        offset=offset,
        source_type=source_type,
        status=status,
        agent_id=agent_id,
        unread_only=unread_only,
    )
    return {"events": events}


@router.post("/inbox/read", dependencies=[Depends(require_monitor_admin)])
async def post_mark_inbox_read(payload: MarkInboxReadRequest):
    from ..inbox_store import mark_all_read, mark_read

    if payload.all:
        updated = await mark_all_read()
    else:
        updated = await mark_read(payload.event_ids)
    return {"updated": updated}


@router.delete("/inbox/events/{event_id}", dependencies=[Depends(require_monitor_admin)])
async def delete_inbox_event(event_id: str):
    from ..inbox_store import delete_event
    from ..inbox_trace_store import delete_trace

    deleted, run_id, run_id_still_referenced = await delete_event(event_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="event not found")
    trace_deleted = False
    if run_id and not run_id_still_referenced:
        trace_deleted = await delete_trace(run_id)
    return {
        "deleted": True,
        "trace_deleted": trace_deleted,
        "run_id": run_id,
    }


@router.get("/inbox/traces/{run_id}", dependencies=[Depends(require_monitor_admin)])
async def get_inbox_trace(run_id: str):
    from ..inbox_trace_store import get_trace

    trace = await get_trace(run_id)
    if trace is None:
        raise HTTPException(
            status_code=404,
            detail="trace not found",
        )
    return trace


# ── Background chat task endpoints ──


def _parse_sse_payload(line: str) -> Optional[Dict[str, Any]]:
    """Parse a single SSE data line into a dict."""
    stripped = line.strip()
    if stripped.startswith("data: "):
        try:
            return json.loads(stripped[6:])
        except (json.JSONDecodeError, ValueError):
            return None
    return None


@router.post(
    "/chat/task",
    status_code=200,
    summary="Submit a background chat task",
)
async def post_console_chat_task(
    request_data: Union[AgentRequest, dict],
    request: Request,
) -> dict:
    """Run an agent chat as a background task.

    Returns a ``task_id`` immediately. Poll status via
    ``GET /console/chat/task/{task_id}``.
    """
    workspace = await get_agent_for_request(request)
    console_channel = await workspace.channel_manager.get_channel("console")
    if console_channel is None:
        raise HTTPException(
            status_code=503,
            detail="Channel Console not found",
        )

    task_id = f"task-{uuid.uuid4().hex[:12]}"
    scope = chat_scope()
    native_payload = _extract_session_and_payload(request_data)
    authorize_chat_payload(native_payload, scope)
    session_id = console_channel.resolve_session_id(
        sender_id=native_payload["sender_id"],
        channel_meta=native_payload["meta"],
    )

    task_timeout: Optional[float] = None
    if isinstance(request_data, dict):
        task_timeout = request_data.get("timeout")
    elif hasattr(request_data, "timeout"):
        task_timeout = getattr(request_data, "timeout", None)

    bg = _BackgroundTask(
        owner=scope.owner if scope is not None else None,
        status="running",
        started_at=time.time(),
    )

    async def _run() -> None:
        last_response: Optional[Dict[str, Any]] = None
        try:
            async for sse_line in console_channel.stream_one(
                native_payload,
            ):
                parsed = _parse_sse_payload(sse_line)
                if parsed and parsed.get("type") != "turn_usage":
                    last_response = parsed
        except asyncio.CancelledError:
            bg.status = "finished"
            bg.finished_at = time.time()
            bg.result = {
                "status": "failed",
                "error": {"message": "Task cancelled"},
            }
            return
        except Exception as exc:
            bg.status = "finished"
            bg.finished_at = time.time()
            bg.result = {
                "status": "failed",
                "error": {"message": str(exc)},
            }
            return

        bg.status = "finished"
        bg.finished_at = time.time()
        if last_response is not None:
            bg.result = {
                "status": "completed",
                "session_id": session_id,
                **last_response,
            }
        else:
            bg.result = {
                "status": "completed",
                "session_id": session_id,
                "output": [],
            }

    atask = asyncio.create_task(_run())
    bg.asyncio_task = atask

    if task_timeout is not None and task_timeout > 0:

        async def _timeout_guard() -> None:
            await asyncio.sleep(task_timeout)
            if not atask.done():
                atask.cancel()

        asyncio.create_task(_timeout_guard())

    async with _bg_lock:
        _bg_tasks[task_id] = bg

    return {"task_id": task_id}


@router.get(
    "/chat/task/{task_id}",
    status_code=200,
    summary="Check background chat task status",
)
async def get_console_chat_task(task_id: str) -> dict:
    """Return the current status of a background chat task."""
    async with _bg_lock:
        bg = _bg_tasks.get(task_id)
    scope = chat_scope()
    if bg is None or bg.owner != (scope.owner if scope is not None else None):
        raise HTTPException(
            status_code=404,
            detail=f"Task not found: {task_id}",
        )
    response: Dict[str, Any] = {"status": bg.status}
    if bg.started_at is not None:
        response["started_at"] = bg.started_at
    if bg.status == "finished" and bg.result is not None:
        response["result"] = bg.result
    return response
