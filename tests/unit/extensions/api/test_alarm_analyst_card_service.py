from __future__ import annotations

import json
import pytest

from qwenpaw.extensions.api.alarm_analyst_card_models import AlarmAnalystCard
from qwenpaw.extensions.api.alarm_analyst_card_service import (
    build_alarm_analyst_card,
    build_alarm_analyst_topology,
    extract_display_fields,
    is_alarm_analyst_card_candidate,
)


PORTAL_ALARM_ANALYST_CARD_MARKER = "# PORTAL ALARM ANALYST CARD MODE"


def _build_table_test_card(sections: str) -> AlarmAnalystCard:
    return build_alarm_analyst_card(
        chat_id="table-chat",
        message_id="table-report",
        employee_id="fault",
        report_markdown=(
            "## 告警分析报告：资源告警\n"
            "## 告警基础信息\n"
            "| 字段 | 值 |\n"
            "|---|---|\n"
            "| 设备名称 | example-host |\n"
            "| 资源 ID（CI ID） | 3094 |\n"
            + sections
        ),
        process_blocks=[],
    )

def test_recommendations_preserve_complete_multiline_manual_commands():
    card = _build_table_test_card(
        "## 根因判断\n待核验。\n"
        "## 处置建议\n"
        "### 根因修复\n"
        "1. 人工执行：在已授权 K3s 环境定位并登录目标。\n"
        "   前提：现场确认 Namespace、Pod 和容器，不能默认取第一条。\n"
        "   ```bash\n"
        '   kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" get pods\n'
        "   # 1. 此代码行不是新建议\n"
        '   kubectl exec -it "$MYSQL_POD" -- mysql --user="$DB_USER" --password\n'
        "   ```\n"
        "   ```sql\n"
        "   SHOW FULL PROCESSLIST;\n"
        "   SELECT DIGEST_TEXT FROM performance_schema.events_statements_summary_by_digest;\n"
        "   ```\n"
        "   风险：未确认参数不得执行。\n"
        "2. 人工执行：核验恢复后的业务请求。\n"
        "## 📊 总结\n- 通知状态：未执行\n"
    )
    assert len(card.recommendations) == 2
    first = card.recommendations[0]
    assert "```bash" in first.description and "```sql" in first.description
    assert 'kubectl --context "$KUBE_CONTEXT"' in first.description
    assert "events_statements_summary_by_digest" in first.description
    assert first.action_type == "manual"
    assert first.risk and "未确认参数" in first.risk
    assert card.workorder_proposal
    assert "```bash" in card.workorder_proposal.suggestions[0]


def test_ordinary_fault_card_uses_cmdb_tool_results_for_the_access_guide():
    import json

    root = {
        "_id": 7961, "_type": 77, "name": "天翼智观mysql-01",
        "db_ip": "10.2.0.15", "db_port": 30306,
        "login_user": "root", "login_pwd": "not-for-output",
    }
    blocks = [
        {"toolName": "cmdb-query__listCiTypes",
         "outputContent": json.dumps({"ci_types": [{"id": 77, "name": "mysql"}]})},
        {"toolName": "cmdb-query__getCiInstance",
         "outputContent": json.dumps({"content": [{
             "type": "text", "text": json.dumps({"ci": root}),
         }]})},
        {"toolName": "cmdb-query__getCiRelations",
         "outputContent": json.dumps({"result": [
             {"_id": 7995, "ci_type": "kubernetes", "name": "k3s-SYM01"},
             {"_id": 7, "ci_type": "physicalmachine", "name": "host-1"},
         ]})},
    ]
    card = build_alarm_analyst_card(
        chat_id="chat", message_id="report", employee_id="fault",
        report_markdown=(
            "## 告警分析报告：慢 SQL\n"
            "| 资源名称 | 天翼智观mysql-01 |\n"
            "## 处置建议\n1. 登录 MySQL。\n"
            "```bash\nmysql -h 10.2.0.15 -P 30306 -u root -p\n```\n"
        ),
        process_blocks=iter(blocks),
    )
    assert card.manual_guide is not None
    guide = card.manual_guide
    assert guide.deployment_kind == "kubernetes"
    assert not guide.deployment_confirmed
    assert 'ssh "${SSH_USER}@${SSH_TARGET}"' in guide.markdown
    assert "exec -it" in guide.markdown
    assert "DB_PORT" in guide.missing_parameters
    assert "DB_USER" in guide.missing_parameters
    assert "not-for-output" not in guide.markdown
    assert AlarmAnalystCard.model_validate_json(card.model_dump_json(by_alias=True)).manual_guide == guide


def test_report_claims_are_not_used_as_cmdb_deployment_evidence():
    card = _build_table_test_card(
        "## 根因判断\n资源 3094 在 K3s。\n"
        "## 处置建议\n1. 登录 MySQL。\n"
    )
    assert card.manual_guide is None


def test_slow_sql_advice_without_alarm_id_gets_a_guide_but_no_auto_workorder():
    import json

    report = (
        "# 天翼智观mysql-01 慢 SQL 完整处置建议\n"
        "| 资源名称 | 天翼智观mysql-01 | CMDB |\n"
        "| 部署链路 | K3s → MySQL |\n"
        "## 处置建议\n1. 登录数据库。\n"
    )
    blocks = [{
        "toolName": "cmdb-query__getCiInstance",
        "outputContent": json.dumps({
            "ci": {"_id": 7961, "ci_type": "mysql", "name": "天翼智观mysql-01",
                   "deployment_kind": "k3s", "db_port": 30306},
        }),
    }]
    assert is_alarm_analyst_card_candidate(
        employee_id="fault", report_markdown=report, process_blocks=blocks,
    )
    assert not is_alarm_analyst_card_candidate(
        employee_id="fault", report_markdown=report, process_blocks=[],
    )
    assert not is_alarm_analyst_card_candidate(
        employee_id="query", report_markdown=report, process_blocks=blocks,
    )
    card = build_alarm_analyst_card(
        employee_id="fault", chat_id="chat", message_id="reply",
        report_markdown=report, process_blocks=blocks,
    )
    assert card.manual_guide is not None
    assert card.workorder_proposal is None


