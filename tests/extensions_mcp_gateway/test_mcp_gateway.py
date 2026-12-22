# -*- coding: utf-8 -*-
"""extensions.mcp_gateway 单测：python -m unittest discover -s tests/extensions_mcp_gateway"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from qwenpaw.extensions.mcp_gateway import authz_api, driver_patch, keys_api, key_store
from qwenpaw.extensions.mcp_gateway import token_mint, tool_gate
from qwenpaw.extensions.mcp_gateway.config import SECRET_ENV_NAMES, load_settings
from qwenpaw.extensions.mcp_gateway.key_store import KeyLimitError, McpKeyStore
from qwenpaw.extensions.mcp_gateway.token_mint import (
    CachedMinter, InnerTokenMinter, KeyOwner, MintError, MintedToken, oauth2_sign,
)
from qwenpaw.extensions.mcp_gateway.tool_gate import (
    ALLOW_TOOLS_HEADER, NO_TOOLS, AllowDecision, decide, flatten_menus,
    parse_gate_config,
)

GATE_YAML = """
default_effect: deny
admin_user_ids: ["1"]
servers:
  zhiguan:
    tools:
      queryHistoricalAlarms: {menus: ["告警中心"]}
      listWorkOrders: {menus: ["工单中心"]}
  open-server:
    menus: []
    tools: "*"
  alarm-only:
    menus: ["告警中心"]
