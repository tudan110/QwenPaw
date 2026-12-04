# cnos-inoe-agent Chart 维护

- `cnos-inoe-agent/` 是唯一的聚合 Chart。父级只声明依赖，不覆盖子 Chart 的默认配置。Portal 和 QwenPaw 保留原软链接，镜像标签和拉取策略沿用子 Chart 原有配置。Higress 的离线网关配置在 `charts/higress/values.yaml`；旧独立 Higress 安装包不参与 Chart 出包。
- MCP 模板与默认值在 QwenPaw 子 Chart 内，MCP 默认开启。QwenPaw 随 `cnos-inoe-agent` 部署，不单独安装。`chart-build/` 仅在打包时从 `../mcp-gateway/tools/` 生成路由和工具准入文件，放进临时 QwenPaw 子 Chart。融合版须用打好的 `.tgz` 安装。

从仓库根目录运行（需要 Helm、Python 3.12+ 和 PyYAML，不需要 Docker 或下载 Helm 依赖）：

```bash
./deploy-all/helm/package-cnos-inoe-agent.sh
```

默认输出到本目录；也可以用第一个位置参数指定临时输出目录。已有同版本 `.tgz` 只有在归档内文件逐个一致时才复用，原有字节和校验和不变。内容变更需先更新 `cnos-inoe-agent/Chart.yaml` 的版本。`cnos-inoe-agent-1.0.0.tgz` 是保留的历史双镜像包，不要覆盖。

融合版交给 `cnos-iomp` 时，按 [Higress 离线交付说明](../higress/README.md) 组装同版本的五个离线镜像和校验清单；不要只交 `.tgz`，也不要用此目录下只导入两个应用镜像的 `deploy-offline.sh` 部署新版。

## QwenPaw 出站策略

- DNS 默认只放行 `kube-system` 中 `k8s-app` 为 `kube-dns` 或 `coredns` 的 Pod，端口为 UDP/TCP 53。自定义 DNS 标签时，设置 `qwenpaw.networkPolicy.dns.podSelector` 替换默认选择器；由 `cnos-iomp` 部署时再加 `cnos-inoe-agent.` 前缀。升级后如果仍保留旧的显式 DNS 选择器，需要移除或更新该覆盖。NodeLocal DNSCache 等部署应按现场网络实现配置并验证，不套用默认 Pod 选择器。
- QwenPaw 基础策略默认放行到同命名空间内智观网关 Pod 的 TCP 8080，与 `zhiguanMcp.enabled` 无关。网关选择器和端口沿用 `qwenpaw.zhiguanMcp.platformGateway`，不需要这条规则时可设置 `qwenpaw.networkPolicy.platformGateway.enabled: false`。
