"""Bound Skill instructions without truncating them into a tool cache."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from typing import Any

from agentscope.message import AssistantMsg, TextBlock, ToolResultState
from agentscope.permission import PermissionContext, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import ToolBase, ToolChunk

_MAX_TOKENS = 8_000
_MAX_BYTES = 32_000
_INDEX_ROWS = 16
_CURSOR = re.compile(r"([0-9a-f]{16}):([bi]):([0-9]{1,12}):([0-9]{1,12})")
_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+([^\r\n]+)")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def _headings(text: str) -> list[tuple[int, str, str]]:
    """Find ATX headings and their source offsets, excluding code fences."""
    result = []
    offset = 0
    fence = ""
    for line in text.splitlines(keepends=True):
        marker = _FENCE.match(line)
        if fence:
            if (
                marker
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not marker[2].strip()
            ):
                fence = ""
        elif marker:
            fence = marker[1]
        elif heading := _HEADING.match(line):
            title = heading[2].strip()[:96]
            if title:
                result.append((offset, heading[1], title))
        offset += len(line)
    return result


def _error(text: str) -> ToolChunk:
    return ToolChunk(
        content=[TextBlock(text=text)],
        state=ToolResultState.ERROR,
    )


class PagedSkillViewer(ToolBase):
    """Page instructions using the SDK viewer's active-skill checks."""

    name = "Skill"
    description = (
        "Check available skills for the user's task and read matching "
        "instructions. If Skill returns an index or a continuation, call "
        "Skill again with the same skill and the indicated cursor. Read the "
        "applicable rules and prerequisites before acting."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "skill": {"type": "string", "description": "Exact skill name."},
            "cursor": {
                "type": "string",
                "description": "Continuation copied from a Skill result.",
            },
        },
        "required": ["skill"],
    }
    is_concurrency_safe = True
    is_read_only = True
    is_state_injected = True

    def __init__(
        self,
        original: ToolBase,
        model: Any,
        *,
        agent_name: str,
        tool_result_limit: int,
        max_bytes: int,
        scroll_token_cap: int | None = None,
    ) -> None:
        self._original = original
        self._model = model
        self._agent_name = agent_name
        context_size = getattr(model, "context_size", None)
        self._max_tokens = min(_MAX_TOKENS, tool_result_limit)
        if isinstance(context_size, int) and context_size > 0:
            self._max_tokens = min(
                self._max_tokens,
                max(1, context_size // 8),
            )
        self._scroll_token_cap = scroll_token_cap
        self._max_bytes = min(max_bytes, _MAX_BYTES)

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context: PermissionContext,
    ) -> PermissionDecision:
        native_input = {k: v for k, v in tool_input.items() if k != "cursor"}
        return await self._original.check_permissions(native_input, context)

    async def __call__(
        self,
        skill: str,
        _agent_state: AgentState,
        cursor: str | None = None,
    ) -> ToolChunk:
        # Resolve through the SDK each time, including when resuming a page.
        # Continuations are offsets in this document, never filesystem paths.
        original = await self._original(skill=skill, _agent_state=_agent_state)
        if (
            original.state == ToolResultState.ERROR
            or len(original.content) != 1
            or not isinstance(original.content[0], TextBlock)
        ):
            return original

        text = original.content[0].text
        if cursor is None and await self._fits(text):
            return original

        revision = hashlib.sha256(f"{skill}\0{text}".encode()).hexdigest()[:16]
        if cursor is None:
            content = await self._index(text, revision, 0)
        else:
            match = (
                _CURSOR.fullmatch(cursor) if isinstance(cursor, str) else None
            )
            if not match or match[1] != revision:
                return _error(
                    "Invalid or outdated Skill cursor. Open the skill again "
                    "without cursor to get current instructions."
                )
            start, end = int(match[3]), int(match[4])
            if match[2] == "i" and end == 0:
                content = await self._index(text, revision, start)
            elif match[2] == "b" and 0 <= start < end <= len(text):
                content = await self._page(text, revision, start, end)
            else:
                content = None
        if content is None:
            return _error(
                "Invalid Skill page or tool result budget too small.",
            )
        return original.model_copy(
            update={"content": [TextBlock(text=content)]},
        )

    async def _fits(self, text: str) -> bool:
        if len(text.encode()) > self._max_bytes:
            return False
        # Match the two downstream counters so they keep the cursor intact.
        blocks = [TextBlock(text=text)]
        tokens = await self._model.count_tokens(
            [AssistantMsg(self._agent_name, content=blocks)],
            None,
        )
        if tokens > self._max_tokens:
            return False
        if self._scroll_token_cap is None:
            return True
        if self._agent_name != "scroll":
            tokens = await self._model.count_tokens(
                [AssistantMsg("scroll", content=blocks)],
                None,
            )
        return tokens <= self._scroll_token_cap

    async def _index(self, text: str, revision: str, start: int) -> str | None:
        headings = _headings(text)
        first_heading = headings[0][0] if headings else 0
        if text[:first_heading].strip():
            headings.insert(0, (0, "", "Preamble (read first)"))
        if start and start >= len(headings):
            return None
        intro = (
            "Call Skill with the same skill and a cursor below. Read any "
            "preamble, parent rules and relevant sections before acting.\n"
            f"Read in order: `{revision}:b:0:{len(text)}`\n"
        )
        entries = []
        for i in range(start, min(len(headings), start + _INDEX_ROWS)):
            offset, depth, title = headings[i]
            end = headings[i + 1][0] if i + 1 < len(headings) else len(text)
            label = f"{depth} {title}".strip()
            entries.append(f"- {label}: `{revision}:b:{offset}:{end}`\n")
        for size in range(len(entries), -1, -1):
            # With no room for even one heading, the beginning cursor still
            # still provides access to all content.
            next_index = start + size
            more = (
                f"More headings: `{revision}:i:{next_index}:0`\n"
                if size and next_index < len(headings)
                else ""
            )
            result = intro + "".join(entries[:size]) + more
            if await self._fits(result):
                return result
        return None

    async def _page(
        self,
        text: str,
        revision: str,
        start: int,
        end: int,
    ) -> str | None:
        def render(stop: int) -> str:
            body = text[start:stop]
            if stop < end:
                return (
                    f"{body}\n\n[Call Skill with the same skill and cursor "
                    f"`{revision}:b:{stop}:{end}` to continue.]"
                )
            return body

        # Bytes bound the maximum character span before calling the token
        # counter. Always measure the entire page, including its cursor.
        last = min(end, start + self._max_bytes)
        if await self._fits(candidate := render(last)):
            return candidate
        stop = await self._largest_prefix(render, start, last - 1)
        if stop <= start:
            return None
        newline = text.rfind("\n", start + (stop - start) * 3 // 4, stop)
        if newline >= start:
            candidate = render(newline + 1)
            if await self._fits(candidate):
                return candidate
        return render(stop)

    async def _largest_prefix(
        self,
        render: Callable[[int], str],
        start: int,
        last: int,
    ) -> int:
        best, low = start, start + 1
        while low <= last:
            mid = (low + last) // 2
            if await self._fits(render(mid)):
                best, low = mid, mid + 1
            else:
                last = mid - 1
        return best
