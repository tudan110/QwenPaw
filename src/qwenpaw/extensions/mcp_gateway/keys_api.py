# -*- coding: utf-8 -*-
"""30083「配置管理 → MCP 管理 → 对外接入」：登录用户管理自己的 MCP key。

key 生成那一刻的登录人就是 key 的主人；之后外部智能体拿这把 key 调用，
拿到的就是这个人在平台下的权限与数据范围。
"""

from __future__ import annotations

import asyncio
import unicodedata
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request

from .config import GatewaySettings, load_settings
from .key_store import KeyLimitError, get_key_store
from .token_mint import get_cached_minter, MintError

router = APIRouter(prefix="/mcp-keys", tags=["mcp-keys"])

_USER_SOURCES = {"inoe", "qwenpaw", "mixed"}


def _identity(request: Request):
    identity = getattr(request.state, "access_identity", None)
    if identity is None or not identity.user_id:
        raise HTTPException(401, "需要登录")
    if getattr(identity, "source", "") not in _USER_SOURCES:
        raise HTTPException(403, "只有登录用户本人可以管理自己的 MCP key")
    return identity


def _is_admin(identity) -> bool:
    """与管理接口的判定一致：关闭生产守卫时不区分；否则看平台身份是否 AI 管理员。"""
    from qwenpaw.extensions.security.execution_policy import enabled

    return not enabled() or bool(getattr(identity, "is_admin", False))


def connection_info(settings: GatewaySettings) -> dict[str, Any]:
    server = settings.external_server
    return {
        "public_base_url": settings.public_base_url,
        "server": server,
        # 只给 streamable HTTP：Higress 的 SSE 握手不经 ext-auth 鉴权，已关闭（测试报告 H-03）。
        "streamable_path": f"/mcp-servers/{server}",
        "key_header": settings.key_header,
        "gateway_ready": bool(settings.gateway_secret),
        "mint_mode": settings.mint_mode,
    }


_HARD_MAX_DAYS = 36500  # 100 年；再长请选"永久"。防止超大数值让时间计算溢出。


def _parse_validity(body: dict, settings: GatewaySettings) -> dict[str, Any]:
    """有效期三种：permanent（永久）/ days（N 天）/ range（自定义起止，起点可留空=立即）。

    key 与登录会话无关：页面登录过期、关掉浏览器，外部照样能用，直到到期或被吊销；
    主人账号在平台被停用时立即失效（authz 每次调用都查账号状态）。
    没指定有效期时按默认天数；永久必须明确选择（测试报告 H-04）。
    """
    import math
    import time

    raw_kind = body.get("validity")
    if raw_kind is not None and not isinstance(raw_kind, str):
        raise HTTPException(400, "validity 只能是 permanent / days / range")
    kind = (raw_kind or "").strip().lower() or "days"
    now = time.time()
    limit_days = _HARD_MAX_DAYS if settings.key_allow_permanent else settings.key_max_days
    max_seconds = limit_days * 86400

    def _number(name: str, raw: Any) -> float:
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise HTTPException(400, f"{name} 不是有效的数值")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise HTTPException(400, f"{name} 不是有效的数值") from None
        if not math.isfinite(value):
            raise HTTPException(400, f"{name} 不是有效的数值")
        return value

    def _ts(name: str) -> float | None:
        raw = body.get(name)
        if raw in (None, ""):
            return None
        value = _number(name, raw)
        value = value / 1000 if value > 1e11 else value  # 兼容毫秒
        if value <= 0 or value > now + max_seconds:
            raise HTTPException(400, f"{name} 超出允许范围（最长 {limit_days} 天）")
        return value

    if kind == "permanent":
        if not settings.key_allow_permanent:
            raise HTTPException(400, "本环境不允许生成永久有效的 key，请选择有效期")
        return {"permanent": True}
    if kind == "days":
        raw = body.get("expires_days")
        if raw in (None, ""):
            days = min(settings.key_default_days, limit_days)
        else:
            value = _number("expires_days", raw)
            if value != int(value):
                raise HTTPException(400, "有效期天数必须是整数")
            days = int(value)
        if days < 1 or days > limit_days:
            raise HTTPException(400, f"有效期需在 1–{limit_days} 天之间")
        return {"days": days}
    if kind == "range":
        not_before, expires_at = _ts("not_before"), _ts("expires_at")
        if expires_at is None:
            raise HTTPException(400, "自定义时间范围需要填写失效时间")
        if not_before is not None and not_before <= now:
            not_before = None  # 起点在过去 = 立即生效
        start = not_before or now
        if expires_at <= start:
            raise HTTPException(400, "失效时间必须晚于生效时间和当前时间")
        return {"expires_at": expires_at, "not_before": not_before}
    raise HTTPException(400, "validity 只能是 permanent / days / range")


