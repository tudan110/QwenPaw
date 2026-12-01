# 智观 AI × Higress MCP 融合（"甲"方案：外部 key 绑定真人）

外部智能体（WorkBuddy / TeleAgent）填 **一个地址 + 一把 key** 调智观能力；key 是谁在 30083 生成的，调用就按谁在平台下的权限与数据范围取数。内部 qwenpaw 调同一套 MCP 时按当前登录人透传令牌。Higress、qwenpaw 里都不另造权限，只做"你是谁 + 能用哪些工具"。

## 链路

```
外部：智能体 ──X-API-Key: zgk_…──▶ Higress /mcp-servers/zhiguan
        ext-auth ──▶ 智观 /api/portal/mcp-gateway/authz
                     查 key → 主人张三 → 现签张三本人令牌（按人缓存）→ 按张三菜单算工具白名单
        ◀── Authorization: Bearer <张三令牌>, x-envoy-allow-mcp-tools: <白名单>
        mcp-server 按白名单过滤 tools/list、tools/call，透传令牌 ──▶ 平台网关 ──▶ 按张三权限返回
内部：qwenpaw（张三在 30083 登录）──X-API-Key: <内部 key> + Authorization: <张三登录令牌>──▶ Higress
        ext-auth → authz 校验令牌是谁 → 只回白名单（令牌原样透传）
```

## 代码位置（只改 `src/qwenpaw/extensions/` 与 `portal/`）

| 文件 | 作用 |
|---|---|
| `extensions/mcp_gateway/keys_api.py` | `/api/portal/mcp-keys`：生成（明文只返回一次）/ 列表 / 吊销 / 使用记录；超管也能生成（`QWENPAW_MCP_KEY_DENY_USER_IDS` 可配置禁止名单，默认空）。有效期三选一：永久 / 按时长 / 自定义起止时间。key 与页面登录无关，退出登录后外部照样能用，主人账号被停用即失效 |
| `extensions/mcp_gateway/internal_connection.py` | 启动时自动给网关 Agent 建「智观平台能力」内部连接 |
| `extensions/mcp_gateway/key_store.py` | key 库 `SECRET_DIR/mcp_keys.db`：只存 SHA-256；审计保留 180 天 |
| `extensions/mcp_gateway/authz_api.py` | Higress ext-auth 鉴权服务（共享密钥头 `X-Zhiguan-Gateway-Secret`） |
| `extensions/mcp_gateway/token_mint.py` | 换票适配器：`inner`（平台新接口，默认）/ `oauth2`（平台现有委托登录）；按人缓存、拒签禁止名单里的账号（默认空）、轮换时登出旧令牌 |
| `extensions/mcp_gateway/tool_gate.py` + `tool_gate.default.yaml` | 工具准入闸：工具 ↔ 平台菜单（`getRouters`），不按 `permissions` 判断 |
| `extensions/mcp_gateway/driver_patch.py` | 内部路径：对 `QWENPAW_MCP_PER_USER_URL_PREFIXES` 的 MCP 每次调用开短会话带登录人令牌；无登录人（定时任务）直接拒绝 |
| `extensions/api/{portal_backend,sso_token_middleware,access_policy}.py`、`integrations/agent_api_auth.py`、`security/__init__.py` | 挂路由、authz 免 SSO、普通用户可管自己的 key、密钥不进智能体子进程、启动安装补丁 |
| `portal/src/pages/digital-employee/McpKeysPanel.tsx`、`portal/src/api/mcpKeys.ts` | 「MCP 管理 → 对外接入 · 我的 Key」页；非 AI 管理员只看到这一页 |
| `tests/extensions_mcp_gateway/` | 单测（30 个）：`python -m unittest discover -s tests/extensions_mcp_gateway` |

## 部署

1. 平台：按 `platform-patch/inner-token-by-username.md` 加接口、出 `inoe-system-auth` 新镜像；Nacos 配 `zhiguan.inner-token.secret`。
2. 插件：`plugins/ext-auth-plugin-2.0.4.oci.tar.gz` 与 mcp-server 插件一起推进集群内插件仓库（`skopeo copy oci-archive:… docker://<registry>/plugins/ext-auth:2.0.4`，或解成 oci 目录后 `skopeo copy oci:<dir>:ext-auth:2.0.4 …`）。
3. 建 Secret `zg-mcp-gateway`，qwenpaw 加 `manifests/qwenpaw-env.yaml` 里的环境变量，换新镜像。
4. `NS=cnos-iomp sh apply.sh`：先从 `tools/*.yaml` 渲染（`render.py` 带校验），再下发每个服务的 Ingress、对外汇总 server `zhiguan`、ext-auth 和 mcp-server（令牌透传）两个插件、authz 锚点 Ingress、准入闸 ConfigMap、auth 内部 Service。
5. 内部接入**不用手动配**：qwenpaw 启动时，网关 Agent 按 `QWENPAW_MCP_INTERNAL_SERVERS` 自动建连接，一个服务一条，连接名就是服务名（alarm、resource……），所以技能里的工具名不用改。请求头只存内部 key 的占位符，真 key 在发请求时才填进去。删了重启会补回来，管理员手动停用的保持停用。
5b. AI 管理员跟平台走：平台超管自动是；其他人通过平台权限标识 `zhiguan:ai:admin` 授权（在平台「菜单管理」里建一个按钮权限，再到「角色管理」勾选）。
6. 正式环境对外走 HTTPS（TeleAgent 规范要求），`QWENPAW_MCP_PUBLIC_BASE_URL` 填对外地址。

加工具、改工具：只改 `tools/<服务>.yaml`，每个工具都要填 `x-zhiguan.menus`（需要的平台菜单），否则 `render.py` 校验不通过。详见 `MAINTAINING.md`。不要去 Higress 控制台手改。

## 验证

改完工具后，用 `mcp_probe.py`（官方 MCP SDK）直接调一次：`python mcp_probe.py http://<节点>:31080/mcp-servers/<服务> '{"X-API-Key":"<key>"}' [工具] ['<参数JSON>']`。

联调用例脚本、替身服务另放在《qwenpaw-联调工具.patch》（`lab/` 目录，只用于实验环境，不进正式包）。其中 `lab/run_probes.sh` 经 Higress 31080 用官方 MCP SDK 打 8 类用例：无 key / 错 key 拒绝；外部 key 只能访问 zhiguan；test1 只见并只能调告警、lisi 只见工单；伪造 Authorization 被覆盖为本人令牌；伪造白名单头不能扩权；内部 key 无令牌只能发现；上游收不到 `x-api-key`；吊销后立即 401。实操平台还没有新接口，换票用 `lab/zg_stub.py` 替身（只用于实验）。