@pytest.mark.parametrize("score", [90, 100])
def test_v2_scoped_score_survives_card_and_registry_display(score: int) -> None:
    confidence = (
        f"{score}%（评分对象：CPU采样命中配置阈值而触发告警；"
        "非统计概率）"
    )
    card = _build_table_test_card(
        "## 根因判断\n"
        "已确认阈值触发；配置合理性待核验。\n"
        "## 影响范围\n业务影响待验证。\n"
        "## 📊 总结\n"
        f"- 置信度：{confidence}\n"
        "- 故障性质：CPU阈值触发，未证实耗尽\n"
        "- 根因方向：已核验规则条件命中，配置适用性待核验\n"
        "- 通知状态：未执行\n"
    )
    restored = AlarmAnalystCard.model_validate_json(
        card.model_dump_json(by_alias=True),
    )
    displayed = extract_display_fields(restored.model_dump(by_alias=True))
    assert displayed["confidence"] == confidence
    assert "业务影响待验证" in restored.raw_report_markdown


@pytest.mark.parametrize(
    "knowledge_result",
    [
        (
            "已按「MySQL 锁等待」检索，query_id=query-1。\n"
            "知识库来源：PaaS层故障根因分析.md，数据库与缓存故障，"
            "evidence_id=12；场景指引，仅部分适用，需核对实例版本。\n"
        ),
        (
            "已按「MySQL 锁等待」检索，query_id=query-2；"
            "本次知识库检索未找到可靠匹配资料，建议补充同实例历史工单。\n"
        ),
        "知识库检索失败：HTTP 503，未取得补充资料；不等于无匹配。\n",
        "知识库未查询：未取得应用地址，请求未发出。\n",
    ],
)
def test_knowledge_result_survives_card_serialization(knowledge_result):
    card = _build_table_test_card(
        "## 根因判断\n锁等待原因待核验。\n"
        "## 影响范围\n业务影响待验证。\n"
        "## 知识匹配与适用性\n"
        + knowledge_result
        + "本地参考：references/rca-paas.md 数据库章节，仅作排查参考。\n"
        "## 处置建议\n1. 只读核对锁等待链。\n"
        "## 📊 总结\n- 通知状态：未执行\n"
    )
    stored = card.model_dump_json(by_alias=True)
    restored = AlarmAnalystCard.model_validate_json(stored)
    assert knowledge_result in restored.raw_report_markdown
    assert "本地参考：references/rca-paas.md" in restored.raw_report_markdown
    assert "## 📊 总结" in restored.raw_report_markdown


@pytest.mark.parametrize(
    "table",
    [
        (
            "| 故障类型 | 根因 | 置信度 | 依据 |\n"
            "|---|---|---|---|\n"
            "| 连接超时 | 连接池等待，具体原因待核验 | 中 | 连接使用率偏高 |\n"
        ),
        (
            "| 依据 | 置信度 | 根因 |\n"
            "|:---|:---:|---:|\n"
            "| 连接使用率偏高 | 中 | 连接池等待，具体原因待核验 |\n"
        ),
        (
            "| 根因 | 置信度 | 依据 |\n"
            "|---|---|---|\n"
            "| 连接池等待，具体原因待核验 | 中 | 连接使用率偏高 |\n"
        ),
    ],
)
def test_root_summary_uses_reason_column_not_table_header(table: str) -> None:
    card = _build_table_test_card("## 根因判断\n" + table)

    assert card.summary.conclusion == "连接池等待，具体原因待核验"
    assert card.root_cause.reason == card.summary.conclusion
    assert "|" not in card.summary.conclusion
    assert card.summary.status == "suspected"


def test_root_summary_keeps_prose_before_candidate_table() -> None:
    card = _build_table_test_card(
        "## 根因判断\n"
        "具体根因尚未确认，需要核验连接池状态。\n"
        "| 根因 | 置信度 | 依据 |\n"
        "|---|---|---|\n"
        "| 连接池等待 | 中 | 连接数偏高 |\n"
    )

    assert card.summary.conclusion == "具体根因尚未确认，需要核验连接池状态。"


def test_root_summary_prefers_intro_over_supporting_fact_bullets() -> None:
    card = _build_table_test_card(
        "## 根因判断\n"
        "**已确认阈值触发；配置合理性待核验。**\n\n"
        "已确认事实：\n"
        "- CPU 达到配置阈值。\n"
        "- 缺少本站基线，不能判断规则是否错误。\n"
        "## 📊 总结\n"
        "- 置信度：30%（证据支持评分，非统计概率）\n"
    )

    assert card.summary.conclusion == "已确认阈值触发；配置合理性待核验。"
    assert card.root_cause.reason == card.summary.conclusion
    assert card.summary.status == "suspected"


def test_root_summary_still_supports_bullets_without_intro() -> None:
    card = _build_table_test_card(
        "## 根因判断\n"
        "- 具体负载来源待核验。\n"
        "- 告警达到阈值。\n"
    )

    assert card.summary.conclusion == "具体负载来源待核验。"


def test_display_fields_preserve_explicit_quantified_confidence() -> None:
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        extract_display_fields,
    )

    card = _build_table_test_card(
        "## 根因判断\n疑似连接池等待，仍需验证。\n"
        "## 📊 总结\n"
        "- 置信度：30%（证据支持评分：20+10+0+0+0，非统计概率）\n"
    )
    display = extract_display_fields(card.model_dump(by_alias=True))

    assert display["confidence"] == (
        "30%（证据支持评分：20+10+0+0+0，非统计概率）"
    )