@router.get("")
async def list_my_keys(request: Request) -> dict[str, Any]:
    identity = _identity(request)
    settings = load_settings()
    keys = await asyncio.to_thread(get_key_store().list_keys, identity.user_id)
    return {
        "user": {
            "user_id": identity.user_id,
            "username": str(identity.user.get("username") or ""),
            "nick_name": str(identity.user.get("nickName") or ""),
        },
        "can_manage_ai": _is_admin(identity),
        "can_create": identity.user_id not in settings.deny_user_ids,
        "limits": {
            "default_days": min(settings.key_default_days, settings.key_max_days),
            "max_days": settings.key_max_days,
            "max_active": settings.key_max_per_user,
            "allow_permanent": settings.key_allow_permanent,
        },
        "connection": connection_info(settings),
        "keys": [record.to_public() for record in keys],
    }


@router.post("")
async def create_key(request: Request, body: dict = Body(...)) -> dict[str, Any]:
    identity = _identity(request)
    if getattr(identity, "source", "") not in {"qwenpaw", "mixed"}:
        # 生成 key 只认 30083 的浏览器会话：直接拿平台令牌（比如从日志里捡到的）不能
        # 把它变成长期 key（MCP 测试 H-04 缓解；根治靠资产中心不再打印令牌 C3）。
        raise HTTPException(403, "请在 30083 页面上生成 MCP key")
    settings = load_settings()
    if identity.user_id in settings.deny_user_ids:
        raise HTTPException(403, "当前账号已被配置为不允许生成对外 MCP key，请联系管理员")
    raw_name = body.get("name")
    if not isinstance(raw_name, str):
        raise HTTPException(400, "名称必填，最多 40 个字")
    name = raw_name.strip()
    if any(unicodedata.category(ch)[0] == "C" for ch in name):
        raise HTTPException(400, "名称不能包含控制字符")
    if not name or len(name) > 40:
        raise HTTPException(400, "名称必填，最多 40 个字")
    validity = _parse_validity(body, settings)
    username = str(identity.user.get("username") or "").strip()
    if not username:
        raise HTTPException(502, "登录信息缺少用户名，无法绑定 key")
    phone_enc = ""
    if settings.mint_mode == "oauth2":
        phone = str(identity.user.get("phonenumber") or "").strip()
        if not phone or "*" in phone:
            raise HTTPException(
                409, "当前换票方式按手机号认人，但你的平台账号没有可用手机号，请联系管理员")
        from qwenpaw.security.secret_store import encrypt

        phone_enc = encrypt(phone)
    try:
        record, plaintext = await asyncio.to_thread(
            lambda: get_key_store().create(
                user_id=identity.user_id,
                username=username,
                nick_name=str(identity.user.get("nickName") or ""),
                name=name,
                max_active=settings.key_max_per_user,
                phone_enc=phone_enc,
                **validity,
            )
        )
    except KeyLimitError as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {
        "key": record.to_public(),
        # 明文只在这里出现一次。
        "plaintext": plaintext,
        "connection": connection_info(settings),
    }


@router.delete("/{key_id}")
async def revoke_key(key_id: str, request: Request) -> dict[str, Any]:
    identity = _identity(request)
    store = get_key_store()
    record = await asyncio.to_thread(store.get, key_id)
    if record is None or (record.user_id != identity.user_id and not _is_admin(identity)):
        raise HTTPException(404, "没有这把 key")
    actor = str(identity.user.get("username") or identity.user_id)
    revoked = await asyncio.to_thread(lambda: store.revoke(key_id, actor=actor))
    # 不登出主人的缓存令牌：令牌按人共用、从不交给外部，吊销后 authz 每次调用都会查到 key
    # 已失效；登出反而会让同一个人其它 key 正在进行的调用失败（测试报告 L-12）。
    refreshed = await asyncio.to_thread(store.get, key_id)
    return {"revoked": revoked, "key": refreshed.to_public() if refreshed else None}


@router.get("/{key_id}/audit")
async def key_audit(key_id: str, request: Request) -> dict[str, Any]:
    identity = _identity(request)
    store = get_key_store()
    record = await asyncio.to_thread(store.get, key_id)
    if record is None or (record.user_id != identity.user_id and not _is_admin(identity)):
        raise HTTPException(404, "没有这把 key")
    events = await asyncio.to_thread(lambda: store.list_audit(key_id=key_id, limit=100))
    return {"key": record.to_public(), "events": events}


@router.get("/admin/all")
async def list_all_keys(request: Request) -> dict[str, Any]:
    identity = _identity(request)
    if not _is_admin(identity):
        raise HTTPException(403, "仅 AI 管理员可查看全部 key")
    keys = await asyncio.to_thread(get_key_store().list_keys, None)
    return {"keys": [record.to_public() for record in keys]}
