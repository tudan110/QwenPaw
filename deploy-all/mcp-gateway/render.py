# -*- coding: utf-8 -*-
"""从 tools/*.yaml（唯一源头）生成 Higress MCP 配置与工具准入闸配置。

python render.py --ns cnos-iomp --registry higress-registry.higress-registry.svc.cluster.local:5000 \
                 --out out/

生成：
  out/higress-mcp.yaml   每个服务一条 Ingress（/mcp-servers/<服务>）+ 对外汇总 server（zhiguan）
                         + mcp-server WasmPlugin（令牌透传）+ ext-auth WasmPlugin + authz 锚点 Ingress。
                         网关共享密钥保留为 ${GATEWAY_SECRET}，由 apply.sh 部署时替换。
  out/tool_gate.yaml     准入闸：每个工具要求的平台菜单（含汇总 server）。挂进 qwenpaw，
                         由 QWENPAW_MCP_TOOL_GATE_FILE 指向。

校验（不通过直接退出非 0，CI 里跑）：
  * 不允许写死 Authorization；url 必须以 {{platform}} 开头；
  * 每个工具必须有 x-zhiguan.menus；同一服务内工具名不重复；
  * 对外汇总时工具重名，自动改名为 <服务>_<工具> 并提示。
"""

from __future__ import annotations

import argparse
import copy
import pathlib
import re
import sys
from urllib.parse import urlsplit

import yaml

HERE = pathlib.Path(__file__).resolve().parent


# 工具模板里不允许写死的请求头（凭据类）：由网关透传调用人令牌，模板写死就等于给所有人一张固定身份。
_FORBIDDEN_HEADERS = {"authorization", "proxy-authorization", "cookie", "x-api-key",
                      "from-source", "x-inoe-token", "x-zhiguan-secret",
                      "x-zhiguan-gateway-secret"}
_PLATFORM = "{{platform}}"
_TOKEN_MARKERS = ("eyJ", "Bearer ", "bearer ", "zgk_", "zgi_")


def _looks_like_credential(value: str) -> bool:
    return any(marker in value for marker in _TOKEN_MARKERS)


def _validate_tool(where: str, tool: dict, errors: list[str]) -> None:
    """严格校验一个工具（测试报告 M-03：头名加空白、Cookie、url 改主机、空菜单、字符串布尔都绕过过）。"""
    rt = tool.get("requestTemplate")
    if not isinstance(rt, dict):
        errors.append(f"{where}: 缺少 requestTemplate")
        return
    headers = rt.get("headers") or []
    if not isinstance(headers, list):
        errors.append(f"{where}: requestTemplate.headers 必须是 [{{key, value}}] 列表")
        headers = []
    for header in headers:
        key = header.get("key") if isinstance(header, dict) else None
        if not isinstance(key, str) or not key or key != key.strip():
            errors.append(f"{where}: 请求头名必须是不带空白的字符串：{key!r}")
            continue
        if key.lower() in _FORBIDDEN_HEADERS:
            errors.append(f"{where}: 不允许写死凭据类请求头 {key}（由网关透传调用人令牌）")
        if _looks_like_credential(str(header.get("value", ""))):
            errors.append(f"{where}: 请求头 {key} 的值看起来是写死的令牌或 key")
    url = rt.get("url")
    if not isinstance(url, str) or not url.startswith(_PLATFORM + "/"):
        errors.append(f"{where}: url 必须以 {{{{platform}}}}/ 开头")
    else:
        parsed = urlsplit("http://platform.invalid" + url[len(_PLATFORM):])
        if parsed.netloc != "platform.invalid":
            errors.append(f"{where}: url 不能改变目标主机：{url}")
        if _looks_like_credential(url):
            errors.append(f"{where}: url 里看起来写死了令牌或 key")
    meta = tool.get("x-zhiguan")
    if not isinstance(meta, dict):
        errors.append(f"{where}: 缺少 x-zhiguan")
        return
    menus = meta.get("menus")
    if (not isinstance(menus, list) or not menus
            or any(not isinstance(m, str) or not m.strip() for m in menus)):
        errors.append(f"{where}: x-zhiguan.menus 必须是非空的菜单名列表（准入闸要求的平台菜单）")
    for flag in ("external", "write"):
        if not isinstance(meta.get(flag), bool):
            errors.append(f"{where}: x-zhiguan.{flag} 必须写成 true 或 false")
    if meta.get("external") is True and meta.get("write") is True:
        errors.append(f"{where}: 写操作工具不能对外开放（external 必须为 false）")