@pytest.mark.parametrize(
    "root_text",
    [
        "未达到资源耗尽（持续高位/100%），具体原因待核验。",
        "资源使用率100%，资源阈值为3094，具体原因待核验。",
        "资源位于10.2.0.15，具体原因待核验。",
        "资源异常发生于2026-10-28，具体原因待核验。",
    ],
)
def test_root_metric_numbers_do_not_override_explicit_ci(
    root_text: str,
) -> None:
    card = _build_table_test_card("## 根因判断\n" + root_text)

    assert card.root_cause.resource_id == "3094"
    assert card.root_cause.ci_id == "3094"
    assert card.topology.highlighted_node_ids[0] == "3094"
    if card.workorder_proposal is not None:
        assert card.workorder_proposal.resource_id == "3094"


@pytest.mark.parametrize(
    "root_text",
    [
        "资源耗尽（100%），不能定位根因对象。",
        "资源使用率100%，不能定位根因对象。",
        "资源位于10.2.0.15，不能定位根因对象。",
        "资源于2026-10-28发生异常，不能定位根因对象。",
        "资源 ID：100%，不是有效对象标识。",
        "CI ID：10.2.0.15，不是有效对象标识。",
        "资源 ID：未知，CPU数值3094。",
    ],
)
def test_metric_numbers_without_ci_do_not_create_resource_id(
    root_text: str,
) -> None:
    card = build_alarm_analyst_card(
        chat_id="numeric-chat",
        message_id="numeric-report",
        employee_id="fault",
        report_markdown=(
            "## 告警分析报告：资源告警\n"
            "## 根因判断\n" + root_text
        ),
        process_blocks=[],
    )

    assert card.root_cause.resource_id is None
    assert card.root_cause.ci_id is None
    assert not card.topology.highlighted_node_ids
    if card.workorder_proposal is not None:
        assert card.workorder_proposal.resource_id == ""


@pytest.mark.parametrize(
    "root_text,expected",
    [
        ("根资源 MySQL（CI ID 12）锁等待。", "12"),
        ("根因资源 ID：5002，候选对象已定位。", "5002"),
        ("MySQL 资源 3094 存在锁等待。", "3094"),
        ("根资源：5002，发生锁等待。", "5002"),
        ("resId: 5002，发生锁等待。", "5002"),
    ],
)
def test_explicit_root_ci_and_legacy_direct_resource_ids_are_preserved(
    root_text: str, expected: str,
) -> None:
    card = _build_table_test_card("## 根因判断\n" + root_text)

    assert card.root_cause.ci_id == expected


def test_root_summary_preserves_key_value_table_support() -> None:
    card = _build_table_test_card(
        "## 根因判断\n"
        "| 项目 | 内容 |\n"
        "|---|---|\n"
        "| 根因方向 | 连接池等待，仍需核验 |\n"
    )

    assert card.summary.conclusion == "连接池等待，仍需核验"


def test_root_summary_falls_back_to_summary_when_root_table_has_no_data() -> None:
    card = _build_table_test_card(
        "## 根因判断\n"
        "| 根因 | 置信度 | 依据 |\n"
        "|---|---|---|\n"
        "## 📊 总结\n"
        "- 置信度：未量化\n"
        "- 故障性质：连接超时，具体原因未确定\n"
    )

    assert "连接超时，具体原因未确定" in card.summary.conclusion
    assert "置信度 | 依据" not in card.summary.conclusion
    assert card.summary.status == "unknown"


def test_summary_metadata_does_not_substitute_for_missing_root_cause() -> None:
    card = _build_table_test_card(
        "## 根因判断\n"
        "| 根因 | 置信度 | 依据 |\n"
        "|---|---|---|\n"
        "## 📊 总结\n"
        "- 置信度：未量化\n"
        "- 分析状态：partial\n"
    )

    assert "未能确定" in card.summary.conclusion
    assert card.summary.status == "unknown"
    assert card.summary.confidence is None


def test_header_only_tables_do_not_claim_success_or_become_card_values() -> None:
    card = _build_table_test_card(
        "## 根因判断\n"
        "| 根因 | 置信度 | 依据 |\n"
        "|---|---|---|\n"
        "## 影响范围\n"
        "| 范围层级 | 受影响对象 | 影响程度 | 验证状态 |\n"
        "|---|---|---|---|\n"
    )

    assert "未能确定" in card.summary.conclusion
    assert "已完成" not in card.summary.conclusion
    assert card.summary.status == "unknown"
    assert card.summary.confidence is None
    assert card.impact.blast_radius_text
    assert "待确认" in card.impact.blast_radius_text
    assert "|" not in card.impact.blast_radius_text


@pytest.mark.parametrize(
    "table",
    [
        (
            "| 范围层级 | 受影响对象 | 影响程度 | 验证状态 |\n"
            "|---|---|---|---|\n"
            "| 设备 | example-host | 指标告警 | 已观测 |\n"
            "| 服务 | example-service | 可能受影响 | 待验证 |\n"
        ),
        (
            "| 验证状态 | 影响程度 | 受影响对象 |\n"
            "|:---:|---|---|\n"
            "| 已观测 | 指标告警 | example-host |\n"
            "| 待验证 | 可能受影响 | example-service |\n"
        ),
    ],
)
def test_impact_table_summary_preserves_objects_effects_and_uncertainty(
    table: str,
) -> None:
    card = _build_table_test_card(
        "## 根因判断\n- 具体原因待核验。\n## 影响范围\n" + table
    )

    text = card.impact.blast_radius_text or ""
    for value in ("example-host", "指标告警", "example-service", "待验证"):
        assert value in text
    assert "|" not in text
    assert "---" not in text
    assert not card.impact.affected_applications
    assert not card.impact.affected_resources


