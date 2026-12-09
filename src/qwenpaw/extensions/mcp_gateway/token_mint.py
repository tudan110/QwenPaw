# -*- coding: utf-8 -*-
"""换票适配器：按 key 的主人现签"他本人"的平台令牌。

两种实现，切换只改 ``QWENPAW_MCP_TOKEN_MINT_MODE``：

* ``inner``（默认、最终形态）：调平台 auth 服务新增的
  ``POST /inner/token-by-username``（集群内直连，带 ``from-source: inner`` 与
  ``X-Zhiguan-Secret``）。按用户名认人，不需要密码、手机号。
* ``oauth2``（平台未出新镜像前的顶替）：平台已有的委托登录
  ``/oauth2/authorize`` + ``/oauth2/token``，按手机号认人、HMAC 签名。

外面再包一层按人缓存：平台 ``createToken`` 每签一次就在 Redis 建一个
12 小时会话，不能每次工具调用都签。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import httpx

from .config import GatewaySettings

logger = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
# 平台 createToken 的 expires_in 单位是分钟（若依默认 720）。
_DEFAULT_EXPIRES_MINUTES = 720
_REFRESH_MARGIN_SECONDS = 300
# 轮换后旧令牌延迟登出：Higress 可能还拿着它在调平台（测试报告"轮换时进行中的请求"）。
_ROTATION_GRACE_SECONDS = 60.0


class MintError(Exception):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class KeyOwner:
    user_id: str
    username: str
    phone: str = ""


@dataclass(frozen=True)
class MintedToken:
    token: str
    expires_at: float


class TokenMinter(Protocol):
    async def mint(self, owner: KeyOwner) -> MintedToken: ...

    async def revoke(self, token: str) -> None: ...


def _expires_at(expires_in: Any, now: float) -> float:
    try:
        minutes = float(expires_in)
    except (TypeError, ValueError):
        minutes = _DEFAULT_EXPIRES_MINUTES
    if minutes <= 0:
        minutes = _DEFAULT_EXPIRES_MINUTES
    # 防御：有的接口按秒返回（> 1 周的分钟数视为秒）。
    seconds = minutes if minutes > 7 * 24 * 60 else minutes * 60
    return now + seconds


def _bearer(token: str) -> str:
    token = token.strip()
    return token[7:].strip() if token.lower().startswith("bearer ") else token


class InnerTokenMinter:
    """``inoe-system-auth`` 的 ``/inner/token-by-username``（平台新增接口）。"""

    def __init__(self, base_url: str, secret: str,
                 client: httpx.AsyncClient | None = None) -> None:
        if not base_url:
            raise MintError("未配置 QWENPAW_MCP_AUTH_INNER_URL（平台 auth 服务集群内地址）", 503)
        if not secret:
            raise MintError("未配置 QWENPAW_MCP_AUTH_INNER_SECRET", 503)
        self._base = base_url.rstrip("/")
        self._secret = secret
        self._client = client

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False,
                                             follow_redirects=False)
        return self._client

    async def mint(self, owner: KeyOwner) -> MintedToken:
        try:
            response = await self._http().post(
                f"{self._base}/inner/token-by-username",
                params={"username": owner.username},
                headers={"from-source": "inner", "X-Zhiguan-Secret": self._secret},
            )
        except httpx.HTTPError as exc:
            raise MintError("平台换票服务连接失败") from exc
        if response.status_code in {401, 403}:
            raise MintError("平台拒绝换票（内部来源或共享密钥不对）", 502)
        try:
            body = response.json()
        except ValueError as exc:
            raise MintError(f"平台换票响应不是 JSON（HTTP {response.status_code}）") from exc
        if not isinstance(body, dict) or str(body.get("code")) != "200":
            msg = str(body.get("msg") or "")[:120] if isinstance(body, dict) else ""
            raise MintError(f"平台拒绝为该用户签发令牌：{msg or 'unknown'}", 403)
        data = body.get("data") or {}
        token = _bearer(str(data.get("access_token") or ""))
        if not token:
            raise MintError("平台换票响应缺少 access_token")
        return MintedToken(token, _expires_at(data.get("expires_in"), time.time()))

    async def revoke(self, token: str) -> None:
        try:
            await self._http().delete(
                f"{self._base}/logout",
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError:
            logger.debug("mcp_gateway: logout of rotated token failed", exc_info=True)

    async def account_active(self, owner: KeyOwner) -> bool:
        """平台 ``GET /inner/user-status``：账号仍是正常状态、且 userId 未变才算有效。"""
        try:
            response = await self._http().get(
                f"{self._base}/inner/user-status",
                params={"username": owner.username},
                headers={"from-source": "inner", "X-Zhiguan-Secret": self._secret},
            )
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MintError("查询 key 主人账号状态失败") from exc
        if not isinstance(body, dict):
            raise MintError("查询 key 主人账号状态失败：响应格式不对", 503)
        if str(body.get("code")) != "200":
            msg = str(body.get("msg") or "")
            if str(body.get("code")) == "500" and msg.startswith("用户不存在"):
                return False  # 平台明确说没有这个人（已删除）
            # 平台依赖故障（如 admin 重启、远程调用失败）不能当成"账号停用"：拒绝本次调用，
            # 但不作废缓存的令牌、不记成停用（测试报告 M-04）。
            raise MintError(f"平台暂时无法确认账号状态，请稍后重试（{msg[:60] or body.get('code')}）",
                            503)
        data = body.get("data") or {}
        return (
            str(data.get("userId") or "") == owner.user_id
            and str(data.get("status") if data.get("status") is not None else "") == "0"
            and str(data.get("delFlag") if data.get("delFlag") is not None else "0") == "0"
        )


def oauth2_sign(secret: str, params: dict[str, str]) -> str:
    """与平台 ``Oauth2SignUtil`` 一致：按 key 排序、跳过空值、k=v&k=v、HMAC-SHA256 hex。"""
    canonical = "&".join(f"{k}={v}" for k, v in sorted(params.items()) if v)
    return hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()


class Oauth2TokenMinter:
    """平台已有的委托登录（按手机号认人）。需在 Nacos ``sys.auth.idp.clients`` 登记客户端。"""

    def __init__(self, base_url: str, client_id: str, client_secret: str,
                 redirect_uri: str, scope: str = "",
                 client: httpx.AsyncClient | None = None) -> None:
        if not (base_url and client_id and client_secret and redirect_uri):
            raise MintError("委托登录未配置完整（AUTH_INNER_URL / OAUTH2_CLIENT_ID / "
                            "OAUTH2_CLIENT_SECRET / OAUTH2_REDIRECT_URI）", 503)
        self._base = base_url.rstrip("/")
        self._client_id = client_id
        self._secret = client_secret
        self._redirect = redirect_uri
        self._scope = scope
        self._client = client

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False,
                                             follow_redirects=False)
        return self._client

    def _signed(self, params: dict[str, str]) -> dict[str, str]:
        params = {**params, "timestamp": str(int(time.time() * 1000)),
                  "nonce": secrets.token_hex(16)}
        params["sign"] = oauth2_sign(self._secret, params)
        return params

    async def _post(self, path: str, body: dict[str, str]) -> dict[str, Any]:
        try:
            response = await self._http().post(f"{self._base}{path}", json=body)
        except httpx.HTTPError as exc:
            raise MintError("平台委托登录服务连接失败") from exc
        try:
            data = response.json()
        except ValueError as exc:
            raise MintError(f"委托登录响应不是 JSON（HTTP {response.status_code}）") from exc
        if response.status_code != 200 or not isinstance(data, dict) or data.get("error"):
            desc = str(data.get("error_description") or data.get("error") or "")[:120] \
                if isinstance(data, dict) else ""
            status = 403 if response.status_code in {400, 401, 403} else 502
            raise MintError(f"平台委托登录失败：{desc or response.status_code}", status)
        return data

    async def mint(self, owner: KeyOwner) -> MintedToken:
        if not owner.phone or "*" in owner.phone:
            raise MintError("委托登录按手机号认人，但该 key 主人没有可用的明文手机号", 403)
        state = secrets.token_hex(8)
        authorize = await self._post("/oauth2/authorize", self._signed({
            "clientId": self._client_id, "redirectUri": self._redirect,
            "phonenumber": owner.phone, "scope": self._scope, "state": state,
        }))
        code = str(authorize.get("code") or "")
        if not code:
            for field in ("callback", "redirectUrl", "redirect_uri", "url"):
                query = parse_qs(urlsplit(str(authorize.get(field) or "")).query)
                if query.get("code"):
                    code = query["code"][0]
                    break
        if not code:
            raise MintError("委托登录未返回授权码")
        token_body = self._signed({"clientId": self._client_id, "code": code,
                                   "redirectUri": self._redirect})
        token_body["grantType"] = "authorization_code"
        issued = await self._post("/oauth2/token", token_body)
        token = _bearer(str(issued.get("access_token") or ""))
        if not token:
            raise MintError("委托登录响应缺少 access_token")
        return MintedToken(token, _expires_at(issued.get("expires_in"), time.time()))

    async def revoke(self, token: str) -> None:
        try:
            await self._http().delete(f"{self._base}/logout",
                                      headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError:
            logger.debug("mcp_gateway: logout of rotated token failed", exc_info=True)


_BACKGROUND: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def fetch_token_user_id(base_url: str, token: str,
                              client: httpx.AsyncClient | None = None) -> str:
    """用令牌问平台"你是谁"（/admin/user/getInfo），返回 userId。"""
    from qwenpaw.extensions.api.sso_auth import extract_user, parse_userinfo_response

    own = client is None
    http = client or httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False,
                                       follow_redirects=False)
    try:
        response = await http.get(f"{base_url.rstrip('/')}/admin/user/getInfo",
                                  headers={"Authorization": f"Bearer {token}"})
        user = extract_user(parse_userinfo_response(response))
    except httpx.HTTPError as exc:
        raise MintError("核对签出令牌的身份时连不上平台") from exc
    except Exception as exc:  # HTTPException from parse_userinfo_response
        raise MintError(f"核对签出令牌的身份失败：{getattr(exc, 'detail', exc)}") from exc
    finally:
        if own:
            await http.aclose()
    return str(user.get("userId") or "").strip()


class CachedMinter:
    """按人缓存平台令牌；deny_user_ids（QWENPAW_MCP_KEY_DENY_USER_IDS，默认空）里的账号一律不签。

    ``verify_user_id``：新签的令牌先问平台它属于谁，必须等于 key 记录的 userId。
    防止账号删了又建了同名的新人、或手机号被转给别人后，旧 key 签成别人的令牌。
    """

    def __init__(self, inner: TokenMinter, *, cache_seconds: int,
                 deny_user_ids: frozenset[str],
                 verify_user_id=None,
                 status_cache_seconds: int = 3,
                 rotation_grace_seconds: float = _ROTATION_GRACE_SECONDS,
                 clock=time.time) -> None:
        self._inner = inner
        self._cache_seconds = cache_seconds
        self._deny = deny_user_ids
        self._verify = verify_user_id
        self._status_ttl = status_cache_seconds
        self._rotation_grace = rotation_grace_seconds
        self._clock = clock
        self._cache: dict[str, tuple[MintedToken, float]] = {}
        self._status: dict[str, tuple[bool, float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def ensure_active(self, owner: KeyOwner, who: str = "key 主人") -> None:
        """账号被停用 / 删除 / 冻结：立刻拒绝，并登出已缓存的令牌。

        换票方式不支持查状态（oauth2）时跳过，由平台踢会话 + 每次校验令牌兜底。
        """
        check = getattr(self._inner, "account_active", None)
        if check is None:
            return
        slot = _slot(owner.user_id, owner.username)
        now = self._clock()
        cached = self._status.get(slot)
        if cached and cached[1] > now:
            active = cached[0]
        else:
            active = await check(owner)
            if self._status_ttl > 0:
                if len(self._status) > 4096:
                    self._status.clear()
                self._status[slot] = (active, now + self._status_ttl)
        if not active:
            self.invalidate(owner.user_id, owner.username)
            raise MintError(f"{who}的平台账号已停用、删除或冻结，已拒绝", 403)

    async def token_for(self, owner: KeyOwner) -> str:
        if owner.user_id in self._deny:
            raise MintError("该账号已被配置为不允许经 MCP key 签发令牌", 403)
        await self.ensure_active(owner)
        # 缓存按 (userId, 用户名) 分：同名的"重建账号"不能拿到别人已核对过的令牌。
        slot = _slot(owner.user_id, owner.username)
        lock = self._locks.setdefault(slot, asyncio.Lock())
        async with lock:
            now = self._clock()
            cached = self._cache.get(slot)
            if cached and cached[1] > now:
                return cached[0].token
            minted = await self._inner.mint(owner)
            if self._verify is not None:
                actual = await self._verify(minted.token)
                if not actual or actual != owner.user_id:
                    _spawn(self._inner.revoke(minted.token))
                    raise MintError(
                        "签出的令牌不属于 key 的主人（账号可能被删除后重建或改名），已拒绝；"
                        "请让本人重新生成 key", 403)
            until = min(now + self._cache_seconds,
                        minted.expires_at - _REFRESH_MARGIN_SECONDS)
            if until > now:
                self._cache[slot] = (minted, until)
            if cached:
                # 旧令牌在平台 Redis 里还活着：宽限一会儿再登出，不打断正在用它的调用。
                _spawn(self._revoke_later(cached[0].token))
            return minted.token

    async def _revoke_later(self, token: str) -> None:
        if self._rotation_grace > 0:
            await asyncio.sleep(self._rotation_grace)
        await self._inner.revoke(token)

    def invalidate(self, user_id: str, username: str) -> None:
        """丢掉该人的缓存令牌（账号停用、令牌在平台侧失效时），宽限一会儿再登出：
        正在用它的调用不受影响（MCP 测试 N-09）。"""
        cached = self._cache.pop(_slot(user_id, username), None)
        if cached:
            _spawn(self._revoke_later(cached[0].token))


def _slot(user_id: str, username: str) -> str:
    return f"{user_id}\x00{username}"


def build_minter(settings: GatewaySettings) -> TokenMinter:
    if settings.mint_mode == "oauth2":
        return Oauth2TokenMinter(
            settings.auth_inner_url, settings.oauth2_client_id,
            settings.oauth2_client_secret, settings.oauth2_redirect_uri,
            settings.oauth2_scope,
        )
    if settings.mint_mode != "inner":
        raise MintError(f"未知的换票方式：{settings.mint_mode}", 503)
    return InnerTokenMinter(settings.auth_inner_url, settings.auth_inner_secret)


_CACHED: tuple[tuple, CachedMinter] | None = None


def get_cached_minter(settings: GatewaySettings) -> CachedMinter:
    """配置变了就重建（换票方式切换只改环境变量）。"""
    global _CACHED
    from qwenpaw.extensions.api import inoe_settings_store

    platform_base = settings.menu_base_url or inoe_settings_store.get_base_url()

    async def verify(token: str) -> str:
        return await fetch_token_user_id(platform_base, token)

    signature = (platform_base, settings.mint_mode, settings.auth_inner_url,
                 hashlib.sha256(settings.auth_inner_secret.encode()).hexdigest(),
                 settings.oauth2_client_id,
                 hashlib.sha256(settings.oauth2_client_secret.encode()).hexdigest(),
                 settings.oauth2_redirect_uri, settings.token_cache_seconds,
                 settings.deny_user_ids, settings.status_cache_seconds)
    if _CACHED is None or _CACHED[0] != signature:
        _CACHED = (signature, CachedMinter(
            build_minter(settings), cache_seconds=settings.token_cache_seconds,
            deny_user_ids=settings.deny_user_ids, verify_user_id=verify,
            status_cache_seconds=settings.status_cache_seconds))
    return _CACHED[1]
