import { useCallback, useEffect, useMemo, useState } from "react";

import PortalConfirmDialog from "../../components/PortalConfirmDialog";
import {
  McpKeyAuditEvent,
  McpKeyCreated,
  McpKeyInfo,
  McpKeysPayload,
  McpKeyValidity,
  buildClientConfig,
  formatTime,
  mcpKeysApi,
  resolveMcpBaseUrl,
} from "../../api/mcpKeys";
import "./mcp-keys.css";

const STATUS_LABEL: Record<McpKeyInfo["status"], string> = {
  active: "有效",
  pending: "未生效",
  expired: "已过期",
  revoked: "已吊销",
};

type ValidityMode = "permanent" | "days" | "range";

/** datetime-local 输入值（本地时间）→ 秒级时间戳。 */
function localInputToEpoch(value: string): number | null {
  if (!value) return null;
  const ms = new Date(value).getTime();
  return Number.isFinite(ms) ? Math.floor(ms / 1000) : null;
}

function epochToLocalInput(epoch: number): string {
  const d = new Date(epoch * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

const AUDIT_LABEL: Record<string, string> = {
  create: "生成",
  revoke: "吊销",
  use: "调用",
  deny: "拒绝",
};

function useCopy() {
  const [copied, setCopied] = useState("");
  const copy = useCallback(async (label: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const area = document.createElement("textarea");
      area.value = text;
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }
    setCopied(label);
    window.setTimeout(() => setCopied((current) => (current === label ? "" : current)), 1600);
  }, []);
  return { copied, copy };
}

export function McpKeysPanel() {
  const [data, setData] = useState<McpKeysPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [createOpen, setCreateOpen] = useState(false);
  const [name, setName] = useState("");
  const [days, setDays] = useState(90);
  const [mode, setMode] = useState<ValidityMode>("permanent");
  const [rangeStart, setRangeStart] = useState("");
  const [rangeEnd, setRangeEnd] = useState("");
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState("");
  const [created, setCreated] = useState<McpKeyCreated | null>(null);
  const [revokeTarget, setRevokeTarget] = useState<McpKeyInfo | null>(null);
  const [revoking, setRevoking] = useState(false);
  const [auditKey, setAuditKey] = useState<McpKeyInfo | null>(null);
  const [auditEvents, setAuditEvents] = useState<McpKeyAuditEvent[]>([]);
  const { copied, copy } = useCopy();

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const payload = await mcpKeysApi.list();
      setData(payload);
      setDays(payload.limits.default_days);
      if (!payload.limits.allow_permanent) {
        setMode((current) => (current === "permanent" ? "days" : current));
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const baseUrl = useMemo(
    () => (data ? resolveMcpBaseUrl(data.connection) : ""),
    [data],
  );
  // 未生效的也占名额（与后端一致：未吊销且未过期）。
  const activeCount =
    data?.keys.filter((k) => k.status === "active" || k.status === "pending").length ?? 0;
  const dayOptions = useMemo(() => {
    const max = data?.limits.allow_permanent ? Infinity : (data?.limits.max_days ?? 365);
    return [30, 90, 180, 365, 730].filter((d) => d <= max);
  }, [data]);

  const buildValidity = (): McpKeyValidity | string => {
    if (mode === "permanent") return { validity: "permanent" };
    if (mode === "days") return { validity: "days", expires_days: days };
    const start = localInputToEpoch(rangeStart);
    const end = localInputToEpoch(rangeEnd);
    if (!end) return "请选择失效时间";
    if (end <= Math.max(start ?? 0, Date.now() / 1000)) return "失效时间必须晚于生效时间和当前时间";
    return { validity: "range", not_before: start, expires_at: end };
  };

  const submitCreate = async () => {
    const trimmed = name.trim();
    if (!trimmed) {
      setCreateError("请填写名称，例如“WorkBuddy-张三”");
      return;
    }
    const validity = buildValidity();
    if (typeof validity === "string") {
      setCreateError(validity);
      return;
    }
    setCreating(true);
    setCreateError("");
    try {
      const result = await mcpKeysApi.create(trimmed, validity);
      setCreated(result);
      setCreateOpen(false);
      setName("");
      await load();
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "生成失败");
    } finally {
      setCreating(false);
    }
  };

  const confirmRevoke = async () => {
    if (!revokeTarget) return;
    setRevoking(true);
    try {
      await mcpKeysApi.revoke(revokeTarget.key_id);
      setRevokeTarget(null);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "吊销失败");
      setRevokeTarget(null);
    } finally {
      setRevoking(false);
    }
  };

  const openAudit = async (key: McpKeyInfo) => {
    setAuditKey(key);
    setAuditEvents([]);
    try {
      const result = await mcpKeysApi.audit(key.key_id);
      setAuditEvents(result.events);
    } catch (err) {
      setError(err instanceof Error ? err.message : "审计记录加载失败");
    }
  };

  if (loading && !data) {
    return <div className="mcp-empty"><div className="mcp-loading">正在加载对外接入信息...</div></div>;
  }
  if (!data) {
    return <div className="mcp-panel-notice error">{error || "加载失败"}</div>;
  }

  const conn = data.connection;
  const streamUrl = baseUrl && conn.gateway_ready ? `${baseUrl}${conn.streamable_path}` : "";
  const createdBaseUrl = created?.connection.gateway_ready ? resolveMcpBaseUrl(created.connection) : "";

  return (
    <div className="mcp-keys">
      <section className="mcp-keys-intro">
        <div className="mcp-keys-intro-copy">
          <h4>把智观能力接到外部智能体</h4>
          <p>
            在 WorkBuddy、TeleAgent 等智能体里填 <b>一个地址 + 一把 key</b> 即可调用。
            key 绑定生成它的人——当前是 <b>{data.user.nick_name || data.user.username}</b>
            （{data.user.username}）：对方拿这把 key 调用，看到的就是你在平台里的权限和数据范围，
            你在「角色管理」里有哪些菜单，就能用哪些工具。
          </p>
        </div>
        <dl className="mcp-keys-endpoints">
          <div>
            <dt>Streamable HTTP</dt>
            <dd>
              {streamUrl ? (
                <>
                  <code>{streamUrl}</code>
                  <button type="button" onClick={() => void copy("stream", streamUrl)}>
                    {copied === "stream" ? "已复制" : "复制"}
                  </button>
                </>
              ) : <span>暂不可用</span>}
            </dd>
          </div>
          <div>
            <dt>请求头</dt>
            <dd><code>{conn.key_header}: &lt;你的 key&gt;</code></dd>
          </div>
        </dl>
        {!streamUrl ? (
          <div className="mcp-panel-notice error">
            管理员还未配置 MCP 对外入口或网关。Key 可以先保存，暂不能连接外部客户端。
          </div>
        ) : null}
      </section>

      <div className="mcp-keys-toolbar">
        <span>
          我的 key：{activeCount} / {data.limits.max_active} 把有效
        </span>
        <button
          type="button"
          className="portal-model-btn"
          disabled={!data.can_create || activeCount >= data.limits.max_active}
          title={!data.can_create ? "当前账号已被配置为不允许生成对外 key" : undefined}
          onClick={() => {
            setCreateError("");
            setCreateOpen(true);
          }}
        >
          <i className="fas fa-key" />
          生成 Key
        </button>
      </div>
      {!data.can_create ? (
        <div className="mcp-panel-notice error">当前账号已被配置为不允许生成对外 key，如需开通请联系管理员。</div>
      ) : null}
      {error ? <div className="mcp-panel-notice error">{error}</div> : null}

      {data.keys.length ? (
        <div className="mcp-keys-table-wrap">
          <table className="mcp-keys-table">
            <thead>
              <tr>
                <th>名称</th>
                <th>Key</th>
                <th>状态</th>
                <th>生成时间</th>
                <th>生效</th>
                <th>到期</th>
                <th>最近调用</th>
                <th>次数</th>
                <th aria-label="操作" />
              </tr>
            </thead>
            <tbody>
              {data.keys.map((key) => (
                <tr key={key.key_id} className={key.status !== "active" ? "inactive" : ""}>
                  <td>{key.name}</td>
                  <td><code>{key.key_prefix}…</code></td>
                  <td><span className={`mcp-key-status ${key.status}`}>{STATUS_LABEL[key.status]}</span></td>
                  <td>{formatTime(key.created_at)}</td>
                  <td>{key.not_before ? formatTime(key.not_before) : "立即"}</td>
                  <td>{key.permanent ? "永久" : formatTime(key.expires_at)}</td>
                  <td>{formatTime(key.last_used_at)}</td>
                  <td>{key.use_count}</td>
                  <td className="mcp-keys-actions">
                    <button type="button" onClick={() => void openAudit(key)}>记录</button>
                    {key.status === "active" || key.status === "pending" ? (
                      <button type="button" className="danger" onClick={() => setRevokeTarget(key)}>吊销</button>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="mcp-empty">
          <i className="ri-key-2-line" />
          <strong>还没有对外 key</strong>
          <span>生成一把，填到外部智能体的 MCP 连接配置里。</span>
        </div>
      )}

      {createOpen ? (
        <div className="mcp-modal-backdrop" onClick={() => !creating && setCreateOpen(false)}>
          <div className="mcp-modal mcp-keys-modal" onClick={(event) => event.stopPropagation()}>
            <div className="mcp-modal-header">
              <div>
                <h3>生成对外 MCP key</h3>
                <p>这把 key 代表你本人（{data.user.username}），请只交给你信任的智能体。</p>
              </div>
              <button type="button" className="mcp-modal-close" onClick={() => setCreateOpen(false)} aria-label="关闭">×</button>
            </div>
            <div className="mcp-form">
              <label className="mcp-keys-field">
                <span>名称</span>
                <input
                  value={name}
                  maxLength={40}
                  placeholder="例如：WorkBuddy-办公电脑"
                  onChange={(event) => setName(event.target.value)}
                />
              </label>
              <div className="mcp-keys-field">
                <span>有效期</span>
                <div className="mcp-keys-validity" role="radiogroup" aria-label="有效期">
                  {data.limits.allow_permanent ? (
                    <label><input type="radio" checked={mode === "permanent"} onChange={() => setMode("permanent")} />永久有效</label>
                  ) : null}
                  <label><input type="radio" checked={mode === "days"} onChange={() => setMode("days")} />按时长</label>
                  <label>
                    <input
                      type="radio"
                      checked={mode === "range"}
                      onChange={() => {
                        setMode("range");
                        if (!rangeEnd) setRangeEnd(epochToLocalInput(Date.now() / 1000 + 90 * 86400));
                      }}
                    />
                    自定义时间范围
                  </label>
                </div>
                {mode === "days" ? (
                  <select value={days} onChange={(event) => setDays(Number(event.target.value))}>
                    {dayOptions.map((d) => (
                      <option key={d} value={d}>{d % 365 === 0 ? `${d / 365} 年` : `${d} 天`}</option>
                    ))}
                  </select>
                ) : null}
                {mode === "range" ? (
                  <div className="mcp-keys-range">
                    <label>
                      生效时间
                      <input type="datetime-local" value={rangeStart} onChange={(e) => setRangeStart(e.target.value)} />
                    </label>
                    <label>
                      失效时间
                      <input type="datetime-local" value={rangeEnd} onChange={(e) => setRangeEnd(e.target.value)} />
                    </label>
                    <small>生效时间不填 = 生成后立即生效。</small>
                  </div>
                ) : null}
                <small className="mcp-keys-validity-hint">
                  key 不跟页面登录走：退出登录、关掉页面后外部照样能用，直到{mode === "permanent" ? "你吊销它" : "到期或你吊销它"}；
                  你的平台账号被停用时立即失效。
                </small>
              </div>
              {createError ? <div className="mcp-panel-notice error">{createError}</div> : null}
              <div className="mcp-form-actions">
                <button type="button" className="mcp-form-cancel" onClick={() => setCreateOpen(false)} disabled={creating}>取消</button>
                <button type="button" className="mcp-form-submit" onClick={() => void submitCreate()} disabled={creating}>
                  {creating ? "生成中..." : "生成"}
                </button>
              </div>
            </div>
          </div>
        </div>
      ) : null}

      {created ? (
        <div className="mcp-modal-backdrop">
          <div className="mcp-modal mcp-keys-modal" onClick={(event) => event.stopPropagation()}>
            <div className="mcp-modal-header">
              <div>
                <h3>key 已生成：{created.key.name}</h3>
                <p>完整 key 只显示这一次，关掉后无法再查看，请现在复制保存。</p>
              </div>
            </div>
            <div className="mcp-keys-secret">
              <code>{created.plaintext}</code>
              <button type="button" onClick={() => void copy("key", created.plaintext)}>
                {copied === "key" ? "已复制" : "复制 key"}
              </button>
            </div>
            {createdBaseUrl ? (
              <div className="mcp-keys-snippet">
                <div className="mcp-keys-snippet-head">
                  <span>通用 MCP 客户端配置（WorkBuddy 等）</span>
                  <button
                    type="button"
                    onClick={() => void copy("cfg", buildClientConfig(createdBaseUrl, created.connection, created.plaintext))}
                  >
                    {copied === "cfg" ? "已复制" : "复制配置"}
                  </button>
                </div>
                <pre>{buildClientConfig(createdBaseUrl, created.connection, created.plaintext)}</pre>
                <p className="mcp-keys-hint">
                  TeleAgent「应用连接」：地址填 <code>{`${createdBaseUrl}${created.connection.streamable_path}`}</code>，请求头名称填
                  <code>{created.connection.key_header}</code>（不要放进 Authorization）。
                </p>
              </div>
            ) : (
              <p className="mcp-keys-hint">请先保存 Key。管理员配置 MCP 对外入口及网关后，再到本页查看连接地址。</p>
            )}
            <div className="mcp-form-actions">
              <button type="button" className="mcp-form-submit" onClick={() => setCreated(null)}>我已保存</button>
            </div>
          </div>
        </div>
      ) : null}

      {auditKey ? (
        <div className="mcp-modal-backdrop" onClick={() => setAuditKey(null)}>
          <div className="mcp-modal mcp-keys-modal" onClick={(event) => event.stopPropagation()}>
            <div className="mcp-modal-header">
              <div>
                <h3>{auditKey.name} · 使用记录</h3>
                <p>最近 100 条（调用按分钟合并）。</p>
              </div>
              <button type="button" className="mcp-modal-close" onClick={() => setAuditKey(null)} aria-label="关闭">×</button>
            </div>
            <ul className="mcp-keys-audit">
              {auditEvents.length ? auditEvents.map((event, index) => (
                <li key={`${event.ts}-${index}`}>
                  <span className="when">{formatTime(event.ts)}</span>
                  <span className={`what ${event.event}`}>{AUDIT_LABEL[event.event] || event.event}</span>
                  <span className="detail">{event.detail}</span>
                </li>
              )) : <li className="empty">暂无记录</li>}
            </ul>
          </div>
        </div>
      ) : null}

      <PortalConfirmDialog
        open={Boolean(revokeTarget)}
        title="吊销 key"
        message={`吊销后「${revokeTarget?.name ?? ""}」立即失效，用它的外部智能体将无法再调用。确定吊销？`}
        confirmLabel="确认吊销"
        confirmIconClass="fa-ban"
        submitting={revoking}
        onClose={() => setRevokeTarget(null)}
        onConfirm={() => void confirmRevoke()}
      />
    </div>
  );
}