def test_impact_table_skips_empty_table_before_readable_records() -> None:
    card = _build_table_test_card(
        "## 根因判断\n- 原因待核验。\n"
        "## 影响范围\n"
        "### 资源关联\n"
        "| 受影响对象 | 影响程度 |\n"
        "|---|---|\n"
        "### 业务影响\n"
        "| 受影响对象 | 影响程度 | 验证状态 |\n"
        "|---|---|---|\n"
        "| example-service | 可能受影响 | 待验证 |\n"
    )

    assert "example-service" in (card.impact.blast_radius_text or "")
    assert "待验证" in (card.impact.blast_radius_text or "")


def test_display_fields_reuse_structured_impact_for_registry() -> None:
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        extract_display_fields,
    )

    card = _build_table_test_card(
        "## 根因判断\n- 原因待核验。\n"
        "## 影响范围\n"
        "| 受影响对象 | 影响程度 | 验证状态 |\n"
        "|---|---|---|\n"
        "| example-service | 可能受影响 | 待验证 |\n"
    )
    display = extract_display_fields(card.model_dump(by_alias=True))

    assert display["impactScope"] == card.impact.blast_radius_text
    assert "待验证" in display["impactScope"]


def test_is_alarm_analyst_card_candidate_matches_report_with_rca_markers() -> None:
    matched = is_alarm_analyst_card_candidate(
        employee_id="fault",
        report_markdown=(
            "🔴 数据库锁异常 — 完整故障分析报告\n"
            "## 根因分析结论\n"
            "- 根资源 MySQL（CI ID 3094）出现锁等待放大\n"
            "## 处置建议\n"
            "- 优先终止异常会话并观察告警收敛\n"
        ),
        process_blocks=[
            {
                "kind": "tool",
                "toolName": "read_file",
                "outputContent": (
                    "{\"title\":{\"text\":\"CMDB 应用关系拓扑\"},"
                    "\"series\":[{\"type\":\"graph\",\"data\":[],\"links\":[]}]}"
                ),
            }
        ],
    )

    assert matched is True


def test_is_alarm_analyst_card_candidate_rejects_progress_message() -> None:
    assert is_alarm_analyst_card_candidate(
        employee_id="fault",
        report_markdown=(
            "推送已发送。现在整理完整分析结果给用户：\n"
            "告警识别 — syslog上报 Link Down，两端口 ICMP Ping=0.0，阈值0触发。\n"
            "根因方向：需要进一步确认设备端口状态。\n"
            "处置建议：登录设备检查端口和光模块。\n"
        ),
        process_blocks=[],
    ) is False


def test_build_alarm_analyst_card_extracts_summary_recommendations_and_hash() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-1",
        message_id="assistant-1",
        employee_id="fault",
        report_markdown=(
            "🔴 数据库锁异常 — 完整故障分析报告\n"
            "## 根因分析结论\n"
            "- 根因：MySQL 资源 3094 存在锁等待放大，导致 CMDB 写入失败。\n"
            "## 影响范围\n"
            "- 受影响应用：CMDB\n"
            "- 受影响资源：3094、3092\n"
            "## 处置建议\n"
            "- P0：终止异常慢 SQL 会话。\n"
            "- P1：继续观察最近 10 分钟告警是否收敛。\n"
        ),
        process_blocks=[
            {
                "kind": "tool",
                "toolName": "read_file",
                "outputContent": (
                    "```json\n"
                    "{\"title\":{\"text\":\"CMDB 应用关系拓扑\"},"
                    "\"series\":[{\"type\":\"graph\",\"data\":[{\"id\":\"3094\",\"name\":\"MySQL\"}],"
                    "\"links\":[{\"source\":\"3094\",\"target\":\"3092\"}]}]}\n"
                    "```"
                ),
            }
        ],
    )

    assert card.type == "alarm-analyst-card"
    assert card.summary.title == "数据库锁异常"
    assert "MySQL" in card.summary.conclusion
    assert card.source.content_hash
    assert card.source.chat_id == "chat-1"
    assert card.root_cause.ci_id == "3094"
    assert card.impact.affected_applications[0].name == "CMDB"
    assert card.impact.affected_resources[0].id == "3094"
    assert card.topology.nodes[0]["id"] == "3094"
    assert card.recommendations[0].priority == "p0"
    assert card.recommendations[1].action_type == "observe"
    assert card.evidence[-1].kind == "tool"


def test_build_alarm_analyst_card_filters_noisy_impact_and_sanitizes_titles() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-2",
        message_id="assistant-2",
        employee_id="fault",
        report_markdown=(
            "数据库锁异常 — 完整故障分析报告\n"
            "## 根因分析结论\n"
            "- 根因：MySQL 资源 3094 存在锁竞争。\n"
            "## 影响范围\n"
            "### 受影响应用\n"
            "- CMDB\n"
            "- 应用拓扑确认（query -> zgops-cmdb）\n"
            "- 天翼智观应用中依赖 MySQL 的写入链路\n"
            "### 受影响资源\n"
            "- 3094\n"
            "- Redis-01\n"
            "- | 2980 | 天翼智观（应用） | ✅ 0条 |\n"
            "## 处置建议\n"
            "- P0：`数据库死锁 + 数据库锁异常 + 连接异常` 三告警同一时间点出现 → 锁竞争已激化到死锁级别。\n"
        ),
        process_blocks=[],
    )

    assert [item.name for item in card.impact.affected_applications] == ["CMDB"]
    assert [item.name for item in card.impact.affected_resources] == ["3094", "Redis-01"]
    assert card.impact.blast_radius_text == "影响 1 个应用、2 个资源"
    assert card.recommendations[0].title == "数据库死锁 + 数据库锁异常 + 连接异常 三告警同一时间点出现"


