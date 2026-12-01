# MCP 工具维护手册

## 原则

- **唯一源头**：`tools/<服务名>.yaml`。一个 MCP Server 一个文件，内容就是 Higress mcp-server 的工具定义，另外每个工具多一段 `x-zhiguan`。
- **不手改 Higress**：Higress 控制台里的 MCP Server、ext-auth、mcp-server 插件配置都由 `render.py` 生成、`apply.sh` 下发。控制台里手改的内容，下次下发会被覆盖。
- **接口归属**：每个工具调的是哪个仓库的接口，写在 `x-zhiguan.owner`。那个仓库改接口时，**同一个版本里**要同步改这里（见"接口变更流程"）。

## 文件格式

```yaml
server:
  name: alarm                 # = 文件名 = 对外路径 /mcp-servers/alarm = 30083 内部连接名
  description: 告警
tools:
- name: queryHistoricalAlarms # 工具名；技能里按 "<服务名>__<工具名>" 调用，改名要同步改技能
  description: |              # 给大模型看的说明：写清用途、必填参数、取值约定
    查询告警列表……
  args:                       # 参数：name / position(query|path|body|header) / type / required / enum / description
  - {name: beginTime, position: query, required: true, type: string, description: "YYYY-MM-DD HH:MM:SS"}
  requestTemplate:
    method: GET
    url: "{{platform}}/resource/alarm/statistics/hisAlarmList"   # 必须以 {{platform}} 开头
    # 不要写 Authorization：网关会自动透传"调用人本人"的平台令牌
  responseTemplate: {prependBody: "字段说明……"}                # 可选
  x-zhiguan:
    menus: ["告警中心"]       # 准入闸：调用人在平台有其中任一菜单才放行（菜单名或路由 path）
    external: true            # 必须写 true/false：是否进对外汇总 server zhiguan（外部 key 只能用这里的工具）
    write: false              # 必须写 true/false：是否增删改。write: true 的工具不允许 external: true
    owner: "inoe-web（inoe-web-res 告警）"
```

## 常见操作

| 要做的事 | 步骤 |
|---|---|
| 新增工具 | 在对应 `tools/<服务>.yaml` 加一段，填 `x-zhiguan.menus`，跑 `python render.py` 做校验，再用 `apply.sh` 下发 |
| 新增服务 | 新建 `tools/<新服务>.yaml`；30083 内部也要用的话，把它加进 `QWENPAW_MCP_INTERNAL_SERVERS` |
| 接口路径或参数变了 | 改对应工具的 `url` / `args`；工具名尽量不改（技能依赖）。必须改名时，同一个版本里同步改技能 |
| 下线工具 | 删掉这一段；搜一下技能里有没有 `<服务>__<工具>` 的引用，一起改 |
| 调整谁能用 | 只改 `x-zhiguan.menus`，或者在平台「角色管理」里调菜单。不需要改代码 |
| 是否对外开放 | 改 `x-zhiguan.external` |

## 接口变更流程（给 inoe-web / inoe-cmdb / inoe-system 研发）

1. 改了被 MCP 工具使用的接口（路径、参数、返回字段）时，在 qwenpaw 仓库 `deploy-all/mcp-gateway/tools/` 里搜接口路径，看有没有工具在用。
2. 有的话，在**同一个版本**里提交 qwenpaw 的工具改动，再由 qwenpaw 维护人同步改相关技能（`deploy-all/qwenpaw/working/workspaces/*/skills/`）。
3. 只增字段、不删不改，通常不用动工具；删字段或改语义，要更新 `description` 和 `responseTemplate`。
4. 建议在 CI 里跑 `python render.py --out /tmp/x`。校验失败就不让合并。`render.py` 会拒绝：
   - 写死凭据类请求头：`Authorization`、`Cookie`、`X-API-Key`、`from-source` 等（头名前后不能带空白）；请求头的值或 url 里出现像令牌、key 的串（`eyJ…`、`Bearer `、`zgk_`、`zgi_`）；
   - url 不是以 `{{platform}}/` 开头，或者拼出来的主机不是平台（比如 `{{platform}}@别的主机`）；
   - `menus` 不是非空的菜单名列表（空字符串也不行；准入闸里没有有效菜单的工具一律拒绝）；
   - `external`、`write` 不是布尔值，或者写操作工具对外开放；
   - 同一服务里工具重名、`server.name` 和文件名不一致。

## 本地验证

```bash
python render.py --out out             # 只渲染 + 校验
NS=cnos-iomp sh apply.sh               # 下发到集群
python mcp_probe.py http://<节点>:31080/mcp-servers/<服务> '{"X-API-Key":"<你的key>"}' <工具> '<参数JSON>'
```

## 来源

`tools/` 里的初始内容由 `tools/_convert_from_81.py` 从 81 Higress 导出的工具转换而来（2026-11-27，6 个服务 45 个工具），转换时去掉了写死的令牌，菜单填的是按服务给的默认值，**需要和平台的真实菜单核对**。81 上的另外两个服务这次没转：`inoe-system-gateway` 是联调测试用的；`web-check-app` 是独立应用，不经平台鉴权，要不要纳入、怎么鉴权，另行决定。
