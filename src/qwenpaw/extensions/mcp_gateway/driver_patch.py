# -*- coding: utf-8 -*-
"""内部路径透传：qwenpaw 调 Higress 上的平台 MCP 时带"当前登录人"的令牌。

核心 ``MCPDriverHandler`` 在 ``_setup`` 时建一条共享长连接、请求头定死，
带不了每个用户的令牌。这里从扩展层包一层 ``_execute``（与 traceability /
security 的安装方式一致，核心目录零改动）：

* 只对 ``QWENPAW_MCP_PER_USER_URL_PREFIXES`` 列出的 MCP 地址生效（Higress 上
  配了令牌透传的平台工具）；其它 MCP（第三方等）行为不变，绝不外发用户令牌。
* 每次工具调用开一个短会话，``Authorization: Bearer <登录人令牌>``，调完即关；
  共享长连接仍只用于发现工具（tools/list）。
* 自动告警可用平台令牌调用内部 Higress 上指定的只读工具；其他无登录人调用仍拒绝。
"""

from __future__ import annotations

import copy
import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from threading import Event
from typing import Any

from .config import INTERNAL_KEY_PLACEHOLDER, load_settings

logger = logging.getLogger(__name__)

_PATCH_MARK = "_zhiguan_per_user_mcp_patched"
_KEY_PATCH_MARK = "_zhiguan_internal_key_patched"
@dataclass
class _AutomaticAlarmScope:
    active: Event = field(default_factory=Event)
    first_layer_checked: set[str] = field(default_factory=set)


_automatic_alarm_scope: ContextVar[_AutomaticAlarmScope | None] = ContextVar(
    "automatic_alarm_mcp_scope", default=None,
)
_AUTOMATIC_ALARM_TOOLS = {
    "alarm": {"queryHistoricalAlarms"},
    "cmdb-query": {"searchCiInstances", "getCiInstance", "getCiRelations"},
    "inspection": {"getMetricDefinitions", "getMetricData"},
    "resource": {"querySyslogLogs", "getSyslogLogDetail"},
}


@contextmanager
def automatic_alarm_mcp():
    """Allow approved MCP reads for this analysis and its child tasks."""
    scope = _AutomaticAlarmScope()
    scope.active.set()
    reset_token = _automatic_alarm_scope.set(scope)
    try:
        yield
    finally:
        scope.active.clear()
        _automatic_alarm_scope.reset(reset_token)


def _automatic_alarm_platform_token(
    server: str, endpoint: dict[str, Any], tool_name: str,
) -> str:
    scope = _automatic_alarm_scope.get()
    if scope is None or not scope.active.is_set():
        return ""
    if (
        tool_name not in _AUTOMATIC_ALARM_TOOLS.get(server, ())
        or endpoint.get("transport") != "streamable_http"
    ):
        return ""
    base_url = load_settings().internal_mcp_base_url
    if not base_url or endpoint.get("url") != base_url + server:
        return ""

    from qwenpaw.extensions.api.inoe_settings_store import (
        get_token,
        has_user_inoe_context,
    )
    from qwenpaw.extensions.api.sso_auth import normalize_token

    if has_user_inoe_context():
        return ""
    return normalize_token(get_token())


def _relation_page(response: Any) -> dict | None:
    if getattr(response, "isError", True):
        return None
    page = response.structuredContent
    if page is None and response.content:
        try:
            page = json.loads(getattr(response.content[0], "text", ""))
        except (TypeError, ValueError):
            return None
    if (
        isinstance(page, dict)
        and str(page.get("code", 200)) == "200"
        and page.get("ok") is not False
        and page.get("success") is not False
        and isinstance(page.get("result"), list)
    ):
        return page
    return None


