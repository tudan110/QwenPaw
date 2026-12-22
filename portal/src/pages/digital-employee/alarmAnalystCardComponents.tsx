import { memo, useEffect, useMemo, useState, type ComponentPropsWithoutRef } from "react";

import { PortalQwenPawMarkdown } from "../../components/PortalQwenPawMarkdown";
import { ManualOperationGuidePanel } from "../../components/ManualOperationGuidePanel";
import { DeferredEChartsBlock } from "../../components/DeferredVisualizationBlocks";
import { buildTopologySeries } from "../../components/topologyLayout";
import {
  formatAlarmAnalystConfidence as mapConfidenceLabel,
  type AlarmAnalystCardV1,
} from "../../alarm-analyst/shared";
import {
  normalizeMarkdownDisplayContent,
  unwrapPortalAlarmAnalystCardContent,
} from "./helpers";
import {
  FAULT_ANALYSIS_CONFIDENCE_VISIBILITY_CHANGED_EVENT,
  readFaultAnalysisConfidenceVisible,
} from "./faultAnalysisSettings";

type AlarmAnalystSummaryRowTone = "accent" | "success" | "warning" | "neutral";

type AlarmAnalystSummaryRow = {
  label: string;
  value: string;
  tone?: AlarmAnalystSummaryRowTone;
};

type AlarmAnalystSpotlight = AlarmAnalystSummaryRow & {
  variant: "primary" | "secondary" | "action" | "status" | "warning";
};

type AlarmAnalystAutomationCard = {
  label: string;
  title: string;
  detail: string;
  items?: string[];
  variant: "workorder" | "notification";
};

type AlarmAnalystStatusItem = {
  label: string;
  detail?: string;
  state: "success" | "alert";
};

type AlarmAnalystDecisionCard = {
  label: string;
  value: string;
  accent?: boolean;
};

const SUMMARY_LABEL_ORDER = [
  "置信度",
  "故障性质",
  "根因方向",
  "影响范围",
  "紧急预案",
  "优先动作",
  "关联资源告警查询状态",
  "关键提醒",
] as const;

const SUMMARY_LABEL_ALIASES: Record<string, string> = {
  影响面: "影响范围",
  根因结论: "根因方向",
  优先建议: "优先动作",
  应急预案: "紧急预案",
  止血动作: "紧急预案",
  关键问题: "关键提醒",
  关联告警查询: "关联资源告警查询状态",
  关联告警: "关联资源告警查询状态",
  关联资源告警查询: "关联资源告警查询状态",
  关联资源告警: "关联资源告警查询状态",
};

const GENERIC_FILLER_PATTERNS = [
  /^已完成故障根因分析[。.]?$/u,
  /^已完成根因分析[。.]?$/u,
  /^分析完成[。.]?$/u,
  /^无[。.]?$/u,
];

const AI_THINKING_RE =
  /^(?:我来分析|我先|先读取|先加载|先并行|先查|先执行|好的[，,。]|现在按|现在开始|现在继续|技能文档已|文档已读取|文档已加载|让我|让我们|资源确认为|资源确认完毕|很好[！!]|接下来|下一步|📋\s*Step|\d+\.\s*(?:查|读取|确认|执行)|拓扑关系中|指标值返回|关键发现|数据完整|数据非常|现在推送|分析报告已)/u;

const PROGRESS_CHATTER_RE = /(?:报告推送成功|通知已推送|现在我来汇总|汇总完整的?分析结论|下面输出完整(?:的)?分析报告|开始输出完整(?:的)?分析报告)/u;

function isAiThinkingText(value: string): boolean {
  const cleaned = String(value || "")
    .trim()
    .replace(/^[\W_]+/, "");
  if (!cleaned) return false;
  return AI_THINKING_RE.test(cleaned);
}