_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DNS_LABEL_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


def _validate_backend(where: str, backend: dict, errors: list[str]) -> None:
    """x-zhiguan-backend 只能指向本命名空间里的 Service（MCP 测试 N-03：service 写成
    'evil.example:80/x#' 会把所有调用人的令牌发到外部主机）。"""
    if not isinstance(backend, dict):
        errors.append(f"{where}: x-zhiguan-backend 必须是 {{service, port}}")
        return
    service, port = backend.get("service"), backend.get("port")
    if not isinstance(service, str) or not _DNS_LABEL_RE.fullmatch(service):
        errors.append(f"{where}: x-zhiguan-backend.service 必须是本命名空间的 Service 名（DNS label）：{service!r}")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        errors.append(f"{where}: x-zhiguan-backend.port 必须是 1–65535 的整数：{port!r}")


def load_servers(tools_dirs: list[pathlib.Path], reserved: set[str] | None = None) -> list[dict]:
    servers, errors = [], []
    paths = [p for d in tools_dirs for p in sorted(d.glob("*.yaml"))]
    for path in paths:
        data = yaml.safe_load(path.read_text("utf-8")) or {}
        name = (data.get("server") or {}).get("name") or path.stem
        if name != path.stem:
            errors.append(f"{path.name}: server.name 必须与文件名一致")
        if not isinstance(name, str) or not _DNS_LABEL_RE.fullmatch(name):
            errors.append(f"{path.name}: 服务名只能用小写字母、数字、短横线：{name!r}")
        if reserved and name in reserved:
            errors.append(f"{path.name}: 服务名 {name} 是保留名（对外汇总服务），不能用作工具文件名")
        if "x-zhiguan-backend" in data:
            _validate_backend(path.name, data["x-zhiguan-backend"], errors)
        seen = set()
        for tool in data.get("tools") or []:
            tname = tool.get("name")
            where = f"{path.name}:{tname}"
            if not isinstance(tname, str) or not _NAME_RE.fullmatch(tname) or tname in seen:
                errors.append(f"{where}: 工具名必须是 1–64 位字母、数字、_、-，且同一服务内不重复"
                              "（工具名会进逗号分隔的白名单头）")
            seen.add(tname)
            _validate_tool(where, tool, errors)
        servers.append({"name": name, "data": data})
    if errors:
        sys.exit("工具源文件校验失败：\n  " + "\n  ".join(errors))
    return servers


def _upstream(args, data: dict) -> tuple[str, str, int, str]:
    """(url 前缀, 后端服务, 端口, McpBridge 目的地)。服务文件可用 x-zhiguan-backend 指定自己的后端。"""
    own = data.get("x-zhiguan-backend") or {}
    if own:
        svc, port = own["service"], int(own["port"])
        return f"http://{svc}.{args.ns}.svc.cluster.local:{port}", svc, port, ""
    platform = f"http://{args.platform_service}.{args.platform_ns or args.ns}.svc.cluster.local:" \
               f"{args.platform_port}"
    return platform, args.platform_service, args.platform_port, args.mcpbridge_destination


def _strip(tool: dict, platform: str) -> dict:
    tool = copy.deepcopy(tool)
    tool.pop("x-zhiguan", None)
    rt = tool["requestTemplate"]
    rt["url"] = rt["url"].replace("{{platform}}", platform)
    return tool


SECURITY = {
    "securitySchemes": [{"id": "PlatformBearer", "type": "http", "scheme": "bearer"}],
    "defaultDownstreamSecurity": {"id": "PlatformBearer", "passthrough": True},
    "defaultUpstreamSecurity": {"id": "PlatformBearer"},
}