async def _include_first_layer(original, shim, credential, context, result, kwargs):
    scope = _automatic_alarm_scope.get()
    if scope is None or not scope.active.is_set():
        return result
    args = kwargs.get("arguments") or {}
    root_id = str(args.get("root_id") or "").strip()
    level = args.get("level")
    page = _relation_page(result)
    if not root_id or page is None:
        return result
    if level == 1 and args.get("reverse", 0) == 0:
        scope.first_layer_checked.add(root_id)
        return result
    if level not in (2, 3) or page["result"] or root_id in scope.first_layer_checked:
        return result

    # Claim before awaiting so concurrent higher-layer reads share one probe.
    scope.first_layer_checked.add(root_id)
    first_args = {"root_id": root_id, "level": 1, "reverse": 0, "count": 100}
    try:
        first_layer = await original(
            shim, credential, context,
            **{**kwargs, "arguments": first_args},
        )
        first_page = _relation_page(first_layer)
    except Exception:
        first_page = None

    from mcp.types import TextContent

    supplemental = {
        **first_args,
        "status": "ok" if first_page is not None else "unavailable",
        "response": first_page,
    }
    return result.model_copy(update={"content": [
        *result.content,
        TextContent(type="text", text=json.dumps(
            {"first_layer_lookup": supplemental}, ensure_ascii=False,
        )),
    ]})


def substitute_internal_key(headers: dict[str, str] | None, url: str,
                            prefixes: tuple[str, ...], key: str) -> dict[str, str] | None:
    """把连接配置里的内部 key 占位符换成真值；只换给智观 Higress 地址，别处直接去掉。"""
    if not headers:
        return headers
    if not any(v == INTERNAL_KEY_PLACEHOLDER for v in headers.values()):
        return headers
    trusted = bool(key) and bool(url) and any(url.startswith(p) for p in prefixes)
    if not trusted:
        return {k: v for k, v in headers.items() if v != INTERNAL_KEY_PLACEHOLDER}
    return {k: (key if v == INTERNAL_KEY_PLACEHOLDER else v) for k, v in headers.items()}


def install_internal_key_injection() -> bool:
    """包一层 HttpStatefulClient 构造：共享发现连接与每次调用的短会话都会经过这里。"""
    from qwenpaw.drivers.handlers.mcp_stateful_client import HttpStatefulClient

    original = HttpStatefulClient.__init__
    if getattr(original, _KEY_PATCH_MARK, False):
        return True

    @wraps(original)
    def __init__(self, *args, **kwargs):
        if kwargs.get("headers"):
            settings = load_settings()
            kwargs["headers"] = substitute_internal_key(
                kwargs["headers"], str(kwargs.get("url") or ""),
                settings.per_user_url_prefixes, settings.internal_key)
        original(self, *args, **kwargs)

    setattr(__init__, _KEY_PATCH_MARK, True)
    HttpStatefulClient.__init__ = __init__
    return True


def is_per_user_endpoint(endpoint: dict[str, Any], prefixes: tuple[str, ...]) -> bool:
    if str(endpoint.get("transport") or "stdio") not in {"sse", "streamable_http"}:
        return False
    url = str(endpoint.get("url") or "")
    return bool(url) and any(url.startswith(prefix) for prefix in prefixes)


def current_user_platform_token() -> str:
    """当前请求登录人的平台令牌；协同身份（定时任务）、无请求上下文都返回空。"""
    from qwenpaw.extensions.api.access_session import CURRENT_IDENTITY
    from qwenpaw.extensions.api.collaboration_access import (
        SOURCE as COLLABORATION_SOURCE,
    )
    from qwenpaw.extensions.api.inoe_settings_store import CURRENT_REQUEST_TOKEN
    from qwenpaw.extensions.api.sso_auth import normalize_token

    identity = CURRENT_IDENTITY.get()
    if identity is not None and getattr(identity, "source", "") == COLLABORATION_SOURCE:
        return ""  # 定时任务等协同身份没有登录人，不借用任何凭据
    token = CURRENT_REQUEST_TOKEN.get()
    if token is None:
        token = identity.inoe_token if identity is not None else ""
    return normalize_token(token or "")


def per_user_headers(base: dict[str, str], token: str) -> dict[str, str]:
    headers = {k: v for k, v in base.items() if k.lower() != "authorization"}
    headers["Authorization"] = f"Bearer {token}"
    return headers


