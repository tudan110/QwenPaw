# -*- coding: utf-8 -*-
"""Higress ext-auth 的鉴权服务：认 key、换票、算工具白名单。

Higress 每个 MCP 请求转发前先问这里（forward_auth 模式）。三种来人：

1. 外部智能体：``X-API-Key: zgk_...``（某个真人的 key）
   → 查出 key 主人 → 现签他本人的平台令牌 → 回 ``Authorization: Bearer <令牌>``
     + ``x-envoy-allow-mcp-tools``；Higress 用它们覆盖原请求头，mcp-server
     插件再把令牌透传给平台。
2. 内部 qwenpaw：``X-API-Key: <内部 key>`` + ``Authorization: Bearer <登录人令牌>``
   → 校验令牌是谁 → 只回工具白名单，令牌原样透传（不换票）。
   内部 key 不带令牌时只能做发现（tools/list），调用会被平台 401。
3. 其它：401。

本接口不走 SSO 中间件，靠共享密钥头 ``X-Zhiguan-Gateway-Secret``（+可选来源网段）。
"""

from __future__ import annotations

import hmac
import logging
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .config import GatewaySettings, load_settings
from .key_store import KeyRecord, get_key_store
from .token_mint import KeyOwner, MintError, get_cached_minter
from .tool_gate import (
    ALLOW_TOOLS_HEADER,
    NO_TOOLS,
    MenuFetcher,
    decide,
    load_gate_config,
)

# 一个工具都没有权限时直接拒绝：Higress 过滤成空列表时会回 "tools": null，
# 标准 MCP 客户端会报格式错误，不如在这里给出明确的 403。
_NO_TOOLS_MESSAGE = "你在平台上没有使用该 MCP 服务的菜单权限（请联系管理员在角色管理里授权）"

logger = logging.getLogger(__name__)

SECRET_HEADER = "X-Zhiguan-Gateway-Secret"
USER_HEADER = "x-zhiguan-mcp-user"
_SERVER_RE = re.compile(r"/mcp-servers/([^/?#]+)")
_AUDIT_INTERVAL_SECONDS = 60.0

router = APIRouter(prefix="/mcp-gateway", tags=["mcp-gateway"])

_validator = None
_fetchers: dict[tuple, MenuFetcher] = {}
_last_audit: dict[str, float] = {}


def _get_validator():
    global _validator
    if _validator is None:
        from qwenpaw.extensions.api.sso_auth import InoeTokenValidator

        # 只缓存 5 秒：平台踢掉会话（停用账号）后几秒内内部调用也随之失效。
        _validator = InoeTokenValidator(ttl_seconds=5.0)
    return _validator


def _get_fetcher(settings: GatewaySettings) -> MenuFetcher:
    from qwenpaw.extensions.api import inoe_settings_store

    base = settings.menu_base_url or inoe_settings_store.get_base_url()
    key = (base, settings.menu_system, settings.menu_cache_seconds)
    fetcher = _fetchers.get(key)
    if fetcher is None:
        fetcher = MenuFetcher(base_url=base, system=settings.menu_system,
                              cache_seconds=settings.menu_cache_seconds)
        _fetchers.clear()
        _fetchers[key] = fetcher
    return fetcher


def _deny(status: int, error: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": error, "message": message},
        headers={"Cache-Control": "no-store"},
    )


def server_from_request(request: Request, rest: str = "") -> str:
    for candidate in (
        request.headers.get("X-Original-Uri", ""),
        request.headers.get("X-Forwarded-Uri", ""),
        request.headers.get("X-Envoy-Original-Path", ""),
        "/" + rest.lstrip("/") if rest else "",
        request.url.path,
    ):
        match = _SERVER_RE.search(candidate or "")
        if match:
            return match.group(1)
    return ""


def _owner(record: KeyRecord) -> KeyOwner:
    phone = ""
    if record.phone_enc:
        try:
            from qwenpaw.security.secret_store import decrypt

            phone = decrypt(record.phone_enc) or ""
        except Exception:  # pragma: no cover - key material unavailable
            logger.warning("mcp_gateway: cannot decrypt key owner phone")
    return KeyOwner(user_id=record.user_id, username=record.username, phone=phone)


def _audit_use(record: KeyRecord, server: str, uri: str) -> None:
    store = get_key_store()
    store.touch(record.key_id)
    now = time.monotonic()
    if now - _last_audit.get(record.key_id, -1e9) < _AUDIT_INTERVAL_SECONDS:
        return
    _last_audit[record.key_id] = now
    store.audit("use", key_id=record.key_id, user_id=record.user_id,
                username=record.username,
                detail=f"server={server}; uri={uri[:200]}")


async def _allow_header(settings: GatewaySettings, server: str, user_id: str,
                        token: str) -> str | None:
    menus = await _get_fetcher(settings).menus_for(token)
    decision = decide(load_gate_config(settings.tool_gate_file), server, user_id, menus)
    return decision.header_value()


