// 对外 MCP key 管理（"甲"方案：key 绑定生成它的登录人本人）。
// 后端路由 `/api/portal/mcp-keys*`，nginx 把 `/portal-api/*` 反代到那里。

const PORTAL_API_BASE_URL = (
  import.meta.env.VITE_PORTAL_API_BASE_URL || "/portal-api"
).replace(/\/$/, "");

export type McpKeyStatus = "active" | "pending" | "expired" | "revoked";

/** 有效期：永久 / N 天 / 自定义起止（秒级时间戳，起点可空 = 立即生效）。 */
export type McpKeyValidity =
  | { validity: "permanent" }
  | { validity: "days"; expires_days: number }
  | { validity: "range"; not_before?: number | null; expires_at: number };

export interface McpKeyInfo {
  key_id: string;
  key_prefix: string;
  user_id: string;
  username: string;
  nick_name: string;
  name: string;
  created_at: number;
  not_before: number | null;
  expires_at: number | null;
  permanent: boolean;
  revoked_at: number | null;
  revoked_by: string;
  last_used_at: number | null;
  use_count: number;
  status: McpKeyStatus;
}

export interface McpConnectionInfo {
  public_base_url: string;
  server: string;
  streamable_path: string;
  key_header: string;
  gateway_ready: boolean;
  mint_mode: string;
}

export interface McpKeysPayload {
  user: { user_id: string; username: string; nick_name: string };
  can_manage_ai: boolean;
  can_create: boolean;
  limits: { default_days: number; max_days: number; max_active: number; allow_permanent: boolean };
  connection: McpConnectionInfo;
  keys: McpKeyInfo[];
}

export interface McpKeyCreated {
  key: McpKeyInfo;
  plaintext: string;
  connection: McpConnectionInfo;
}

export interface McpKeyAuditEvent {
  ts: number;
  key_id: string;
  user_id: string;
  username: string;
  event: string;
  detail: string;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${PORTAL_API_BASE_URL}/mcp-keys${path}`, {
    ...init,
    headers: {
      ...(init.body ? { "Content-Type": "application/json" } : {}),
      ...(init.headers || {}),
    },
  });
  const text = await response.text();
  let body: unknown;
  try {
    body = text ? JSON.parse(text) : undefined;
  } catch {
    body = text;
  }
  if (!response.ok) {
    const detail =
      body && typeof body === "object" && "detail" in (body as object)
        ? String((body as { detail: unknown }).detail)
        : `请求失败 (${response.status})`;
    throw new Error(detail);
  }
  return body as T;
}

export const mcpKeysApi = {
  list: () => request<McpKeysPayload>(""),
  create: (name: string, validity: McpKeyValidity) =>
    request<McpKeyCreated>("", {
      method: "POST",
      body: JSON.stringify({ name, ...validity }),
    }),
  revoke: (keyId: string) =>
    request<{ revoked: boolean; key: McpKeyInfo | null }>(
      `/${encodeURIComponent(keyId)}`,
      { method: "DELETE" },
    ),
  audit: (keyId: string) =>
    request<{ key: McpKeyInfo; events: McpKeyAuditEvent[] }>(
      `/${encodeURIComponent(keyId)}/audit`,
    ),
};

/** 对外地址：后端配置了公网地址就用它，否则按当前页面主机 + Higress 31080 推一个。 */
export function resolveMcpBaseUrl(connection: McpConnectionInfo, location: Location): string {
  if (connection.public_base_url) return connection.public_base_url.replace(/\/$/, "");
  return `${location.protocol}//${location.hostname}:31080`;
}

/** 给 WorkBuddy / Cursor 等通用 MCP 客户端的配置片段（streamable HTTP）。 */
export function buildClientConfig(
  baseUrl: string,
  connection: McpConnectionInfo,
  key: string,
): string {
  return JSON.stringify(
    {
      mcpServers: {
        [`tianyi-${connection.server}`]: {
          type: "streamableHttp",
          url: `${baseUrl}${connection.streamable_path}`,
          headers: { [connection.key_header]: key },
        },
      },
    },
    null,
    2,
  );
}

export function formatTime(value: number | null | undefined): string {
  if (!value) return "—";
  const d = new Date(value * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