def _ingress(ns: str, server: str, backend_service: str, backend_port: int,
             mcpbridge_destination: str = "") -> dict:
    annotations = {
        "higress.io/mcp-server": "true",
        "higress.io/mcp-server-match-rule-domains": "*",
        "higress.io/mcp-server-match-rule-type": "prefix",
        "higress.io/mcp-server-match-rule-value": f"/mcp-servers/{server}",
        # 用户的 MCP key 只给 ext-auth 看，不转给上游；客户端带来的来源、Cookie、内部来源标记
        # 也不转给平台（资产中心信任 X-Real-IP，测试报告 M-02）。
        "higress.io/request-header-control-remove":
            "x-api-key,x-real-ip,x-forwarded-for,x-forwarded-host,x-original-forwarded-for,"
            "forwarded,true-client-ip,x-client-ip,cookie,proxy-authorization,from-source,"
            "x-inoe-token,tenant-id,tenantid,x-tenant-id,cf-connecting-ip,x-cluster-client-ip,"
            "x-original-url,x-rewrite-url,x-http-method-override",
    }
    if mcpbridge_destination:
        # Higress 与平台不在同一命名空间时（如实验环境），经 McpBridge 静态源到平台网关。
        annotations["higress.io/destination"] = mcpbridge_destination
        backend = {"resource": {"apiGroup": "networking.higress.io", "kind": "McpBridge",
                                "name": "default"}}
    else:
        backend = {"service": {"name": backend_service, "port": {"number": backend_port}}}
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "Ingress",
        "metadata": {
            "name": f"mcp-server-{server}.internal",
            "namespace": ns,
            "annotations": annotations,
            "labels": {"higress.io/biz-type": "mcp-server", "higress.io/internal": "true",
                       "higress.io/mcp-server-type": "OPEN_API",
                       "higress.io/resource-definer": "higress"},
        },
        "spec": {"ingressClassName": "higress", "rules": [{"http": {"paths": [{
            "path": f"/mcp-servers/{server}", "pathType": "Prefix", "backend": backend,
        }]}}]},
    }


