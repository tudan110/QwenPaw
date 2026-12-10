# -*- coding: utf-8 -*-
"""30083 内部接入：启动时自动建好到智观 Higress 的 MCP 连接，不需要任何人点。

* 每个 Higress MCP Server 一条连接，连接名 = 服务名（alarm、resource、order……），
  技能里写的工具名 ``<服务名>__<工具名>``（如 ``alarm__queryHistoricalAlarms``）保持不变；
* 默认 gateway 注册全量，其余内置业务 Agent 仅补齐各自 Skill 所需的连接；
* 自定义 ``QWENPAW_MCP_INTERNAL_AGENT_ID`` 时保留原有的单 Agent 行为；
* 请求头只放内部 key 占位符（真 key 在发请求时由 ``driver_patch.substitute_internal_key``
  填入，不落盘）；数据权限永远是"当前对话登录人"的平台令牌；
* 没有就建；已有连接仅在主 Agent 沿用原来的地址迁移逻辑，专业 Agent 保持原样。
  保留管理员设的启用/停用状态；删除的默认连接下次启动会补回。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from functools import wraps
from typing import Any

from .config import (
    DEFAULT_INTERNAL_AGENT_ID,
    INTERNAL_KEY_PLACEHOLDER,
    GatewaySettings,
    load_settings,
)

logger = logging.getLogger(__name__)

_PATCH_MARK = "_zhiguan_internal_connection_patched"

# Only shipped INOE services used by each managed workspace's Skills.
# Keep write-only cmdb-edit and separately deployed web-check-app out of this map.
_WORKSPACE_SERVERS = {
    "query": ("alarm", "cmdb-query", "resource"),
    "fault": ("alarm", "cmdb-query", "inspection", "resource"),
    "resource": ("cmdb-query", "resource"),
    "inspection": ("cmdb-query", "inspection"),
    "order": ("order",),
}


def _servers_for_agent(agent_id: str | None, settings: GatewaySettings) -> tuple[str, ...]:
    if agent_id == settings.internal_agent_id:
        return settings.internal_servers
    if settings.internal_agent_id != DEFAULT_INTERNAL_AGENT_ID:
        return ()
    return tuple(server for server in _WORKSPACE_SERVERS.get(agent_id or "", ())
                 if server in settings.internal_servers)


def _ready(settings: GatewaySettings) -> bool:
    return bool(settings.internal_key and settings.internal_mcp_base_url
                and settings.per_user_url_prefixes and settings.internal_servers)


def _fields(settings: GatewaySettings, server: str) -> dict[str, Any]:
    return dict(
        name=server,
        description=f"智观平台 MCP（{server}），经 Higress 按当前对话人权限取数；系统自动维护。",
        enabled=True,
        transport="streamable_http",
        url=settings.internal_mcp_base_url + server,
        headers={settings.key_header: INTERNAL_KEY_PLACEHOLDER},
    )


async def ensure_internal_connections(
    service: Any, settings: GatewaySettings, *, preserve_existing: bool = False,
) -> dict[str, str]:
    """``service`` 是 MCPConfigService。返回 {服务名: created/updated/unchanged}；未部署返回 {}。"""
    if not _ready(settings):
        return {}
    from qwenpaw.app.mcp.schemas import MCPClientCreateRequest, MCPClientUpdateRequest

    from qwenpaw.app.mcp.schemas import MCPAccessPolicy

    existing = {c.key: c for c in await service.list_clients()}
    outcomes: dict[str, str] = {}
    created: list[str] = []
    for server in settings.internal_servers:
        fields = _fields(settings, server)
        current = existing.get(server)
        if current is None:
            await service.create_client(server, MCPClientCreateRequest(**fields))
            created.append(server)
            outcomes[server] = "created"
        elif not preserve_existing and (
            current.url != fields["url"] or current.transport != "streamable_http"
        ):
            fields.pop("enabled")  # 尊重管理员手动停用
            await service.update_client(server, MCPClientUpdateRequest(**fields))
            outcomes[server] = "updated"
            if not any(str(current.url or "").startswith(p) for p in settings.per_user_url_prefixes):
                # 原来指向别处（如 81 上手工建、指向公网 Higress 的连接）= 首次接管：
                # 和新建一样设"全部允许"，升级后不用管理员再去改（现场零配置）。
                created.append(server)
        else:
            outcomes[server] = "unchanged"
    if created:  # 新建的 + 首次接管的
        await _apply_initial_policy(service, created, settings.internal_policy, MCPAccessPolicy)
    return outcomes


async def _wait_reloads(service: Any, timeout: float = 30.0) -> None:
    """等 create/update 触发的后台重载跑完。

    核心 ``DriverManager.reload_driver`` 是"读卡片 → 连接 → 写回卡片"，在它读与写之间
    改的配置会被旧卡片覆盖；所以要先等它跑完再改策略。"""
    driver_config = getattr(service, "_driver_config", None)
    pending = [t for t in getattr(driver_config, "_reload_tasks", ()) if not t.done()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)


async def _apply_initial_policy(service: Any, servers: list[str], effect: str,
                                policy_cls: Any) -> None:
    """首次建连接时设调用策略（默认 allow：对话里直接调用，不逐次弹确认）。
    数据权限仍按对话人本人令牌由平台判定，工具范围由准入闸按菜单限制。"""
    policy = policy_cls.model_validate({"default_effect": effect, "client_overrides": [],
                                        "tool_defaults": [], "tool_overrides": []})
    pending = list(servers)
    for _ in range(3):
        await _wait_reloads(service)
        for server in pending:
            await service.update_policy(server, policy)
        await _wait_reloads(service)
        get_policy = getattr(service, "get_policy", None)
        if get_policy is None:
            return
        pending = [s for s in pending if (await get_policy(s)).default_effect != effect]
        if not pending:
            return
    logger.warning("mcp_gateway: initial policy not applied for %s", pending)


async def _reload_inactive_internal_driver(
    manager: Any, name: str, expected_url: str,
) -> bool:
    """Build a missing runtime handler without rewriting the saved card.

    A normal reload writes its snapshot back after connecting. A background
    retry must not undo a stop, deletion, or edit made during that connection.
    The store and runtime lock here are the same ones the manager uses.
    """
    async def load_card():
        path = await manager._card_store.stored_path(name)
        if path is not None:
            return await manager._card_store.load_path(path)
        return None

    async with manager._lock:
        if name in manager._handlers:
            return True
        card = await load_card()
        if (
            card is None
            or not card.enabled
            or card.protocol != "mcp"
            or card.endpoint.get("transport") != "streamable_http"
            or card.endpoint.get("url") != expected_url
        ):
            return True

    handler = await manager._build_and_init_handler(card)
    published = False
    try:
        async with manager._lock:
            if name in manager._handlers:
                return True
            if await load_card() != card:
                return False
            manager._handlers[name] = handler
            published = True
        logger.info("mcp_gateway: internal driver '%s' recovered", name)
        return True
    finally:
        if not published:
            await manager._shutdown_handler(handler)


async def _recover_internal_drivers(
    manager: Any, settings: GatewaySettings, *, interval: float = 5.0,
    max_interval: float = 30.0,
) -> None:
    pending = set(settings.internal_servers)
    delay = interval

    async def attempt(name: str) -> bool:
        try:
            return await _reload_inactive_internal_driver(
                manager, name, settings.internal_mcp_base_url + name,
            )
        except Exception as exc:
            # No endpoints, headers, or credentials in retry diagnostics.
            logger.debug("mcp_gateway: retrying internal driver '%s' (%s)",
                         name, type(exc).__name__)
            return False

    while pending:
        await asyncio.sleep(delay)
        names = sorted(pending)
        outcomes = await asyncio.gather(*(attempt(name) for name in names))
        pending.difference_update(name for name, done in zip(names, outcomes) if done)
        delay = min(delay * 2, max_interval)


def _schedule_internal_recovery(manager: Any, settings: GatewaySettings) -> None:
    if not _ready(settings):
        return
    task = asyncio.create_task(
        _recover_internal_drivers(manager, settings),
        name="zhiguan-internal-mcp-recovery",
    )
    shutdown_all = manager.shutdown_all

    @wraps(shutdown_all)
    async def shutdown_with_recovery():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await shutdown_all()

    manager.shutdown_all = shutdown_with_recovery


def install_internal_connection() -> bool:
    """Ensure the configured internal connections at each workspace startup."""
    from qwenpaw.app.workspace import workspace as workspace_module

    original = workspace_module.create_driver_service
    if getattr(original, _PATCH_MARK, False):
        return True

    @wraps(original)
    async def create_driver_service(ws, service):
        result = await original(ws, service)
        settings = load_settings()
        agent_id = getattr(ws, "agent_id", None)
        servers = _servers_for_agent(agent_id, settings)
        if servers and _ready(settings):
            try:
                from qwenpaw.app.mcp.config_service import MCPConfigService

                workspace_settings = replace(settings, internal_servers=servers)
                outcomes = await ensure_internal_connections(
                    MCPConfigService(ws), workspace_settings,
                    preserve_existing=agent_id != settings.internal_agent_id,
                )
                logger.info("mcp_gateway: workspace %s internal MCP connections %s",
                            agent_id, outcomes)
                _schedule_internal_recovery(result, workspace_settings)
            except Exception:  # never block agent startup
                logger.warning("mcp_gateway: ensure internal MCP connections failed",
                               exc_info=True)
        return result

    setattr(create_driver_service, _PATCH_MARK, True)
    workspace_module.create_driver_service = create_driver_service
    return True
