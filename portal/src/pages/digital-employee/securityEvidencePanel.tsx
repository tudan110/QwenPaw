import { useEffect, useState } from "react";
import { Alert, Button, DatePicker, Input, Select, Space, Table } from "antd";
import {
  securityEvidenceApi, SecurityEvidenceError,
  type AuditPage, type AuditRecord,
} from "../../api/securityEvidence";
import { auditCsvCell } from "./evidenceDisplay";

const CLOCK = (value: string | number) => new Date(value).toLocaleString();
const ERROR_TEXT = (error: unknown) => error instanceof SecurityEvidenceError
  ? error.message : "无法读取安全取证数据，请稍后重试。";
const DECISIONS = { allow: "允许", deny: "拒绝", ask: "请求确认", sandbox_fallback: "沙箱回退" };
const PAGE_SIZE = 50;

export function PortalSecurityEvidence() {
  const [draft, setDraft] = useState({ agent_id: "", tool_name: "", decision: "" });
  const [times, setTimes] = useState<{ since?: number; until?: number }>({});
  const [query, setQuery] = useState<Record<string, string | number>>({ limit: PAGE_SIZE, offset: 0 });
  const [data, setData] = useState<AuditPage>();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setData(undefined);
    setError("");
    void securityEvidenceApi.audit(query, controller.signal).then((result) => {
      if (!controller.signal.aborted) setData(result);
    }).catch((error) => {
      if (!controller.signal.aborted) setError(ERROR_TEXT(error));
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [query]);

  const page = Number(query.offset) / PAGE_SIZE + 1;
  const exportPage = () => {
    if (!data?.records.length) return;
    const fields = ["ts", "agent_id", "session_id", "tool_name", "target", "decision", "reason"] as const;
    const rows = [
      ["record_kind", data.record_kind, "execution_result", data.execution_result],
      ["queried_at", data.queried_at, "scope", "current_page", "page", page],
      fields,
      ...data.records.map((record) => fields.map((field) => record[field])),
    ];
    const blob = new Blob(["\uFEFF", rows.map((row) => row.map(auditCsvCell).join(",")).join("\r\n")], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `policy-audit-page-${page}.csv`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  return (
    <section className="settings-section" aria-label="策略审计">
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Alert type="info" showIcon message="这里记录工具策略决策，执行结果未记录。审计留存期与防篡改能力需另行验证。" />
        <Space wrap>
          <Input aria-label="智能体 ID" placeholder="智能体 ID" maxLength={200} value={draft.agent_id}
            onChange={(event) => setDraft({ ...draft, agent_id: event.target.value })} />
          <Input aria-label="工具名称" placeholder="工具名称" maxLength={200} value={draft.tool_name}
            onChange={(event) => setDraft({ ...draft, tool_name: event.target.value })} />
          <Select aria-label="策略决策" value={draft.decision} style={{ width: 120 }}
            options={[{ value: "", label: "全部决策" }, ...Object.entries(DECISIONS).map(([value, label]) => ({ value, label }))]}
            onChange={(decision) => setDraft({ ...draft, decision })} />
          <DatePicker.RangePicker showTime placeholder={["开始时间", "结束时间"]}
            onChange={(values) => setTimes(values?.[0] && values[1] ? { since: values[0].valueOf(), until: values[1].valueOf() } : {})} />
          <Button loading={loading} onClick={() => setQuery({
            ...Object.fromEntries(Object.entries(draft).map(([key, value]) => [key, value.trim()]).filter(([, value]) => value)),
            ...times, offset: 0, limit: PAGE_SIZE,
          })}>查询</Button>
          <Button disabled={loading || !data?.records.length} onClick={exportPage}>导出当前显示页</Button>
        </Space>
        {error && <Alert type="error" showIcon message={error} />}
        {data && <span>数据源：{data.source} · 读取时间：{CLOCK(data.queried_at)}</span>}
        {data?.storage_status === "not_created" && <Alert type="info" message="尚无审计数据库。" />}
        {data?.storage_status === "unsupported_schema" && <Alert type="warning" message="现有审计库结构不支持只读展示，数据未迁移。" />}
        <Table<AuditRecord> rowKey="rowid" size="small" loading={loading} dataSource={data?.records ?? []}
          scroll={{ x: 950 }} locale={{ emptyText: error ? "数据未读取" : "没有匹配的可读策略记录" }}
          pagination={{ current: page, pageSize: PAGE_SIZE, total: Math.min(data?.total ?? 0, 100000 + PAGE_SIZE), showSizeChanger: false,
            onChange: (next) => setQuery((current) => ({ ...current, offset: (next - 1) * PAGE_SIZE })) }}
          columns={[
            { title: "时间", dataIndex: "ts", render: CLOCK },
            { title: "智能体 ID", dataIndex: "agent_id" },
            { title: "会话 ID", dataIndex: "session_id" },
            { title: "工具", dataIndex: "tool_name" },
            { title: "目标（脱敏）", dataIndex: "target" },
            { title: "策略决策", dataIndex: "decision", render: (value: keyof typeof DECISIONS) => DECISIONS[value] || value },
            { title: "原因（脱敏）", dataIndex: "reason" },
          ]} />
      </Space>
    </section>
  );
}
