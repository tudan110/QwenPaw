#!/bin/sh
# 把 MCP 工具与鉴权配置装进集群。用法：
#   NS=cnos-iomp PLUGIN_REGISTRY=higress-registry.higress-registry.svc.cluster.local:5000 sh apply.sh
# 前置：Higress 已装在 $NS；Secret $NS/zg-mcp-gateway 已建（见 manifests/qwenpaw-env.yaml）；
#       plugins/ext-auth-plugin-2.0.4.oci.tar.gz 已推进 $PLUGIN_REGISTRY（与 mcp-server 插件同一仓库）。
# 做三件事：从 tools/*.yaml 渲染配置 → 替换网关密钥后 apply → 准入闸写进 ConfigMap（qwenpaw 挂载）。
set -eu
NS=${NS:-cnos-iomp}
PLUGIN_REGISTRY=${PLUGIN_REGISTRY:-higress-registry.higress-registry.svc.cluster.local:5000}
HERE=$(cd "$(dirname "$0")" && pwd)
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT

python3 "$HERE/render.py" --ns "$NS" --registry "$PLUGIN_REGISTRY" --out "$OUT"

GATEWAY_SECRET=$(kubectl -n "$NS" get secret zg-mcp-gateway -o jsonpath='{.data.gateway-secret}' | base64 -d)
[ -n "$GATEWAY_SECRET" ] || { echo "缺少 Secret $NS/zg-mcp-gateway 的 gateway-secret" >&2; exit 1; }
export GATEWAY_SECRET
# 密钥只在管道里替换，不落盘。
python3 -c 'import os,sys; sys.stdout.write(open(sys.argv[1], encoding="utf-8").read().replace("${GATEWAY_SECRET}", os.environ["GATEWAY_SECRET"]))' \
  "$OUT/higress-mcp.yaml" | kubectl apply --server-side --force-conflicts --field-manager=zhiguan-mcp -f -
# 用 server-side apply：客户端 apply 会把整份配置（含网关密钥）写进 last-applied-configuration 注解。

kubectl -n "$NS" create configmap zg-mcp-tool-gate --from-file=tool_gate.yaml="$OUT/tool_gate.yaml" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f "$HERE/manifests/inoe-system-auth-inner-svc.yaml"
echo "完成。qwenpaw 需挂载 ConfigMap zg-mcp-tool-gate 并设 QWENPAW_MCP_TOOL_GATE_FILE（见 manifests/qwenpaw-env.yaml）。"
echo "对外地址：http(s)://<节点>:31080|31443/mcp-servers/zhiguan（请求头 X-API-Key）"