def test_alarm_analyst_card_protocol_marker_matches_and_preserves_raw_report() -> None:
    report_markdown = (
        f"{PORTAL_ALARM_ANALYST_CARD_MARKER}\n\n"
        "---\n"
        "## 告警分析报告：数据库锁异常\n"
        "## 告警基础信息\n"
        "| 字段 | 值 |\n"
        "|---|---|\n"
        "| 资源 ID（CI ID） | 3094 |\n"
        "| 资源名称 | db_mysql_001 |\n"
        "## 根因判断\n"
        "- MySQL 锁等待放大，导致写入链路受阻。\n"
        "## 影响范围\n"
        "- 受影响应用：CMDB\n"
        "- 受影响资源：3094\n"
        "## 处置建议\n"
        "- P0：终止异常慢 SQL 会话。\n"
        "## 📊 总结\n"
        "- 置信度：86%\n"
    )

    assert is_alarm_analyst_card_candidate(
        employee_id="fault",
        report_markdown=report_markdown,
        process_blocks=[],
    ) is True

    card = build_alarm_analyst_card(
        chat_id="chat-3",
        message_id="assistant-3",
        employee_id="fault",
        report_markdown=report_markdown,
        process_blocks=[],
    )

    assert card.summary.title == "数据库锁异常"
    assert "锁等待放大" in card.summary.conclusion
    assert card.root_cause.ci_id == "3094"
    assert card.raw_report_markdown.startswith(PORTAL_ALARM_ANALYST_CARD_MARKER)


def test_alarm_analyst_card_protocol_marker_matches_with_preface_text() -> None:
    report_markdown = (
        "工单已成功创建，通知状态为部分推送成功。现在我已拥有完整的分析数据，可以输出最终报告了。\n\n"
        "---\n\n"
        f"{PORTAL_ALARM_ANALYST_CARD_MARKER}\n\n"
        "---\n\n"
        "## 告警分析报告：数据库锁异常\n\n"
        "## 告警基础信息\n\n"
        "| 字段 | 值 |\n"
        "|---|---|\n"
        "| 资源 ID（CI ID） | 3094 |\n"
        "| 资源名称 | db_mysql_001 |\n\n"
        "## 根因判断\n\n"
        "- MySQL 锁等待放大，导致写入链路受阻。\n\n"
        "## 影响范围\n\n"
        "- 受影响应用：CMDB\n"
        "- 受影响资源：3094\n\n"
        "## 处置建议\n\n"
        "- P0：终止异常慢 SQL 会话。\n\n"
        "## 📊 总结\n\n"
        "- 置信度：86%\n"
    )

    assert is_alarm_analyst_card_candidate(
        employee_id="fault",
        report_markdown=report_markdown,
        process_blocks=[],
    ) is True

    card = build_alarm_analyst_card(
        chat_id="chat-4",
        message_id="assistant-4",
        employee_id="fault",
        report_markdown=report_markdown,
        process_blocks=[],
    )

    assert card.summary.title == "数据库锁异常"
    assert card.root_cause.ci_id == "3094"
    assert card.raw_report_markdown.startswith("工单已成功创建")


def test_alarm_analyst_card_protocol_ignores_trailing_supplement_after_report() -> None:
    report_markdown = (
        "工单已创建成功，通知状态部分推送成功。\n\n"
        "---\n\n"
        f"{PORTAL_ALARM_ANALYST_CARD_MARKER}\n\n"
        "---\n\n"
        "## 告警分析报告：数据库锁异常\n\n"
        "## 告警基础信息\n\n"
        "| 字段 | 值 |\n"
        "|---|---|\n"
        "| 资源 ID（CI ID） | 3094 |\n"
        "| 资源名称 | db_mysql_001 |\n\n"
        "## 根因判断\n\n"
        "- MySQL 锁等待放大，导致写入链路受阻。\n\n"
        "## 影响范围\n\n"
        "- 受影响应用：CMDB\n"
        "- 受影响资源：3094\n\n"
        "## 处置建议\n\n"
        "- P0：终止异常慢 SQL 会话。\n\n"
        "## 📊 总结\n\n"
        "- 置信度：86%\n\n"
        "---\n\n"
        "> 💡 补充说明：这里是报告后的补充说明，不应覆盖主报告正文。\n"
    )

    assert is_alarm_analyst_card_candidate(
        employee_id="fault",
        report_markdown=report_markdown,
        process_blocks=[],
    ) is True

    card = build_alarm_analyst_card(
        chat_id="chat-5",
        message_id="assistant-5",
        employee_id="fault",
        report_markdown=report_markdown,
        process_blocks=[],
    )

    assert card.summary.title == "数据库锁异常"
    assert card.root_cause.ci_id == "3094"


def test_alarm_analyst_card_protocol_keeps_all_report_sections_across_separators() -> None:
    report_markdown = (
        "工单已创建成功！现在组织完整的 Portal 告警分析报告：\n\n"
        f"{PORTAL_ALARM_ANALYST_CARD_MARKER}\n\n"
        "---\n\n"
        "## 告警分析报告：数据库锁异常\n\n"
        "---\n\n"
        "## 告警基础信息\n\n"
        "| 字段 | 值 |\n"
        "|---|---|\n"
        "| 资源 ID（CI ID） | 3094 |\n"
        "| 资源名称 | db_mysql_001 |\n\n"
        "---\n\n"
        "## 根因判断\n\n"
        "- MySQL 锁等待放大，导致写入链路受阻。\n\n"
        "---\n\n"
        "## 影响范围\n\n"
        "- 受影响应用：CMDB\n"
        "- 受影响资源：3094\n\n"
        "---\n\n"
        "## 处置建议\n\n"
        "- P0：终止异常慢 SQL 会话。\n\n"
        "---\n\n"
        "## 📊 总结\n\n"
        "- 置信度：86%\n"
    )

    assert is_alarm_analyst_card_candidate(
        employee_id="fault",
        report_markdown=report_markdown,
        process_blocks=[],
    ) is True

    card = build_alarm_analyst_card(
        chat_id="chat-6",
        message_id="assistant-6",
        employee_id="fault",
        report_markdown=report_markdown,
        process_blocks=[],
    )

    assert "锁等待放大" in card.summary.conclusion
    assert card.impact.affected_applications[0].name == "CMDB"
    assert card.recommendations[0].priority == "p0"


