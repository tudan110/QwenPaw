# cnos-inoe-agent：Higress MCP 集成与离线交付

本目录维护 **Higress 网关镜像、离线制品组装和本地联调**。子 Chart 源码与正式 `.tgz` 统一在 [`../helm/`](../helm/README.md)；本目录只引用原 Helm 打包入口生成的归档，不再单独组装 Chart。离线套件生成在 Git 忽略的 `dist/`。完整产品继续由一个 `cnos-iomp` release 管理，不另外安装 Higress 或执行原来的 `apply.sh`。

## 交给完整产品维护人

- `chart/cnos-inoe-agent-<version>.tgz`：含 Portal、QwenPaw、Higress Core 和 CRD 的可离线消费子 Chart。不会拉取 Chart 依赖；不部署 Higress Console、Redis、插件 Registry。
- `images/*.tar.gz`：**5 个 linux/amd64 镜像**。两个 Wasm 模块经 OCI blob 摘要校验，内置在 Higress 网关镜像；不需要另传插件归档、启动内网 Registry 或使用 Skopeo 推插件。
- `ARTIFACTS.txt`、`SHA256SUMS`：版本、源提交、架构、镜像引用与镜像 ID、制品校验。当前不提供 arm64。

### 接入 `cnos-iomp`

1. 在完整交付方的工作树中，将此归档解包到 `chart/cnos-iomp/charts/cnos-inoe-agent/`，用新目录替换旧目录，不在 `charts/` 内同时保留同名 `.tgz`。将父级 `Chart.yaml` 中 `cnos-inoe-agent` 的依赖版本改成归档版本；父 Chart 自身版本不变。如果父级用依赖锁发布，按该项目流程同步锁。打包父 Chart 时应保留已带的子 Chart，不在客户环境运行依赖下载。
2. 校验 `SHA256SUMS` 后，把 5 个镜像归档放入完整交付目录 `release/images/` 的扫描范围。不要改名镜像内部的引用；镜像必须在各可能调度的 K3s 节点预导入。该流程无需把 Wasm OCI 归档交给镜像导入器。
3. Higress 和 QwenPaw 默认是 ClusterIP（Portal 沿用原端口）。默认同一个 namespace，Kubernetes DNS 域是 `cluster.local`。须有可用 StorageClass（QwenPaw RWO PVC）；更新不要删已有 PVC。安装用户需要管理相应 ClusterRole、IngressClass、CRD 等权限。本包固定使用 `higress` IngressClass；已有 Higress/Istio/同名 CRD 的集群须先核对所有权和 CRD 版本，不能直接强制接管。Helm 不升级/卸载 `crds/` 里的 CRD，CRD 变更须有单独的升级方案。
4. 平台认证接入由 `inoe-k8s-docs` 维护：以 `release/helm/MCP-platform-auth.md` 为准，由父级安装脚本在 Helm 前准备 Secret，`release/helm/mcp-platform-auth-values.yaml` 配置 INOE auth 内部 Service 和两端对同一份 Secret 的引用。仅传入 values 不会创建 Secret。新环境确认没有既有凭证才初始化；已有环境校验并复用，不在升级中轮换。平台若已通过 Nacos 设置 `zhiguan.inner-token.secret`，须确认与 Secret 一致，不依赖环境变量覆盖。正式交付不要在 Chart、离线包或日志中放密钥明文。

   `browserOrigins`、`publicBaseUrl` 由部署方按实际访问地址设置。旧版 `cnos-inoe-agent.global.zhiguanMcp` 覆盖仍兼容；同一字段不要在新旧路径同时设置，旧路径优先。
5. 父级维护人在干净、隔离外网的 Linux/K3s 环境，用包含新父 Chart 和上述镜像的最终 `release` 运行现有 `install_all.sh`。确认现有安装脚本能在关键组件未就绪时返回失败（例如为 Helm 启用 `--wait --timeout`，并另外跑 MCP smoke）。Higress 不强制要求独立安装步骤；平台 Secret 和正式 TLS 入口由父级安装/既有客户配置负责。

网关自身的 `zg-mcp-gateway` 密钥由 Chart 首装生成，升级通过 API `lookup` 保持不变；不需要写入 values。共享网关密钥在 WasmPlugin 配置和 Helm release 数据里也可读取，集群 RBAC 应限制 Secret、该 WasmPlugin 以及 Helm release 的读取，不把正式 `helm get manifest` / 调试输出发到日志或工单。换签票 Secret 后需按现场流程重启 QwenPaw（环境变量不会自动刷新）。

## 现场开通个人 MCP Key 的验收门槛

