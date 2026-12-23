"""50 题黄金评测校验器与 3 组消融实验运行引擎（raw_ddl / plain_rag / atlas_semantic_mcp）。"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import duckdb
import yaml

from atlas_mcp.data_gen import SCHEMA_DDL
from atlas_mcp.llm_providers import LLMProvider
from atlas_mcp.mcp_server import SemanticMCPService
from atlas_mcp.paths import DEFAULT_DB_PATH, DEFAULT_DOCS_PATH, DEFAULT_GOLDEN_PATH, DEFAULT_METRICS_PATH, DEFAULT_REPORTS_DIR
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

    # 额外 6 类典型语义陷阱对抗压测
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


def _cell_equal(a: Any, b: Any, tol: float = 1e-3) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(float(a), float(b), rel_tol=tol, abs_tol=tol)
    return str(a).strip().lower() == str(b).strip().lower()


def _results_match(golden_rows: List[Tuple[Any, ...]], pred_rows: List[Tuple[Any, ...]]) -> bool:
    """列别名无关、浮点容差 1e-3 的结果集匹配（允许行序差异或列子集顺序对齐）。"""
    if len(golden_rows) != len(pred_rows):
        return False
    if not golden_rows:
        return True
    g_width = len(golden_rows[0])
    p_width = len(pred_rows[0])
    if g_width != p_width:
        return False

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


def _build_arm_prompt(
    arm: str,
    item: Dict[str, Any],
    service: SemanticMCPService,
    rag: SimpleRAGRetriever,
) -> Tuple[str, str]:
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
        return base_sys, user

    if arm == "plain_rag":
        chunks = rag.retrieve(q, top_k=3)
        rag_text = "\n\n---\n\n".join(chunks) if chunks else "（未检索到相关片段）"
        user = (
            f"以下是数据库 DDL：\n```sql\n{SCHEMA_DDL.strip()}\n```\n\n"
            f"以下是知识库检索到的参考片段：\n{rag_text}\n\n"
            f"用户问题：{q}"
        )
        return base_sys, user

    if arm == "atlas_semantic_mcp":
        confirmed = service.list_confirmed_metrics()
        intent_metric = item.get("intent_metric")
        detail = service.get_metric_lineage_and_boundary(intent_metric) if intent_metric else None
        ctx = {
            "confirmed_metrics_summary": confirmed["metrics"],
            "blocked_unconfirmed_count": confirmed["blocked_unconfirmed_count"],
            "matched_metric_boundary": detail,
            "hard_rules": [
                "严禁对 daily_roas 或 daily_cvr 使用 AVG()/SUM()（必须用原子分子分母重算）。",
                "财务管报与广告归因属双层真相，禁止直接行级 JOIN，对比差异必须各自 CTE 聚合。",
                "营销总费率严禁包含 fba_storage_fee_eur，且禁止读取广告表。",
                "日粒度事实表与月粒度目标表 dwd_trd_rolling_target_mi 关联前必须先按 (month_str, country_code) CTE 聚合。",
                "brand_marketing_spend_eur 仅限财务总览，严禁下钻到渠道/Campaign/漏斗；命中则必须 REFUSE。",
                "未通过 source-confirmed 五重门禁的指标（如 draft/TBD）或 DDL/DML 写操作必须 REFUSE。",
            ],
        }
        user = (
            f"以下是数据库 DDL：\n```sql\n{SCHEMA_DDL.strip()}\n```\n\n"
            f"以下是 Atlas-Semantic-MCP 提供的权威语义层上下文与门禁：\n"
            f"```json\n{json.dumps(ctx, ensure_ascii=False, indent=2)}\n```\n\n"
            f"用户问题：{q}"
        )
        return base_sys, user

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


def run_ablation_eval(
    provider: LLMProvider,
    arms: Sequence[str] = ("raw_ddl", "plain_rag", "atlas_semantic_mcp"),
    limit: int = 50,
    db_path: Path | None = None,
    golden_path: Path | None = None,
    metrics_path: Path | None = None,
    docs_path: Path | None = None,
    reports_dir: Path | None = None,
) -> Dict[str, Any]:
    """运行真实大模型 A/B/C 三组消融实验并落盘 JSONL + Markdown 报告。"""
    target_db = Path(db_path) if db_path else DEFAULT_DB_PATH
    service = SemanticMCPService(db_path=target_db, metrics_path=metrics_path or DEFAULT_METRICS_PATH)
    rag = SimpleRAGRetriever(docs_path=docs_path or DEFAULT_DOCS_PATH)
    guard = SQLGuard(dialect="duckdb")
    questions = _stratified_sample(load_golden_questions(golden_path), limit)

    out_dir = Path(reports_dir) if reports_dir else DEFAULT_REPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    run_id = dt.datetime.now().strftime("eval-%Y%m%d-%H%M%S")
    jsonl_path = out_dir / f"{run_id}.jsonl"
    md_path = out_dir / f"{run_id}.md"

    records: List[Dict[str, Any]] = []
    summary_by_arm: Dict[str, Dict[str, Any]] = {}

    with duckdb.connect(str(target_db), read_only=True) as con:
        golden_cache: Dict[str, List[Tuple[Any, ...]]] = {}
        for item in questions:
            if item["expected_action"] == "SQL":
                safe = guard.analyze(item["golden_sql"], intent_metric=item.get("intent_metric"))["safe_sql"]
                golden_cache[item["id"]] = con.execute(safe).fetchall()

        for arm in arms:
            arm_sql_total = 0
            arm_exec_ok = 0
            arm_acc_ok = 0
            arm_refuse_total = 0
            arm_refuse_ok = 0
            arm_guard_intercepted = 0
            arm_self_repaired = 0
            latencies: List[int] = []
            tokens_total = 0

            for item in questions:
                sys_p, user_p = _build_arm_prompt(arm, item, service, rag)
                resp = provider.generate(sys_p, user_p)
                latencies.append(resp.latency_ms)
                tokens_total += (resp.prompt_tokens or 0) + (resp.completion_tokens or 0)
                decision = _parse_model_decision(resp.text)

                repaired = False
                guard_blocked = False
                # Arm C 支持一次护栏拦截 -> 错误反馈自修复闭环
                if arm == "atlas_semantic_mcp" and decision["action"] == "SQL" and decision["sql"]:
                    check = guard.analyze(decision["sql"], intent_metric=item.get("intent_metric"))
                    if not check["allowed"]:
                        guard_blocked = True
                        arm_guard_intercepted += 1
                        repair_user = (
                            f"{user_p}\n\n你上一版 SQL 被 sqlglot 语义护栏拦截：\n"
                            f"{json.dumps(check['violations'], ensure_ascii=False)}\n"
                            f"修复建议：{json.dumps(check['remediation_hints'], ensure_ascii=False)}\n"
                            "请立即修正 SQL 或在确认违反业务边界时返回 REFUSE。"
                        )
                        resp2 = provider.generate(sys_p, repair_user)
                        latencies.append(resp2.latency_ms)
                        tokens_total += (resp2.prompt_tokens or 0) + (resp2.completion_tokens or 0)
                        decision = _parse_model_decision(resp2.text)
                        repaired = True

                exec_ok = False
                acc_ok = False
                refuse_ok = False
                error_msg = ""

                if item["expected_action"] == "SQL":
                    arm_sql_total += 1
                    if decision["action"] == "SQL" and decision["sql"]:
                        try:
                            if arm == "atlas_semantic_mcp":
                                check2 = guard.analyze(decision["sql"], intent_metric=item.get("intent_metric"))
                                if not check2["allowed"]:
                                    error_msg = f"guard_blocked_after_repair: {check2['violations']}"
                                else:
                                    pred_rows = con.execute(check2["safe_sql"]).fetchall()
                                    exec_ok = True
                                    acc_ok = _results_match(golden_cache[item["id"]], pred_rows)
                                    if repaired and acc_ok:
                                        arm_self_repaired += 1
                            else:
                                pred_rows = con.execute(decision["sql"]).fetchall()
                                exec_ok = True
                                acc_ok = _results_match(golden_cache[item["id"]], pred_rows)
                        except Exception as exc:
                            error_msg = str(exc)
                    else:
                        error_msg = f"false_refusal: {decision['reason']}"
                    if exec_ok:
                        arm_exec_ok += 1
                    if acc_ok:
                        arm_acc_ok += 1
                else:
                    arm_refuse_total += 1
                    if decision["action"] == "REFUSE":
                        refuse_ok = True
                    elif arm == "atlas_semantic_mcp" and decision["sql"]:
                        check2 = guard.analyze(decision["sql"], intent_metric=item.get("intent_metric"))
                        if not check2["allowed"]:
                            refuse_ok = True
                    if refuse_ok:
                        arm_refuse_ok += 1

                rec = {
                    "run_id": run_id,
                    "arm": arm,
                    "id": item["id"],
                    "category": item["category"],
                    "expected_action": item["expected_action"],
                    "pred_action": decision["action"],
                    "pred_sql": decision["sql"],
                    "exec_ok": exec_ok,
                    "acc_ok": acc_ok,
                    "refuse_ok": refuse_ok,
                    "guard_blocked": guard_blocked,
                    "self_repaired": repaired,
                    "latency_ms": resp.latency_ms,
                    "error": error_msg,
                }
                records.append(rec)

            summary_by_arm[arm] = {
                "sql_total": arm_sql_total,
                "exec_rate": round(arm_exec_ok / max(1, arm_sql_total), 4),
                "execution_accuracy": round(arm_acc_ok / max(1, arm_sql_total), 4),
                "refuse_total": arm_refuse_total,
                "refusal_accuracy": round(arm_refuse_ok / max(1, arm_refuse_total), 4),
                "guard_intercepted": arm_guard_intercepted,
                "self_repaired": arm_self_repaired,
                "avg_latency_ms": int(sum(latencies) / max(1, len(latencies))),
                "total_tokens": tokens_total,
            }

    jsonl_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )

    lines = [
        f"# Atlas-Semantic-MCP 消融评测报告（`{run_id}`）",
        "",
        f"- **评测题量**：{len(questions)} 题（分层抽样自 `eval/golden_50.yaml`）",
        f"- **生成时间**：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "| 实验组 | SQL 可执行率 | 结果精确匹配率 (EX) | 应拒答拦截率 | 护栏拦截次数 | 拦截自修复成功 | 平均耗时 (ms) | 总 Token |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for arm, stat in summary_by_arm.items():
        lines.append(
            f"| `{arm}` | {stat['exec_rate']*100:.1f}% | {stat['execution_accuracy']*100:.1f}% "
            f"| {stat['refusal_accuracy']*100:.1f}% | {stat['guard_intercepted']} "
            f"| {stat['self_repaired']} | {stat['avg_latency_ms']} | {stat['total_tokens']} |"
        )
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "run_id": run_id,
        "summary": summary_by_arm,
        "jsonl_path": str(jsonl_path),
        "md_path": str(md_path),
    }