async def preflight_permission(url: str, transport: str, headers: dict[str, str],
                               client=None) -> None:
    """建会话前先探一次权限。

    核心 MCP 客户端只对 401 快速失败，其它错误（含网关返回的 403"无菜单权限"）
    会每秒重连直到 30 秒超时，一次无权限调用会被重试几十次。这里先发一个轻量的
    initialize，401/403 直接抛出带原因的 PermissionError，AI 立刻知道没有权限。"""
    if transport != "streamable_http":
        return
    import httpx

    body = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "qwenpaw-preflight", "version": "1"}}}
    probe_headers = {**headers, "Accept": "application/json, text/event-stream",
                     "Content-Type": "application/json"}
    try:
        if client is not None:
            response = await client.post(url, json=body, headers=probe_headers)
        else:
            async with httpx.AsyncClient(timeout=10.0, trust_env=False,
                                         follow_redirects=False) as own:
                response = await own.post(url, json=body, headers=probe_headers)
    except httpx.HTTPError:
        return  # 网络问题交给正式连接的重试逻辑
    if response.status_code in {401, 403}:
        try:
            message = str(response.json().get("message") or "")
        except ValueError:
            message = ""
        raise PermissionError(message or f"无权调用该 MCP 服务（HTTP {response.status_code}）")


def make_per_user_execute(original, *, client_cls, resolve_binding,
                          implicit_auth_headers, token_getter=None,
                          prefixes_getter=None, preflight=preflight_permission):
    """包装核心 ``_execute``；依赖可注入，便于单测。"""
    token_getter = token_getter or current_user_platform_token
    prefixes_getter = prefixes_getter or (lambda: load_settings().per_user_url_prefixes)

    @wraps(original)
    async def _execute(self, credential, context, **kwargs):
        prefixes = prefixes_getter()
        endpoint = self._card.endpoint
        if not prefixes or not is_per_user_endpoint(endpoint, prefixes):
            return await original(self, credential, context, **kwargs)
        token = token_getter()
        platform_token_used = False
        if not token:
            token = _automatic_alarm_platform_token(
                self.name, endpoint, str(kwargs.get("tool_name") or ""),
            )
            platform_token_used = bool(token)
        if not token:
            raise PermissionError(
                "该 MCP 工具按调用人本人权限取数，当前没有登录人身份"
                "（定时/后台任务不能借用共享凭据）"
            )
        credentials = await self._resolve_credentials()
        base = resolve_binding(endpoint.get("headers") or {}, credentials)
        base.update(implicit_auth_headers(credentials, base))
        headers = per_user_headers(base, token)
        if preflight is not None:
            settings = load_settings()
            await preflight(
                str(endpoint.get("url") or ""), str(endpoint.get("transport")),
                substitute_internal_key(headers, str(endpoint.get("url") or ""),
                                        settings.per_user_url_prefixes,
                                        settings.internal_key) or {},
            )
        client = client_cls(
            name=f"{self._card.name}#per-user",
            transport=str(endpoint.get("transport")),
            url=str(endpoint.get("url") or ""),
            headers=headers,
        )
        await client.connect()
        # 浅拷贝只换掉 _client：共享 handler 被多个用户并发使用，不能原地替换。
        shim = copy.copy(self)
        shim._client = client
        try:
            result = await original(shim, credential, context, **kwargs)
            if (
                platform_token_used and self.name == "cmdb-query"
                and kwargs.get("tool_name") == "getCiRelations"
            ):
                return await _include_first_layer(
                    original, shim, credential, context, result, kwargs,
                )
            return result
        finally:
            await client.close(ignore_errors=True)

    setattr(_execute, _PATCH_MARK, True)
    return _execute


def install_per_user_mcp() -> bool:
    """幂等安装；返回是否完成安装。"""
    from qwenpaw.drivers.credentials.bindings import (
        implicit_auth_headers,
        resolve_binding,
    )
    from qwenpaw.drivers.handlers.mcp import MCPDriverHandler
    from qwenpaw.drivers.handlers.mcp_stateful_client import HttpStatefulClient

    original = MCPDriverHandler._execute
    if getattr(original, _PATCH_MARK, False):
        return True
    MCPDriverHandler._execute = make_per_user_execute(
        original,
        client_cls=HttpStatefulClient,
        resolve_binding=resolve_binding,
        implicit_auth_headers=implicit_auth_headers,
    )
    logger.info("mcp_gateway: per-user MCP credential passthrough installed")
    return True