- **平台版本**：与平台团队确认目标环境的 `inoe-system-auth` 和 `inoe-system-admin` 已包含交付包第 1 部分的平台改动。至少验证 `POST /inner/token-by-username`、`GET /inner/user-status`，以及平台用户信息/菜单链路；认证 Deployment 已就绪不代表这些接口已经上线。签票共享密钥必须由同一保密来源注入平台配置 `zhiguan.inner-token.secret` 和 QwenPaw 引用的 Secret；不在 Chart、交付压缩包或日志中保存明文。
- **保留原网页登录**：MCP 内部签票不要求启用 `sso.login.enabled`。`.211` 实测平台 auth 镜像内的 `NV202611201000__beta_tyzg_system_auth.yml` 会在启动时向 Nacos 发布 `sso.login.enabled: true`；因此不能把一次性修改 Nacos 或 Helm 静态渲染通过当作登录回归。先由平台维护方确认本地账号登录环境如何持久保留 `false`（包含配置迁移），在隔离的 `cnos-iomp` 环境用同版平台镜像验证首装和重启后真实账号仍可登录，再验证个人 MCP Key。不要在生产上通过关闭整套配置迁移、修改迁移记录或重复重启来试错。
- **客户端入口**：正式 HTTPS 模式由部署方把 `/mcp-servers/zhiguan` 路由到 `higress-gateway`，并将实际 HTTPS 基址填入 `cnos-inoe-agent.qwenpaw.zhiguanMcp.publicBaseUrl`；单独填 URL 不会创建路由。无证书的可信内网可选择下文的托管 HTTP 模式，不要求域名。HTTPS 和托管 HTTP 模式二选一。
- **按顺序验收**：先在集群内用真实的短期测试 Key 检查 `initialize`、`tools/list` 和一项只读 `tools/call`，再从 TeleAgent 所在网络通过配置的入口复测。继续验证权限隔离、撤销 Key、停用账号。业务权限验证需要各业务仓库的对应版本，不能用本机模拟数据或内部网关 Key 代替。

### 内置智能体的 MCP 默认连接

启用融合 MCP 后，使用包含此功能的 QwenPaw 镜像启动时会自动补齐下列连接；一键安装不需要交付人员额外填写参数，也不需要用户手工配置。`gateway` 原有六条连接保持不变。

| 智能体 | 默认连接 |
| --- | --- |
| `query` | `alarm`、`cmdb-query`、`resource` |
| `fault` | `alarm`、`cmdb-query`、`inspection`、`resource` |
| `resource` | `cmdb-query`、`resource` |
| `inspection` | `cmdb-query`、`inspection` |
| `order` | `order` |

`knowledge`、`operator`、`fde` 不自动添加。升级保留专业智能体已有连接和策略（含停用状态）；删除默认连接后，下次启动会补回，要长期不用可停用。内部连接仍按当前登录人的平台权限调用，不需要个人 MCP Key；不改变菜单和写操作审批。已有部署若自定义了 `QWENPAW_MCP_INTERNAL_AGENT_ID` 为非 `gateway`，仍只初始化所指定的智能体；`QWENPAW_MCP_INTERNAL_SERVERS` 对所有自动连接生效。

### 无证书的可信内网入口

由父包的一键安装传入 `MCP_INTRANET_IP`（固定的、TeleAgent 可访问的节点 RFC1918 IPv4）和可选 `MCP_INTRANET_NODE_PORT`（默认 `31080`）。Chart 通过同一组 values 创建专用 HTTP NodePort 和生成 `publicBaseUrl`，不改变 Portal、QwenPaw、Higress 的原有 Service。代理沿用已交付的 Portal 镜像，不使用 Portal 的网页配置，不增加镜像；仅转发精确路径 `/mcp-servers/zhiguan`，其他路径返回 `404`，保留个人 `X-API-Key` 和 MCP 流式响应。

不启用时不创建入口。HTTP 明文传输 Key，仅用于可信内网；部署方仍须在外层防火墙限制访问网段，不能转发到公网。入口过滤 RFC1918 客户端地址，且 NodePort 使用本地转发保留客户端源 IP；所选节点须有代理 Pod 和预加载镜像。已有 HTTPS 地址时先清空旧 `publicBaseUrl`（含旧 global 覆盖）。已有托管 HTTP 配置的升级会复用历史 values；停用时显式将 `global.zhiguanMcpIntranet` 设为 `null`，并移除安装参数。

## 从本仓库构建 AMD64

准备 Docker/Buildx、Helm、Python 3.12+ 和 PyYAML。先导入旧离线包中 **gateway/controller/pilot 2.2.3 amd64** 归档，作为只读构建输入；另外需要 `mcp-server` 2.0.0 和本仓库 `ext-auth` 2.0.4 OCI 归档。应用镜像构建可能需要访问基础镜像和依赖源；客户安装不执行构建。

从 QwenPaw 仓库根目录运行（应用源码使用干净的 `dev` 提交；不要拿旧归档改 tag 充当新版）。应用镜像引用以 `deploy-all/helm/cnos-inoe-agent` 为准，下面使用当前标签。新旧应用镜像使用相同标签，交付目录中应替换旧归档，不要同时保留两个版本并依赖导入顺序：

