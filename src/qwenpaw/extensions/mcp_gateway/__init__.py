# -*- coding: utf-8 -*-
"""智观 AI × Higress MCP 融合（"甲"方案：外部 key 绑定真人）。

* :mod:`keys_api` —— 登录用户生成 / 吊销自己的对外 MCP key（/api/portal/mcp-keys）。
* :mod:`authz_api` —— Higress ext-auth 的鉴权服务（/api/portal/mcp-gateway/authz）：
  外部 key 换成本人平台令牌，内部调用透传登录人令牌，并按菜单算工具白名单。
* :mod:`driver_patch` —— qwenpaw 自己调 Higress 平台 MCP 时按登录人透传令牌。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

__all__ = ["install_mcp_gateway"]


def install_mcp_gateway() -> None:
    """启动时调用一次。永不抛异常。"""
    try:
        from .driver_patch import install_internal_key_injection, install_per_user_mcp

        install_per_user_mcp()
        install_internal_key_injection()
    except Exception:  # pragma: no cover - defensive
        logger.exception("mcp_gateway: per-user MCP patch install failed")
    try:
        from .internal_connection import install_internal_connection

        install_internal_connection()
    except Exception:  # pragma: no cover - defensive
        logger.exception("mcp_gateway: internal connection auto-provision install failed")