def test_build_alarm_analyst_card_extracts_monitor_object_and_host_labels() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-anchor-1",
        message_id="assistant-anchor-1",
        employee_id="fault",
        report_markdown=(
            "## 告警分析报告：数据库锁异常\n"
            "## 告警基础信息\n"
            "| 字段 | 值 |\n"
            "|---|---|\n"
            "| 监控对象 | db_mysql_prod_01 |\n"
            "| 主机 | 10.43.150.186 |\n"
            "## 根因判断\n"
            "- MySQL 锁等待放大，导致写入链路受阻。\n"
            "## 处置建议\n"
            "- P0：终止异常慢 SQL 会话。\n"
        ),
        process_blocks=[],
    )

    assert card.root_cause.resource_name == "db_mysql_prod_01"
    assert card.workorder_proposal is not None
    assert card.workorder_proposal.device_name == "db_mysql_prod_01"
    assert card.workorder_proposal.manage_ip == "10.43.150.186"



def test_extract_display_fields_falls_back_to_monitor_object_and_host_labels() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-anchor-2",
        message_id="assistant-anchor-2",
        employee_id="fault",
        report_markdown=(
            "## 告警分析报告：数据库锁异常\n"
            "## 告警基础信息\n"
            "- 监控对象：db_mysql_prod_01\n"
            "- 主机：10.43.150.186\n"
            "## 根因判断\n"
            "- MySQL 锁等待放大，导致写入链路受阻。\n"
            "## 处置建议\n"
            "- P0：终止异常慢 SQL 会话。\n"
        ),
        process_blocks=[],
    )

    from qwenpaw.extensions.api.alarm_analyst_card_service import extract_display_fields

    display = extract_display_fields(card.model_dump(by_alias=True))

    assert display["anchorObject"] == "db_mysql_prod_01"
    assert display["rootCauseObject"] == "db_mysql_prod_01"



def test_build_alarm_analyst_card_generates_workorder_proposal_from_report_context() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-wo-1",
        message_id="assistant-wo-1",
        employee_id="fault",
        report_markdown=(
            "## 告警分析报告：数据库锁异常\n"
            "## 告警基础信息\n"
            "| 字段 | 值 |\n"
            "|---|---|\n"
            "| 设备名称 | db_mysql_001 |\n"
            "| 设备IP | 10.1.1.8 |\n"
            "| 告警时间 | 2026-07-22 10:00:00 |\n"
            "## 根因判断\n"
            "- MySQL 锁等待放大，导致写入链路阻塞。\n"
            "## 处置建议\n"
            "- P0：先切换到备用实例恢复访问。\n"
        ),
        process_blocks=[],
    )

    assert card.workorder_proposal is not None
    assert card.workorder_proposal.device_name == "db_mysql_001"
    assert card.workorder_proposal.manage_ip == "10.1.1.8"
    assert card.workorder_proposal.event_time == "2026-07-22 10:00:00"
    assert card.workorder_proposal.suggestions == ["P0：先切换到备用实例恢复访问。"]
    assert card.workorder_status is not None
    assert card.workorder_status.state == "idle"



def test_build_alarm_analyst_card_generates_workorder_proposal_from_table_recommendations() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-wo-table-1",
        message_id="assistant-wo-table-1",
        employee_id="fault",
        report_markdown=(
            "## 告警分析报告：进程监控内存超阈值\n"
            "## 告警基础信息\n"
            "| 字段 | 值 |\n"
            "|---|---|\n"
            "| 监控对象 | docker-zg-01 |\n"
            "| 主机 IP | 82.156.83.38 |\n"
            "| 告警时间 | 2026-07-28 10:00:00 |\n"
            "## 根因判断\n"
            "- k3s 进程内存持续增长，触发内存阈值告警。\n"
            "## 处置建议\n"
            "| 优先级 | 动作 | 说明 |\n"
            "|--------|------|------|\n"
            "| 🚑 **紧急** | 检查 k3s 进程当前内存占用趋势 | 在 82.156.83.38 上执行 top/htop 观察 k3s 进程 RES 内存，确认是否持续增长 |\n"
            "| 🔧 修复 | 检查集群 Pod 数量变化 | 排查是否有业务批量部署或调度异常导致 k3s 负载增加 |\n"
        ),
        process_blocks=[],
    )

    assert [item.priority for item in card.recommendations] == ["p0", "p1"]
    assert [item.stage for item in card.recommendations] == ["emergency", "repair"]
    assert card.recommendations[0].title == "检查 k3s 进程当前内存占用趋势"
    assert (
        card.recommendations[0].description
        == "检查 k3s 进程当前内存占用趋势：在 82.156.83.38 上执行 top/htop 观察 k3s 进程 RES 内存，确认是否持续增长"
    )
    assert card.workorder_proposal is not None
    assert card.workorder_proposal.device_name == "docker-zg-01"
    assert card.workorder_proposal.manage_ip == "82.156.83.38"
    assert card.workorder_proposal.suggestions == [
        "检查 k3s 进程当前内存占用趋势：在 82.156.83.38 上执行 top/htop 观察 k3s 进程 RES 内存，确认是否持续增长",
        "检查集群 Pod 数量变化：排查是否有业务批量部署或调度异常导致 k3s 负载增加",
    ]