```bash
rev=$(git rev-parse HEAD)
chart_version=$(helm show chart deploy-all/helm/cnos-inoe-agent | awk '$1 == "version:" {print $2}')
docker buildx build --platform linux/amd64 --load -f deploy-all/qwenpaw/Dockerfile \
  --label "org.opencontainers.image.revision=$rev" -t qwenpaw:latest .
docker buildx build --platform linux/amd64 --load -f deploy-all/portal/Dockerfile \
  --label "org.opencontainers.image.revision=$rev" -t digital-workforce-portal:0.1.0 .
deploy-all/higress/scripts/package.sh "$chart_version" # 与原 Helm 源码 Chart.yaml 的版本一致
```

`package.sh` 调用原 Helm 打包入口，然后按归档实际渲染到的镜像引用导出镜像。网关模板中的镜像 tag 必须与两个插件和 Dockerfile 计算出的 tag 一致。只检查、不构建或导出镜像：`deploy-all/higress/scripts/package.sh 1.1.3 --check`。构建新的套件前请先按 Helm 目录的发布规则升版本；已有套件不会被覆盖。插件从网关容器内 `/opt/zhiguan-*.wasm` 读取，两个插件使用 FAIL_CLOSE。工具定义从 `mcp-gateway/tools/` 进入 Chart，不在现场手改 WasmPlugin。

## 本地验收与父级检查

```bash
bundle=deploy-all/higress/dist/cnos-inoe-agent-1.1.3-amd64
deploy-all/higress/scripts/install-orbstack.sh "$bundle"
deploy-all/higress/scripts/fixture-orbstack.sh
python3 deploy-all/higress/scripts/smoke-orbstack.py
deploy-all/higress/scripts/check-parent.sh /path/to/inoe-k8s-docs/chart/cnos-iomp \
  "$bundle/chart/cnos-inoe-agent-1.1.3.tgz"
```

`install-orbstack.sh` 固定使用 `orbstack` 上的 `zg-agent-test` release/namespace，先核验并导入归档，再运行 Helm。`fixture-orbstack.sh` 只在该 namespace 用简易 HTTP 服务占位平台 `gateway`，不模拟签票、菜单、业务数据，不在交付 Chart 内。Smoke 验证 Portal → QwenPaw 健康、Portal 不暴露 authz、Higress → QwenPaw 鉴权拒绝、MCP 初始化/发现、QwenPaw 至六个内侧 MCP 端点。父 Chart 检查在临时副本中换入待验收的子包，不补 INOE 模板。默认读取父仓库的 `release/helm/mcp-platform-auth-values.yaml`，也可用第三个参数传入父包实际使用的 MCP values；两侧 Secret 引用、内部 Service 等接入不正确时应检查失败。静态渲染不能代替整包部署。Portal、QwenPaw 沿用 `IfNotPresent`；离线安装前必须把镜像导入所有可能调度的节点，缺镜像时此策略可能尝试拉取。Higress 保持 `Never`。OrbStack 联调不等同于全新断网 Linux/K3s 验收。

同版本执行 `helm upgrade --install` 会保留网关密钥，但沿用现有应用 Chart 的 release revision 注解，Portal 和 QwenPaw 可能滚动重建；这不是零停机承诺。

交付前仍需用真实平台验收首装时六条内侧连接是否自动就绪（不要手工重启来掩盖启动顺序问题）、签票、菜单和用户权限隔离、凭据撤销/账号停用、正式 HTTPS 对接和升级/回滚；不以 smoke 通过代替生产验收。客户不应执行 OrbStack 测试脚本。

### 不接真实平台：本机个人 Key / `tools/call` 联调

先完成上面的 OrbStack 安装和占位服务步骤。下面的命令固定使用 `orbstack` 的 `zg-agent-test`，只接受该环境原有的占位网关和默认测试 values；不要针对客户或生产环境运行。脚本自行做端口转发，不需要浏览器登录、额外镜像或手工输入 Key。

```bash
python3 deploy-all/higress/lab/test-personal-key-orbstack.py --run
```

脚本临时部署模拟签票、账号状态、用户信息、菜单和历史告警接口。用真实 QwenPaw Key 存储创建两把 10 分钟测试 Key，通过真实 Higress MCP 入口 `/mcp-servers/zhiguan` 验证：

- 测试账号 A 有告警菜单，能列出 `queryHistoricalAlarms` 并返回 `LOCAL-ALARM-001`。
- 测试账号 B 有工单菜单但没有告警菜单，能发现其他工具，但告警工具不出现在列表里，直接调用也会被拒绝且不访问告警后端。
- 撤销 A 的 Key 后，重新发起请求返回 `401 invalid_key`。

测试会短暂重启本机 QwenPaw 以注入临时签票 Secret，结束后撤销测试 Key（保留本地审计记录）、恢复原网关占位、删除临时资源并重启 QwenPaw 恢复配置。不显示 Key 明文，不修改发布 Chart、镜像或父仓库。不要在执行中并行升级/清理这个测试 namespace。此测试不覆盖真实平台 SSO、真实数据权限或生产 HTTPS。