@router.api_route("/authz", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"])
@router.api_route("/authz/{rest:path}",
                  methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"])
async def authz(request: Request, rest: str = ""):
    settings = load_settings()
    if any(h in request.headers for h in ("x-forwarded-for", "x-real-ip", "forwarded")):
        # Higress ext-auth 直接调 qwenpaw 的 Service，不带转发头；带转发头说明是经门户 nginx
        # 等代理转进来的（/copaw-api/…、/api/… 都转给 qwenpaw），一律拒绝（MCP 测试 N-02）。
        return _deny(403, "untrusted_route", "鉴权接口只接受 MCP 网关在集群内直接调用")
    if not settings.gateway_secret:
        return _deny(503, "not_configured", "智观未配置 MCP 网关共享密钥")
    supplied = request.headers.get(SECRET_HEADER, "")
    if not hmac.compare_digest(supplied.encode(), settings.gateway_secret.encode()):
        logger.warning("mcp_gateway: authz call without valid gateway secret")
        return _deny(401, "untrusted_gateway", "调用方不是受信 MCP 网关")
    if not settings.caller_allowed(request.client.host if request.client else None):
        return _deny(403, "untrusted_source", "调用来源不在允许网段")

    server = server_from_request(request, rest)
    uri = request.headers.get("X-Original-Uri", "") or request.url.path
    key = request.headers.get(settings.key_header, "").strip()
    if not key:
        return _deny(401, "missing_key", f"缺少 {settings.key_header}")
    if "," in key:
        # 重复的 key 头会被拼成逗号分隔：不猜用哪一个，直接拒绝（测试报告 L-07）。
        return _deny(401, "invalid_key", f"{settings.key_header} 只能有一个")

    # ---- 内部 qwenpaw：透传登录人令牌，只算白名单 ----
    if settings.internal_key and hmac.compare_digest(
        key.encode(), settings.internal_key.encode()
    ):
        from qwenpaw.extensions.api import sso_settings_store
        from qwenpaw.extensions.api.sso_auth import normalize_token

        token = normalize_token(request.headers.get("Authorization", ""))
        if not token:
            return JSONResponse({"ok": True, "caller": "internal-discovery"},
                                headers={"Cache-Control": "no-store"})
        try:
            user = await _get_validator().validate(
                token, sso_settings_store.get_userinfo_url())
            user_id = str(user.get("userId") or "").strip()
            # 平台停用账号不会踢掉已有会话：内部调用也要现查账号状态。
            await get_cached_minter(settings).ensure_active(
                KeyOwner(user_id=user_id, username=str(user.get("username") or "")),
                who="当前登录账号")
            header = await _allow_header(settings, server, user_id, token)
        except PermissionError as exc:
            return _deny(403, "menu_unavailable", str(exc))
        except MintError as exc:
            status = exc.status_code if exc.status_code in {401, 403, 503} else 502
            # 503 = 平台暂时确认不了账号状态，不是账号被停用：错误码也要如实说（MCP 测试 X-16）
            return _deny(status, "platform_unavailable" if status == 503 else "account_inactive",
                         str(exc))
        except Exception as exc:  # HTTPException from validator
            status = getattr(exc, "status_code", 502)
            return _deny(401 if status == 401 else 502, "invalid_user_token",
                         str(getattr(exc, "detail", "")) or "登录令牌校验失败")
        if header == NO_TOOLS:
            return _deny(403, "no_tools", _NO_TOOLS_MESSAGE)
        headers = {"Cache-Control": "no-store",
                   USER_HEADER: str(user.get("username") or user_id)}
        if header is not None:
            headers[ALLOW_TOOLS_HEADER] = header
        return JSONResponse({"ok": True, "caller": "internal"}, headers=headers)

    # ---- 外部：key → 本人 → 现签本人令牌 ----
    store = get_key_store()
    record = store.resolve(key)
    if record is None:
        return _deny(401, "invalid_key", "MCP key 无效、未到生效时间、已过期或已吊销")
    if server != settings.external_server:
        # 对外 key 只能用对外汇总服务（只读工具）。各业务服务（含 cmdb-edit 写工具）只给
        # 30083 内部用（内部 key + 登录人令牌）。超管的 key 也一样（测试报告 F-01）。
        store.audit("deny", key_id=record.key_id, user_id=record.user_id,
                    username=record.username, detail=f"scope: server={server}")
        return _deny(403, "external_scope",
                     f"对外 MCP key 只能访问 /mcp-servers/{settings.external_server}")
    owner = _owner(record)
    minter = get_cached_minter(settings)
    header: str | None = None
    for attempt in (1, 2):
        try:
            token = await minter.token_for(owner)
        except MintError as exc:
            reason = "platform_unavailable" if exc.status_code == 503 else "mint"
            store.audit("deny", key_id=record.key_id, user_id=record.user_id,
                        username=record.username, detail=f"{reason}: {exc}")
            status = exc.status_code if exc.status_code in {401, 403, 503} else 502
            return _deny(status, "platform_unavailable" if status == 503 else "mint_failed",
                         str(exc))
        try:
            header = await _allow_header(settings, server, record.user_id, token)
            break
        except PermissionError as exc:
            if attempt == 1:
                # 缓存的令牌可能已在平台侧失效（被踢下线等）：丢掉重签一次。
                minter.invalidate(owner.user_id, owner.username)
                continue
            store.audit("deny", key_id=record.key_id, user_id=record.user_id,
                        username=record.username, detail=f"menu: {exc}")
            return _deny(403, "menu_unavailable", str(exc))
    if header == NO_TOOLS:
        store.audit("deny", key_id=record.key_id, user_id=record.user_id,
                    username=record.username, detail=f"no tools: server={server}")
        return _deny(403, "no_tools", _NO_TOOLS_MESSAGE)
    _audit_use(record, server, uri)
    headers = {
        "Cache-Control": "no-store",
        "Authorization": f"Bearer {token}",
        USER_HEADER: record.username,
    }
    if header is not None:
        headers[ALLOW_TOOLS_HEADER] = header
    return JSONResponse({"ok": True, "caller": "external"}, headers=headers)