function normalizeChartToken(value: unknown) {
  return String(value || "")
    .replace(/[*_~`>#]/g, "")
    .replace(/\s+/g, "")
    .toLowerCase()
    .trim();
}

function isGenericFiller(value: string): boolean {
  const trimmed = String(value || "").trim();
  if (!trimmed) return true;
  return GENERIC_FILLER_PATTERNS.some((pattern) => pattern.test(trimmed));
}

function isJunkValue(value: string): boolean {
  return isGenericFiller(value) || isAiThinkingText(value) || PROGRESS_CHATTER_RE.test(value);
}

function buildHighlightTokens(card: AlarmAnalystCardV1) {
  return [
    card.rootCause.resourceId,
    card.rootCause.resourceName,
    card.rootCause.ciId,
    ...card.impact.affectedApplications.map((item) => item.id || item.name || ""),
    ...card.impact.affectedResources.map((item) => item.id || item.name || ""),
  ]
    .map((item) => String(item || "").trim())
    .filter(Boolean);
}

function shouldHighlightNode(candidate: unknown, highlightTokens: string[]) {
  const normalizedCandidate = normalizeChartToken(candidate);
  if (!normalizedCandidate) {
    return false;
  }
  return highlightTokens.some((token) => {
    const normalizedToken = normalizeChartToken(token);
    return normalizedToken
      && (
        normalizedCandidate.includes(normalizedToken)
        || normalizedToken.includes(normalizedCandidate)
      );
  });
}

function buildStructuredTopologyChart(card: AlarmAnalystCardV1, highlightTokens: string[]) {
  const nodes = Array.isArray(card.topology?.nodes) ? card.topology.nodes : [];
  const edges = Array.isArray(card.topology?.edges) ? card.topology.edges : [];
  if (!nodes.length) {
    return "";
  }

  return JSON.stringify({
    title: { text: "影响拓扑" },
    tooltip: {},
    animationDurationUpdate: 300,
    series: [
      {
        ...buildTopologySeries(nodes.map((node: any) => ({
          ...node,
          value: node?.value || 1,
          category: node?.category || 0,
          symbolSize: node?.symbolSize || 42,
          itemStyle:
            card.topology?.highlightedNodeIds?.includes(String(node?.id || node?.name || ""))
            || shouldHighlightNode(node?.id || node?.name || "", highlightTokens)
            ? { color: "#ef4444", borderColor: "#991b1b", borderWidth: 2 }
            : node?.itemStyle,
        })), edges.map((edge: any) => ({
          ...edge,
          lineStyle: edge?.lineStyle || { opacity: 0.8, width: 2 },
        }))),
      },
    ],
  });
}

function extractRawTopologyChart(content: string) {
  const match = String(content || "").match(/```echarts\s*([\s\S]*?)```/i);
  return match?.[1]?.trim() || "";
}

function markTreeNodes(node: any, highlightTokens: string[]) {
  if (!node || typeof node !== "object") {
    return node;
  }

  const isHighlighted = shouldHighlightNode(node.name || node.id || "", highlightTokens);
  const children = Array.isArray(node.children)
    ? node.children.map((child) => markTreeNodes(child, highlightTokens))
    : node.children;

  return {
    ...node,
    children,
    itemStyle: isHighlighted
      ? {
          ...(node.itemStyle || {}),
          color: "#ef4444",
          borderColor: "#991b1b",
          borderWidth: 2,
        }
      : node.itemStyle,
    label: isHighlighted
      ? {
          ...(node.label || {}),
          color: "#991b1b",
          fontWeight: 700,
        }
      : node.label,
  };
}

function buildReportTopologyChart(card: AlarmAnalystCardV1, highlightTokens: string[]) {
  const rawChart = extractRawTopologyChart(
    unwrapPortalAlarmAnalystCardContent(card.rawReportMarkdown),
  );
  if (!rawChart) {
    return "";
  }

  try {
    const config = JSON.parse(rawChart) as Record<string, any>;
    const series = Array.isArray(config.series)
      ? config.series.filter((item) => (
        Array.isArray(item?.data) && (
          (item.type === "tree" && item.data.some((node: any) => node?.children?.length))
          || (item.type === "graph" && Array.isArray(item.links) && item.links.length)
        )
      ))
      : [];
    if (!series.length) return "";
    const nextSeries = series.map((item: any) => ({
      ...item,
      data: Array.isArray(item?.data)
        ? item.data.map((node: any) => markTreeNodes(node, highlightTokens))
        : item?.data,
    }));
    return JSON.stringify({
      ...config,
      series: nextSeries,
    });
  } catch {
    return "";
  }
}

function buildTopologyChart(card: AlarmAnalystCardV1) {
  const highlightTokens = buildHighlightTokens(card);
  const structuredChart = buildStructuredTopologyChart(card, highlightTokens);
  if (structuredChart && card.topology?.edges?.length) {
    return { chart: structuredChart, hasRelationships: true };
  }
  const reportChart = buildReportTopologyChart(card, highlightTokens);
  if (reportChart) {
    return { chart: reportChart, hasRelationships: true };
  }
  const resource = [
    card.workorderProposal?.deviceName, card.rootCause.resourceName,
    card.rootCause.resourceId, card.rootCause.ciId,
  ].find((value) => value?.trim() && !isJunkValue(value));
  const fallbackNode = {
    id: "alarm-resource",
    name: resource || "告警对象未识别",
    symbolSize: 26,
    itemStyle: { color: "#64748b" },
  };
  return {
    chart: structuredChart || JSON.stringify({
      series: [{
        ...buildTopologySeries([fallbackNode], []),
        left: 20,
        right: 20,
        label: { show: true, position: "bottom" },
        leaves: { label: { position: "bottom", align: "center" } },
      }],
    }),
    hasRelationships: false,
  };
}

function AlarmAnalystReportTable(props: ComponentPropsWithoutRef<"table">) {
  const { className, ...rest } = props;

  return (
    <div className="alarm-analyst-raw-report-table-scroll">
      <table {...rest} className={className} />
    </div>
  );
}

function AlarmAnalystMarkdown({ content }: { content: string }) {
  const isDarkTheme =
    typeof document !== "undefined"
    && document.querySelector(".portal-digital-employee")?.classList.contains("theme-dark");
  const markdownThemeClass = isDarkTheme ? "x-markdown-dark" : "x-markdown-light";
  const normalizedContent = unwrapPortalAlarmAnalystCardContent(
    normalizeMarkdownDisplayContent(content),
  );

  return (
    <PortalQwenPawMarkdown
      className={`portal-x-markdown ${markdownThemeClass}`}
      content={normalizedContent}
      isStreaming={false}
      components={{ table: AlarmAnalystReportTable }}
    />
  );
}

function stripMarkdownInline(value: string) {
  return String(value || "")
    .replace(/[*_~`>#]/g, "")
    .replace(/\[(.*?)\]\((.*?)\)/g, "$1")
    .replace(/^\p{Extended_Pictographic}+\s*/u, "")
    .replace(/\s+/g, " ")
    .trim();
}

function normalizeLabel(value: string) {
  const stripped = stripMarkdownInline(value).replace(/[：:]/g, "").trim();
  return SUMMARY_LABEL_ALIASES[stripped] || stripped;
}

function escapeRegExp(value: string) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function extractMarkdownSection(content: string, titles: string[]) {
  const normalized = String(content || "").replace(/\r\n/g, "\n");
  if (!normalized.trim()) {
    return "";
  }

  const headingMatches = [...normalized.matchAll(/^#{1,6}\s*(.+?)\s*$/gm)];
  if (!headingMatches.length) {
    return "";
  }

  const targetIndex = headingMatches.findIndex((match) => {
    const heading = stripMarkdownInline(match[1]);
    return titles.some((title) => heading.includes(title));
  });
  if (targetIndex === -1) {
    return "";
  }

  const startMatch = headingMatches[targetIndex];
  const start = (startMatch.index || 0) + startMatch[0].length;
  const currentLevel = (startMatch[0].match(/^#+/)?.[0].length) || 1;
  let end = normalized.length;
  for (const nextMatch of headingMatches.slice(targetIndex + 1)) {
    const nextLevel = (nextMatch[0].match(/^#+/)?.[0].length) || 1;
    if (nextLevel <= currentLevel) {
      end = nextMatch.index || normalized.length;
      break;
    }
  }
  return normalized.slice(start, end).trim();
}

function extractBulletEntries(content: string) {
  const rows: string[] = [];
  let current = "";

  for (const line of String(content || "").split("\n")) {
    const bulletMatch = line.match(/^\s*[-*•]\s+(.+)\s*$/u);
    if (bulletMatch) {
      if (current) {
        rows.push(current.trim());
      }
      current = bulletMatch[1].trim();
      continue;
    }

    // Parse markdown table rows: | **label** | value |
    const tableMatch = line.match(
      /^\s*\|\s*\*{0,2}([^|*]{1,30})\*{0,2}\s*\|\s*\*{0,2}(.+?)\*{0,2}\s*\|?\s*$/u,
    );
    if (tableMatch) {
      const label = stripMarkdownInline(tableMatch[1]).trim();
      const value = stripMarkdownInline(tableMatch[2]).trim();
      if (label && value && !/^[-:]+$/.test(label) && !/^[-:]+$/.test(value)) {
        if (current) {
          rows.push(current.trim());
        }
        current = `${label}：${value}`;
        continue;
      }
    }

    const trimmed = line.trim();
    if (!trimmed || /^[-]{3,}$/.test(trimmed)) {
      continue;
    }
    if (!current) {
      continue;
    }
    current = `${current} ${trimmed}`.trim();
  }

  if (current) {
    rows.push(current.trim());
  }

  return rows.map((row) => stripMarkdownInline(row)).filter(Boolean);
}

function buildSummaryRowsFromReport(card: AlarmAnalystCardV1): AlarmAnalystSummaryRow[] {
  const summarySection = extractMarkdownSection(
    unwrapPortalAlarmAnalystCardContent(card.rawReportMarkdown),
    ["总结"],
  );
  if (!summarySection) {
    return [];
  }

  const rowsByLabel = new Map<string, AlarmAnalystSummaryRow>();
  for (const entry of extractBulletEntries(summarySection)) {
    const match = entry.match(/^([^：:]{1,24})[：:]\s*(.+)$/u);
    if (!match) {
      continue;
    }
    const label = normalizeLabel(match[1]);
    const rawValue = stripMarkdownInline(match[2]);
    const value = label === "置信度" ? mapConfidenceLabel(rawValue) : rawValue;
    if (!label || !value || isJunkValue(value)) {
      continue;
    }
    rowsByLabel.set(label, {
      label,
      value,
      tone:
        label === "优先动作" || label === "紧急预案"
          ? "accent"
          : label === "关联资源告警查询状态"
          ? "success"
          : label === "关键提醒"
          ? "warning"
          : "neutral",
    });
  }

  return SUMMARY_LABEL_ORDER
    .map((label) => rowsByLabel.get(label))
    .filter((row): row is AlarmAnalystSummaryRow => Boolean(row));
}

function joinUnique(items: string[] = []) {
  return [...new Set(items.map((item) => item.trim()).filter(Boolean))].join("、");
}

function mapStatusLabel(value: string) {
  if (value === "identified") {
    return "已定位";
  }
  if (value === "suspected") {
    return "待确认";
  }
  if (value === "unknown") {
    return "待分析";
  }
  return String(value || "").trim();
}

function mapSeverityLabel(value: string) {
  const normalized = String(value || "").trim().toLowerCase();
  if (!normalized) {
    return "";
  }
  if (normalized === "critical" || normalized === "p0") {
    return "严重";
  }
  if (normalized === "major" || normalized === "p1") {
    return "高";
  }
  if (normalized === "minor" || normalized === "p2") {
    return "中";
  }
  return String(value).trim();
}

function extractReportTitle(card: AlarmAnalystCardV1) {
  const normalized = unwrapPortalAlarmAnalystCardContent(card.rawReportMarkdown)
    .replace(/\r\n/g, "\n");
  const match = normalized.match(/^##+\s*.*?告警分析报告[：:]\s*(.+?)\s*$/m);
  if (match?.[1]) {
    return stripMarkdownInline(match[1]);
  }
  const title = stripMarkdownInline(card.summary.title || "");
  if (title && !isAiThinkingText(title)) {
    return title;
  }
  return "故障根因分析";
}

function extractReportField(content: string, labels: string[]) {
  const normalized = String(content || "").replace(/\r\n/g, "\n");
  for (const label of labels) {
    const escaped = escapeRegExp(label);
    const tablePattern = new RegExp(
      `\\|\\s*(?:\\*\\*)?${escaped}(?:\\*\\*)?\\s*\\|\\s*([^|\\n]+?)\\s*\\|`,
      "iu",
    );
    const linePattern = new RegExp(
      `(?:^|\\n)\\s*(?:[-*•]\\s*)?${escaped}\\s*[：:]\\s*([^\\n]+)`,
      "iu",
    );
    const match = normalized.match(tablePattern) || normalized.match(linePattern);
    const value = stripMarkdownInline(match?.[1] || "").replace(/^自身$/u, "").trim();
    if (value) {
      return value;
    }
  }
  return "";
}

function extractReportLine(content: string, labels: string[]) {
  const normalized = String(content || "").replace(/\r\n/g, "\n");
  for (const label of labels) {
    const escaped = escapeRegExp(label);
    const pattern = new RegExp(`(?:^|\\n)\\s*(?:[-*•]\\s*)?${escaped}\\s*[：:]\\s*([^\\n]+)`, "iu");
    const match = normalized.match(pattern);
    const value = stripMarkdownInline(match?.[1] || "").trim();
    if (value) {
      return value;
    }
  }
  return "";
}

function removeKnownLabelPrefixes(value: string, labels: string[]) {
  let next = String(value || "").trim();
  for (const label of labels) {
    const pattern = new RegExp(`^${escapeRegExp(label)}\\s*[：:]\\s*`, "iu");
    next = next.replace(pattern, "").trim();
  }
  return next;
}

function buildNotificationAutomationCard(reportText: string, notificationStatus: boolean, notificationPayload: string) {
  const notificationSection = extractMarkdownSection(reportText, ["飞书通知", "消息通知"]);
  const userId = extractReportLine(notificationSection, ["飞书用户 ID", "用户 ID", "通知对象"]);
  const conversationId = extractReportLine(notificationSection, ["飞书会话 ID", "会话 ID"]);
  const notificationTargets = joinUnique([
    userId ? `通知对象：${userId}` : "",
    conversationId ? `会话：${conversationId}` : "",
  ].filter(Boolean));

  const contentItems = (
    notificationPayload
      ? notificationPayload.split(/[、，,]/u)
      : extractBulletEntries(notificationSection)
          .filter((entry) => /通知内容包含|通知内容|发送内容/u.test(entry))
          .map((entry) =>
            removeKnownLabelPrefixes(entry, ["通知内容包含", "通知内容", "发送内容"]),
          )
          .flatMap((entry) => entry.split(/[、，,]/u))
  )
    .map((item) => stripMarkdownInline(item))
    .filter(Boolean);

  if (!notificationStatus && !notificationTargets && !contentItems.length) {
    return null;
  }

  return {
    label: "AI 自动通知",
    title: notificationStatus ? "已自动发送飞书通知" : "已准备通知内容",
    detail: notificationTargets || "通知内容已由 AI 自动整理并发送。",
    items: contentItems.length
      ? contentItems.map((item) => `通知包含：${item}`)
      : undefined,
    variant: "notification" as const,
  };
}

const RESOURCE_NAME_REJECT_VALUES = new Set([
  "ci id", "ciid", "ci_id", "ci", "resid", "res_id", "res id",
  "资源id", "资源 id", "无", "未知", "n/a", "-", "--", "未配置",
  "详情", "detail", "details", "详细信息",
]);

function isValidResourceName(value: string): boolean {
  return Boolean(value) && !RESOURCE_NAME_REJECT_VALUES.has(value.toLowerCase().trim());
}

function buildFaultNatureText(card: AlarmAnalystCardV1) {
  const conclusionText = isJunkValue(card.summary.conclusion || "")
    ? ""
    : stripMarkdownInline(card.summary.conclusion || "");
  if (conclusionText) {
    return conclusionText;
  }

  const reasonText = isJunkValue(card.rootCause.reason || "")
    ? ""
    : stripMarkdownInline(card.rootCause.reason || "");
  if (reasonText) {
    return reasonText;
  }

  const titleText = stripMarkdownInline(card.summary.title || "");
  return isJunkValue(titleText) ? "" : titleText;
}

function buildPriorityActionText(card: AlarmAnalystCardV1) {
  if (card.manualGuide?.deploymentKind === "kubernetes") {
    return card.manualGuide.deploymentConfirmed
      ? "先进入授权的集群管理环境，定位 Namespace、Pod 和容器，再访问目标组件。"
      : "先核验集群承载关系；如由集群部署，再进入管理环境定位 Pod/容器。";
  }
  if (card.manualGuide?.deploymentKind === "docker") {
    return card.manualGuide.deploymentConfirmed
      ? "先进入授权的 Docker 宿主环境，核对目标容器，再访问目标组件。"
      : "先核验是否为裸 Docker 部署，再进入授权宿主环境定位容器。";
  }
  const primaryRecommendation = card.recommendations[0];
  if (!primaryRecommendation) {
    return "";
  }

  const title = stripMarkdownInline(primaryRecommendation.title || "");
  const description = stripMarkdownInline(
    String(primaryRecommendation.description || "").split("\n", 1)[0],
  );
  const merged = title && description && title !== description && !description.includes(title)
    ? `${title}：${description}`
    : (description || title);

  return isJunkValue(merged) ? "" : merged;
}

function buildAnchorText(card: AlarmAnalystCardV1) {
  const reportText = unwrapPortalAlarmAnalystCardContent(card.rawReportMarkdown);
  const candidateName = (
    card.rootCause.resourceName && card.rootCause.resourceName !== "自身"
      ? card.rootCause.resourceName
      : ""
  );
  const resourceCandidates = [
    candidateName,
    card.workorderProposal?.deviceName || "",
    ...card.impact.affectedResources.map((item) => item.name || item.id || ""),
    extractReportField(reportText, [
      "监控对象",
      "主机名",
      "主机",
      "设备名称",
      "资产编号",
      "资源名称",
      "实例",
      "根因资源",
    ]),
  ];
  const resourceName = resourceCandidates
    .map((item) => stripMarkdownInline(item))
    .find((item) => isValidResourceName(item)) || "";
  const manageIp = [
    card.workorderProposal?.manageIp || "",
    extractReportField(reportText, [
      "主机 IP",
      "主机IP",
      "管理 IP",
      "管理IP",
      "设备 IP",
      "设备IP",
      "IP",
    ]),
  ]
    .map((item) => stripMarkdownInline(item))
    .find(Boolean) || "";

  return [resourceName, manageIp]
    .filter(Boolean)
    .join(" · ");
}

function buildFallbackRows(card: AlarmAnalystCardV1): AlarmAnalystSummaryRow[] {
  const rows: AlarmAnalystSummaryRow[] = [];
  const confidence = mapConfidenceLabel(card.summary.confidence || "");
  if (confidence) {
    rows.push({ label: "置信度", value: confidence, tone: "neutral" });
  }

  const faultNature = buildFaultNatureText(card);
  if (faultNature) {
    rows.push({ label: "故障性质", value: faultNature, tone: "neutral" });
  }

  const reasonText = isJunkValue(card.rootCause.reason || "") ? "" : stripMarkdownInline(card.rootCause.reason || "");
  const rootCause = joinUnique([
    reasonText,
    stripMarkdownInline(
      [card.rootCause.resourceName || card.rootCause.resourceId]
        .filter(Boolean)
        .join(" · "),
    ),
  ].filter(Boolean));
  if (rootCause) {
    rows.push({ label: "根因方向", value: rootCause, tone: "neutral" });
  }

  const blastRadius = stripMarkdownInline(card.impact.blastRadiusText || "");
  let impactText = isJunkValue(blastRadius) ? "" : blastRadius;
  if (!impactText) {
    const rawImpactSection = extractMarkdownSection(
      unwrapPortalAlarmAnalystCardContent(card.rawReportMarkdown),
      ["影响范围", "影响面", "影响分析"],
    );
    if (rawImpactSection) {
      const firstEntry = extractBulletEntries(rawImpactSection)[0] || rawImpactSection.split("\n")[0];
      const cleaned = stripMarkdownInline(firstEntry);
      if (cleaned && !isJunkValue(cleaned)) {
        impactText = cleaned;
      }
    }
  }
  const impactSegments = [
    impactText,
    card.impact.affectedApplications.length
      ? `受影响应用：${joinUnique(card.impact.affectedApplications.map((item) => item.name || ""))}`
      : "",
    card.impact.affectedResources.length
      ? `受影响资源：${joinUnique(card.impact.affectedResources.map((item) => item.name || ""))}`
      : "",
  ].filter(Boolean);
  if (impactSegments.length) {
    rows.push({ label: "影响范围", value: impactSegments.join("；"), tone: "neutral" });
  }

  const priorityAction = buildPriorityActionText(card);
  if (priorityAction) {
    rows.push({ label: "优先动作", value: priorityAction, tone: "accent" });
  }

  const evidenceSummary = joinUnique(
    card.evidence.slice(0, 2)
      .map((item) => item.summary || item.title || "")
      .filter((item) => !isJunkValue(item))
  );
  if (evidenceSummary && !isJunkValue(evidenceSummary)) {
    rows.push({ label: "关键提醒", value: stripMarkdownInline(evidenceSummary), tone: "warning" });
  } else {
    const rawEvidenceSection = extractMarkdownSection(
      unwrapPortalAlarmAnalystCardContent(card.rawReportMarkdown),
      ["证据摘要", "关键证据", "分析依据", "异常指标"],
    );
    if (rawEvidenceSection) {
      const firstEntry = extractBulletEntries(rawEvidenceSection)[0] || rawEvidenceSection.split("\n")[0];
      const cleaned = stripMarkdownInline(firstEntry);
      if (cleaned && !isJunkValue(cleaned)) {
        rows.push({ label: "关键提醒", value: cleaned, tone: "warning" });
      }
    }
  }

  return rows;
}

function mergeSummaryRows(
  reportRows: AlarmAnalystSummaryRow[],
  fallbackRows: AlarmAnalystSummaryRow[],
): AlarmAnalystSummaryRow[] {
  const reportMap = new Map(reportRows.map((row) => [row.label, row]));
  const fallbackMap = new Map(fallbackRows.map((row) => [row.label, row]));

  return SUMMARY_LABEL_ORDER
    .map((label) => {
      const reportRow = reportMap.get(label);
      if (reportRow && reportRow.value && !isJunkValue(reportRow.value)) {
        return reportRow;
      }
      const fallbackRow = fallbackMap.get(label);
      if (fallbackRow && fallbackRow.value && !isJunkValue(fallbackRow.value)) {
        return fallbackRow;
      }
      return null;
    })
    .filter((row): row is AlarmAnalystSummaryRow => Boolean(row));
}

function buildDisplayModel(card: AlarmAnalystCardV1, showConfidence: boolean) {
  const reportText = unwrapPortalAlarmAnalystCardContent(card.rawReportMarkdown);
  const reportSummaryRows = buildSummaryRowsFromReport(card);
  const fallbackSummaryRows = buildFallbackRows(card);
  const summaryRows = mergeSummaryRows(reportSummaryRows, fallbackSummaryRows)
    .filter((row) => showConfidence || row.label !== "置信度");
  const rowsByLabel = new Map(summaryRows.map((row) => [row.label, row]));

  const titleText = extractReportTitle(card);
  const leadCandidate = (
    rowsByLabel.get("故障性质")?.value ||
    rowsByLabel.get("根因方向")?.value ||
    stripMarkdownInline(card.summary.conclusion || "")
  );
  // Avoid showing the same text as both title and lead
  const lead = leadCandidate === titleText ? "" : leadCandidate;

  const confidenceLabel = showConfidence
    ? (rowsByLabel.get("置信度")?.value || mapConfidenceLabel(card.summary.confidence || ""))
    : "";
  const severityBadge = mapSeverityLabel(card.summary.severity || "");
  const badges = severityBadge ? [severityBadge] : [];

  const anchorText = buildAnchorText(card);
  const workorderTitle = extractReportField(reportText, ["工单标题"]);
  const procInsId = extractReportField(reportText, ["procInsId"]);
  const notificationPayload = extractReportLine(reportText, ["通知内容包含"]);
  const notificationStatus = /飞书通知已发送成功|通知已发送成功/iu.test(reportText);

  const affectedEntities = [
    ...card.impact.affectedApplications.map((item) => item.name || item.id || ""),
    ...card.impact.affectedResources.map((item) => item.name || item.id || ""),
  ]
    .map((item) => stripMarkdownInline(item))
    .filter(Boolean);

  const spotlightSections: AlarmAnalystSpotlight[] = [
    rowsByLabel.get("故障性质")
      ? { ...rowsByLabel.get("故障性质")!, variant: "primary" }
      : null,
    rowsByLabel.get("根因方向")
      ? { ...rowsByLabel.get("根因方向")!, variant: "secondary" }
      : null,
    rowsByLabel.get("影响范围")
      ? { ...rowsByLabel.get("影响范围")!, variant: "secondary" }
      : null,
    rowsByLabel.get("优先动作")
      ? { ...rowsByLabel.get("优先动作")!, variant: "action" }
      : null,
    rowsByLabel.get("关联资源告警查询状态")
      ? { ...rowsByLabel.get("关联资源告警查询状态")!, variant: "status" }
      : null,
    rowsByLabel.get("关键提醒")
      ? { ...rowsByLabel.get("关键提醒")!, variant: "warning" }
      : null,
  ].filter((item): item is AlarmAnalystSpotlight => Boolean(item));

  const automationCards: AlarmAnalystAutomationCard[] = [
    buildNotificationAutomationCard(reportText, notificationStatus, notificationPayload),
  ].filter((item): item is AlarmAnalystAutomationCard => Boolean(item));

  const statusChecklist = [
    rowsByLabel.get("关联资源告警查询状态")
      ? {
          label: rowsByLabel.get("关联资源告警查询状态")!.value,
          state: /完成|成功|正常|已清除/u.test(rowsByLabel.get("关联资源告警查询状态")!.value)
            ? ("success" as const)
            : ("alert" as const),
        }
      : null,
    automationCards.find((item) => item.variant === "notification")
      ? {
          label: "AI 自动通知已完成",
          detail: automationCards.find((item) => item.variant === "notification")!.title,
          state: "success" as const,
        }
      : null,
    rowsByLabel.get("关键提醒")
      ? {
          label: "关键提醒需优先处理",
          detail: rowsByLabel.get("关键提醒")!.value,
          state: "alert" as const,
        }
      : null,
  ].filter(Boolean) as AlarmAnalystStatusItem[];

  const decisionCards = [
    rowsByLabel.get("故障性质")?.value
      ? { label: "根因类型", value: rowsByLabel.get("故障性质")!.value }
      : null,
    anchorText
      ? { label: "根因对象", value: anchorText }
      : null,
    rowsByLabel.get("根因方向")?.value
      ? { label: "故障原因", value: rowsByLabel.get("根因方向")!.value }
      : null,
    confidenceLabel
      ? { label: "定位置信度", value: confidenceLabel, accent: true }
      : null,
  ].filter(Boolean) as AlarmAnalystDecisionCard[];

  // Group recommendations into 3 tiers: emergency, repair, prevention
  const groups = {
    emergency: [] as string[],
    repair: [] as string[],
    prevention: [] as string[],
  };

  for (const rec of card.recommendations) {
    const rawContent = String(rec.description || rec.title || "").trim();
    const labelContent = stripMarkdownInline(rawContent.split("\n", 1)[0]);
    if (!rawContent || isJunkValue(labelContent)) {
      continue;
    }

    let stage = rec.stage;
    if (!stage) {
      if (labelContent.startsWith("🚑") || /紧急|止血|切备|主备倒换|隔离|降级|限流|回滚/u.test(labelContent)) {
        stage = "emergency";
      } else if (/预防|中长期|长期|基线|纳管|CMDB|cmdb|阈值|监控|巡检|备件/u.test(labelContent)) {
        stage = "prevention";
      } else {
        stage = "repair";
      }
    }

    if (stage in groups) {
      groups[stage as keyof typeof groups].push(rawContent);
    } else {
      groups.repair.push(rawContent);
    }
  }

  const tierRows: { tier: "emergency" | "repair" | "prevention"; label: string; items: string[] }[] = [];
  if (groups.emergency.length) {
    tierRows.push({ tier: "emergency", label: "紧急止血（人工确认后执行）", items: groups.emergency });
  }
  if (groups.repair.length) {
    tierRows.push({ tier: "repair", label: "根因修复（计划内操作 / 短期）", items: groups.repair });
  }
  if (groups.prevention.length) {
    tierRows.push({ tier: "prevention", label: "预防措施（中长期）", items: groups.prevention });
  }

  const hasDetailTiers = tierRows.length > 0;

  // Ranked Top-N candidate root causes; per-candidate confidence obeys the
  // same visibility toggle as the main confidence badge.
  let rootCauseCandidates = (card.rootCause.candidates || [])
    .filter((item) => Boolean(item?.reason))
    .map((item) => ({
      rank: item.rank,
      reason: stripMarkdownInline(item.reason),
      resourceName: stripMarkdownInline(item.resourceName || ""),
      confidence: showConfidence
        ? stripMarkdownInline(item.confidence || "")
        : "",
      evidence: stripMarkdownInline(item.evidence || ""),
    }));

  if (rootCauseCandidates.length === 0) {
    const mainReason = (
      rowsByLabel.get("根因方向")?.value ||
      stripMarkdownInline(card.rootCause.reason || "") ||
      rowsByLabel.get("故障性质")?.value ||
      stripMarkdownInline(card.summary.conclusion || "")
    );
    if (mainReason && !isJunkValue(mainReason)) {
      const evidenceText = (
        rowsByLabel.get("关键提醒")?.value ||
        card.evidence
          .slice(0, 2)
          .map((e) => e.summary || e.title || "")
          .filter((s) => !isJunkValue(s))
          .join("；") ||
        ""
      );
      rootCauseCandidates = [
        {
          rank: 1,
          reason: mainReason,
          resourceName: anchorText || stripMarkdownInline(card.rootCause.resourceName || ""),
          confidence: showConfidence ? (confidenceLabel || "90%") : "",
          evidence: evidenceText,
        },
      ];
    }
  }

  return {
    title: titleText,
    lead,
    summaryRows,
    badges,
    anchorText,
    affectedEntities,
    spotlightSections,
    automationCards,
    statusChecklist,
    decisionCards,
    rootCauseCandidates,
    hasDetailTiers,
    tierRows,
  };
}

export const AlarmAnalystCardPanel = memo(function AlarmAnalystCardPanel({
  card,
}: {
  card: AlarmAnalystCardV1;
}) {
  const [showConfidence, setShowConfidence] = useState(() => readFaultAnalysisConfidenceVisible());

  useEffect(() => {
    const handleFaultAnalysisConfidenceVisibilityChanged = () => {
      setShowConfidence(readFaultAnalysisConfidenceVisible());
    };

    window.addEventListener(
      FAULT_ANALYSIS_CONFIDENCE_VISIBILITY_CHANGED_EVENT,
      handleFaultAnalysisConfidenceVisibilityChanged,
    );
    return () => {
      window.removeEventListener(
        FAULT_ANALYSIS_CONFIDENCE_VISIBILITY_CHANGED_EVENT,
        handleFaultAnalysisConfidenceVisibilityChanged,
      );
    };
  }, []);

  const topologyChart = useMemo(() => buildTopologyChart(card), [card]);
  const display = useMemo(() => buildDisplayModel(card, showConfidence), [card, showConfidence]);

  return (
    <div className="alarm-analyst-card-stack">
      {card.rawReportMarkdown ? (
        <details className="alarm-analyst-raw-report alarm-analyst-raw-report-priority">
          <summary>
            <span>查看完整分析</span>
            <small>展开最后一次完整回复</small>
          </summary>
          <div className="alarm-analyst-raw-report-body">
            <AlarmAnalystMarkdown content={card.rawReportMarkdown} />
          </div>
        </details>
      ) : null}

      <section className="alarm-analyst-card alarm-analyst-summary-card">
        <div className="alarm-analyst-card-header">
          <div>
            <div className="alarm-analyst-card-eyebrow">根因分析总结</div>
            <h3>{display.title}</h3>
          </div>
          {display.badges.length ? (
            <div className="alarm-analyst-summary-badges">
              {display.badges.map((badge) => (
                <span key={badge} className="alarm-analyst-badge">
                  {badge}
                </span>
              ))}
            </div>
          ) : null}
        </div>

        {display.lead ? (
          <p className="alarm-analyst-summary-text alarm-analyst-summary-lead">
            {display.lead}
          </p>
        ) : null}

        {display.anchorText ? (
          <div className="alarm-analyst-summary-anchor">
            <span>定位对象</span>
            <strong>{display.anchorText}</strong>
          </div>
        ) : null}

        {display.affectedEntities.length ? (
          <div className="alarm-analyst-affected-strip">
            <span className="alarm-analyst-affected-label">受影响对象</span>
            <div className="alarm-analyst-affected-list">
              {display.affectedEntities.map((item) => (
                <span key={item} className="alarm-analyst-affected-chip">
                  {item}
                </span>
              ))}
            </div>
          </div>
        ) : null}

        {display.spotlightSections.length ? (
          <div className="alarm-analyst-spotlight-grid">
            {display.spotlightSections.map((item) => (
              <article
                key={item.label}
                className={`alarm-analyst-spotlight-card ${item.variant} ${item.tone || "neutral"}`}
              >
                <div className="alarm-analyst-spotlight-label">{item.label}</div>
                <div className="alarm-analyst-spotlight-value">{item.value}</div>
              </article>
            ))}
          </div>
        ) : null}

        {display.rootCauseCandidates.length ? (
          <div className="alarm-analyst-candidate-strip">
            <div className="alarm-analyst-candidate-head">
              <span className="alarm-analyst-candidate-label">候选根因排序</span>
              <small>按置信度降序 Top-{display.rootCauseCandidates.length}</small>
            </div>
            <ol className="alarm-analyst-candidate-list">
              {display.rootCauseCandidates.map((item) => (
                <li
                  key={`${item.rank}-${item.reason}`}
                  className="alarm-analyst-candidate-item"
                >
                  <span className="alarm-analyst-candidate-rank">{item.rank}</span>
                  <div className="alarm-analyst-candidate-body">
                    <div className="alarm-analyst-candidate-main">
                      <strong>{item.reason}</strong>
                      {item.resourceName ? (
                        <span className="alarm-analyst-candidate-resource">
                          {item.resourceName}
                        </span>
                      ) : null}
                      {item.confidence ? (
                        <span className="alarm-analyst-candidate-confidence">
                          {mapConfidenceLabel(item.confidence)}
                        </span>
                      ) : null}
                    </div>
                    {item.evidence ? (
                      <p className="alarm-analyst-candidate-evidence">{item.evidence}</p>
                    ) : null}
                  </div>
                </li>
              ))}
            </ol>
          </div>
        ) : null}

        {card.manualGuide ? <ManualOperationGuidePanel guide={card.manualGuide} /> : null}

        {display.hasDetailTiers && display.tierRows.length ? (
          <div className="alarm-analyst-tier-grid">
            {display.tierRows.map((row) => (
              <div
                key={row.tier}
                className={`alarm-analyst-tier-row tier-${row.tier}`}
              >
                <div className="alarm-analyst-tier-badge">
                  {row.tier === "emergency" ? "🚨" : row.tier === "repair" ? "🔧" : "🛡️"}
                </div>
                <div className="alarm-analyst-tier-body">
                  <h5 className="alarm-analyst-tier-label">{row.label}</h5>
                  <ol className="alarm-analyst-tier-list">
                    {row.items.map((item, idx) => (
                      <li key={idx}><AlarmAnalystMarkdown content={item} /></li>
                    ))}
                  </ol>
                </div>
              </div>
            ))}
          </div>
        ) : null}

        {display.automationCards.length ? (
          <div className="alarm-analyst-automation-grid">
            {display.automationCards.map((item) => (
              <article
                key={item.label}
                className={`alarm-analyst-automation-card ${item.variant}`}
              >
                <div className="alarm-analyst-automation-label">{item.label}</div>
                <h4>{item.title}</h4>
                <p>{item.detail}</p>
                {item.variant !== "notification" && item.items?.length ? (
                  <div className="alarm-analyst-automation-list">
                    {item.items.map((detail) => (
                      <span key={detail} className="alarm-analyst-automation-pill">
                        {detail}
                      </span>
                    ))}
                  </div>
                ) : null}
              </article>
            ))}
          </div>
        ) : null}

        {display.statusChecklist.length ? (
          <div className="alarm-analyst-status-board">
            {display.statusChecklist.map((item) => (
              <div key={item.label} className={`alarm-analyst-status-item ${item.state}`}>
                <span className="alarm-analyst-status-icon">
                  {item.state === "success" ? "✓" : "✕"}
                </span>
                <div className="alarm-analyst-status-content">
                  <strong>{item.label}</strong>
                  {item.detail ? <span>{item.detail}</span> : null}
                </div>
              </div>
            ))}
          </div>
        ) : null}
      </section>

      <section className="alarm-analyst-card">
        <div className="alarm-analyst-topology-header">
          <div>
            <div className="alarm-analyst-card-eyebrow">应用 / 资源拓扑</div>
            <p className="alarm-analyst-topology-hint">
              {topologyChart.hasRelationships
                ? "红色节点表示根因资源或已识别的受影响节点"
                : "本次分析未取得可绘制的关系数据"}
            </p>
          </div>
          {topologyChart.hasRelationships ? (
            <span className="alarm-analyst-topology-legend">
              <span className="alarm-analyst-topology-legend-dot" />
              受影响节点
            </span>
          ) : null}
        </div>
        <div className="alarm-analyst-topology-panel">
          <DeferredEChartsBlock
            chart={topologyChart.chart}
            style={{ height: topologyChart.hasRelationships ? 360 : 180 }}
            fallbackMinHeight={topologyChart.hasRelationships ? 360 : 180}
          />
        </div>
      </section>

      {display.decisionCards.length ? (
        <section className="alarm-analyst-card alarm-analyst-decision-card">
          <div className="alarm-analyst-decision-header">
            <div className="alarm-analyst-card-eyebrow">根因确定</div>
          </div>
          <div className="alarm-analyst-decision-grid">
            {display.decisionCards.map((item) => (
              <article
                key={item.label}
                className={`alarm-analyst-decision-item ${item.accent ? "accent" : ""}`}
              >
                <span>{item.label}</span>
                <strong>{item.value}</strong>
              </article>
            ))}
          </div>
        </section>
      ) : null}
    </div>
  );
});
