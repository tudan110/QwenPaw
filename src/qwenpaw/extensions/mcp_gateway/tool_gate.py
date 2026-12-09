# -*- coding: utf-8 -*-
"""工具准入闸：MCP 工具 ↔ 平台菜单。

调用人在平台"角色管理"里被勾了哪些菜单（``/admin/menu/getRouters/{system}``
按他本人令牌返回的菜单树），AI 就能用对应的工具。不按 ``getInfo`` 的
``permissions`` 判断：实测只勾了"告警中心"菜单的账号 permissions 为空。

判断结果交给 Higress mcp-server 插件的 ``x-envoy-allow-mcp-tools`` 请求头，
由网关统一过滤 tools/list 与 tools/call（内外部调用方同一道闸）。
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

logger = logging.getLogger(__name__)

ALLOW_TOOLS_HEADER = "x-envoy-allow-mcp-tools"
# 一个肯定不存在的工具名：表示"一个都不放"（不依赖插件对空值的解释）。
NO_TOOLS = "__zhiguan_no_tool__"


@dataclass(frozen=True)
class ServerRule:
    menus: tuple[str, ...] = ()
    # None 表示 "*"：该 server 全部工具共用 server 级菜单要求。
    tools: dict[str, tuple[str, ...] | None] | None = None


@dataclass(frozen=True)
class GateConfig:
    default_effect: str = "deny"
    admin_user_ids: frozenset[str] = frozenset({"1"})
    servers: dict[str, ServerRule] = field(default_factory=dict)


@dataclass(frozen=True)
class AllowDecision:
    all_tools: bool
    tools: tuple[str, ...] = ()

    def header_value(self) -> str | None:
        """None = 不限制（不下发头）；否则逗号分隔的放行工具名。"""
        if self.all_tools:
            return None
        return ",".join(self.tools) if self.tools else NO_TOOLS


def _names(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise ValueError("menus 必须是字符串或字符串列表")
    return tuple(str(v).strip() for v in value if str(v).strip())


def parse_gate_config(data: Any) -> GateConfig:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("工具准入闸配置必须是映射")
    effect = str(data.get("default_effect") or "deny").lower()
    if effect not in {"deny", "allow"}:
        raise ValueError("default_effect 只能是 deny 或 allow")
    servers: dict[str, ServerRule] = {}
    for name, raw in (data.get("servers") or {}).items():
        raw = raw or {}
        if not isinstance(raw, dict):
            raise ValueError(f"server {name} 配置必须是映射")
        tools_raw = raw.get("tools", "*")
        tools: dict[str, tuple[str, ...] | None] | None
        if tools_raw in ("*", None):
            tools = None
        elif isinstance(tools_raw, dict):
            tools = {}
            for tool, spec in tools_raw.items():
                if spec is None or spec == {}:
                    tools[str(tool)] = None
                elif isinstance(spec, dict):
                    tools[str(tool)] = (
                        _names(spec["menus"]) if "menus" in spec else None
                    )
                else:
                    tools[str(tool)] = _names(spec)
        elif isinstance(tools_raw, list):
            tools = {str(tool): None for tool in tools_raw}
        else:
            raise ValueError(f"server {name} 的 tools 只能是 '*'、列表或映射")
        servers[str(name)] = ServerRule(_names(raw.get("menus")), tools)
    return GateConfig(
        default_effect=effect,
        admin_user_ids=frozenset(str(v) for v in _names(data.get("admin_user_ids", ["1"]))),
        servers=servers,
    )


_CONFIG_CACHE: dict[Path, tuple[float, GateConfig]] = {}


def load_gate_config(path: Path) -> GateConfig:
    """按文件修改时间缓存；文件坏了沿用上一版并告警，没有上一版就全拒。"""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        logger.warning("mcp_gateway: tool gate file missing: %s", path)
        return _CONFIG_CACHE.get(path, (0, GateConfig()))[1]
    cached = _CONFIG_CACHE.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        config = parse_gate_config(yaml.safe_load(path.read_text("utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logger.error("mcp_gateway: invalid tool gate file %s: %s", path, exc)
        return cached[1] if cached else GateConfig()
    _CONFIG_CACHE[path] = (mtime, config)
    return config


def flatten_menus(routers: Any) -> set[str]:
    """菜单树 → 可匹配的名字集合：标题、路由 name、path、完整 path。"""
    found: set[str] = set()

    def walk(nodes: Any, parent: str) -> None:
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, dict):
                continue
            meta = node.get("meta") if isinstance(node.get("meta"), dict) else {}
            path = str(node.get("path") or "").strip()
            full = path if path.startswith("/") else f"{parent.rstrip('/')}/{path}"
            for value in (meta.get("title"), node.get("name"), node.get("menuName"),
                          path, full):
                if value and str(value).strip():
                    found.add(str(value).strip())
            walk(node.get("children"), full if path else parent)

    walk(routers, "")
    return found


def _matches(required: tuple[str, ...], menus: set[str]) -> bool:
    if not required:
        # 没配菜单（含空字符串）一律拒绝，不能变成"谁都能用"（测试报告 M-03）；超管另有放行。
        return False
    folded = {m.casefold() for m in menus}
    return any(r in menus or r.casefold() in folded for r in required)


def decide(config: GateConfig, server: str, user_id: str,
           menus: set[str]) -> AllowDecision:
    if user_id and user_id in config.admin_user_ids:
        return AllowDecision(all_tools=True)
    rule = config.servers.get(server)
    if rule is None:
        return AllowDecision(all_tools=config.default_effect == "allow")
    if rule.tools is None:
        return AllowDecision(all_tools=_matches(rule.menus, menus))
    allowed = tuple(
        tool for tool, required in rule.tools.items()
        if _matches(rule.menus if required is None else required, menus)
    )
    return AllowDecision(all_tools=False, tools=allowed)


class MenuFetcher:
    """按调用人本人令牌取他的菜单树（带短缓存，缓存键不含令牌明文）。"""

    def __init__(self, *, base_url: str, system: str, cache_seconds: int,
                 client: httpx.AsyncClient | None = None, clock=time.monotonic) -> None:
        self._base = base_url.rstrip("/")
        self._system = system
        self._ttl = cache_seconds
        self._client = client
        self._clock = clock
        self._cache: dict[str, tuple[float, set[str]]] = {}

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0),
                                             trust_env=False, follow_redirects=False)
        return self._client

    async def menus_for(self, token: str) -> set[str]:
        key = hashlib.sha256(token.encode()).hexdigest()
        now = self._clock()
        cached = self._cache.get(key)
        if cached and cached[0] > now:
            return set(cached[1])
        try:
            response = await self._http().get(
                f"{self._base}/admin/menu/getRouters/{self._system}",
                headers={"Authorization": f"Bearer {token}"},
            )
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PermissionError("取调用人平台菜单失败") from exc
        if response.status_code != 200 or not isinstance(body, dict) \
                or str(body.get("code")) != "200":
            raise PermissionError("平台拒绝返回调用人菜单（令牌无效或无权限）")
        menus = flatten_menus(body.get("data"))
        if self._ttl > 0:
            if len(self._cache) > 2048:
                self._cache.clear()
            self._cache[key] = (now + self._ttl, menus)
        return set(menus)