def test_build_alarm_analyst_card_skips_table_header_as_title() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-wo-2",
        message_id="assistant-wo-2",
        employee_id="fault",
        report_markdown=(
            "| 项目 | 值 |\n"
            "|---|---|\n"
            "| 设备名称 | 172.28.75.4 |\n"
            "| 告警时间 | 2026-07-21 16:42:32 |\n"
            "## 根因判断\n"
            "- 正常逻辑：系统平均负载超过阈值（如 >80）才应告警。\n"
            "## 处置建议\n"
            "- P1：检查采集阈值与规则配置。\n"
        ),
        process_blocks=[],
    )

    assert card.workorder_proposal is not None
    assert card.workorder_proposal.title != "项目 | 值"
    assert card.summary.title != "项目 | 值"


def test_build_alarm_analyst_card_without_candidates_subsection() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-8",
        message_id="assistant-8",
        employee_id="fault",
        report_markdown=(
            "🔴 数据库锁异常 — 完整故障分析报告\n"
            "## 根因分析结论\n"
            "- 根因：MySQL 资源 3094 存在锁等待放大。\n"
            "## 处置建议\n"
            "- P0：终止异常慢 SQL 会话。\n"
        ),
        process_blocks=[],
    )

    assert card.root_cause.candidates == []


def test_extract_root_cause_candidates_tolerates_messy_table() -> None:
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        _extract_root_cause_candidates,
    )

    # Reordered columns, a row with no reason, and a separator row.
    candidates = _extract_root_cause_candidates(
        "### 候选根因\n"
        "| 候选根因 | 置信度 | 排名 |\n"
        "|---|---|---|\n"
        "| 仅有根因列 | | 1 |\n"
        "| | 50% | 2 |\n"
        "| 第三条 | 30% | 3 |\n"
    )

    assert [item.reason for item in candidates] == ["仅有根因列", "第三条"]
    assert candidates[0].rank == 1
    assert candidates[0].confidence == ""
    assert candidates[1].rank == 3
    assert candidates[1].confidence == "30%"


def test_extract_topology_payload_flattens_tree_series() -> None:
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        _extract_topology_payload,
    )

    process_blocks = [
        {
            "kind": "tool",
            "toolName": "cmdb_topology",
            "outputContent": (
                "{\"series\":[{\"type\":\"tree\",\"orient\":\"LR\","
                "\"data\":[{\"name\":\"天翼智观\",\"children\":["
                "{\"name\":\"k3s-SYM01\",\"children\":["
                "{\"name\":\"天翼智观部署虚机\"}]}]}]}]}"
            ),
        }
    ]

    nodes, edges = _extract_topology_payload(process_blocks)

    names = {node["name"] for node in nodes}
    assert names == {"天翼智观", "k3s-SYM01", "天翼智观部署虚机"}
    assert len(edges) == 2
    root_id = next(node["id"] for node in nodes if node["name"] == "天翼智观")
    mid_id = next(node["id"] for node in nodes if node["name"] == "k3s-SYM01")
    assert {"source": root_id, "target": mid_id} in edges


def test_extract_topology_payload_still_supports_graph_series() -> None:
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        _extract_topology_payload,
    )

    process_blocks = [
        {
            "kind": "tool",
            "toolName": "cmdb_topology",
            "outputContent": (
                "{\"series\":[{\"type\":\"graph\","
                "\"data\":[{\"id\":\"a\",\"name\":\"A\"},{\"id\":\"b\",\"name\":\"B\"}],"
                "\"links\":[{\"source\":\"a\",\"target\":\"b\"}]}]}"
            ),
        }
    ]

    nodes, edges = _extract_topology_payload(process_blocks)

    assert nodes == [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}]
    assert edges == [{"source": "a", "target": "b"}]


def test_alarm_topology_uses_first_layer_and_lldp_without_report_chart() -> None:
    port = {"_id": "p1", "ci_type": "port", "name": "GE4/0/2",
            "manage_ip": "192.0.2.1", "snmp_if_name": "GE4/0/2"}
    lldp = {"_id": "l1", "ci_type": "link", "local_ip": "192.0.2.1",
            "remote_ip": "192.0.2.2", "snmp_lldp_local_port": "GE4/0/2",
            "snmp_lldp_remote_port": "GE0/0/1"}
    blocks = [
        {"toolName": "cmdb-query__getCiInstance", "outputContent": json.dumps(
            {"ci": {"_id": "d1", "ci_type": "networkdevice",
                    "name": "Hj-S7706-1", "manage_ip": "192.0.2.1"}},
        )},
        {"toolName": "cmdb-query__getCiRelations",
         "inputContent": '{"root_id":"d1","level":3}',
         "outputContent": '{"result": []}' + json.dumps(
            {"first_layer_lookup": {"root_id": "d1", "level": 1, "status": "ok",
                                    "response": {"result": [port]}}},
        )},
        {"toolName": "cmdb-query__searchCiInstances", "outputContent": json.dumps(
            [{"type": "text", "text": json.dumps({"result": [lldp]})}],
        )},
        {"toolName": "cmdb-query__getCiRelations",
         "inputContent": '{"root_id":"d1","level":2}',
         "outputContent": '{"result":[{"_id":"unconfirmed-direct-edge"}]}'},
    ]
    topology = build_alarm_analyst_topology("", blocks, root_id="d1")

    assert {"id": "d1", "name": "Hj-S7706-1"} in topology.nodes
    assert {"source": "d1", "target": "p1", "name": "设备端口"} in topology.edges
    assert {"source": "p1", "target": "192.0.2.2/GE0/0/1",
            "name": "LLDP 直连"} in topology.edges
    assert all(node["id"] != "unconfirmed-direct-edge" for node in topology.nodes)


