# -*- coding: utf-8 -*-
"""一次性：把 81 Higress 控制台导出的 MCP Server（已去令牌的基线）转成本目录的工具源文件。

用法：python _convert_from_81.py <81基线/mcp-servers 目录> <输出目录>

转换规则（只做机械变换，工具名、参数、描述、接口路径一律不改，技能不受影响）：
* 去掉 requestTemplate.headers 里写死的 Authorization（改由网关透传调用人本人令牌）；
* url 主机统一换成 ``{{platform}}``（render.py 渲染成平台网关集群内地址）；
* 每个工具补 ``x-zhiguan``：menus（准入闸要求的平台菜单，先按服务给默认值，需与平台核对）、
  external（是否进对外汇总 server；写操作默认 false）、owner（接口归属仓库）；
* 跳过：inoe-system-gateway（联调测试用，含验证码接口）、zgops（空）、
  web-check-app（独立应用，不经平台鉴权，单独处理）。
"""

from __future__ import annotations

import pathlib
import re
import sys

import yaml

SKIP = {"inoe-system-gateway", "zgops", "web-check-app"}
# 服务 → (默认菜单, 接口归属仓库)。2026-11-27 已按实操平台 getRouters 核对：告警中心、监控中心、
# 运维中心→自动巡检、工单中心、资产中心。
DEFAULTS = {
    "alarm": (["告警中心"], "inoe-web（inoe-web-res 告警）"),
    "resource": (["监控中心"], "inoe-web（inoe-web-res）"),
    "inspection": (["自动巡检"], "inoe-web（inoe-web-res 巡检）/ inoe-system"),
    "order": (["工单中心"], "inoe-web（inoe-ferry 工单）"),
    "cmdb-query": (["资产中心"], "inoe-cmdb"),
    "cmdb-edit": (["资产中心"], "inoe-cmdb"),
}
WRITE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}
READ_LIKE_POST = re.compile(r"(query|list|search|stat|get|page)", re.I)


def convert(src: pathlib.Path, dst: pathlib.Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for path in sorted(src.glob("*.yaml")):
        name = path.stem
        if name in SKIP:
            print(f"skip {name}")
            continue
        data = yaml.safe_load(path.read_text("utf-8")) or {}
        menus, owner = DEFAULTS.get(name, (["待定"], "待定"))
        tools = []
        for tool in data.get("tools") or []:
            rt = dict(tool.get("requestTemplate") or {})
            headers = [h for h in rt.get("headers") or []
                       if str(h.get("key", "")).lower() != "authorization"]
            if headers:
                rt["headers"] = headers
            else:
                rt.pop("headers", None)
            rt["url"] = re.sub(r"^https?://[^/]+", "{{platform}}", str(rt.get("url", "")))
            method = str(rt.get("method", "GET")).upper()
            is_write = method in WRITE_METHODS and not (
                method == "POST" and READ_LIKE_POST.search(tool.get("name", ""))
            )
            tool = {**tool, "requestTemplate": rt}
            tool["x-zhiguan"] = {
                "menus": list(menus),
                "external": not is_write and name != "cmdb-edit",
                "owner": owner,
                "write": bool(is_write or name == "cmdb-edit"),
            }
            tools.append(tool)
        out = {
            "server": {"name": name, "description": (data.get("server") or {}).get(
                "description") or name},
            "tools": tools,
        }
        target = dst / f"{name}.yaml"
        header = (f"# MCP Server「{name}」工具源文件（由 81 导出转换，2026-11-27）。\n"
                  f"# 改这里，再跑 ../render.py；不要去 Higress 控制台手改。维护规范见 MAINTAINING.md。\n")
        target.write_text(header + yaml.safe_dump(out, allow_unicode=True, sort_keys=False,
                                                  width=120), "utf-8")
        print(f"{name}: {len(tools)} tools -> {target}")


if __name__ == "__main__":
    convert(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]))
