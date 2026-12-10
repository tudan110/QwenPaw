# -*- coding: utf-8 -*-
"""MCP 网关（Higress）对接配置：全部来自环境变量，启动后可热读。

密钥类变量（SECRET_ENV_NAMES）会在派生技能 / shell 子进程时从环境里剔除，
见 ``extensions/integrations/agent_api_auth.subprocess_request_environment``。
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from pathlib import Path

from qwenpaw.constant import EnvVarLoader

# 只有 Higress ext-auth 知道的共享密钥（请求头 X-Zhiguan-Gateway-Secret）。
ENV_GATEWAY_SECRET = "QWENPAW_MCP_GATEWAY_SECRET"
# 可选：只接受这些来源网段调用 authz（逗号分隔 CIDR）。
ENV_GATEWAY_ALLOWED_CIDRS = "QWENPAW_MCP_GATEWAY_ALLOWED_CIDRS"
# qwenpaw 自己调 Higress 时用的内部 key（真正身份由透传的用户令牌携带）。
ENV_INTERNAL_KEY = "QWENPAW_MCP_INTERNAL_KEY"
ENV_KEY_HEADER = "QWENPAW_MCP_KEY_HEADER"
ENV_PUBLIC_BASE_URL = "QWENPAW_MCP_PUBLIC_BASE_URL"
ENV_EXTERNAL_SERVER = "QWENPAW_MCP_EXTERNAL_SERVER"
ENV_KEY_DEFAULT_DAYS = "QWENPAW_MCP_KEY_DEFAULT_DAYS"
ENV_KEY_MAX_DAYS = "QWENPAW_MCP_KEY_MAX_DAYS"
ENV_KEY_MAX_PER_USER = "QWENPAW_MCP_KEY_MAX_PER_USER"
# 是否允许"永久有效"的 key（默认允许；关掉后自定义到期也受 MAX_DAYS 限制）。
ENV_KEY_ALLOW_PERMANENT = "QWENPAW_MCP_KEY_ALLOW_PERMANENT"
ENV_DENY_USER_IDS = "QWENPAW_MCP_KEY_DENY_USER_IDS"
ENV_MINT_MODE = "QWENPAW_MCP_TOKEN_MINT_MODE"
ENV_AUTH_INNER_URL = "QWENPAW_MCP_AUTH_INNER_URL"
ENV_AUTH_INNER_SECRET = "QWENPAW_MCP_AUTH_INNER_SECRET"
ENV_OAUTH2_CLIENT_ID = "QWENPAW_MCP_OAUTH2_CLIENT_ID"
ENV_OAUTH2_CLIENT_SECRET = "QWENPAW_MCP_OAUTH2_CLIENT_SECRET"
ENV_OAUTH2_REDIRECT_URI = "QWENPAW_MCP_OAUTH2_REDIRECT_URI"
ENV_OAUTH2_SCOPE = "QWENPAW_MCP_OAUTH2_SCOPE"
ENV_TOKEN_CACHE_SECONDS = "QWENPAW_MCP_TOKEN_CACHE_SECONDS"
ENV_TOOL_GATE_FILE = "QWENPAW_MCP_TOOL_GATE_FILE"
ENV_MENU_SYSTEM = "QWENPAW_MCP_MENU_SYSTEM"
# 取调用人菜单的平台网关地址；默认同 INOE_API_BASE_URL。
ENV_MENU_BASE_URL = "QWENPAW_MCP_MENU_BASE_URL"
ENV_MENU_CACHE_SECONDS = "QWENPAW_MCP_MENU_CACHE_SECONDS"
ENV_PER_USER_URL_PREFIXES = "QWENPAW_MCP_PER_USER_URL_PREFIXES"
# 30083 内部接入：启动时自动建 MCP 连接。每个 Higress MCP Server 一条，连接名 = 服务名，
# 这样技能里写的工具名（如 alarm__queryHistoricalAlarms）不用改。
ENV_INTERNAL_MCP_BASE_URL = "QWENPAW_MCP_INTERNAL_MCP_BASE_URL"
ENV_INTERNAL_SERVERS = "QWENPAW_MCP_INTERNAL_SERVERS"
ENV_INTERNAL_AGENT_ID = "QWENPAW_MCP_INTERNAL_AGENT_ID"
DEFAULT_INTERNAL_AGENT_ID = "gateway"
DEFAULT_INTERNAL_SERVERS = "alarm,resource,inspection,order,cmdb-query,cmdb-edit"
# 自动建的内部连接的默认调用策略：allow（直接调用，用户定）/ ask（每次先问用户）/ deny。
# 只在首次建连接时设置；之后管理员在页面上改了，以管理员为准。
ENV_INTERNAL_POLICY = "QWENPAW_MCP_INTERNAL_POLICY"
# key 主人状态（停用/删除/冻结）多久查一次平台；0 = 每次都查。
ENV_STATUS_CACHE_SECONDS = "QWENPAW_MCP_USER_STATUS_CACHE_SECONDS"

# MCP 连接配置里只写这个占位符，真正的内部 key 在发请求时才从环境变量填进去，
# 而且只填给 QWENPAW_MCP_PER_USER_URL_PREFIXES 列出的智观 Higress 地址。
INTERNAL_KEY_PLACEHOLDER = "{{zhiguan:internal-key}}"

SECRET_ENV_NAMES = (
    ENV_GATEWAY_SECRET,
    ENV_INTERNAL_KEY,
    ENV_AUTH_INNER_SECRET,
    ENV_OAUTH2_CLIENT_SECRET,
)

# 不允许经环境变量页面修改（与 access_policy._SECURITY_KEYS 合并）。
PROTECTED_KEY_SUFFIXES = tuple(
    name[len("QWENPAW_"):]
    for name in (
        ENV_GATEWAY_SECRET,
        ENV_GATEWAY_ALLOWED_CIDRS,
        ENV_INTERNAL_KEY,
        ENV_KEY_HEADER,
        ENV_DENY_USER_IDS,
        ENV_KEY_ALLOW_PERMANENT,
        ENV_MINT_MODE,
        ENV_AUTH_INNER_URL,
        ENV_AUTH_INNER_SECRET,
        ENV_OAUTH2_CLIENT_ID,
        ENV_OAUTH2_CLIENT_SECRET,
        ENV_OAUTH2_REDIRECT_URI,
        ENV_OAUTH2_SCOPE,
        ENV_TOOL_GATE_FILE,
        ENV_MENU_BASE_URL,
        ENV_PER_USER_URL_PREFIXES,
        ENV_INTERNAL_MCP_BASE_URL,
        ENV_INTERNAL_SERVERS,
        ENV_INTERNAL_AGENT_ID,
    )
)

DEFAULT_TOOL_GATE_FILE = Path(__file__).with_name("tool_gate.default.yaml")


def _str(name: str, default: str = "") -> str:
    return (EnvVarLoader.get_str(name, default) or "").strip()


def _int(name: str, default: int, *, lo: int, hi: int) -> int:
    try:
        value = int(_str(name, str(default)) or default)
    except ValueError:
        value = default
    return max(lo, min(hi, value))


def _csv(name: str, default: str = "") -> tuple[str, ...]:
    return tuple(v.strip() for v in _str(name, default).split(",") if v.strip())


@dataclass(frozen=True)
class GatewaySettings:
    gateway_secret: str
    allowed_cidrs: tuple[str, ...]
    internal_key: str
    key_header: str
    public_base_url: str
    external_server: str
    key_default_days: int
    key_max_days: int
    key_max_per_user: int
    key_allow_permanent: bool
    deny_user_ids: frozenset[str]
    mint_mode: str
    auth_inner_url: str
    auth_inner_secret: str
    oauth2_client_id: str
    oauth2_client_secret: str
    oauth2_redirect_uri: str
    oauth2_scope: str
    token_cache_seconds: int
    tool_gate_file: Path
    menu_system: str
    menu_base_url: str
    menu_cache_seconds: int
    per_user_url_prefixes: tuple[str, ...]
    internal_mcp_base_url: str
    internal_servers: tuple[str, ...]
    internal_agent_id: str
    internal_policy: str
    status_cache_seconds: int

    def caller_allowed(self, host: str | None) -> bool:
        """authz 来源网段校验；未配置网段时只靠共享密钥。"""
        if not self.allowed_cidrs:
            return True
        if not host:
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return False
        for cidr in self.allowed_cidrs:
            try:
                if address in ipaddress.ip_network(cidr, strict=False):
                    return True
            except ValueError:
                continue
        return False


def load_settings() -> GatewaySettings:
    from qwenpaw.extensions.api import inoe_settings_store

    gate_file = _str(ENV_TOOL_GATE_FILE)
    prefixes = _csv(ENV_PER_USER_URL_PREFIXES)
    external_server = _str(ENV_EXTERNAL_SERVER, "zhiguan") or "zhiguan"
    internal_base = _str(ENV_INTERNAL_MCP_BASE_URL) or (prefixes[0] if prefixes else "")
    menu_system = _str(ENV_MENU_SYSTEM)
    if not menu_system:
        try:
            menu_system = inoe_settings_store.get_menu_app_code() or "inoe"
        except Exception:  # pragma: no cover - settings DB unavailable
            menu_system = "inoe"
    return GatewaySettings(
        gateway_secret=_str(ENV_GATEWAY_SECRET),
        allowed_cidrs=_csv(ENV_GATEWAY_ALLOWED_CIDRS),
        internal_key=_str(ENV_INTERNAL_KEY),
        key_header=_str(ENV_KEY_HEADER, "X-API-Key") or "X-API-Key",
        public_base_url=_str(ENV_PUBLIC_BASE_URL).rstrip("/"),
        external_server=external_server,
        key_default_days=_int(ENV_KEY_DEFAULT_DAYS, 90, lo=1, hi=3650),
        key_max_days=_int(ENV_KEY_MAX_DAYS, 365, lo=1, hi=3650),
        key_max_per_user=_int(ENV_KEY_MAX_PER_USER, 5, lo=1, hi=100),
        key_allow_permanent=_str(ENV_KEY_ALLOW_PERMANENT, "true").lower()
        not in {"false", "0", "no", "off"},
        deny_user_ids=frozenset(_csv(ENV_DENY_USER_IDS, "")),  # 默认不拦任何人（含超管，用户 11-27 定）
        mint_mode=(_str(ENV_MINT_MODE, "inner") or "inner").lower(),
        auth_inner_url=_str(ENV_AUTH_INNER_URL).rstrip("/"),
        auth_inner_secret=_str(ENV_AUTH_INNER_SECRET),
        oauth2_client_id=_str(ENV_OAUTH2_CLIENT_ID),
        oauth2_client_secret=_str(ENV_OAUTH2_CLIENT_SECRET),
        oauth2_redirect_uri=_str(ENV_OAUTH2_REDIRECT_URI),
        oauth2_scope=_str(ENV_OAUTH2_SCOPE),
        token_cache_seconds=_int(ENV_TOKEN_CACHE_SECONDS, 1800, lo=0, hi=43200),
        tool_gate_file=Path(gate_file) if gate_file else DEFAULT_TOOL_GATE_FILE,
        menu_system=menu_system,
        menu_base_url=_str(ENV_MENU_BASE_URL).rstrip("/"),
        # 菜单、账号状态都只缓存几秒：角色里勾掉菜单、平台停用账号，几秒内生效。
        menu_cache_seconds=_int(ENV_MENU_CACHE_SECONDS, 5, lo=0, hi=3600),
        per_user_url_prefixes=prefixes,
        internal_mcp_base_url=(internal_base.rstrip("/") + "/") if internal_base else "",
        internal_servers=_csv(ENV_INTERNAL_SERVERS, DEFAULT_INTERNAL_SERVERS),
        internal_agent_id=(_str(ENV_INTERNAL_AGENT_ID, DEFAULT_INTERNAL_AGENT_ID)
                           or DEFAULT_INTERNAL_AGENT_ID),
        internal_policy=(_str(ENV_INTERNAL_POLICY, "allow").lower()
                         if _str(ENV_INTERNAL_POLICY, "allow").lower() in {"allow", "ask", "deny"}
                         else "allow"),
        # 1 秒：只合并同一次工具调用里连发的几个请求（initialize/list/call），停用即刻生效。
        status_cache_seconds=_int(ENV_STATUS_CACHE_SECONDS, 1, lo=0, hi=300),
    )
