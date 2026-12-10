"""Verified Portal owners for chat and collaboration resources.

Use the dev-81 namespace format without the inspection-only policy stack.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

from fastapi import HTTPException

from ...constant import EnvVarLoader
from .access_session import CURRENT_IDENTITY

OWNER_PREFIX = "qpowner1"
SESSION_PREFIX = "qpsession1"
_SESSION = re.compile(r"qpsession1([0-9a-f]{32})[0-9a-f]{32}")


def chat_isolation_enabled() -> bool:
    """Opt in at deployment after verifying ownership of legacy data."""
    return EnvVarLoader.get_str(
        "QWENPAW_TRUSTED_CHAT_ISOLATION",
        "false",
    ).strip().lower() in {"1", "true", "on", "yes"}


@dataclass(frozen=True)
class PortalChatScope:
    digest: str
    human: bool = True

    @property
    def owner(self) -> str:
        return f"{OWNER_PREFIX}{self.digest}"

    @property
    def session_prefix(self) -> str:
        return f"{SESSION_PREFIX}{self.digest}"

    def owns_session(self, value: str) -> bool:
        match = _SESSION.fullmatch(value) if isinstance(value, str) else None
        return bool(match and match[1] == self.digest)

    def session_id(self, value: str) -> str:
        if not isinstance(value, str) or not value or len(value) > 256:
            raise HTTPException(422, "会话标识无效")
        if is_reserved_chat("", value):
            if not self.owns_session(value):
                raise HTTPException(404, "会话不存在")
            return value
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]
        return f"{self.session_prefix}{digest}"

    def owns(self, chat) -> bool:
        return bool(
            chat is not None
            and chat.channel == "console"
            and chat.user_id == self.owner
            and self.owns_session(chat.session_id)
        )


def chat_scope() -> PortalChatScope | None:
    if not chat_isolation_enabled():
        return None
    identity = CURRENT_IDENTITY.get()
    if identity is None:
        raise HTTPException(401, "请先通过智观认证")

    from .collaboration_access import SOURCE
    from .sso_settings_store import get_userinfo_url

    realm = get_userinfo_url()
    if identity.source == SOURCE:
        job_id = identity.user.get("job_id")
        if not isinstance(job_id, str) or not job_id or len(job_id) > 200:
            raise HTTPException(401, "协同任务缺少有效归属")
        material = f"\0cron\0{realm}\0{job_id}"
    elif identity.source in {"inoe", "qwenpaw", "mixed"} and identity.user_id:
        material = f"{realm}\0{identity.user_id}"
    else:
        raise HTTPException(401, "请先通过智观认证")
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return PortalChatScope(digest, human=identity.source != SOURCE)


def require_monitor_admin() -> None:
    if not chat_isolation_enabled():
        return
    identity = CURRENT_IDENTITY.get()
    scope = chat_scope()
    if not scope or not scope.human or not identity or not identity.is_admin:
        raise HTTPException(403, "仅 AI 管理员可访问运行监控")


def is_reserved_session(session_id: str) -> bool:
    return str(session_id).casefold().startswith(SESSION_PREFIX)


def is_reserved_chat(owner: str, session_id: str) -> bool:
    return any(
        str(value).casefold().startswith((OWNER_PREFIX, SESSION_PREFIX))
        for value in (owner, session_id)
    )


def reject_reserved_legacy_namespace(owner: str, session_id: str) -> None:
    if is_reserved_chat(owner, session_id):
        raise HTTPException(404, "会话不存在")


async def require_owned_chat(
    manager, chat_id: str, scope: PortalChatScope | None
):
    chat = await manager.get_chat(chat_id)
    if chat is None or (scope is not None and not scope.owns(chat)):
        raise HTTPException(404, "会话不存在")
    if scope is None:
        reject_reserved_legacy_namespace(chat.user_id, chat.session_id)
    return chat


def authorize_chat_payload(
    payload: dict, scope: PortalChatScope | None
) -> None:
    meta = payload["meta"]
    if scope is None:
        reject_reserved_legacy_namespace(
            payload["sender_id"], meta["session_id"]
        )
        return
    if payload["channel_id"] != "console":
        raise HTTPException(422, "该入口仅支持 Portal 会话")
    payload["sender_id"] = meta["user_id"] = scope.owner
    meta["session_id"] = scope.session_id(meta["session_id"])
    # Do not forward runtime-only context, including local project paths.
    context = meta.pop("request_context", None)
    if isinstance(context, dict) and context.get("approval_level") in (
        "smart",
        "strict",
    ):
        meta["request_context"] = {"approval_level": context["approval_level"]}
