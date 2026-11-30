"""Append a bounded note to the current Beijing date in fault memory."""

from __future__ import annotations

import asyncio
import os
import stat
from contextlib import ExitStack, suppress
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from agentscope.message import TextBlock, ToolResultState
from agentscope.tool import ToolChunk

from qwenpaw.constant import WORKING_DIR

_MAX_NOTE_BYTES = 4096
_MAX_DAILY_BYTES = 1024 * 1024


def is_fault_workspace(workspace: Path) -> bool:
    try:
        root = Path(WORKING_DIR).resolve()
        expected = root / "workspaces" / "fault"
        return (
            workspace.resolve() == expected
            and not expected.parent.is_symlink()
        )
    except (OSError, RuntimeError):
        return False


def _append_note(workspace: Path, content: str) -> None:
    if not is_fault_workspace(workspace):
        raise ValueError("每日告警笔记只允许写故障工作区")
    if len(content) > _MAX_NOTE_BYTES:
        raise ValueError("告警笔记过长，请只保留简短结论")
    normalized = " ".join(content.split())
    if not normalized or any(not char.isprintable() for char in normalized):
        raise ValueError("告警笔记必须是非空的普通文本")
    note = normalized.encode("utf-8")
    if len(note) > _MAX_NOTE_BYTES:
        raise ValueError("告警笔记过长，请只保留简短结论")
    if os.name != "posix" or os.open not in os.supports_dir_fd:
        raise ValueError("当前平台不支持安全追加告警笔记")
    import fcntl

    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    entry = f"\n- {now:%H:%M:%S}：".encode() + note + b"\n"
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = Path(WORKING_DIR).resolve()
    with ExitStack() as stack:
        root_fd = os.open(root, dir_flags)
        stack.callback(os.close, root_fd)
        workspaces_fd = os.open("workspaces", dir_flags, dir_fd=root_fd)
        stack.callback(os.close, workspaces_fd)
        fault_fd = os.open("fault", dir_flags, dir_fd=workspaces_fd)
        stack.callback(os.close, fault_fd)
        with suppress(FileExistsError):
            os.mkdir("memory", 0o700, dir_fd=fault_fd)
        memory_fd = os.open("memory", dir_flags, dir_fd=fault_fd)
        stack.callback(os.close, memory_fd)
        file_flags = (
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        fd = os.open(
            f"{now:%Y-%m-%d}.md",
            file_flags,
            0o600,
            dir_fd=memory_fd,
        )
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("每日告警笔记目标不是独立的普通文件")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.fstat(fd).st_size + len(entry) > _MAX_DAILY_BYTES:
            raise ValueError("每日告警笔记已达到大小上限")
        pending = memoryview(entry)
        while pending:
            written = os.write(fd, pending)
            if written <= 0:
                raise OSError("zero-byte note write")
            pending = pending[written:]


def make_alarm_daily_note_tool(workspace: Path):
    async def append_alarm_daily_note(content: str) -> ToolChunk:
        """Append a brief safe conclusion to today's fault workspace note.

        Args:
            content: Brief Chinese conclusion without credentials, personal
                information, or raw tool output. Do not include a path.
        """
        try:
            await asyncio.to_thread(_append_note, workspace, content)
        except (ValueError, OSError, KeyError) as exc:
            text = (
                str(exc) if isinstance(exc, ValueError) else "每日告警笔记暂不可写"
            )
            return ToolChunk(
                content=[TextBlock(text=f"{text}；请继续交付告警分析，不重试。")],
                state=ToolResultState.ERROR,
            )
        return ToolChunk(
            content=[TextBlock(text="已追加一条告警每日笔记。")],
            state=ToolResultState.SUCCESS,
        )

    return append_alarm_daily_note