def render(args) -> None:
    servers = load_servers([pathlib.Path(d) for d in (args.tools or [str(HERE / "tools")])],
                           reserved={args.external_server})
    platform, _, _, _ = _upstream(args, {})
    docs: list[dict] = []
    match_rules, gate_servers, ingresses = [], {}, []
    aggregated, agg_gate, agg_names = [], {}, {}

    for item in servers:
        name, data = item["name"], item["data"]
        tools = data.get("tools") or []
        url_base, svc, port, bridge = _upstream(args, data)
        ingresses.append(f"mcp-server-{name}.internal")
        docs.append(_ingress(args.ns, name, svc, port, bridge))
        match_rules.append({"ingress": [f"mcp-server-{name}.internal"], "config": {
            "server": {**data.get("server", {}), "name": name, **SECURITY},
            "tools": [_strip(t, url_base) for t in tools],
        }})
        gate_servers[name] = {"tools": {t["name"]: {"menus": t["x-zhiguan"]["menus"]}
                                        for t in tools}}
        for tool in tools:
            if not tool["x-zhiguan"].get("external") or data.get("x-zhiguan-backend"):
                continue
            agg_name = tool["name"]
            if agg_name in agg_names:
                agg_name = f"{name}_{tool['name']}"
                print(f"提示：对外汇总里 {tool['name']} 重名，{name} 的改名为 {agg_name}",
                      file=sys.stderr)
            agg_names[agg_name] = name
            stripped = _strip(tool, platform)
            stripped["name"] = agg_name
            aggregated.append(stripped)
            agg_gate[agg_name] = {"menus": tool["x-zhiguan"]["menus"]}

    ext = args.external_server
    ingresses.append(f"mcp-server-{ext}.internal")
    docs.append(_ingress(args.ns, ext, args.platform_service, args.platform_port,
                         args.mcpbridge_destination))
    match_rules.append({"ingress": [f"mcp-server-{ext}.internal"], "config": {
        "server": {"name": ext, "description": "天翼智观 AI 能力（对外汇总，按调用人本人权限取数）",
                   **SECURITY},
        "tools": aggregated,
    }})
    gate_servers[ext] = {"tools": agg_gate}

    qns = args.qwenpaw_ns or args.ns
    docs.insert(0, {
        "apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
        "metadata": {"name": "zg-authz-anchor", "namespace": qns},
        "spec": {"ingressClassName": "higress", "rules": [{"host": "zg-authz.internal", "http": {
            # 锚点只是让 Higress 下发 qwenpaw 这个集群，ext-auth 直接按 service 调 authz。
            # 路径故意不是 authz：否则任何人带 Host: zg-authz.internal 就能经网关打到 authz（M-01）。
            "paths": [{"path": "/__zg_authz_anchor__", "pathType": "Exact",
                       "backend": {"service": {"name": args.qwenpaw_service,
                                               "port": {"number": args.qwenpaw_port}}}}]}}]},
    })
    docs.append({
        "apiVersion": "extensions.higress.io/v1alpha1", "kind": "WasmPlugin",
        "metadata": {"name": "ext-auth.zhiguan", "namespace": args.ns,
                     "labels": {"higress.io/resource-definer": "higress"}},
        "spec": {
            "defaultConfigDisable": True, "failStrategy": "FAIL_CLOSE", "phase": "AUTHN",
            "priority": 360, "url": f"oci://{args.registry}/plugins/ext-auth:2.0.4",
            "matchRules": [{"ingress": ingresses, "configDisable": False, "config": {
                "http_service": {
                    "endpoint_mode": "forward_auth",
                    "endpoint": {
                        "service_name": f"{args.qwenpaw_service}.{qns}.svc.cluster.local",
                        "service_port": args.qwenpaw_port, "service_host": "zg-authz.internal",
                        "path": "/api/portal/mcp-gateway/authz", "request_method": "POST"},
                    "timeout": 5000,
                    "authorization_request": {
                        "allowed_headers": [{"exact": "x-api-key"}, {"exact": "authorization"}],
                        "headers_to_add": {"X-Zhiguan-Gateway-Secret": "${GATEWAY_SECRET}"}},
                    "authorization_response": {
                        "allowed_upstream_headers": [{"exact": "authorization"},
                                                     {"exact": "x-envoy-allow-mcp-tools"},
                                                     {"exact": "x-zhiguan-mcp-user"}],
                        "allowed_client_headers": [{"exact": "content-type"}]}},
                "failure_mode_allow": False, "status_on_error": 503}}]},
    })
    docs.append({
        "apiVersion": "extensions.higress.io/v1alpha1", "kind": "WasmPlugin",
        "metadata": {"name": "mcp-server.internal", "namespace": args.ns,
                     "labels": {"higress.io/resource-definer": "higress"}},
        "spec": {"defaultConfigDisable": True, "failStrategy": "FAIL_OPEN",
                 "url": f"oci://{args.registry}/plugins/mcp-server:2.0.0",
                 "matchRules": match_rules},
    })

    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    banner = "# 由 deploy-all/mcp-gateway/render.py 从 tools/*.yaml 生成，请勿手改。\n"
    (out / "higress-mcp.yaml").write_text(
        banner + yaml.safe_dump_all(docs, allow_unicode=True, sort_keys=False, width=120),
        "utf-8")
    gate = {"default_effect": "deny", "admin_user_ids": ["1"], "servers": gate_servers}
    (out / "tool_gate.yaml").write_text(
        banner + yaml.safe_dump(gate, allow_unicode=True, sort_keys=False, width=120), "utf-8")
    total = sum(len(s["data"].get("tools") or []) for s in servers)
    print(f"OK：{len(servers)} 个服务 / {total} 个工具；对外汇总 {ext} {len(aggregated)} 个工具 -> {out}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tools", action="append",
                   help="工具源目录，可给多个（默认 tools/）")
    p.add_argument("--out", default=str(HERE / "out"))
    p.add_argument("--ns", default="cnos-iomp", help="Higress 所在命名空间")
    p.add_argument("--platform-ns", default="", help="平台网关所在命名空间（默认同 --ns）")
    p.add_argument("--mcpbridge-destination", default="",
                   help="Higress 与平台不同命名空间时，经 McpBridge 静态源，如 inoe-system-gateway.static:80")
    p.add_argument("--qwenpaw-ns", default="", help="qwenpaw 所在命名空间（默认同 --ns）")
    p.add_argument("--registry", default="higress-registry.higress-registry.svc.cluster.local:5000")
    p.add_argument("--platform-service", default="gateway")
    p.add_argument("--platform-port", type=int, default=8080)
    p.add_argument("--qwenpaw-service", default="qwenpaw")
    p.add_argument("--qwenpaw-port", type=int, default=8088)
    p.add_argument("--external-server", default="zhiguan")
    render(p.parse_args())


if __name__ == "__main__":
    main()
