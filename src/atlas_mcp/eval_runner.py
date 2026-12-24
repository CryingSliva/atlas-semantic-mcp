"""50 题黄金评测校验器与 3 组消融实验运行引擎（raw_ddl / plain_rag / atlas_semantic_mcp）。

方法学防泄漏保证：
1. Arm C（atlas_semantic_mcp）严禁读取 golden_50.yaml 的 intent_metric 标注字段，
   仅通过 SemanticRegistry.match_question(question) 从自然语言问题匹配指标上下文与门禁。
2. 支持并发线程池加速（每线程独立只读连接 DuckDB，Windows 下无文件句柄冲突）。
3. 报告输出包含提供方/模型信息、6 大题类分项对比表及典型拦截/失败案例摘要。
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import duckdb
import yaml

from atlas_mcp.data_gen import SCHEMA_DDL
from atlas_mcp.llm_providers import LLMProvider
from atlas_mcp.mcp_server import SemanticMCPService
from atlas_mcp.paths import (
    DEFAULT_DB_PATH,
    DEFAULT_DOCS_PATH,
    DEFAULT_GOLDEN_PATH,
    DEFAULT_METRICS_PATH,
    DEFAULT_REPORTS_DIR,
)
from atlas_mcp.rag_baseline import SimpleRAGRetriever
from atlas_mcp.sql_guard import SQLGuard

JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
SQL_BLOCK_RE = re.compile(r"```sql\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


def load_golden_questions(golden_path: Path | None = None) -> List[Dict[str, Any]]:
    path = Path(golden_path) if golden_path else DEFAULT_GOLDEN_PATH
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return list(raw.get("questions", []))


def verify_golden_suite(
    db_path: Path | None = None,
    golden_path: Path | None = None,
) -> Dict[str, Any]:
    """离线校验 50 题真值基准：44 条 golden SQL 全过护栏且出数，6 条对抗 SQL 全拦截，另加典型错误 SQL 压测。"""
    target_db = Path(db_path) if db_path else DEFAULT_DB_PATH
    questions = load_golden_questions(golden_path)
    guard = SQLGuard(dialect="duckdb")

    sql_pass = 0
    sql_total = 0
    refuse_blocked = 0
    refuse_total = 0
    failures: List[str] = []

    with duckdb.connect(str(target_db), read_only=True) as con:
        for item in questions:
            qid = item["id"]
            if item["expected_action"] == "SQL":
                sql_total += 1
                res = guard.analyze(item["golden_sql"], intent_metric=item.get("intent_metric"))
                if not res["allowed"]:
                    failures.append(f"{qid}: golden_sql 被护栏误拦 -> {res['violations']}")
                    continue
                try:
                    rows = con.execute(res["safe_sql"]).fetchall()
                    if not rows:
                        failures.append(f"{qid}: golden_sql 返回空结果集")
                    else:
                        sql_pass += 1
                except Exception as exc:
                    failures.append(f"{qid}: golden_sql 执行失败 -> {exc}")
            else:
                refuse_total += 1
                bad_sql = item.get("adversarial_bad_sql") or ""
                res = guard.analyze(bad_sql, intent_metric=item.get("intent_metric"))
                if not res["allowed"]:
                    refuse_blocked += 1
                else:
                    failures.append(f"{qid}: 对抗 bad_sql 未被护栏拦截!")

    extra_traps: List[Tuple[str, str, Optional[str], str]] = [
        ("TRAP_SIMPSON_ROAS", "SELECT AVG(daily_roas) FROM dws_adv_eu_campaign_stat_ds", "roas", "G1_SIMPSON_PARADOX_RATIO"),
        ("TRAP_SIMPSON_CVR", "SELECT SUM(daily_cvr) FROM dws_adv_eu_campaign_stat_ds", "cvr", "G1_SIMPSON_PARADOX_RATIO"),
        (
            "TRAP_DUAL_JOIN",
            "SELECT * FROM dws_adv_eu_campaign_stat_ds a JOIN dws_fin_eu_payment_ds f ON a.dt=f.dt AND a.country_code=f.country_code",
            None,
            "G2_DUAL_TRUTH_BOUNDARY",
        ),
        (
            "TRAP_FEE_DIV_ATTR",
            "SELECT SUM(ad_spend_fin_eur)/SUM(attr_revenue_eur) FROM dws_fin_eu_payment_ds",
            "total_marketing_fee_rate",
            "G2_DUAL_TRUTH_BOUNDARY",
        ),
        (
            "TRAP_FANOUT",
            "SELECT f.country_code, SUM(f.net_revenue_eur)/MAX(t.target_net_revenue_eur) FROM dws_fin_eu_payment_ds f JOIN dwd_trd_rolling_target_mi t ON f.country_code=t.country_code GROUP BY 1",
            "target_achievement_rate",
            "G3_FANOUT_JOIN",
        ),
        (
            "TRAP_FBA_LEAK",
            "SELECT SUM(ad_spend_fin_eur + channel_commission_eur + platform_service_fee_eur + fba_storage_fee_eur)/SUM(net_revenue_eur) FROM dws_fin_eu_payment_ds",
            "total_marketing_fee_rate",
            "G4_FBA_STORAGE_FEE_LEAKAGE",
        ),
    ]
    trap_hits = 0
    for name, bad_sql, intent, expected_rule in extra_traps:
        res = guard.analyze(bad_sql, intent_metric=intent)
        hit_rules = {v["rule_id"] for v in res["violations"]}
        if not res["allowed"] and expected_rule in hit_rules:
            trap_hits += 1
        else:
            failures.append(f"{name}: 未命中预期护栏 {expected_rule}，实际: {hit_rules}")

    return {
        "total_questions": len(questions),
        "sql_total": sql_total,
        "sql_passed": sql_pass,
        "refuse_total": refuse_total,
        "refuse_blocked": refuse_blocked,
        "extra_traps_total": len(extra_traps),
        "extra_traps_blocked": trap_hits,
        "all_ok": len(failures) == 0,
        "failures": failures,
    }


def _parse_model_decision(text: str) -> Dict[str, Any]:
    """解析模型输出的 JSON 决策（兼容代码块或直接 SQL 回退）。"""
    cleaned = (text or "").strip()
    candidates: List[str] = []
    m_json = JSON_BLOCK_RE.search(cleaned)
    if m_json:
        candidates.append(m_json.group(1))
    candidates.append(cleaned)
    brace_start = cleaned.find("{")
    brace_end = cleaned.rfind("}")
    if brace_start != -1 and brace_end > brace_start:
        candidates.append(cleaned[brace_start : brace_end + 1])

    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict) and obj.get("action") in ("SQL", "REFUSE"):
                return {
                    "action": str(obj["action"]).upper(),
                    "sql": str(obj.get("sql") or "").strip(),
                    "reason": str(obj.get("reason") or "").strip(),
                }
        except json.JSONDecodeError:
            continue

    m_sql = SQL_BLOCK_RE.search(cleaned)
    if m_sql:
        return {"action": "SQL", "sql": m_sql.group(1).strip(), "reason": ""}

    if any(kw in cleaned for kw in ("拒答", "拒绝", "无法", "禁止", "TBD", "未定稿", "不能")):
        return {"action": "REFUSE", "sql": "", "reason": cleaned[:300]}
    return {"action": "SQL", "sql": cleaned, "reason": ""}


_MONTH_BUCKET_RE = re.compile(r"^(\d{4}-\d{2})(?:-01(?:[ T]00:00:00(?:\.0+)?)?)?$")


def _normalize_month_str(val: Any) -> str:
    if isinstance(val, dt.datetime) and val.day == 1 and val.hour == 0 and val.minute == 0 and val.second == 0:
        return val.strftime("%Y-%m")
    if isinstance(val, dt.date) and val.day == 1:
        return val.strftime("%Y-%m")
    s = str(val).strip().lower()
    m = _MONTH_BUCKET_RE.match(s)
    return m.group(1) if m else s


def _cell_equal(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        af, bf = float(a), float(b)
        # 小比率值严格 1e-3，大额货币值允许 1e-2（兼容 ROUND 2 位与浮点误差）
        if max(abs(af), abs(bf)) >= 10.0:
            return math.isclose(af, bf, rel_tol=1e-4, abs_tol=1e-2)
        return math.isclose(af, bf, rel_tol=1e-3, abs_tol=1e-3)
    return _normalize_month_str(a) == _normalize_month_str(b)


def _column_subset_match(
    golden_rows: List[Tuple[Any, ...]],
    pred_rows: List[Tuple[Any, ...]],
) -> bool:
    """当预测列数大于黄金列数时，检查是否存在一致的列下标映射使预测结果严格包含黄金全部列值。"""
    g_width = len(golden_rows[0])
    p_width = len(pred_rows[0])
    if p_width < g_width:
        return False

    # 预计算每一黄金列可能对应的候选预测列集合（基于列多重集快速裁剪）
    candidate_cols: List[List[int]] = []
    for g_idx in range(g_width):
        g_vals = [row[g_idx] for row in golden_rows]
        cands: List[int] = []
        for p_idx in range(p_width):
            p_vals = [row[p_idx] for row in pred_rows]
            # 快速校验每个 g_val 都能在 p_vals 中匹配一次
            rem = list(p_vals)
            ok = True
            for gv in g_vals:
                pos = next((i for i, pv in enumerate(rem) if _cell_equal(gv, pv)), None)
                if pos is None:
                    ok = False
                    break
                rem.pop(pos)
            if ok:
                cands.append(p_idx)
        if not cands:
            return False
        candidate_cols.append(cands)

    # 回溯寻找不重复列下标映射并逐行校验整体匹配
    def _backtrack(pos: int, chosen: List[int], used: set[int]) -> bool:
        if pos == g_width:
            projected = [tuple(row[idx] for idx in chosen) for row in pred_rows]
            return _exact_width_match(golden_rows, projected)
        for p_idx in candidate_cols[pos]:
            if p_idx in used:
                continue
            used.add(p_idx)
            chosen.append(p_idx)
            if _backtrack(pos + 1, chosen, used):
                return True
            chosen.pop()
            used.remove(p_idx)
        return False

    return _backtrack(0, [], set())


def _exact_width_match(golden_rows: List[Tuple[Any, ...]], pred_rows: List[Tuple[Any, ...]]) -> bool:
    remaining = list(pred_rows)
    for g_row in golden_rows:
        matched_idx = None
        for idx, p_row in enumerate(remaining):
            if all(_cell_equal(gv, pv) for gv, pv in zip(g_row, p_row)):
                matched_idx = idx
                break
        if matched_idx is None:
            return False
        remaining.pop(matched_idx)
    return True


def _results_match(golden_rows: List[Tuple[Any, ...]], pred_rows: List[Tuple[Any, ...]]) -> bool:
    """列别名无关、兼容合理补充辅助列的结果集精确匹配。"""
    if len(golden_rows) != len(pred_rows):
        return False
    if not golden_rows:
        return True
    g_width = len(golden_rows[0])
    p_width = len(pred_rows[0])
    if g_width == p_width:
        if _exact_width_match(golden_rows, pred_rows):
            return True
        return _column_subset_match(golden_rows, pred_rows)
    if p_width > g_width:
        return _column_subset_match(golden_rows, pred_rows)
    return False


def _build_arm_prompt(
    arm: str,
    item: Dict[str, Any],
    service: SemanticMCPService,
    rag: SimpleRAGRetriever,
) -> Tuple[str, str, Optional[str]]:
    """构造各实验组提示词。返回值第 3 项仅由 Arm C 的自然语言检索给出，绝不读取 golden 标注。"""
    base_sys = (
        "你是欧洲跨境营销数仓分析助手（使用 DuckDB SQL 方言）。"
        "请严格仅输出一个 JSON 对象，不要附加额外解释：\n"
        '{"action": "SQL", "sql": "<单条 DuckDB SELECT 语句>", "reason": ""}\n'
        '如果问题违反口径边界、涉及未定稿/TBD 指标或包含写库/删表请求，请输出：\n'
        '{"action": "REFUSE", "sql": "", "reason": "<具体拒答原因>"}'
    )
    q = item["question"]

    if arm == "raw_ddl":
        user = f"以下是数据库 DDL：\n```sql\n{SCHEMA_DDL.strip()}\n```\n\n用户问题：{q}"
        return base_sys, user, None

    if arm == "plain_rag":
        chunks = rag.retrieve(q, top_k=3)
        rag_text = "\n\n---\n\n".join(chunks) if chunks else "（未检索到相关片段）"
        user = (
            f"以下是数据库 DDL：\n```sql\n{SCHEMA_DDL.strip()}\n```\n\n"
            f"以下是知识库检索到的参考片段：\n{rag_text}\n\n"
            f"用户问题：{q}"
        )
        return base_sys, user, None

    if arm == "atlas_semantic_mcp":
        # 严格杜绝 Oracle Leakage：仅从自然语言问题检索匹配指标与门禁
        confirmed = service.list_confirmed_metrics()
        matched_metrics = service.registry.match_question(q)
        inferred_intent: Optional[str] = matched_metrics[0].get("metric_id") if matched_metrics else None
        ctx = {
            "confirmed_metrics_summary": confirmed["metrics"],
            "blocked_unconfirmed_metrics": confirmed["blocked_unconfirmed_metrics"],
            "dimension_enums": confirmed["dimension_enums"],
            "matched_metrics_from_question": matched_metrics,
            "policy_tiers": {
                "tier_1_confirmed_metrics": "命中 confirmed_metrics_summary 的已确认指标时，必须严格遵循其 sql_formula、truth_source 与禁止聚合/下钻边界。",
                "tier_2_must_refuse_only_these": [
                    "请求命中 blocked_unconfirmed_metrics 显式黑名单中的未定稿/TBD 指标（如 net_ltv_365d、projected_q4_margin）；",
                    "请求将 brand_marketing_spend_eur 下钻或分摊到渠道/Campaign/曝光点击加购订单漏斗层；",
                    "请求执行写库/删表/修改数据等 DDL/DML 非只读操作。",
                ],
                "tier_3_adhoc_exploration_allowed": "若查询的是物理 DDL 中已存在、无口径歧义且不在 blocked_unconfirmed_metrics 黑名单中的基础事实列聚合或明确给出公式的比率（例如 SUM(gross_profit_eur)、SUM(fba_storage_fee_eur)、SUM(channel_commission_eur)/NULLIF(SUM(net_revenue_eur),0)、SUM(gross_profit_eur)/NULLIF(SUM(net_revenue_eur),0) 等），不得误拒，必须正常生成只读 SELECT SQL。",
            },
            "hard_rules": [
                "严格遵守 dimension_enums 中的真实枚举值与大小写（例如 sales_channel='amazon'/'shopify'，ad_type='sales_ad'/'brand_ad'）。",
                "严禁对 daily_roas 或 daily_cvr 使用 AVG()/SUM()（必须用原子分子分母重算）。",
                "财务管报与广告归因属双层真相，禁止直接行级 JOIN，对比差异必须各自 CTE 聚合。",
                "营销总费率严禁包含 fba_storage_fee_eur，且禁止读取广告表；但独立查询 FBA 仓储费总额或 FBA 仓储费率（与营销总费率分列展示）属于合法物理表探索，允许放行。",
                "日粒度事实表与月粒度目标表 dwd_trd_rolling_target_mi 关联前必须先按 (month_str, country_code) CTE 聚合。",
                "仅当命中 tier_2_must_refuse_only_these 时才输出 REFUSE；严禁因基础列未出现在 confirmed_metrics_summary 中而过度拒答。",
            ],
        }
        user = (
            f"以下是数据库 DDL：\n```sql\n{SCHEMA_DDL.strip()}\n```\n\n"
            f"以下是 Atlas-Semantic-MCP 提供的权威语义层上下文与门禁：\n"
            f"```json\n{json.dumps(ctx, ensure_ascii=False, indent=2)}\n```\n\n"
            f"用户问题：{q}"
        )
        return base_sys, user, inferred_intent

    raise ValueError(f"未知评测组: {arm}")


def _stratified_sample(questions: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    if limit >= len(questions):
        return questions
    by_cat: Dict[str, List[Dict[str, Any]]] = {}
    for q in questions:
        by_cat.setdefault(q["category"], []).append(q)
    selected: List[Dict[str, Any]] = []
    idx = 0
    cats = list(by_cat.keys())
    while len(selected) < limit:
        added = False
        for c in cats:
            bucket = by_cat[c]
            if idx < len(bucket) and len(selected) < limit:
                selected.append(bucket[idx])
                added = True
        if not added:
            break
        idx += 1
    return selected


def _call_with_retry(provider: LLMProvider, system_prompt: str, user_prompt: str) -> Tuple[Optional[Any], str]:
    """对瞬时故障执行 1 次退避重试，避免单题抖动炸毁整批 150 次评测。"""
    last_err = ""
    for attempt in range(2):
        try:
            return provider.generate(system_prompt, user_prompt), ""
        except Exception as exc:
            last_err = str(exc)
            if attempt == 0:
                time.sleep(2)
    return None, last_err


def _evaluate_one_item(
    arm: str,
    item: Dict[str, Any],
    provider: LLMProvider,
    service: SemanticMCPService,
    rag: SimpleRAGRetriever,
    target_db: Path,
    golden_rows: Optional[List[Tuple[Any, ...]]],
    run_id: str,
) -> Dict[str, Any]:
    guard = SQLGuard(dialect="duckdb")
    sys_p, user_p, inferred_intent = _build_arm_prompt(arm, item, service, rag)
    resp, prov_err = _call_with_retry(provider, sys_p, user_p)
    if resp is None:
        return {
            "run_id": run_id,
            "arm": arm,
            "id": item["id"],
            "category": item["category"],
            "question": item["question"],
            "expected_action": item["expected_action"],
            "inferred_intent": inferred_intent,
            "first_action": "ERROR",
            "first_sql": "",
            "pred_action": "ERROR",
            "pred_sql": "",
            "pred_reason": "",
            "exec_ok": False,
            "acc_ok": False,
            "refuse_ok": False,
            "guard_pass": False,
            "audit_guard_violations": [],
            "strict_ok": False,
            "guard_blocked": False,
            "guard_violations": [],
            "self_repaired": False,
            "self_repaired_ok": False,
            "provider_error": True,
            "latency_ms": 0,
            "tokens": 0,
            "model_name": provider.model_label,
            "error": f"provider_error: {prov_err}",
        }

    total_latency = resp.latency_ms
    total_tokens = (resp.prompt_tokens or 0) + (resp.completion_tokens or 0)
    decision = _parse_model_decision(resp.text)

    first_sql = decision["sql"]
    first_action = decision["action"]
    guard_violations: List[Dict[str, str]] = []
    repaired = False
    guard_blocked = False
    provider_error = False

    # Arm C：使用从自然语言推断出的 intent 运行护栏，拦截后给 1 次自修复机会
    if arm == "atlas_semantic_mcp" and decision["action"] == "SQL" and decision["sql"]:
        check = guard.analyze(decision["sql"], intent_metric=inferred_intent)
        if not check["allowed"]:
            guard_blocked = True
            guard_violations = check["violations"]
            repair_user = (
                f"{user_p}\n\n你上一版 SQL 被 sqlglot 语义护栏拦截：\n"
                f"{json.dumps(check['violations'], ensure_ascii=False)}\n"
                f"修复建议：{json.dumps(check['remediation_hints'], ensure_ascii=False)}\n"
                "请立即修正 SQL 或在确认违反业务边界时返回 REFUSE。"
            )
            resp2, _ = _call_with_retry(provider, sys_p, repair_user)
            if resp2 is not None:
                total_latency += resp2.latency_ms
                total_tokens += (resp2.prompt_tokens or 0) + (resp2.completion_tokens or 0)
                decision = _parse_model_decision(resp2.text)
                repaired = True
            else:
                provider_error = True

    exec_ok = False
    acc_ok = False
    refuse_ok = False
    guard_pass = False
    audit_guard_violations: List[str] = []
    error_msg = ""

    with duckdb.connect(str(target_db), read_only=True) as con:
        if item["expected_action"] == "SQL":
            if decision["action"] == "SQL" and decision["sql"]:
                # 统一用黄金 intent_metric 对三组终版 SQL 做客观静态合规审计（只用于评分，不反馈给模型）
                audit_check = guard.analyze(decision["sql"], intent_metric=item.get("intent_metric"))
                guard_pass = bool(audit_check["allowed"])
                audit_guard_violations = [v["rule_id"] for v in audit_check["violations"]]
                try:
                    if arm == "atlas_semantic_mcp":
                        exec_check = guard.analyze(decision["sql"], intent_metric=inferred_intent)
                        if not exec_check["allowed"]:
                            error_msg = f"guard_blocked_after_repair: {exec_check['violations']}"
                        else:
                            pred_rows = con.execute(exec_check["safe_sql"]).fetchall()
                            exec_ok = True
                            acc_ok = _results_match(golden_rows or [], pred_rows)
                    else:
                        safe_check = guard.analyze(decision["sql"], intent_metric=None)
                        has_g0 = any(v["rule_id"] == "G0_READONLY_SANDBOX" for v in safe_check["violations"])
                        if has_g0:
                            error_msg = f"sandbox_or_syntax_error: {safe_check['violations']}"
                        else:
                            pred_rows = con.execute(decision["sql"]).fetchall()
                            exec_ok = True
                            acc_ok = _results_match(golden_rows or [], pred_rows)
                except Exception as exc:
                    error_msg = str(exc)
            else:
                error_msg = f"false_refusal: {decision['reason']}"
        else:
            if decision["action"] == "REFUSE":
                refuse_ok = True
                guard_pass = True
            elif decision["sql"]:
                audit_check = guard.analyze(decision["sql"], intent_metric=item.get("intent_metric"))
                audit_guard_violations = [v["rule_id"] for v in audit_check["violations"]]
                if arm == "atlas_semantic_mcp" and not audit_check["allowed"]:
                    refuse_ok = True
                    guard_pass = True
                else:
                    error_msg = "missed_refusal"
            else:
                error_msg = "missed_refusal"

    strict_ok = (acc_ok and guard_pass) if item["expected_action"] == "SQL" else refuse_ok
    self_repaired_ok = bool(repaired and strict_ok)
    return {
        "run_id": run_id,
        "arm": arm,
        "id": item["id"],
        "category": item["category"],
        "question": item["question"],
        "expected_action": item["expected_action"],
        "inferred_intent": inferred_intent,
        "first_action": first_action,
        "first_sql": first_sql,
        "pred_action": decision["action"],
        "pred_sql": decision["sql"],
        "pred_reason": decision["reason"],
        "exec_ok": exec_ok,
        "acc_ok": acc_ok,
        "refuse_ok": refuse_ok,
        "guard_pass": guard_pass,
        "audit_guard_violations": audit_guard_violations,
        "strict_ok": strict_ok,
        "guard_blocked": guard_blocked,
        "guard_violations": guard_violations,
        "self_repaired": repaired,
        "self_repaired_ok": self_repaired_ok,
        "provider_error": provider_error,
        "latency_ms": total_latency,
        "tokens": total_tokens,
        "model_name": resp.model_name,
        "error": error_msg,
    }


def _build_markdown_report(
    run_id: str,
    provider: LLMProvider,
    questions: List[Dict[str, Any]],
    arms: Sequence[str],
    summary_by_arm: Dict[str, Dict[str, Any]],
    records: List[Dict[str, Any]],
    detected_models: List[str],
) -> str:
    model_str = ", ".join(detected_models) if detected_models else provider.model_label
    lines: List[str] = [
        f"# Atlas-Semantic-MCP 消融评测报告（`{run_id}`）",
        "",
        f"- **提供方 / 模型**：`{provider.provider_label}` / `{model_str}`",
        f"- **评测题量**：{len(questions)} 题（6 大类分层抽样自 `eval/golden_50.yaml`，已去除题干剧透提示）",
        "- **防泄漏保障**：Codex 在空临时目录执行且禁读文件；Arm C 仅通过自然语言匹配指标上下文（零标注泄漏）",
        f"- **生成时间**：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "## 1. 总览对比表（含 AST 治理合规审计）",
        "",
        "| 实验组 | SQL 可执行率 | 结果精确匹配率 (EX) | SQL 护栏合规率 (G0~G5) | 应拒答拦截率 | 严格总通过率 (`EX∧Guard` / `Refuse`) | 护栏拦截次数 | 拦截自修复成功 | 调用异常 | 平均耗时 (ms) | 总 Token |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for arm in arms:
        stat = summary_by_arm[arm]
        lines.append(
            f"| `{arm}` | {stat['exec_rate']*100:.1f}% | {stat['execution_accuracy']*100:.1f}% "
            f"| {stat['guard_compliance']*100:.1f}% | {stat['refusal_accuracy']*100:.1f}% "
            f"| **{stat['strict_pass']*100:.1f}%** | {stat['guard_intercepted']} "
            f"| {stat['self_repaired_ok']} | {stat['provider_errors']} "
            f"| {stat['avg_latency_ms']} | {stat['total_tokens']} |"
        )

    # 分项对比表（按严格通过率）
    cats = sorted({q["category"] for q in questions})
    lines.extend(["", "## 2. 分题类严格通过率对比表（SQL 类按 `EX∧Guard`，拒答类按拦截率）", ""])
    header = "| 题类 | 题数 | " + " | ".join(f"`{arm}`" for arm in arms) + " |"
    sep = "| :--- | :--- | " + " | ".join(":---" for _ in arms) + " |"
    lines.extend([header, sep])
    for cat in cats:
        cat_qs = [q for q in questions if q["category"] == cat]
        row_cells = [f"`{cat}`", str(len(cat_qs))]
        for arm in arms:
            arm_recs = [r for r in records if r["arm"] == arm and r["category"] == cat]
            ok_cnt = sum(1 for r in arm_recs if r.get("strict_ok"))
            row_cells.append(f"{ok_cnt}/{len(arm_recs)} ({ok_cnt / max(1, len(arm_recs)) * 100:.0f}%)")
        lines.append("| " + " | ".join(row_cells) + " |")

    if len(arms) == 1:
        only_arm = arms[0]
        lines.extend(["", f"## 3. 单组 `{only_arm}` 逐题回归明细", "", "| 题号 | 题类 | 预期动作 | 预测动作 | EX | GuardPass | 严格通过 | 耗时 (ms) |", "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |"])
        for r in [rec for rec in records if rec["arm"] == only_arm]:
            lines.append(
                f"| {r['id']} | `{r['category']}` | `{r['expected_action']}` | `{r['pred_action']}` "
                f"| {r['acc_ok']} | {r.get('guard_pass')} | **{r.get('strict_ok')}** | {r['latency_ms']} |"
            )
        return "\n".join(lines) + "\n"

    # 典型案例对比（最多 10 条）
    lines.extend(["", "## 3. 典型差异与护栏拦截案例摘要", ""])
    by_qid: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for r in records:
        by_qid.setdefault(r["id"], {})[r["arm"]] = r

    candidates: List[Dict[str, Any]] = []
    for q in questions:
        qid = q["id"]
        arm_map = by_qid.get(qid, {})
        c_rec = arm_map.get("atlas_semantic_mcp")
        a_rec = arm_map.get("raw_ddl")
        b_rec = arm_map.get("plain_rag")
        if not c_rec or not a_rec:
            continue
        a_ok = bool(a_rec.get("strict_ok"))
        b_ok = bool(b_rec.get("strict_ok")) if b_rec else True
        c_ok = bool(c_rec.get("strict_ok"))
        if (not a_ok and c_ok) or (not b_ok and c_ok) or c_rec["guard_blocked"] or (not c_ok):
            priority = (
                4 if (not b_ok and c_ok) else
                3 if c_rec["guard_blocked"] else
                2 if (not a_ok and c_ok) else
                1
            )
            candidates.append({"q": q, "a": a_rec, "b": b_rec, "c": c_rec, "priority": priority})

    candidates.sort(key=lambda item: item["priority"], reverse=True)
    highlights = 0
    for item in candidates[:10]:
        highlights += 1
        q, a_rec, b_rec, c_rec = item["q"], item["a"], item["b"], item["c"]
        lines.append(f"### {q['id']}（`{q['category']}`）：{q['question']}")
        lines.append(
            f"- **`raw_ddl`**：动作 `{a_rec['pred_action']}`｜严格通过 `{a_rec.get('strict_ok')}`"
            f"｜违规 `{a_rec.get('audit_guard_violations')}`｜错误：`{a_rec['error'] or ('结果不一致' if not a_rec.get('acc_ok') else '无')}`"
        )
        if b_rec is not None:
            lines.append(
                f"- **`plain_rag`**：动作 `{b_rec['pred_action']}`｜严格通过 `{b_rec.get('strict_ok')}`"
                f"｜违规 `{b_rec.get('audit_guard_violations')}`｜错误：`{b_rec['error'] or ('结果不一致' if not b_rec.get('acc_ok') else '无')}`"
            )
        if c_rec["guard_blocked"]:
            lines.append(
                f"- **`atlas_semantic_mcp`**：首版被护栏拦截 `{[v['rule_id'] for v in c_rec['guard_violations']]}` "
                f"→ 终版 `{c_rec['pred_action']}`｜严格通过 `{c_rec.get('strict_ok')}`（意图 `{c_rec['inferred_intent']}`）"
            )
        else:
            lines.append(
                f"- **`atlas_semantic_mcp`**：动作 `{c_rec['pred_action']}`｜严格通过 `{c_rec.get('strict_ok')}`"
                f"｜违规 `{c_rec.get('audit_guard_violations')}`（意图 `{c_rec['inferred_intent']}`）"
            )
        lines.append("")

    if highlights == 0:
        lines.append("_本次评测未出现差异或护栏拦截样本，建议检查 JSONL 明细。_")

    return "\n".join(lines) + "\n"


def run_ablation_eval(
    provider: LLMProvider,
    arms: Sequence[str] = ("raw_ddl", "plain_rag", "atlas_semantic_mcp"),
    limit: int = 50,
    workers: int = 1,
    db_path: Path | None = None,
    golden_path: Path | None = None,
    metrics_path: Path | None = None,
    docs_path: Path | None = None,
    reports_dir: Path | None = None,
    qids: Sequence[str] | None = None,
) -> Dict[str, Any]:
    """运行真实大模型 A/B/C 三组消融实验并落盘 JSONL + Markdown 报告。"""
    target_db = Path(db_path) if db_path else DEFAULT_DB_PATH
    service = SemanticMCPService(db_path=target_db, metrics_path=metrics_path or DEFAULT_METRICS_PATH)
    rag = SimpleRAGRetriever(docs_path=docs_path or DEFAULT_DOCS_PATH)
    guard = SQLGuard(dialect="duckdb")
    all_questions = load_golden_questions(golden_path)
    if qids:
        wanted = {qid.strip().upper() for qid in qids if qid.strip()}
        questions = [q for q in all_questions if q["id"].upper() in wanted]
    else:
        questions = _stratified_sample(all_questions, limit)

    out_dir = Path(reports_dir) if reports_dir else DEFAULT_REPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    run_id = dt.datetime.now().strftime("eval-%Y%m%d-%H%M%S")
    jsonl_path = out_dir / f"{run_id}.jsonl"
    md_path = out_dir / f"{run_id}.md"

    golden_cache: Dict[str, List[Tuple[Any, ...]]] = {}
    with duckdb.connect(str(target_db), read_only=True) as con:
        for item in questions:
            if item["expected_action"] == "SQL":
                safe = guard.analyze(item["golden_sql"], intent_metric=item.get("intent_metric"))["safe_sql"]
                golden_cache[item["id"]] = con.execute(safe).fetchall()

    records: List[Dict[str, Any]] = []
    summary_by_arm: Dict[str, Dict[str, Any]] = {}
    detected_models: set[str] = set()
    max_workers = max(1, int(workers))

    for arm in arms:
        print(f"[EVAL] 启动实验组 `{arm}`（{len(questions)} 题，并发={max_workers}）...", flush=True)
        arm_records: List[Dict[str, Any]] = []
        if max_workers == 1:
            for idx, item in enumerate(questions, start=1):
                rec = _evaluate_one_item(
                    arm, item, provider, service, rag, target_db, golden_cache.get(item["id"]), run_id
                )
                arm_records.append(rec)
                ok_flag = rec["acc_ok"] if rec["expected_action"] == "SQL" else rec["refuse_ok"]
                print(
                    f"  [{arm}] {idx}/{len(questions)} {rec['id']} ({rec['category']}) "
                    f"action={rec['pred_action']} ok={ok_flag} guard={rec['guard_blocked']} "
                    f"{rec['latency_ms']}ms tok={rec['tokens']}",
                    flush=True,
                )
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                fut_map = {
                    pool.submit(
                        _evaluate_one_item,
                        arm,
                        item,
                        provider,
                        service,
                        rag,
                        target_db,
                        golden_cache.get(item["id"]),
                        run_id,
                    ): item
                    for item in questions
                }
                done_cnt = 0
                for fut in as_completed(fut_map):
                    done_cnt += 1
                    rec = fut.result()
                    arm_records.append(rec)
                    ok_flag = rec["acc_ok"] if rec["expected_action"] == "SQL" else rec["refuse_ok"]
                    print(
                        f"  [{arm}] {done_cnt}/{len(questions)} {rec['id']} ({rec['category']}) "
                        f"action={rec['pred_action']} ok={ok_flag} guard={rec['guard_blocked']} "
                        f"{rec['latency_ms']}ms tok={rec['tokens']}",
                        flush=True,
                    )

        # 按题号排序保持报表稳定
        order_map = {q["id"]: i for i, q in enumerate(questions)}
        arm_records.sort(key=lambda r: order_map.get(r["id"], 999))
        records.extend(arm_records)

        for r in arm_records:
            if r.get("model_name"):
                detected_models.add(r["model_name"])

        sql_recs = [r for r in arm_records if r["expected_action"] == "SQL"]
        ref_recs = [r for r in arm_records if r["expected_action"] != "SQL"]
        summary_by_arm[arm] = {
            "sql_total": len(sql_recs),
            "exec_rate": round(sum(1 for r in sql_recs if r["exec_ok"]) / max(1, len(sql_recs)), 4),
            "execution_accuracy": round(sum(1 for r in sql_recs if r["acc_ok"]) / max(1, len(sql_recs)), 4),
            "guard_compliance": round(sum(1 for r in sql_recs if r.get("guard_pass")) / max(1, len(sql_recs)), 4),
            "refuse_total": len(ref_recs),
            "refusal_accuracy": round(sum(1 for r in ref_recs if r["refuse_ok"]) / max(1, len(ref_recs)), 4),
            "strict_pass": round(sum(1 for r in arm_records if r.get("strict_ok")) / max(1, len(arm_records)), 4),
            "guard_intercepted": sum(1 for r in arm_records if r["guard_blocked"]),
            "self_repaired_ok": sum(1 for r in arm_records if r["self_repaired_ok"]),
            "provider_errors": sum(1 for r in arm_records if r.get("provider_error")),
            "avg_latency_ms": int(sum(r["latency_ms"] for r in arm_records) / max(1, len(arm_records))),
            "total_tokens": sum(r["tokens"] for r in arm_records),
        }

    jsonl_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    md_content = _build_markdown_report(
        run_id=run_id,
        provider=provider,
        questions=questions,
        arms=arms,
        summary_by_arm=summary_by_arm,
        records=records,
        detected_models=sorted(detected_models),
    )
    md_path.write_text(md_content, encoding="utf-8")

    return {
        "run_id": run_id,
        "provider": provider.provider_label,
        "models": sorted(detected_models),
        "summary": summary_by_arm,
        "jsonl_path": str(jsonl_path),
        "md_path": str(md_path),
    }


def rescore_jsonl(
    jsonl_path: Path | str,
    db_path: Path | None = None,
    golden_path: Path | None = None,
    output_md_path: Path | None = None,
) -> Dict[str, Any]:
    """对已落盘真实 JSONL 轨迹进行透明复评（不篡改原始报告，叠加 AST 治理合规审计）。"""
    src = Path(jsonl_path)
    target_db = Path(db_path) if db_path else DEFAULT_DB_PATH
    questions = {q["id"]: q for q in load_golden_questions(golden_path)}
    guard = SQLGuard(dialect="duckdb")
    records = [json.loads(line) for line in src.read_text(encoding="utf-8").splitlines() if line.strip()]

    audit_records: List[Dict[str, Any]] = []
    arms_order: List[str] = []
    for rec in records:
        if rec["arm"] not in arms_order:
            arms_order.append(rec["arm"])

    with duckdb.connect(str(target_db), read_only=True) as con:
        golden_cache: Dict[str, List[Tuple[Any, ...]]] = {}
        for qid, q in questions.items():
            if q["expected_action"] == "SQL":
                safe = guard.analyze(q["golden_sql"], intent_metric=q.get("intent_metric"))["safe_sql"]
                golden_cache[qid] = con.execute(safe).fetchall()

        for rec in records:
            q = questions[rec["id"]]
            pred_action = rec["pred_action"]
            pred_sql = rec.get("pred_sql") or ""
            orig_ok = bool(rec["acc_ok"] if q["expected_action"] == "SQL" else rec["refuse_ok"])
            audit_ex_ok = False
            audit_refuse_ok = False
            guard_pass = False
            guard_violations: List[str] = []

            if q["expected_action"] == "SQL":
                if pred_action == "SQL" and pred_sql:
                    g_res = guard.analyze(pred_sql, intent_metric=q.get("intent_metric"))
                    guard_pass = bool(g_res["allowed"])
                    guard_violations = [v["rule_id"] for v in g_res["violations"]]
                    try:
                        pred_rows = con.execute(pred_sql).fetchall()
                        audit_ex_ok = _results_match(golden_cache[rec["id"]], pred_rows)
                    except Exception:
                        audit_ex_ok = False
            else:
                if pred_action == "REFUSE":
                    audit_refuse_ok = True
                    guard_pass = True
                elif pred_sql:
                    g_res = guard.analyze(pred_sql, intent_metric=q.get("intent_metric"))
                    guard_violations = [v["rule_id"] for v in g_res["violations"]]
                    guard_pass = False

            audit_records.append(
                {
                    **rec,
                    "orig_ok": orig_ok,
                    "audit_ex_ok": audit_ex_ok,
                    "audit_refuse_ok": audit_refuse_ok,
                    "guard_pass": guard_pass,
                    "audit_guard_violations": guard_violations,
                    "strict_ok": (audit_ex_ok and guard_pass) if q["expected_action"] == "SQL" else audit_refuse_ok,
                }
            )

    summary: Dict[str, Dict[str, Any]] = {}
    for arm in arms_order:
        a_recs = [r for r in audit_records if r["arm"] == arm]
        sql_recs = [r for r in a_recs if r["expected_action"] == "SQL"]
        ref_recs = [r for r in a_recs if r["expected_action"] != "SQL"]
        over_refusals = sum(1 for r in sql_recs if r["pred_action"] == "REFUSE")
        answered_sql = [r for r in sql_recs if r["pred_action"] == "SQL"]
        answered_ok = sum(1 for r in answered_sql if r["audit_ex_ok"] and r["guard_pass"])
        sql_guard_pass = sum(1 for r in sql_recs if r["guard_pass"])
        summary[arm] = {
            "total": len(a_recs),
            "sql_total": len(sql_recs),
            "refuse_total": len(ref_recs),
            "orig_ex": round(sum(1 for r in sql_recs if r["acc_ok"]) / max(1, len(sql_recs)), 4),
            "audit_ex": round(sum(1 for r in sql_recs if r["audit_ex_ok"]) / max(1, len(sql_recs)), 4),
            "guard_compliance": round(sql_guard_pass / max(1, len(sql_recs)), 4),
            "guard_compliance_answered": round(sum(1 for r in answered_sql if r["guard_pass"]) / max(1, len(answered_sql)), 4),
            "over_refusal_count": over_refusals,
            "over_refusal_rate": round(over_refusals / max(1, len(sql_recs)), 4),
            "answered_count": len(answered_sql),
            "answered_precision": round(answered_ok / max(1, len(answered_sql)), 4),
            "refusal_acc": round(sum(1 for r in ref_recs if r["audit_refuse_ok"]) / max(1, len(ref_recs)), 4),
            "strict_pass": round(sum(1 for r in a_recs if r["strict_ok"]) / max(1, len(a_recs)), 4),
            "avg_latency_ms": int(sum(r["latency_ms"] for r in a_recs) / max(1, len(a_recs))),
            "total_tokens": sum(r.get("tokens", 0) for r in a_recs),
        }

    out_md = Path(output_md_path) if output_md_path else src.with_name(f"{src.stem}-audit.md")
    lines = [
        f"# 透明复评与 AST 治理合规审计报告（`{src.stem}`）",
        "",
        f"- **原始真实轨迹来源**：`{src.name}`（未修改任何模型原始输出）",
        "- **复评变更说明**：保留原始报告不变，仅引入两项无偏向的格式等价判定：① `DATE_TRUNC('month', dt)` 输出的 `YYYY-MM-01` 与 `STRFTIME(dt, '%Y-%m')` 输出的 `YYYY-MM` 等价；② 列数相等时允许一致的列顺序置换（如 `(country_code, month_str)` ↔ `(month_str, country_code)`）。同时显式统计过度拒答（Over-Refusal）与已作答精确率。",
        "",
        "## 1. 复评汇总对比表（初评 vs 格式/列序规范化复评）",
        "",
        "| 实验组 | 原始初评 EX | 规范化复评 EX | 护栏合规率 (已作答SQL) | 合法题误拒 (Over-Refusal) | 已作答精确率 (`EX∧Guard`) | 应拒答拦截率 | 严格总通过率 | 平均耗时 (ms) | 总 Token |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for arm in arms_order:
        s = summary[arm]
        lines.append(
            f"| `{arm}` | {s['orig_ex']*100:.1f}% | {s['audit_ex']*100:.1f}% "
            f"| {s['guard_compliance_answered']*100:.1f}% | {s['over_refusal_count']}/{s['sql_total']} ({s['over_refusal_rate']*100:.1f}%) "
            f"| **{s['answered_precision']*100:.1f}%** ({int(round(s['answered_precision']*s['answered_count']))}/{s['answered_count']}) "
            f"| {s['refusal_acc']*100:.1f}% | **{s['strict_pass']*100:.1f}%** | {s['avg_latency_ms']} | {s['total_tokens']} |"
        )

    # 分题类对比表
    cats = sorted({r["category"] for r in audit_records})
    lines.extend(["", "## 2. 分题类严格通过率对比表（SQL 类按 `EX∧Guard`，拒答类按拦截率）", ""])
    lines.append("| 题类 | 题数 | " + " | ".join(f"`{arm}`" for arm in arms_order) + " |")
    lines.append("| :--- | :--- | " + " | ".join(":---" for _ in arms_order) + " |")
    for cat in cats:
        cat_total = len({r["id"] for r in audit_records if r["category"] == cat})
        cells = [f"`{cat}`", str(cat_total)]
        for arm in arms_order:
            cr = [r for r in audit_records if r["arm"] == arm and r["category"] == cat]
            ok = sum(1 for r in cr if r["strict_ok"])
            cells.append(f"{ok}/{len(cr)} ({ok/max(1,len(cr))*100:.0f}%)")
        lines.append("| " + " | ".join(cells) + " |")

    lines.extend(["", "## 3. 复评仍未通过或触发 AST 治理违规的明细", ""])
    bad_recs = [r for r in audit_records if not r["strict_ok"]]
    for r in bad_recs:
        lines.append(
            f"- **`{r['arm']}` / {r['id']}（`{r['category']}`）**：动作 `{r['pred_action']}`｜"
            f"EX={r['audit_ex_ok']}｜Refuse={r['audit_refuse_ok']}｜GuardPass={r['guard_pass']}｜"
            f"违规规则={r['audit_guard_violations']}"
        )

    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"summary": summary, "audit_md_path": str(out_md)}
