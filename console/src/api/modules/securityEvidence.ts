import { request } from "../request";

export interface AuditRecord {
  rowid: number;
  ts: number;
  agent_id: string;
  session_id: string;
  tool_name: string;
  target: string;
  decision: string;
  reason: string;
}
export interface AuditPage {
  records: AuditRecord[];
  total: number;
  storage_status: "available" | "not_created" | "unsupported_schema";
  queried_at: string;
  source: string;
  record_kind: string;
  execution_result: string;
}
export const securityEvidenceApi = {
  audit: (filters: Record<string, string | number>) =>
    request<AuditPage>(
      `/security/evidence/audit?${new URLSearchParams(
        Object.entries(filters).map(([key, value]) => [key, String(value)]),
      )}`,
    ),
};