"""


class KeyStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = McpKeyStore(Path(self.tmp.name) / "keys.db")

    def tearDown(self):
        self.tmp.cleanup()

    def _create(self, **kw):
        args = dict(user_id="60", username="test1", nick_name="测试", name="wb",
                    days=30, max_active=2)
        args.update(kw)
        return self.store.create(**args)

    def test_plaintext_only_hash_stored(self):
        record, plaintext = self._create()
        self.assertTrue(plaintext.startswith("zgk_"))
        raw = (Path(self.tmp.name) / "keys.db").read_bytes()
        self.assertNotIn(plaintext.encode(), raw)
        self.assertEqual(self.store.resolve(plaintext).key_id, record.key_id)
        self.assertNotIn("key_hash", record.to_public())

    def test_resolve_rejects_unknown_revoked_expired(self):
        record, plaintext = self._create()
        self.assertIsNone(self.store.resolve("zgk_" + "x" * 40))
        self.assertIsNone(self.store.resolve("not-a-key"))
        self.assertIsNone(self.store.resolve(plaintext, now=time.time() + 31 * 86400))
        self.assertTrue(self.store.revoke(record.key_id, actor="test1"))
        self.assertIsNone(self.store.resolve(plaintext))
        self.assertFalse(self.store.revoke(record.key_id, actor="test1"))
        self.assertEqual(self.store.get(record.key_id).status(), "revoked")

    def test_active_limit_per_user(self):
        self._create()
        self._create()
        with self.assertRaises(KeyLimitError):
            self._create()
        self._create(user_id="61", username="lisi")  # 别人不受影响

    def test_audit_trail(self):
        record, _ = self._create()
        self.store.revoke(record.key_id, actor="admin")
        events = [e["event"] for e in self.store.list_audit(key_id=record.key_id)]
        self.assertEqual(events, ["revoke", "create"])


class ToolGateTest(unittest.TestCase):
    import yaml as _yaml

    def setUp(self):
        self.config = parse_gate_config(self._yaml.safe_load(GATE_YAML))

    def test_flatten_menus_tree(self):
        menus = flatten_menus([{"name": "Monitor", "path": "/monitor",
                                "meta": {"title": "监控中心"},
                                "children": [{"name": "Alarm", "path": "alarm",
                                              "meta": {"title": "告警中心"}}]}])
        self.assertTrue({"监控中心", "告警中心", "/monitor", "/monitor/alarm",
                         "Alarm"} <= menus)

    def test_decide_per_tool(self):
        decision = decide(self.config, "zhiguan", "60", {"监控中心", "告警中心"})
        self.assertEqual(decision, AllowDecision(False, ("queryHistoricalAlarms",)))
        self.assertEqual(decision.header_value(), "queryHistoricalAlarms")

    def test_decide_none_and_unknown_server(self):
        self.assertEqual(decide(self.config, "zhiguan", "60", set()).header_value(),
                         NO_TOOLS)
        self.assertEqual(decide(self.config, "nope", "60", {"告警中心"}).header_value(),
                         NO_TOOLS)
        self.assertEqual(decide(self.config, "alarm-only", "60", set()).header_value(),
                         NO_TOOLS)

    def test_decide_wildcard_and_admin(self):
        # 没配菜单的服务不再对所有人放行（失败即拒绝，M-03）
        self.assertEqual(decide(self.config, "open-server", "60", set()).header_value(), NO_TOOLS)
        self.assertIsNone(decide(self.config, "alarm-only", "60", {"告警中心"}).header_value())
        self.assertIsNone(decide(self.config, "zhiguan", "1", set()).header_value())

    def test_bad_config(self):
        with self.assertRaises(ValueError):
            parse_gate_config({"default_effect": "maybe"})
        with self.assertRaises(ValueError):
            parse_gate_config({"servers": {"a": {"tools": 3}}})


class _FakeMinter:
    def __init__(self):
        self.minted, self.revoked = [], []

    async def mint(self, owner):
        token = f"tok-{owner.username}-{len(self.minted)}"
        self.minted.append(token)
        return MintedToken(token, time.time() + 720 * 60)

    async def revoke(self, token):
        self.revoked.append(token)


class TokenMintTest(unittest.IsolatedAsyncioTestCase):
    def test_oauth2_sign_matches_platform_canonical(self):
        params = {"clientId": "zg", "nonce": "n1", "phonenumber": "13800000000",
                  "redirectUri": "http://cb", "scope": "", "state": "s",
                  "timestamp": "1700000000000"}
        canonical = ("clientId=zg&nonce=n1&phonenumber=13800000000&"
                     "redirectUri=http://cb&state=s&timestamp=1700000000000")
        expect = hmac.new(b"sec", canonical.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(oauth2_sign("sec", params), expect)

    async def test_cache_reuse_and_rotation(self):
        now = [1000.0]
        fake = _FakeMinter()
        minter = CachedMinter(fake, cache_seconds=600, deny_user_ids=frozenset({"1"}),
                              clock=lambda: now[0], rotation_grace_seconds=0.05)
        owner = KeyOwner("60", "test1")
        first = await minter.token_for(owner)
        self.assertEqual(await minter.token_for(owner), first)
        now[0] += 601
        second = await minter.token_for(owner)
        self.assertNotEqual(first, second)
        await asyncio.sleep(0)
        self.assertEqual(fake.revoked, [])  # 不立刻登出：给正在用旧令牌的调用留时间
        await asyncio.sleep(0.1)
        self.assertEqual(fake.revoked, [first])

    async def test_minted_identity_must_match_key_owner(self):
        fake = _FakeMinter()

        async def verify(token):
            return "60" if token.startswith("tok-test1") else "77"

        minter = CachedMinter(fake, cache_seconds=600, deny_user_ids=frozenset({"1"}),
                              verify_user_id=verify)
        self.assertTrue((await minter.token_for(KeyOwner("60", "test1"))).startswith("tok-test1"))
        # 平台里 test1 已是 userId 60；一把记着 userId 99 的同名旧 key 不能复用 60 的缓存令牌
        with self.assertRaises(MintError) as ctx:
            await minter.token_for(KeyOwner("99", "test1"))
        self.assertEqual(ctx.exception.status_code, 403)
        # 用户名对应的令牌属于别人（userId 不符）同样拒签并登出
        with self.assertRaises(MintError):
            await minter.token_for(KeyOwner("60", "reborn"))
        await asyncio.sleep(0)
        self.assertEqual(fake.revoked, ["tok-test1-1", "tok-reborn-2"])

    async def test_disabled_account_refused_immediately(self):
        class StatusMinter(_FakeMinter):
            def __init__(self):
                super().__init__()
                self.active = True

            async def account_active(self, owner):
                return self.active

        now = [1000.0]
        fake = StatusMinter()
        minter = CachedMinter(fake, cache_seconds=1800, deny_user_ids=frozenset({"1"}),
                              status_cache_seconds=3, clock=lambda: now[0],
                              rotation_grace_seconds=0)
        owner = KeyOwner("61", "lisi")
        token = await minter.token_for(owner)
        fake.active = False          # 平台上停用了 lisi
        now[0] += 3.1                # 状态缓存只有 3 秒
        with self.assertRaises(MintError) as ctx:
            await minter.token_for(owner)
        self.assertEqual(ctx.exception.status_code, 403)
        await asyncio.sleep(0.01)
        self.assertIn(token, fake.revoked)  # 缓存的令牌被登出（宽限期后）
        fake.active = True           # 重新启用后恢复
        now[0] += 3.1
        self.assertNotEqual(await minter.token_for(owner), token)

    async def test_inner_minter_account_status(self):
        def handler(request: httpx.Request):
            name = request.url.params["username"]
            data = {"lisi": {"userId": 61, "status": "0", "delFlag": "0"},
                    "off": {"userId": 62, "status": "1", "delFlag": "0"},
                    "gone": {"userId": 63, "status": "0", "delFlag": "2"}}.get(name)
            return httpx.Response(200, json={"code": 200, "data": data} if data
                                  else {"code": 500, "msg": "用户不存在"})

        m = InnerTokenMinter("http://auth", "s", client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))
        self.assertTrue(await m.account_active(KeyOwner("61", "lisi")))
        self.assertFalse(await m.account_active(KeyOwner("99", "lisi")))  # userId 变了
        self.assertFalse(await m.account_active(KeyOwner("62", "off")))
        self.assertFalse(await m.account_active(KeyOwner("63", "gone")))
        self.assertFalse(await m.account_active(KeyOwner("64", "nobody")))

    async def test_platform_admin_status_is_active_for_internal_use(self):
        # 回归：平台查状态接口对超管也要如实返回 status "0"；超管在 30083 内部对话里要能用 MCP
        def handler(request):
            return httpx.Response(200, json={"code": 200, "data": {
                "userId": 1, "status": "0", "delFlag": "0"}})

        m = InnerTokenMinter("http://auth", "s", client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))
        minter = CachedMinter(m, cache_seconds=60, deny_user_ids=frozenset({"1"}))
        await minter.ensure_active(KeyOwner("1", "zhiguan"), who="当前登录账号")  # 不抛错
        with self.assertRaises(MintError):           # 但外部 key 仍不能给超管签令牌
            await minter.token_for(KeyOwner("1", "zhiguan"))

    async def test_fetch_token_user_id(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"code": 200, "user": {
                "userId": 60, "userName": "test1"}})))
        self.assertEqual(await token_mint.fetch_token_user_id("http://gw", "t", client), "60")
        bad = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(401, json={"code": 401})))
        with self.assertRaises(MintError):
            await token_mint.fetch_token_user_id("http://gw", "t", bad)

    async def test_admin_never_minted(self):
        fake = _FakeMinter()
        minter = CachedMinter(fake, cache_seconds=600, deny_user_ids=frozenset({"1"}))
        with self.assertRaises(MintError) as ctx:
            await minter.token_for(KeyOwner("1", "admin"))
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(fake.minted, [])

    async def test_inner_minter_request_shape(self):
        seen = {}

        def handler(request: httpx.Request):
            seen["url"] = str(request.url)
            seen["from"] = request.headers.get("from-source")
            seen["secret"] = request.headers.get("X-Zhiguan-Secret")
            return httpx.Response(200, json={"code": 200, "data": {
                "access_token": "jwt-abc", "expires_in": 720}})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        minted = await InnerTokenMinter("http://auth:9201", "s3", client=client).mint(
            KeyOwner("60", "test1"))
        self.assertEqual(minted.token, "jwt-abc")
        self.assertGreater(minted.expires_at, time.time() + 700 * 60)
        self.assertEqual(seen["url"], "http://auth:9201/inner/token-by-username?username=test1")
        self.assertEqual((seen["from"], seen["secret"]), ("inner", "s3"))

    async def test_inner_minter_platform_refusal(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"code": 500, "msg": "账号已停用"})))
        with self.assertRaises(MintError) as ctx:
            await InnerTokenMinter("http://auth", "s", client=client).mint(
                KeyOwner("60", "test1"))
        self.assertEqual(ctx.exception.status_code, 403)


class _FakeFetcher:
    def __init__(self, menus):
        self.menus = menus
        self.tokens = []

    async def menus_for(self, token):
        self.tokens.append(token)
        if token == "bad":
            raise PermissionError("平台拒绝")
        return set(self.menus)


class _FakeValidator:
    async def validate(self, token, url, use_cache=True):
        if token != "user-token":
            from fastapi import HTTPException
            raise HTTPException(401, "invalid")
        return {"userId": 60, "username": "test1"}


class AuthzApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        gate = Path(self.tmp.name) / "gate.yaml"
        gate.write_text(GATE_YAML, "utf-8")
        self.env = mock.patch.dict(os.environ, {
            "QWENPAW_MCP_GATEWAY_SECRET": "gw-secret",
            "QWENPAW_MCP_INTERNAL_KEY": "internal-key",
            "QWENPAW_MCP_TOOL_GATE_FILE": str(gate),
            "QWENPAW_MCP_MENU_SYSTEM": "inoe",
        })
        self.env.start()
        self.store = McpKeyStore(Path(self.tmp.name) / "keys.db")
        self.fake_minter = _FakeMinter()
        self.cached = CachedMinter(self.fake_minter, cache_seconds=600,
                                   deny_user_ids=frozenset({"1"}))
        self.fetcher = _FakeFetcher({"告警中心"})
        self.patches = [
            mock.patch.object(authz_api, "get_key_store", lambda: self.store),
            mock.patch.object(authz_api, "get_cached_minter", lambda s: self.cached),
            mock.patch.object(authz_api, "_get_fetcher", lambda s: self.fetcher),
            mock.patch.object(authz_api, "_get_validator", lambda: _FakeValidator()),
        ]
        for p in self.patches:
            p.start()
        app = FastAPI()
        app.include_router(authz_api.router, prefix="/api/portal")
        self.client = TestClient(app)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.tmp.cleanup()

    def call(self, headers, uri="/mcp-servers/zhiguan"):
        base = {"X-Zhiguan-Gateway-Secret": "gw-secret", "X-Original-Uri": uri}
        base.update(headers)
        return self.client.post("/api/portal/mcp-gateway/authz", headers=base)

    def test_rejects_without_gateway_secret(self):
        r = self.client.post("/api/portal/mcp-gateway/authz",
                             headers={"X-API-Key": "internal-key"})
        self.assertEqual(r.status_code, 401)
        r = self.call({"X-Zhiguan-Gateway-Secret": "wrong", "X-API-Key": "internal-key"})
        self.assertEqual(r.status_code, 401)

    def test_missing_and_invalid_key(self):
        self.assertEqual(self.call({}).status_code, 401)
        self.assertEqual(self.call({"X-API-Key": "zgk_" + "a" * 40}).status_code, 401)

    def test_external_key_mints_owner_token_and_gates_tools(self):
        _, plaintext = self.store.create(user_id="60", username="test1", name="wb",
                                         days=30, max_active=5)
        r = self.call({"X-API-Key": plaintext,
                       "Authorization": "Bearer attacker-supplied"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["authorization"], "Bearer tok-test1-0")
        self.assertEqual(r.headers[ALLOW_TOOLS_HEADER], "queryHistoricalAlarms")
        self.assertNotIn("tok-test1", r.text)  # 令牌只在头里
        r2 = self.call({"X-API-Key": plaintext})
        self.assertEqual(r2.headers["authorization"], "Bearer tok-test1-0")  # 缓存
        self.assertEqual(len(self.fake_minter.minted), 1)

    def test_revoked_key_rejected_immediately(self):
        record, plaintext = self.store.create(user_id="60", username="test1", name="wb",
                                              days=30, max_active=5)
        self.assertEqual(self.call({"X-API-Key": plaintext}).status_code, 200)
        self.store.revoke(record.key_id, actor="test1")
        self.assertEqual(self.call({"X-API-Key": plaintext}).status_code, 401)

    def test_admin_owned_key_refused(self):
        _, plaintext = self.store.create(user_id="1", username="admin", name="x",
                                         days=30, max_active=5)
        r = self.call({"X-API-Key": plaintext})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.fake_minter.minted, [])

    def test_internal_passthrough_only_sets_allowlist(self):
        r = self.call({"X-API-Key": "internal-key", "Authorization": "Bearer user-token"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("authorization", r.headers)
        self.assertEqual(r.headers[ALLOW_TOOLS_HEADER], "queryHistoricalAlarms")
        self.assertEqual(self.fetcher.tokens, ["user-token"])

    def test_internal_bad_token_and_discovery(self):
        r = self.call({"X-API-Key": "internal-key", "Authorization": "Bearer nope"})
        self.assertEqual(r.status_code, 401)
        r = self.call({"X-API-Key": "internal-key"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(ALLOW_TOOLS_HEADER, r.headers)

    def test_no_permitted_tools_is_a_clear_403(self):
        # 未登记的服务 / 一个工具都没权限：直接 403（避免 Higress 回 tools:null 让客户端报格式错误）
        r = self.call({"X-API-Key": "internal-key", "Authorization": "Bearer user-token"},
                      uri="/mcp-servers/unregistered/sse")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["error"], "no_tools")
        _, plaintext = self.store.create(user_id="60", username="test1", name="wb",
                                         days=30, max_active=5)
        self.fetcher.menus = set()   # test1 在平台一个相关菜单都没有
        r = self.call({"X-API-Key": plaintext})
        self.assertEqual(r.status_code, 403)

    def test_envoy_mode_path_suffix(self):
        r = self.client.post(
            "/api/portal/mcp-gateway/authz/mcp-servers/zhiguan/sse",
            headers={"X-Zhiguan-Gateway-Secret": "gw-secret", "X-API-Key": "internal-key",
                     "Authorization": "Bearer user-token"})
        self.assertEqual(r.headers[ALLOW_TOOLS_HEADER], "queryHistoricalAlarms")


class KeysApiTest(unittest.TestCase):
    def setUp(self):
        from qwenpaw.extensions.api.access_session import AccessIdentity

        self.tmp = tempfile.TemporaryDirectory()
        self.store = McpKeyStore(Path(self.tmp.name) / "keys.db")
        self.env = mock.patch.dict(os.environ, {"QWENPAW_MCP_KEY_MAX_PER_USER": "2"})
        self.env.start()
        self.patches = [
            mock.patch.object(keys_api, "get_key_store", lambda: self.store),
            mock.patch.object(keys_api, "_is_admin",
                              lambda identity: identity.user_id == "99"),
        ]
        for p in self.patches:
            p.start()
        app = FastAPI()

        @app.middleware("http")
        async def fake_login(request: Request, call_next):
            uid = request.headers.get("X-Test-User")
            if uid:
                request.state.access_identity = AccessIdentity(
                    user={"userId": uid, "username": f"u{uid}", "nickName": "N"},
                    inoe_token="t", source="qwenpaw")
            return await call_next(request)

        app.include_router(keys_api.router, prefix="/api/portal")
        self.client = TestClient(app)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.tmp.cleanup()

    def test_owner_lifecycle(self):
        me = {"X-Test-User": "60"}
        self.assertEqual(self.client.get("/api/portal/mcp-keys").status_code, 401)
        r = self.client.post("/api/portal/mcp-keys", json={"name": "WorkBuddy",
                                                           "expires_days": 30}, headers=me)
        self.assertEqual(r.status_code, 200, r.text)
        created = r.json()
        self.assertTrue(created["plaintext"].startswith("zgk_"))
        listing = self.client.get("/api/portal/mcp-keys", headers=me).json()
        self.assertEqual(len(listing["keys"]), 1)
        self.assertNotIn("plaintext", json.dumps(listing))
        key_id = created["key"]["key_id"]
        # 别人看不到、删不掉
        other = {"X-Test-User": "61"}
        self.assertEqual(self.client.delete(f"/api/portal/mcp-keys/{key_id}",
                                            headers=other).status_code, 404)
        self.assertEqual(self.client.get("/api/portal/mcp-keys", headers=other)
                         .json()["keys"], [])
        r = self.client.delete(f"/api/portal/mcp-keys/{key_id}", headers=me)
        self.assertTrue(r.json()["revoked"])
        self.assertEqual(r.json()["key"]["status"], "revoked")

    def test_permanent_and_time_range(self):
        me = {"X-Test-User": "60"}
        r = self.client.post("/api/portal/mcp-keys",
                             json={"name": "永久", "validity": "permanent"}, headers=me)
        self.assertEqual(r.status_code, 200, r.text)
        key = r.json()["key"]
        self.assertTrue(key["permanent"])
        self.assertIsNone(key["expires_at"])
        self.assertIsNotNone(self.store.resolve(r.json()["plaintext"],
                                                now=time.time() + 100 * 365 * 86400))
        # 自定义范围：明天生效、下周失效 → 现在"未生效"，到点才能用
        start, end = time.time() + 86400, time.time() + 7 * 86400
        r = self.client.post("/api/portal/mcp-keys", headers=me, json={
            "name": "范围", "validity": "range", "not_before": start * 1000,  # 毫秒也认
            "expires_at": end})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["key"]["status"], "pending")
        plaintext = r.json()["plaintext"]
        self.assertIsNone(self.store.resolve(plaintext))
        self.assertIsNotNone(self.store.resolve(plaintext, now=start + 1))
        self.assertIsNone(self.store.resolve(plaintext, now=end + 1))
        # 失效早于生效 → 400
        bad = self.client.post("/api/portal/mcp-keys", headers=me, json={
            "name": "坏", "validity": "range", "not_before": end, "expires_at": start})
        self.assertEqual(bad.status_code, 400)

    def test_validation_and_admin_rules(self):
        me = {"X-Test-User": "60"}
        self.assertEqual(self.client.post("/api/portal/mcp-keys", json={"name": ""},
                                          headers=me).status_code, 400)
        with mock.patch.dict(os.environ, {"QWENPAW_MCP_KEY_ALLOW_PERMANENT": "false"}):
            self.assertEqual(self.client.post("/api/portal/mcp-keys",
                                              json={"name": "a", "expires_days": 99999},
                                              headers=me).status_code, 400)
            self.assertEqual(self.client.post("/api/portal/mcp-keys",
                                              json={"name": "a", "validity": "permanent"},
                                              headers=me).status_code, 400)
        # 默认超管（userId 1）也能生成；配置了禁止名单才拦
        r = self.client.post("/api/portal/mcp-keys", json={"name": "a"},
                             headers={"X-Test-User": "1"})
        self.assertEqual(r.status_code, 200)
        with mock.patch.dict(os.environ, {"QWENPAW_MCP_KEY_DENY_USER_IDS": "1"}):
            r = self.client.post("/api/portal/mcp-keys", json={"name": "b"},
                                 headers={"X-Test-User": "1"})
            self.assertEqual(r.status_code, 403)
        for _ in range(2):
            self.client.post("/api/portal/mcp-keys", json={"name": "a"}, headers=me)
        self.assertEqual(self.client.post("/api/portal/mcp-keys", json={"name": "a"},
                                          headers=me).status_code, 409)
        self.assertEqual(self.client.get("/api/portal/mcp-keys/admin/all",
                                         headers=me).status_code, 403)
        self.assertEqual(len(self.client.get("/api/portal/mcp-keys/admin/all",
                                             headers={"X-Test-User": "99"})
                             .json()["keys"]), 3)


class _FakeClient:
    instances = []

    def __init__(self, *, name, transport, url, headers):
        self.name, self.transport, self.url, self.headers = name, transport, url, headers
        self.closed = False
        _FakeClient.instances.append(self)

    async def connect(self):
        pass

    async def close(self, ignore_errors=True):
        self.closed = True

    async def call_tool(self, name, arguments):
        return {"via": self.name, "auth": self.headers.get("Authorization")}


class _Card:
    def __init__(self, url, headers=None):
        self.name = "inoe"
        self.endpoint = {"transport": "streamable_http", "url": url,
                         "headers": headers or {}}


class _Handler:
    def __init__(self, url, headers=None):
        self._card = _Card(url, headers)
        self._client = _FakeClient(name="shared", transport="", url=url,
                                   headers={"X-API-Key": "internal-key"})

    @property
    def name(self):
        return self._card.name

    async def _resolve_credentials(self):
        return {}

    async def _execute(self, credential, context, **kwargs):
        return await self._client.call_tool(kwargs["tool_name"], {})


class DriverPatchTest(unittest.IsolatedAsyncioTestCase):
    PREFIX = "http://higress-gateway.cnos-iomp.svc/mcp-servers/"

    def make(self, token, preflight=None):
        return driver_patch.make_per_user_execute(
            _Handler._execute, client_cls=_FakeClient,
            resolve_binding=lambda headers, creds: dict(headers),
            implicit_auth_headers=lambda creds, headers: {},
            token_getter=lambda: token, prefixes_getter=lambda: (self.PREFIX,),
            preflight=preflight)

    async def test_no_permission_fails_fast_with_reason(self):
        async def deny(url, transport, headers):
            raise PermissionError("你在平台上没有使用该 MCP 服务的菜单权限")

        _FakeClient.instances.clear()
        handler = _Handler(self.PREFIX + "cmdb-query")
        with self.assertRaises(PermissionError) as ctx:
            await self.make("user-jwt", preflight=deny)(handler, None, None, tool_name="q")
        self.assertIn("菜单权限", str(ctx.exception))
        self.assertEqual([c for c in _FakeClient.instances if c.name.endswith("#per-user")], [])

    async def test_preflight_reads_gateway_403(self):
        def handler(request):
            self.assertEqual(request.headers["authorization"], "Bearer t")
            return httpx.Response(403, json={"error": "no_tools", "message": "没有菜单权限"})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with self.assertRaises(PermissionError) as ctx:
            await driver_patch.preflight_permission(
                self.PREFIX + "cmdb-query", "streamable_http",
                {"Authorization": "Bearer t"}, client=client)
        self.assertEqual(str(ctx.exception), "没有菜单权限")
        ok = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
        await driver_patch.preflight_permission(self.PREFIX + "alarm", "streamable_http", {}, client=ok)
        await driver_patch.preflight_permission(self.PREFIX + "alarm", "sse", {}, client=None)

    async def test_per_user_call_uses_login_token_and_closes(self):
        _FakeClient.instances.clear()
        handler = _Handler(self.PREFIX + "inoe-system-gateway",
                           {"X-API-Key": "internal-key", "Authorization": "Bearer superadmin"})
        result = await self.make("user-jwt")(handler, None, None, tool_name="q")
        self.assertEqual(result, {"via": "inoe#per-user", "auth": "Bearer user-jwt"})
        per_user = _FakeClient.instances[-1]
        self.assertTrue(per_user.closed)
        self.assertEqual(per_user.headers["X-API-Key"], "internal-key")
        self.assertEqual(handler._client.name, "shared")  # 共享连接没被替换

    async def test_no_login_identity_refused(self):
        handler = _Handler(self.PREFIX + "inoe-system-gateway")
        with self.assertRaises(PermissionError):
            await self.make("")(handler, None, None, tool_name="q")

    async def test_automatic_alarm_token_is_scoped_to_internal_read_tools(self):
        from qwenpaw.extensions.api import inoe_settings_store

        handler = _Handler(self.PREFIX + "cmdb-query")
        handler._card.name = "cmdb-query"
        execute = self.make("")
        with (
            mock.patch.object(driver_patch, "load_settings",
                              return_value=mock.Mock(internal_mcp_base_url=self.PREFIX)),
            mock.patch.object(inoe_settings_store, "get_token",
                              return_value="platform-token") as get_token,
            driver_patch.automatic_alarm_mcp(),
        ):
            for url, tool in (
                (self.PREFIX + "cmdb-query", "deleteCi"),
                (self.PREFIX + "resource", "getCiInstance"),
                (self.PREFIX + "cmdb-query?other=1", "getCiInstance"),
            ):
                with self.subTest(url=url, tool=tool), self.assertRaises(PermissionError):
                    handler._card.endpoint["url"] = url
                    await execute(handler, None, None, tool_name=tool)
            get_token.assert_not_called()

            handler._card.endpoint["url"] = self.PREFIX + "cmdb-query"
            result = await self.make("user-token")(handler, None, None, tool_name="getCiInstance")
            self.assertEqual(result["auth"], "Bearer user-token")
            get_token.assert_not_called()

            with mock.patch.object(inoe_settings_store, "has_user_inoe_context", return_value=True):
                with self.assertRaises(PermissionError):
                    await execute(handler, None, None, tool_name="getCiInstance")
            get_token.assert_not_called()

            result = await execute(handler, None, None, tool_name="getCiInstance")
            self.assertEqual(result["auth"], "Bearer platform-token")
            get_token.assert_called_once_with()

            ready = asyncio.Event()

            async def late_call():
                await ready.wait()
                return await execute(handler, None, None, tool_name="getCiInstance")

            late_task = asyncio.create_task(late_call())

        ready.set()
        with self.assertRaises(PermissionError):
            await late_task

    async def test_automatic_alarm_recovers_first_layer_from_empty_deeper_lookup(self):
        from mcp.types import CallToolResult, TextContent
        from qwenpaw.extensions.api import inoe_settings_store

        empty = CallToolResult(content=[TextContent(
            type="text", text='{"result":[],"total":0}',
        )])
        first_page = {"result": [{"_id": "port-1"}], "total": 1}
        first_layer = CallToolResult(content=[], structuredContent=first_page)

        async def query(_handler, _credential, _context, **kwargs):
            if kwargs["arguments"]["level"] == 1:
                return first_layer
            return empty

        original = mock.AsyncMock(wraps=query)
        handler = _Handler(self.PREFIX + "cmdb-query")
        handler._card.name = "cmdb-query"
        execute = driver_patch.make_per_user_execute(
            original, client_cls=_FakeClient,
            resolve_binding=lambda headers, creds: dict(headers),
            implicit_auth_headers=lambda creds, headers: {},
            token_getter=lambda: "", prefixes_getter=lambda: (self.PREFIX,),
            preflight=None,
        )
        with (
            mock.patch.object(driver_patch, "load_settings",
                              return_value=mock.Mock(internal_mcp_base_url=self.PREFIX)),
            mock.patch.object(inoe_settings_store, "get_token", return_value="platform-token"),
            mock.patch.object(inoe_settings_store, "has_user_inoe_context", return_value=False),
            driver_patch.automatic_alarm_mcp(),
        ):
            async def relations(root_id, level):
                return await execute(
                    handler, None, None, tool_name="getCiRelations",
                    arguments={"root_id": root_id, "level": level},
                )

            result = await relations("device-1", 3)
            self.assertEqual(result.content[0], empty.content[0])
            supplement = json.loads(result.content[1].text)["first_layer_lookup"]
            self.assertEqual(supplement["response"], first_page)
            self.assertEqual(supplement["status"], "ok")
            self.assertIs(await relations("device-1", 2), empty)
            self.assertIs(await relations("device-2", 1), first_layer)
            self.assertIs(await relations("device-2", 3), empty)
            self.assertEqual(
                [call.kwargs["arguments"]["level"]
                 for call in original.await_args_list],
                [3, 1, 2, 1, 3],
            )

    async def test_other_servers_untouched(self):
        handler = _Handler("http://third-party.example/mcp")
        result = await self.make("user-jwt")(handler, None, None, tool_name="q")
        self.assertEqual(result["via"], "shared")  # 不外发用户令牌


class InternalKeyInjectionTest(unittest.TestCase):
    PREFIXES = ("http://higress-gateway.cnos-iomp.svc.cluster.local/mcp-servers/",)

    def test_placeholder_only_filled_for_zhiguan_higress(self):
        from qwenpaw.extensions.mcp_gateway.config import INTERNAL_KEY_PLACEHOLDER as P

        sub = driver_patch.substitute_internal_key
        headers = {"X-API-Key": P, "X-Other": "v"}
        self.assertEqual(
            sub(headers, self.PREFIXES[0] + "zhiguan", self.PREFIXES, "zgi_real"),
            {"X-API-Key": "zgi_real", "X-Other": "v"})
        # 别的地址：占位符直接去掉，绝不把内部 key 发出去
        self.assertEqual(sub(headers, "http://third-party/mcp", self.PREFIXES, "zgi_real"),
                         {"X-Other": "v"})
        self.assertEqual(sub(headers, self.PREFIXES[0] + "x", self.PREFIXES, ""),
                         {"X-Other": "v"})
        plain = {"X-API-Key": "literal"}
        self.assertIs(sub(plain, "http://any", self.PREFIXES, "zgi_real"), plain)


class InternalConnectionAutoProvisionTest(unittest.IsolatedAsyncioTestCase):
    BASE = "http://higress-gateway.cnos-iomp.svc.cluster.local/mcp-servers/"
    URL = BASE + "alarm"

    def setUp(self):
        self.created, self.updated, self.clients = [], [], []
        test = self

        class _Info:
            def __init__(self, key, url, enabled=True):
                self.key, self.url, self.enabled = key, url, enabled
                self.transport = "streamable_http"

        class _Service:
            async def list_clients(self):
                return list(test.clients)

            async def create_client(self, key, req):
                test.created.append((key, req))
                test.clients.append(_Info(key, req.url))

            async def update_client(self, key, req):
                test.updated.append((key, req))

            async def update_policy(self, key, access):
                test.policies.append((key, access.default_effect))

        self.policies = []
        self.Info, self.service = _Info, _Service()
        self.env = mock.patch.dict(os.environ, {
            "QWENPAW_MCP_INTERNAL_KEY": "zgi_x",
            "QWENPAW_MCP_PER_USER_URL_PREFIXES": self.BASE,
            "QWENPAW_MCP_INTERNAL_SERVERS": "alarm,order",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()

    async def test_one_connection_per_server_named_like_server(self):
        from qwenpaw.extensions.mcp_gateway.config import INTERNAL_KEY_PLACEHOLDER
        from qwenpaw.extensions.mcp_gateway.internal_connection import (
            ensure_internal_connections,
        )

        settings = load_settings()
        self.assertEqual(await ensure_internal_connections(self.service, settings),
                         {"alarm": "created", "order": "created"})
        key, req = self.created[0]
        # 连接名 = 服务名：技能里的 alarm__queryHistoricalAlarms 不用改
        self.assertEqual((key, req.name, req.url, req.transport),
                         ("alarm", "alarm", self.URL, "streamable_http"))
        self.assertEqual(req.headers, {"X-API-Key": INTERNAL_KEY_PLACEHOLDER})
        self.assertNotIn("zgi_x", json.dumps(req.model_dump()))  # 真 key 不落进连接配置
        # 首次建连接默认"全部允许"（用户定），不逐次弹确认
        self.assertEqual(self.policies, [("alarm", "allow"), ("order", "allow")])
        self.assertEqual(await ensure_internal_connections(self.service, settings),
                         {"alarm": "unchanged", "order": "unchanged"})
        self.assertEqual(len(self.policies), 2)  # 已存在的不再改策略（以管理员设置为准）
        with mock.patch.dict(os.environ, {"QWENPAW_MCP_INTERNAL_POLICY": "ask",
                                          "QWENPAW_MCP_INTERNAL_SERVERS": "inspection"}):
            await ensure_internal_connections(self.service, load_settings())
        self.assertEqual(self.policies[-1], ("inspection", "ask"))

    async def test_existing_wrong_url_fixed_but_disable_respected(self):
        from qwenpaw.extensions.mcp_gateway.internal_connection import (
            ensure_internal_connections,
        )

        self.clients.append(self.Info("alarm", "http://81.70.93.245:31080/mcp-servers/alarm/sse",
                                      enabled=False))
        out = await ensure_internal_connections(self.service, load_settings())
        self.assertEqual(out, {"alarm": "updated", "order": "created"})
        _, req = self.updated[0]
        self.assertEqual(req.url, self.URL)
        self.assertIsNone(req.enabled)  # 管理员手动停用的不强行打开
        # 从 81 手工建的连接迁移过来（原地址不是智观内部地址）= 首次接管，也设"全部允许"
        self.assertIn(("alarm", "allow"), self.policies)
        self.assertIn(("order", "allow"), self.policies)

    async def test_internal_url_transport_fix_keeps_admin_policy(self):
        from qwenpaw.extensions.mcp_gateway.internal_connection import (
            ensure_internal_connections,
        )

        info = self.Info("alarm", self.URL)
        info.transport = "sse"          # 已是智观内部地址、只是传输方式不对：管理员设过的策略不动
        self.clients.append(info)
        out = await ensure_internal_connections(self.service, load_settings())
        self.assertEqual(out["alarm"], "updated")
        self.assertNotIn(("alarm", "allow"), self.policies)

    async def test_skipped_when_not_deployed(self):
        from qwenpaw.extensions.mcp_gateway.internal_connection import (
            ensure_internal_connections,
        )

        with mock.patch.dict(os.environ, {"QWENPAW_MCP_INTERNAL_KEY": ""}):
            self.assertEqual(await ensure_internal_connections(self.service, load_settings()), {})
        self.assertEqual(self.created, [])


class AiAdminFromPlatformTest(unittest.TestCase):
    def test_platform_decides_ai_admin(self):
        from qwenpaw.extensions.api.access_session import AccessIdentity
        from qwenpaw.extensions.api.sso_auth import extract_user

        def ident(body):
            return AccessIdentity(user=extract_user(body), inoe_token="t")

        base = {"code": 200, "user": {"userId": 60, "userName": "test1"}}
        self.assertFalse(ident({**base, "roles": ["ROLE_x"], "permissions": []}).is_admin)
        self.assertTrue(ident({**base, "roles": ["admin"], "permissions": ["*:*:*"]}).is_admin)
        self.assertTrue(ident({**base, "roles": ["ROLE_ops"],
                               "permissions": ["zhiguan:ai:admin"]}).is_admin)
        with mock.patch.dict(os.environ, {"QWENPAW_AI_ADMIN_PERMISSION": "ai:manage"}):
            self.assertFalse(ident({**base, "permissions": ["zhiguan:ai:admin"]}).is_admin)
            self.assertTrue(ident({**base, "permissions": ["ai:manage"]}).is_admin)
        # 兜底名单仍然有效（已有部署不受影响）
        with mock.patch.dict(os.environ, {"QWENPAW_ADMIN_INOE_USER_IDS": "60"}):
            self.assertTrue(ident(base).is_admin)
        # 平台响应里嵌套在 user 下的同名字段不算（只认 getInfo 顶层 roles/permissions）
        self.assertFalse(ident({"code": 200, "user": {"userId": 60, "roles": ["admin"]}})
                         .is_admin)


class SubprocessEnvTest(unittest.TestCase):
    def test_gateway_secrets_not_inherited(self):
        from qwenpaw.extensions.integrations.agent_api_auth import (
            subprocess_request_environment,
        )

        env = {name: "secret" for name in SECRET_ENV_NAMES}
        env["PATH"] = "/bin"
        result = subprocess_request_environment(env)
        for name in SECRET_ENV_NAMES:
            self.assertNotIn(name, result)
        self.assertEqual(result["PATH"], "/bin")


class SettingsTest(unittest.TestCase):
    def test_defaults_and_cidr(self):
        with mock.patch.dict(os.environ, {"QWENPAW_MCP_GATEWAY_ALLOWED_CIDRS":
                                          "10.42.0.0/16"}, clear=False):
            s = load_settings()
        # 用户 11-27 定：平台超管也能生成、使用对外 key，默认不拦任何人；需要时再配置名单
        self.assertEqual(s.deny_user_ids, frozenset())
        self.assertEqual(s.key_header, "X-API-Key")
        self.assertTrue(s.caller_allowed("10.42.3.4"))
        self.assertFalse(s.caller_allowed("8.8.8.8"))
        self.assertFalse(s.caller_allowed(None))


# ---------------------------------------------------------------------------
# 2026-11-27 对抗测试发现的问题的回归用例（编号对应测试报告）
# ---------------------------------------------------------------------------

class ExternalScopeRegressionTest(AuthzApiTest):
    """F-01：外部 key 只能访问对外汇总服务；L-07：重复的 X-API-Key 一律拒绝。"""

    def test_external_key_cannot_reach_internal_servers(self):
        _, plaintext = self.store.create(user_id="60", username="test1", name="wb",
                                         days=30, max_active=5)
        for uri in ("/mcp-servers/cmdb-edit", "/mcp-servers/alarm",
                    "/mcp-servers/cmdb-edit/sse", "/mcp-servers/zg-echo"):
            r = self.call({"X-API-Key": plaintext}, uri=uri)
            self.assertEqual(r.status_code, 403, uri)
            self.assertEqual(r.json()["error"], "external_scope")
        self.assertEqual(self.fake_minter.minted, [])  # 没换票
        self.assertEqual(self.call({"X-API-Key": plaintext}).status_code, 200)

    def test_superadmin_key_also_limited_to_external_server(self):
        _, plaintext = self.store.create(user_id="1", username="zhiguan", name="x",
                                         days=30, max_active=5)
        self.cached = CachedMinter(self.fake_minter, cache_seconds=600,
                                   deny_user_ids=frozenset())
        r = self.call({"X-API-Key": plaintext}, uri="/mcp-servers/cmdb-edit")
        self.assertEqual(r.status_code, 403)

    def test_duplicate_key_header_rejected(self):
        _, plaintext = self.store.create(user_id="60", username="test1", name="wb",
                                         days=30, max_active=5)
        for value in (f"{plaintext}, zgk_wrong", f"zgk_wrong,{plaintext}",
                      f"internal-key, {plaintext}"):
            self.assertEqual(self.call({"X-API-Key": value}).status_code, 401, value)


class GateFailClosedRegressionTest(unittest.TestCase):
    """M-03：菜单为空（含空字符串）一律拒绝，不能变成"谁都能用"。"""

    def test_empty_menus_deny(self):
        config = parse_gate_config({"servers": {
            "s": {"menus": [], "tools": "*"},
            "t": {"tools": {"a": {"menus": [""]}, "b": {"menus": [" "]},
                            "c": {"menus": ["告警中心"]}}},
        }})
        self.assertEqual(decide(config, "s", "60", {"告警中心"}).header_value(), NO_TOOLS)
        self.assertEqual(decide(config, "t", "60", {"告警中心"}).header_value(), "c")
        self.assertEqual(decide(config, "t", "60", set()).header_value(), NO_TOOLS)
        self.assertIsNone(decide(config, "t", "1", set()).header_value())  # 超管照旧


class _StatusMinter(_FakeMinter):
    def __init__(self, outcome):
        super().__init__()
        self.outcome = outcome

    async def account_active(self, owner):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class PlatformFailureRegressionTest(unittest.IsolatedAsyncioTestCase):
    """M-04：平台依赖故障不能当成"账号停用"，也不能登出缓存的令牌。"""

    async def test_status_dependency_failure_is_503(self):
        def handler(request):
            name = request.url.params["username"]
            if name == "down":
                return httpx.Response(200, json={"code": 503, "msg": "平台依赖服务暂不可用"})
            if name == "legacy":
                return httpx.Response(200, json={"code": 500, "msg": "获取用户失败:timeout"})
            return httpx.Response(200, json={"code": 500, "msg": "用户不存在：gone"})

        m = InnerTokenMinter("http://auth", "s", client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))
        for name in ("down", "legacy"):
            with self.assertRaises(MintError) as ctx:
                await m.account_active(KeyOwner("61", name))
            self.assertEqual(ctx.exception.status_code, 503)
        self.assertFalse(await m.account_active(KeyOwner("61", "gone")))

    async def test_dependency_failure_keeps_cached_token(self):
        inner = _StatusMinter(True)
        minter = CachedMinter(inner, cache_seconds=600, deny_user_ids=frozenset(),
                              status_cache_seconds=0, rotation_grace_seconds=0)
        owner = KeyOwner("61", "test2")
        token = await minter.token_for(owner)
        inner.outcome = MintError("平台依赖服务暂不可用", 503)
        with self.assertRaises(MintError) as ctx:
            await minter.token_for(owner)
        self.assertEqual(ctx.exception.status_code, 503)
        await asyncio.sleep(0)
        self.assertEqual(inner.revoked, [])               # 没有登出
        inner.outcome = True
        self.assertEqual(await minter.token_for(owner), token)  # 恢复后沿用缓存，不重签
        inner.outcome = False                              # 真的停用了才登出
        with self.assertRaises(MintError):
            await minter.token_for(owner)
        await asyncio.sleep(0.01)
        self.assertEqual(inner.revoked, [token])


class KeysApiHardeningTest(KeysApiTest):
    """H-04 / L-03 / L-12：参数校验、默认有效期、吊销不登出共享令牌。"""

    def test_default_validity_is_days_not_permanent(self):
        r = self.client.post("/api/portal/mcp-keys", json={"name": "a"},
                             headers={"X-Test-User": "60"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["key"]["permanent"])
        self.assertIsNotNone(r.json()["key"]["expires_at"])

    def test_bad_validity_values_are_400(self):
        me = {"X-Test-User": "60"}
        for body in ({"name": "a", "expires_days": 0}, {"name": "a", "expires_days": -1},
                     {"name": "a", "expires_days": 1e12}, {"name": "a", "expires_days": "x"},
                     {"name": "a", "validity": "range", "expires_at": "inf"},
                     {"name": "a", "validity": "range", "expires_at": 1e300},
                     {"name": "a", "validity": "range", "expires_at": "nan"},
                     {"name": {"a": 1}}, {"name": ["a"]}):
            r = self.client.post("/api/portal/mcp-keys", json=body, headers=me)
            self.assertEqual(r.status_code, 400, (body, r.text))

    def test_revoke_does_not_log_out_shared_token(self):
        calls = []

        class _Minter:
            def invalidate(self, *args):
                calls.append(args)

        me = {"X-Test-User": "60"}
        key_id = self.client.post("/api/portal/mcp-keys", json={"name": "a", "expires_days": 1},
                                  headers=me).json()["key"]["key_id"]
        with mock.patch.object(keys_api, "get_cached_minter", lambda s: _Minter()):
            self.assertTrue(self.client.delete(f"/api/portal/mcp-keys/{key_id}",
                                               headers=me).json()["revoked"])
        self.assertEqual(calls, [])

    def test_connection_info_has_no_sse(self):
        info = self.client.get("/api/portal/mcp-keys", headers={"X-Test-User": "60"}).json()
        self.assertNotIn("sse_path", info["connection"])


class PathPolicyRegressionTest(unittest.TestCase):
    """H-02 / M-06：会话数据、日志、数据库一律不许工具读；落盘的工具结果只能读本人的。"""

    def setUp(self):
        from qwenpaw.extensions.api.access_session import AccessIdentity

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"QWENPAW_PRODUCTION_GUARDS": "true"})
        self.env.start()
        self.me = AccessIdentity(user={"userId": "61", "username": "test2"},
                                 inoe_token="t", source="qwenpaw")
        self.other = AccessIdentity(user={"userId": "62", "username": "x"},
                                    inoe_token="t", source="qwenpaw")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _as(self, identity):
        from qwenpaw.extensions.api.access_session import CURRENT_IDENTITY

        return CURRENT_IDENTITY.set(identity)

    def test_session_logs_and_databases_blocked(self):
        from qwenpaw.extensions.security.execution_policy import check_path

        for p in ("chat_traces/zg-e2e-1.jsonl", "workspaces/gateway/chats.json",
                  "workspaces/gateway/sessions/a.json", "qwenpaw.log", "qwenpaw.log.1",
                  "token_usage.db", "x/data.sqlite", "x/data.db-wal"):
            with self.assertRaises(PermissionError, msg=p):
                check_path(str(self.root / p))

    def test_tool_results_only_readable_by_owner(self):
        from qwenpaw.extensions.api.access_session import CURRENT_IDENTITY
        from qwenpaw.extensions.security.execution_policy import (
            check_path, tool_results_owner_dir,
        )

        base = self.root / "workspaces" / "gateway" / "tool_results"
        token = self._as(self.me)
        try:
            mine = Path(tool_results_owner_dir(str(base)))
            check_path(str(mine / "a.txt"))                    # 本人的可以读
            with self.assertRaises(PermissionError):
                check_path(str(base / "a.txt"))                # 根目录下的不行
            with self.assertRaises(PermissionError):
                check_path(str(base))                          # 列根目录也不行
        finally:
            CURRENT_IDENTITY.reset(token)
        token = self._as(self.other)
        try:
            with self.assertRaises(PermissionError):
                check_path(str(mine / "a.txt"))                # 别人的不行
        finally:
            CURRENT_IDENTITY.reset(token)


class OffloaderRegressionTest(unittest.IsolatedAsyncioTestCase):
    """M-06：落盘内容不能是空的（新分支已处理 TextBlock），且按人分目录。"""

    async def test_pydantic_blocks_written_to_owner_dir(self):
        from qwenpaw.agents.offloader import QwenPawOffloader as Offloader
        from qwenpaw.extensions.api.access_session import CURRENT_IDENTITY, AccessIdentity

        from agentscope.message import TextBlock

        class _Result:
            output = [TextBlock(text="第一段"), {"type": "text", "text": "第二段"}]

        with tempfile.TemporaryDirectory() as tmp:
            off = Offloader(dialog_path=str(Path(tmp) / "dialog"),
                            tool_results_dir=str(Path(tmp) / "tool_results"))
            token = CURRENT_IDENTITY.set(AccessIdentity(
                user={"userId": "61", "username": "test2"}, inoe_token="t", source="qwenpaw"))
            try:
                path = Path(await off.offload_tool_result("s", _Result()))
            finally:
                CURRENT_IDENTITY.reset(token)
            self.assertEqual(path.read_text("utf-8"), "第一段\n第二段")
            self.assertNotEqual(path.parent, Path(tmp) / "tool_results")


class RenderValidationRegressionTest(unittest.TestCase):
    """M-03：render.py 的校验不能被绕过。"""

    @classmethod
    def setUpClass(cls):
        import importlib.util

        path = Path(__file__).resolve().parents[2] / "deploy-all" / "mcp-gateway" / "render.py"
        spec = importlib.util.spec_from_file_location("zg_render", path)
        cls.render = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.render)

    def _check(self, tool: dict) -> None:
        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            base = {"name": "t1", "description": "d",
                    "requestTemplate": {"url": "{{platform}}/x", "method": "GET"},
                    "x-zhiguan": {"menus": ["告警中心"], "external": True, "write": False}}
            for key, value in tool.items():
                if isinstance(value, dict) and isinstance(base.get(key), dict):
                    base[key] = {**base[key], **value}
                else:
                    base[key] = value
            (Path(tmp) / "svc.yaml").write_text(yaml.safe_dump(
                {"server": {"name": "svc"}, "tools": [base]}, allow_unicode=True), "utf-8")
            self.render.load_servers([Path(tmp)])

    def test_good_tool_passes(self):
        self._check({})

    def test_bypasses_are_rejected(self):
        bad = [
            {"requestTemplate": {"headers": [{"key": " Authorization", "value": "Bearer x"}]}},
            {"requestTemplate": {"headers": [{"key": "Cookie", "value": "a=b"}]}},
            {"requestTemplate": {"headers": [{"key": "X-API-Key", "value": "zgk_x"}]}},
            {"requestTemplate": {"headers": {"Authorization": "x"}}},
            {"requestTemplate": {"url": "{{platform}}@evil.example/x"}},
            {"requestTemplate": {"url": "{{platform}}.evil.example/x"}},
            {"requestTemplate": {"url": "{{platform}}/x?access_token=eyJabc"}},
            {"x-zhiguan": {"menus": [""]}},
            {"x-zhiguan": {"menus": [" "]}},
            {"x-zhiguan": {"menus": "告警中心"}},
            {"x-zhiguan": {"external": "false"}},
            {"x-zhiguan": {"write": "no"}},
            {"x-zhiguan": {"write": True, "external": True}},
        ]
        for tool in bad:
            with self.assertRaises(SystemExit, msg=str(tool)):
                self._check(tool)


# ---------------------------------------------------------------------------
# 第二轮对抗测试（N-01 … N-09）的回归用例
# ---------------------------------------------------------------------------

class PathPolicyRound2Test(PathPolicyRegressionTest):
    """N-05 / N-06：配置备份文件不能读；view_image 的 image_path 也要过路径检查。"""

    def test_backup_copies_blocked(self):
        from qwenpaw.extensions.security.execution_policy import check_path

        for p in ("workspaces/gateway/agent.c7bc971f.weixin-migrate.bak",
                  "config.1.weixin-migrate.bak", "x/.exam-sync-1/a/source-1.bak",
                  "credentials.yaml.bak", "agent.json.old", "config.json~", "a.json.orig"):
            with self.assertRaises(PermissionError, msg=p):
                check_path(str(self.root / p))

    def test_view_image_path_checked(self):
        from qwenpaw.extensions.security.execution_policy import check_tool

        with self.assertRaises(PermissionError):
            asyncio.run(check_tool("view_image", {"image_path": str(self.root / "chat_traces" / "a.png")}))


class InvalidateGraceRegressionTest(unittest.IsolatedAsyncioTestCase):
    """N-09：作废缓存令牌也走宽限期，不立刻登出（正在用它的调用不受影响）。"""

    async def test_invalidate_revokes_later(self):
        fake = _FakeMinter()
        minter = CachedMinter(fake, cache_seconds=600, deny_user_ids=frozenset(),
                              rotation_grace_seconds=0.05)
        token = await minter.token_for(KeyOwner("61", "test2"))
        minter.invalidate("61", "test2")
        await asyncio.sleep(0)
        self.assertEqual(fake.revoked, [])
        await asyncio.sleep(0.1)
        self.assertEqual(fake.revoked, [token])


class KeysApiRound2Test(KeysApiTest):
    """L-03 补充：名称里不允许控制字符。"""

    def test_control_chars_in_name_rejected(self):
        for name in ("a\nb", "a\x00b", "a\tb", "\u202ea"):
            r = self.client.post("/api/portal/mcp-keys", json={"name": name, "expires_days": 1},
                                 headers={"X-Test-User": "60"})
            self.assertEqual(r.status_code, 400, repr(name))


class RenderRound2Test(RenderValidationRegressionTest):
    """N-03：后端服务名、保留服务名、工具名字符；M-02：清理的请求头齐全。"""

    def _write(self, tmp, filename, data):
        import yaml

        (Path(tmp) / filename).write_text(yaml.safe_dump(data, allow_unicode=True), "utf-8")

    def _tool(self, name="t1"):
        return {"name": name, "description": "d",
                "requestTemplate": {"url": "{{platform}}/x", "method": "GET"},
                "x-zhiguan": {"menus": ["告警中心"], "external": True, "write": False}}

    def test_backend_service_must_be_dns_label(self):
        for backend in ({"service": "evil.example:80/x#", "port": 80},
                        {"service": "a@b", "port": 80}, {"service": "ok", "port": "80/x"},
                        {"service": "ok", "port": 70000}):
            with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit, msg=str(backend)):
                self._write(tmp, "svc.yaml", {"server": {"name": "svc"}, "x-zhiguan-backend": backend,
                                              "tools": [self._tool()]})
                self.render.load_servers([Path(tmp)])

    def test_reserved_and_bad_names(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit):
            self._write(tmp, "zhiguan.yaml", {"server": {"name": "zhiguan"}, "tools": [self._tool()]})
            self.render.load_servers([Path(tmp)], reserved={"zhiguan"})
        for bad in ("a,b", "a b", "a/b", "", "x" * 65):
            with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit, msg=bad):
                self._write(tmp, "svc.yaml", {"server": {"name": "svc"}, "tools": [self._tool(bad)]})
                self.render.load_servers([Path(tmp)])

    def test_header_removal_list(self):
        ing = self.render._ingress("ns", "svc", "b", 80)
        removed = set(ing["metadata"]["annotations"]["higress.io/request-header-control-remove"].split(","))
        for h in ("x-api-key", "x-real-ip", "x-forwarded-for", "cookie", "from-source",
                  "true-client-ip", "x-client-ip", "forwarded", "x-original-forwarded-for",
                  "proxy-authorization", "x-inoe-token"):
            self.assertIn(h, removed)


# ---------------------------------------------------------------------------
# 第三轮终检（N-02 残留、默认放行按 Agent、生成 key 来源）的回归用例
# ---------------------------------------------------------------------------

class AuthzProxyRegressionTest(AuthzApiTest):
    """N-02：经门户 nginx 等代理转发进来的请求（带转发头）一律拒绝，只认 Higress 直连。"""

    def test_proxied_requests_rejected(self):
        _, plaintext = self.store.create(user_id="60", username="test1", name="wb",
                                         days=30, max_active=5)
        for header in ({"X-Forwarded-For": "1.2.3.4"}, {"X-Real-IP": "1.2.3.4"},
                       {"Forwarded": "for=1.2.3.4"}):
            r = self.call({"X-API-Key": plaintext, **header})
            self.assertEqual(r.status_code, 403, header)
            self.assertEqual(r.json()["error"], "untrusted_route")
        self.assertEqual(self.call({"X-API-Key": plaintext}).status_code, 200)


class KeyCreateSourceTest(KeysApiTest):
    """H-04 缓解：生成 key 只认 30083 的浏览器会话，直接拿平台令牌（X-Inoe-Token）不能生成。"""

    def test_raw_platform_token_cannot_create(self):
        from qwenpaw.extensions.api.access_session import AccessIdentity

        app = FastAPI()

        @app.middleware("http")
        async def raw_token(request: Request, call_next):
            request.state.access_identity = AccessIdentity(
                user={"userId": "60", "username": "u60"}, inoe_token="t", source="inoe")
            return await call_next(request)

        app.include_router(keys_api.router, prefix="/api/portal")
        client = TestClient(app)
        r = client.post("/api/portal/mcp-keys", json={"name": "a", "expires_days": 1})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(client.get("/api/portal/mcp-keys").status_code, 200)  # 查看、吊销照常


class PathPolicyRound3Test(PathPolicyRegressionTest):
    def test_more_backup_suffixes(self):
        from qwenpaw.extensions.security.execution_policy import check_path

        for p in ("agent.json.bak2", "config.json.backup", "a.json.save", ".agent.json.swp",
                  "x.tmp", "agent.json.1"):
            with self.assertRaises(PermissionError, msg=p):
                check_path(str(self.root / p))


class CurrentUserTokenTest(unittest.TestCase):
    """内部透传只用当前登录人的令牌：定时任务（协同身份）、无请求上下文一律为空。"""

    def test_token_sources(self):
        from qwenpaw.extensions.api.access_session import CURRENT_IDENTITY, AccessIdentity
        from qwenpaw.extensions.api.collaboration_access import SOURCE
        from qwenpaw.extensions.api.inoe_settings_store import CURRENT_REQUEST_TOKEN

        self.assertEqual(driver_patch.current_user_platform_token(), "")   # 无上下文
        ident = CURRENT_IDENTITY.set(AccessIdentity(
            user={"userId": "61", "username": "test2"}, inoe_token="Bearer user-tok",
            source="qwenpaw"))
        try:
            self.assertEqual(driver_patch.current_user_platform_token(), "user-tok")
        finally:
            CURRENT_IDENTITY.reset(ident)
        ident = CURRENT_IDENTITY.set(AccessIdentity(
            user={"job_id": "j1"}, inoe_token="", source=SOURCE))
        tok = CURRENT_REQUEST_TOKEN.set("leftover-shared-token")
        try:
            self.assertEqual(driver_patch.current_user_platform_token(), "")  # 协同身份不借用
        finally:
            CURRENT_REQUEST_TOKEN.reset(tok)
            CURRENT_IDENTITY.reset(ident)


class PlatformFailureLabelTest(unittest.TestCase):
    """X-16：平台故障时 authz 返回 503，错误码写 platform_unavailable，不写成账号停用 / 换票失败。"""

    # 借用 AuthzApiTest 的环境，但不继承它的用例（免得重复跑一遍）
    setUp, tearDown, call = AuthzApiTest.setUp, AuthzApiTest.tearDown, AuthzApiTest.call

    def test_error_code_says_platform_unavailable(self):
        _rec, key = self.store.create(user_id="61", username="test2", nick_name="", name="k", max_active=5, days=1)

        async def down(owner, who="key 主人"):
            raise MintError("平台暂时无法确认账号状态，请稍后重试", 503)

        async def disabled(owner, who="key 主人"):
            raise MintError("平台账号已停用", 403)

        async def token_down(owner):
            raise MintError("平台暂时无法确认账号状态，请稍后重试", 503)

        async def token_disabled(owner):
            raise MintError("key 主人的平台账号已停用", 403)

        with mock.patch.object(self.cached, "ensure_active", down), mock.patch.object(self.cached, "token_for", token_down):
            r = self.call({"X-API-Key": "internal-key", "Authorization": "Bearer user-token"}, "/mcp-servers/alarm-only")
            self.assertEqual((r.status_code, r.json()["error"]), (503, "platform_unavailable"))
            r = self.call({"X-API-Key": key})
            self.assertEqual((r.status_code, r.json()["error"]), (503, "platform_unavailable"))
        with mock.patch.object(self.cached, "ensure_active", disabled), mock.patch.object(self.cached, "token_for", token_disabled):
            r = self.call({"X-API-Key": "internal-key", "Authorization": "Bearer user-token"}, "/mcp-servers/alarm-only")
            self.assertEqual((r.status_code, r.json()["error"]), (403, "account_inactive"))
            r = self.call({"X-API-Key": key})
            self.assertEqual((r.status_code, r.json()["error"]), (403, "mint_failed"))


class SsoLoginSwitchTest(unittest.TestCase):
    """智观（30081）的登录换了人而前一个人没退出时，门户不能沿用缓存的 30083 会话。"""

    def _client(self, sessions, users):
        from qwenpaw.extensions.api import sso_backend
        from qwenpaw.extensions.api.access_session import AccessIdentity

        issued = []

        class Store:
            def resolve(self, token):
                inoe = sessions[token]
                return AccessIdentity(user=users[inoe], inoe_token=inoe, source="qwenpaw",
                                      access_token=token, family_id="f1")

            def issue(self, inoe_token, user, family_id=None):
                issued.append((inoe_token, user["username"]))
                return {"access_token": "qp1.new-" + user["username"], "user": user,
                        "expires_in_seconds": 600, "token_type": "Bearer", "token_kind": "qwenpaw"}

        async def validate(url, token):
            if token not in users:
                raise sso_backend.HTTPException(401, "INOE 登录态无效或已过期")
            return {"code": 200, "user": users[token]}

        patches = [mock.patch.object(sso_backend, "get_access_store", lambda: Store()),
                   mock.patch.object(sso_backend, "_validate_inoe_token", validate),
                   mock.patch.object(sso_backend, "_extract_user", lambda body: body["user"]),
                   mock.patch.object(sso_backend, "require_browser_origin", lambda request: None),
                   mock.patch.object(sso_backend.sso_settings_store, "get_userinfo_url",
                                     lambda: "http://inoe/getInfo")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        app = FastAPI()
        app.include_router(sso_backend.router, prefix="/api/portal")
        return TestClient(app), issued

    def test_cached_session_follows_current_inoe_login(self):
        users = {"tok-a": {"userId": "10", "username": "a"}, "tok-b": {"userId": "11", "username": "b"},
                 "tok-a2": {"userId": "10", "username": "a"}}
        client, issued = self._client({"qp1.cached-a": "tok-a"}, users)

        def login(cookie, body):
            client.cookies.clear()
            if cookie:
                client.cookies.set("Cnos-Inoe-Admin-Token", cookie)
            return client.post("/api/portal/sso/token-login", json=body)

        cached = {"token": "qp1.cached-a"}
        # 1. cookie 还是原来那张令牌（或带 Bearer 前缀）：沿用缓存会话
        for cookie in ("tok-a", "Bearer%20tok-a"):
            r = login(cookie, cached)
            self.assertEqual(r.status_code, 200, cookie)
            self.assertEqual(r.json()["user"]["username"], "a")
        # 2. 没有智观 cookie（门户和智观不同主机）：照旧
        self.assertEqual(login("", cached).status_code, 200)
        # 3. 智观换成了 b 登录、a 没退出（a 的令牌仍有效）：缓存会话被拒，不带旧会话重试得到 b
        r = login("tok-b", cached)
        self.assertEqual(r.status_code, 401)
        self.assertIn("已切换", r.json()["detail"])
        r = login("tok-b", {})
        self.assertEqual((r.status_code, r.json()["user"]["username"]), (200, "b"))
        self.assertEqual(issued[-1], ("tok-b", "b"))
        # 4. 同一个人重新登录拿了新令牌：同样改绑到新令牌
        self.assertEqual(login("tok-a2", cached).status_code, 401)
        self.assertEqual(login("tok-a2", {}).json()["user"]["username"], "a")
        self.assertEqual(issued[-1], ("tok-a2", "a"))
        # 5. cookie 是一张无效令牌：缓存会话被拒，重试也 401（前端随后才清理并跳登录）
        self.assertEqual(login("dead", cached).status_code, 401)
        self.assertEqual(login("dead", {}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