def test_build_alarm_analyst_card_extracts_staged_recommendations() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-1",
        message_id="assistant-1",
        employee_id="fault",
        report_markdown=(
            "🔴 端口 LinkDown — 完整故障分析报告\n"
            "## 根因分析结论\n"
            "- 根因：核心链路光模块故障（CI ID 3094）。\n"
            "## 影响范围\n"
            "- 受影响资源：3094\n"
            "## 处置建议\n"
            "### 🚑 紧急预案（止血，立即执行）\n"
            "1. 将受影响用户切换至备用链路恢复访问（需人工确认审批后执行）\n"
            "### 🔧 根因处置（修复，可择机安排）\n"
            "1. 更换故障光模块，安排业务低峰窗口\n"
            "2. 观察告警是否收敛\n"
        ),
        process_blocks=[],
    )

    stages = [item.stage for item in card.recommendations]
    assert stages == ["emergency", "repair", "repair"]
    assert card.recommendations[0].priority == "p0"
    assert "备用链路" in card.recommendations[0].description


def test_extract_recommendations_without_subsections_keeps_stage_none() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-1",
        message_id="assistant-1",
        employee_id="fault",
        report_markdown=(
            "🔴 单用户光猫故障 — 完整故障分析报告\n"
            "## 根因分析结论\n"
            "- 根因：用户光猫光模块老化（CI ID 12）。\n"
            "## 影响范围\n"
            "- 仅该用户\n"
            "## 处置建议\n"
            "- 上门更换光猫，常规工单排期\n"
        ),
        process_blocks=[],
    )

    assert card.recommendations
    assert all(item.stage is None for item in card.recommendations)


def test_extract_display_fields_includes_emergency_plan_row() -> None:
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        extract_display_fields,
    )

    display = extract_display_fields(
        {
            "rawReportMarkdown": (
                "## 告警分析报告：端口 LinkDown\n"
                "## 📊 总结\n"
                "- 置信度：86%\n"
                "- 故障性质：核心链路光模块故障\n"
                "- 影响范围：A 片区 3 栋楼\n"
                "- 紧急预案：先将受影响用户切换至备用链路恢复访问\n"
                "- 优先动作：切换备用链路止血后更换光模块\n"
            ),
            "summary": {},
            "rootCause": {},
        }
    )

    assert display["emergencyPlan"] == "先将受影响用户切换至备用链路恢复访问"


def test_alarm_analyst_card_ignores_progress_chatter_as_impact_scope() -> None:
    card = build_alarm_analyst_card(
        chat_id="chat-progress",
        message_id="assistant-progress",
        employee_id="fault",
        report_markdown=(
            "## 告警分析报告：网卡带宽利用率过高\n"
            "## 影响范围\n"
            "报告推送成功！现在我来汇总完整的分析结论。\n"
            "## 处置建议\n"
            "- P1：核对网卡流量和 QoS 策略。\n"
        ),
        process_blocks=[],
    )

    assert card.impact.blast_radius_text is None
    assert not card.impact.affected_applications
    assert not card.impact.affected_resources
    assert not any(item.title == "影响范围" for item in card.evidence)


def test_extract_display_fields_ignores_progress_chatter_impact_scope() -> None:
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        extract_display_fields,
    )

    display = extract_display_fields(
        {
            "rawReportMarkdown": (
                "## 告警分析报告：网卡带宽利用率过高\n"
                "## 📊 总结\n"
                "- 影响范围：报告推送成功！现在我来汇总完整的分析结论。\n"
            ),
            "summary": {},
            "rootCause": {},
        }
    )

    assert "impactScope" not in display


    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        extract_display_fields,
    )

    display = extract_display_fields(
        {
            "rawReportMarkdown": "## 告警分析报告：端口 LinkDown\n",
            "summary": {},
            "rootCause": {},
            "recommendations": [
                {"title": "建议 1", "description": "🚑 切换至备用链路"},
                {"title": "建议 2", "description": "更换故障光模块"},
                {"title": "建议 3", "description": ""},
            ],
        }
    )

    assert display["disposalSuggestions"] == [
        "1. 🚑 切换至备用链路",
        "2. 更换故障光模块",
        "3. 建议 3",
    ]


def test_extract_display_fields_omits_empty_disposal_suggestions() -> None:
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        extract_display_fields,
    )

    display = extract_display_fields(
        {
            "rawReportMarkdown": "## 告警分析报告：端口 LinkDown\n",
            "summary": {},
            "rootCause": {},
        }
    )

    assert "disposalSuggestions" not in display


def test_recommendation_fences_are_dedented_after_removing_the_list_marker():
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        _extract_recommendations,
    )

    recommendations = _extract_recommendations(
        "10. 人工执行，先核对目标。\n\n"
        "    ```bash\n"
        "    kubectl get pods\n"
        "    ```\n"
    )
    assert len(recommendations) == 1
    assert "\n```bash\nkubectl get pods\n```" in recommendations[0].description


def test_fence_with_an_info_string_does_not_close_a_command_block():
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        _extract_recommendations,
    )

    recommendations = _extract_recommendations(
        "1. 人工查看示例。\n\n"
        "```text\n"
        "```bash\n"
        "1. 这是代码内容，不是新建议\n"
        "```\n\n"
        "2. 人工核对恢复状态。\n"
    )
    assert len(recommendations) == 2
    assert "1. 这是代码内容" in recommendations[0].description


def test_indented_subheadings_remain_with_their_manual_recommendation():
    from qwenpaw.extensions.api.alarm_analyst_card_service import (
        _extract_recommendations,
    )

    recommendations = _extract_recommendations(
        "1. 人工核对环境。\n\n"
        "   ### 参数准备\n\n"
        "   ```bash\n   kubectl get pods\n   ```\n\n"
        "2. 人工核对恢复状态。\n"
    )
    assert len(recommendations) == 2
    assert "### 参数准备" in recommendations[0].description
    assert "\n```bash\nkubectl get pods\n```" in recommendations[0].description
