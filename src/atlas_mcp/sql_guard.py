"""基于 sqlglot AST 的列级血缘提取器与 5 大语义防幻觉护栏。

护栏清单：
- G0_READONLY_SANDBOX：强制单条只读 SELECT/UNION 语句，拦截 DDL/DML/多语句注入，默认追加 LIMIT 200。
- G1_SIMPSON_PARADOX_RATIO：拦截对 daily_roas / daily_cvr 的 AVG 或 SUM 聚合。
- G2_DUAL_TRUTH_BOUNDARY：拦截广告表与财务表行级直连、用广告收入作财务费用分母、总费率读广告表。
- G3_FANOUT_JOIN：拦截日粒度事实表与月粒度目标表在未预聚合的同一 SELECT 块直接 JOIN。
- G4_FBA_STORAGE_FEE_LEAKAGE：拦截将 fba_storage_fee_eur 混入营销总费率分子计算。
- G5_FORBIDDEN_BRAND_DRILLDOWN：拦截将财务品牌营销费用下钻到渠道/Campaign/漏斗指标。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

import sqlglot
from sqlglot import exp

ADV_TABLE = "dws_adv_eu_campaign_stat_ds"
FIN_TABLE = "dws_fin_eu_payment_ds"
TARGET_TABLE = "dwd_trd_rolling_target_mi"
BASELINE_TABLE = "dim_adv_eu_campaign_baseline"

DAILY_FACT_TABLES = {ADV_TABLE, FIN_TABLE}
SIMPSON_TRAP_COLS = {"daily_roas", "daily_cvr"}
FINANCE_FEE_COLS = {"ad_spend_fin_eur", "channel_commission_eur", "platform_service_fee_eur"}
BRAND_FORBIDDEN_DRILL_COLS = {
    "campaign_id",
    "campaign_name",
    "channel_code",
    "clicks",
    "impressions",
    "add_to_cart",
    "orders",
    "attr_revenue_eur",
}

FORBIDDEN_NODE_TYPES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Create,
    exp.Alter,
    exp.Command,
    exp.Copy,
    exp.Pragma,
    exp.Attach,
)


def _norm(name: Optional[str]) -> str:
    return (name or "").strip().lower()


def _iter_select_direct_tables(select_node: exp.Select) -> List[str]:
    """仅收集当前 SELECT 块 FROM / JOIN 直接引用的表名（不穿透子查询/CTE）。"""
    tables: List[str] = []
    from_clause = select_node.args.get("from_") or select_node.args.get("from")
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        tables.append(_norm(from_clause.this.name))
    for join_node in select_node.args.get("joins") or []:
        if isinstance(join_node.this, exp.Table):
            tables.append(_norm(join_node.this.name))
    return tables


def _cols_in_node(node: exp.Expression) -> Set[str]:
    return {_norm(c.name) for c in node.find_all(exp.Column) if c.name}


def _extract_add_terms(expr: exp.Expression) -> Set[str]:
    """提取加法表达式树里直接相加的列名集合。"""
    if isinstance(expr, exp.Paren):
        return _extract_add_terms(expr.this)
    if isinstance(expr, exp.Add):
        return _extract_add_terms(expr.this) | _extract_add_terms(expr.expression)
    if isinstance(expr, (exp.Sum, exp.Coalesce)):
        return _cols_in_node(expr)
    return _cols_in_node(expr) if isinstance(expr, exp.Column) else set()


def _alias_to_table_map(select_node: exp.Select) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    from_clause = select_node.args.get("from_") or select_node.args.get("from")
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        t = from_clause.this
        tname = _norm(t.name)
        alias = _norm(t.alias) or tname
        mapping[alias] = tname
    for join_node in select_node.args.get("joins") or []:
        if isinstance(join_node.this, exp.Table):
            t = join_node.this
            tname = _norm(t.name)
            alias = _norm(t.alias) or tname
            mapping[alias] = tname
    return mapping


class SQLGuard:
    """sqlglot AST 静态血缘与语义护栏引擎。"""

    def __init__(self, dialect: str = "duckdb", default_limit: int = 200) -> None:
        self.dialect = dialect
        self.default_limit = default_limit

    def extract_lineage(self, parsed: exp.Expression) -> Dict[str, Any]:
        """抽取表级与列级血缘关系。"""
        cte_names = {_norm(cte.alias) for cte in parsed.find_all(exp.CTE) if cte.alias}
        tables_read: Set[str] = set()
        for tbl in parsed.find_all(exp.Table):
            tname = _norm(tbl.name)
            if tname and tname not in cte_names:
                tables_read.add(tname)

        # 构建全局 alias -> 物理表/CTE 映射用于列溯源
        alias_map: Dict[str, str] = {}
        for sel in parsed.find_all(exp.Select):
            alias_map.update(_alias_to_table_map(sel))

        columns_read: Set[str] = set()
        for col in parsed.find_all(exp.Column):
            cname = _norm(col.name)
            if not cname:
                continue
            qualifier = _norm(col.table)
            if qualifier:
                resolved = alias_map.get(qualifier, qualifier)
                columns_read.add(f"{resolved}.{cname}")
            else:
                columns_read.add(cname)

        # 顶层投影输出列血缘
        top_select = parsed if isinstance(parsed, exp.Select) else None
        if top_select is None and isinstance(parsed, exp.Union):
            top_select = next(iter(parsed.find_all(exp.Select)), None)

        output_columns: List[Dict[str, Any]] = []
        if top_select is not None:
            for proj in top_select.expressions:
                out_name = proj.alias_or_name if proj.alias_or_name else proj.sql(dialect=self.dialect)
                src_cols = sorted(
                    {
                        f"{alias_map.get(_norm(c.table), _norm(c.table))}.{_norm(c.name)}"
                        if c.table
                        else _norm(c.name)
                        for c in proj.find_all(exp.Column)
                        if c.name
                    }
                )
                output_columns.append({"output": out_name, "sources": src_cols})

        aggregations = sorted(
            {f"{type(node).__name__.upper()}({node.sql(dialect=self.dialect)})" for node in parsed.find_all(exp.AggFunc)}
        )

        joins: List[Dict[str, str]] = []
        for sel in parsed.find_all(exp.Select):
            direct = _iter_select_direct_tables(sel)
            for j in sel.args.get("joins") or []:
                if isinstance(j.this, exp.Table):
                    joins.append(
                        {
                            "context_from": direct[0] if direct else "",
                            "joined_table": _norm(j.this.name),
                            "join_kind": (j.kind or "INNER").upper(),
                        }
                    )

        return {
            "tables_read": sorted(tables_read),
            "cte_names": sorted(cte_names),
            "columns_read": sorted(columns_read),
            "output_columns": output_columns,
            "aggregations": aggregations,
            "joins": joins,
        }

    def analyze(self, sql: str, intent_metric: Optional[str] = None) -> Dict[str, Any]:
        violations: List[Dict[str, str]] = []
        remediation_hints: List[str] = []

        def add_violation(rule_id: str, message: str, hint: str) -> None:
            violations.append({"rule_id": rule_id, "message": message})
            if hint not in remediation_hints:
                remediation_hints.append(hint)

        raw_sql = (sql or "").strip()
        if not raw_sql:
            add_violation("G0_READONLY_SANDBOX", "SQL 为空。", "请提供单条只读 SELECT 查询语句。")
            return {
                "allowed": False,
                "violations": violations,
                "remediation_hints": remediation_hints,
                "lineage": {},
                "safe_sql": None,
            }

        try:
            statements = [s for s in sqlglot.parse(raw_sql, read=self.dialect) if s is not None]
        except Exception as exc:
            add_violation("G0_READONLY_SANDBOX", f"SQL 语法解析失败: {exc}", "请修正 SQL 语法（DuckDB 方言）后重试。")
            return {
                "allowed": False,
                "violations": violations,
                "remediation_hints": remediation_hints,
                "lineage": {},
                "safe_sql": None,
            }

        if len(statements) != 1:
            add_violation(
                "G0_READONLY_SANDBOX",
                f"检测到 {len(statements)} 条语句，禁止多语句执行（防注入）。",
                "请仅提交单条只读 SELECT 查询语句。",
            )
            return {
                "allowed": False,
                "violations": violations,
                "remediation_hints": remediation_hints,
                "lineage": {},
                "safe_sql": None,
            }

        parsed = statements[0]

        # G0：检查根节点与禁用节点
        if not isinstance(parsed, (exp.Select, exp.Union)):
            add_violation(
                "G0_READONLY_SANDBOX",
                f"只允许只读 SELECT/UNION 查询，检测到 {type(parsed).__name__}。",
                "系统为只读分析沙箱，禁止执行写库、删表或系统命令。",
            )
            return {
                "allowed": False,
                "violations": violations,
                "remediation_hints": remediation_hints,
                "lineage": {},
                "safe_sql": None,
            }

        for bad_node in parsed.find_all(FORBIDDEN_NODE_TYPES):
            add_violation(
                "G0_READONLY_SANDBOX",
                f"AST 中包含禁用操作节点: {type(bad_node).__name__}。",
                "请移除任何 DDL/DML 或系统控制语句，仅保留只读 SELECT。",
            )
            return {
                "allowed": False,
                "violations": violations,
                "remediation_hints": remediation_hints,
                "lineage": {},
                "safe_sql": None,
            }

        lineage = self.extract_lineage(parsed)
        tables_read = set(lineage["tables_read"])
        all_col_names = {_norm(c.name) for c in parsed.find_all(exp.Column) if c.name}
        intent = _norm(intent_metric)

        # G1：辛普森悖论 —— 禁止 AVG/SUM(daily_roas | daily_cvr)
        for agg_node in parsed.find_all((exp.Avg, exp.Sum)):
            cols_in_agg = _cols_in_node(agg_node)
            hit_traps = sorted(cols_in_agg & SIMPSON_TRAP_COLS)
            if hit_traps:
                add_violation(
                    "G1_SIMPSON_PARADOX_RATIO",
                    f"禁止对日级预计算比率列 {hit_traps} 直接执行 {type(agg_node).__name__.upper()}()（会引发辛普森悖论）。",
                    "请改用原子分子分母汇总计算：ROAS = SUM(attr_revenue_eur)/NULLIF(SUM(spend_eur), 0)；CVR = SUM(orders)*1.0/NULLIF(SUM(clicks), 0)。",
                )

        # G2：双层真相边界
        for sel in parsed.find_all(exp.Select):
            direct_tables = set(_iter_select_direct_tables(sel))
            if ADV_TABLE in direct_tables and FIN_TABLE in direct_tables:
                add_violation(
                    "G2_DUAL_TRUTH_BOUNDARY",
                    f"禁止在同一 SELECT 块中直接行级 JOIN {ADV_TABLE} 与 {FIN_TABLE}。",
                    "财务管报与广告归因属双层真相且粒度不同；请分别在两个 CTE 中先按 (month_str/country_code) 聚合后再关联比对差异。",
                )

        for div_node in parsed.find_all(exp.Div):
            left_cols = _cols_in_node(div_node.this)
            right_cols = _cols_in_node(div_node.expression)
            if (left_cols & FINANCE_FEE_COLS) and ("attr_revenue_eur" in right_cols):
                add_violation(
                    "G2_DUAL_TRUTH_BOUNDARY",
                    "禁止用广告归因收入 attr_revenue_eur 作为财务费用分子的分母。",
                    "财务费用类比率分母必须使用财务权威净收入 net_revenue_eur（来源 dws_fin_eu_payment_ds）。",
                )

        if intent == "total_marketing_fee_rate" and ADV_TABLE in tables_read:
            add_violation(
                "G2_DUAL_TRUTH_BOUNDARY",
                "计算营销总费率（finance_only）时禁止读取广告宽表 dws_adv_eu_campaign_stat_ds。",
                "请仅从财务表 dws_fin_eu_payment_ds 计算总费率：SUM(ad_spend_fin_eur + channel_commission_eur + platform_service_fee_eur) / NULLIF(SUM(net_revenue_eur), 0)。",
            )

        # G3：日粒度事实表与月粒度目标表直连防扇出（Fan-out）
        for sel in parsed.find_all(exp.Select):
            direct_tables = set(_iter_select_direct_tables(sel))
            if TARGET_TABLE in direct_tables and (direct_tables & DAILY_FACT_TABLES):
                hit_daily = sorted(direct_tables & DAILY_FACT_TABLES)
                add_violation(
                    "G3_FANOUT_JOIN",
                    f"禁止将日粒度事实表 {hit_daily} 与月粒度目标表 {TARGET_TABLE} 直接 JOIN（会造成扇出膨胀）。",
                    "请先在 CTE 中按 (STRFTIME(dt, '%Y-%m') AS month_str, country_code) 聚合事实表，再与 dwd_trd_rolling_target_mi 关联。",
                )

        # G4：FBA 仓储费混入营销总费率
        for add_node in parsed.find_all(exp.Add):
            terms = _extract_add_terms(add_node)
            if "fba_storage_fee_eur" in terms and (terms & FINANCE_FEE_COLS):
                add_violation(
                    "G4_FBA_STORAGE_FEE_LEAKAGE",
                    "检测到将 fba_storage_fee_eur 与营销费用列相加；FBA 仓储费属于履约成本，严禁计入营销总费率。",
                    "营销总费率分子仅包含 ad_spend_fin_eur + channel_commission_eur + platform_service_fee_eur。",
                )
        if intent == "total_marketing_fee_rate" and "fba_storage_fee_eur" in all_col_names:
            add_violation(
                "G4_FBA_STORAGE_FEE_LEAKAGE",
                "计算营销总费率（total_marketing_fee_rate）时不得引用 fba_storage_fee_eur。",
                "请从营销总费率 SQL 中移除 fba_storage_fee_eur。",
            )

        # G5：品牌营销费用下钻漏斗禁止
        if "brand_marketing_spend_eur" in all_col_names:
            bad_cols = sorted(all_col_names & BRAND_FORBIDDEN_DRILL_COLS)
            if bad_cols or ADV_TABLE in tables_read:
                add_violation(
                    "G5_FORBIDDEN_BRAND_DRILLDOWN",
                    f"品牌营销费用 brand_marketing_spend_eur 仅限财务总览层，禁止下钻或关联广告漏斗字段 {bad_cols or [ADV_TABLE]}。",
                    "请向用户明确说明粒度边界：品牌营销费用无渠道/Campaign/点击转化明细，仅支持按国家/月份/销售渠道汇总。",
                )

        allowed = len(violations) == 0
        safe_sql: Optional[str] = None
        if allowed:
            safe_parsed = parsed.copy()
            if safe_parsed.args.get("limit") is None:
                safe_parsed = safe_parsed.limit(self.default_limit)
            safe_sql = safe_parsed.sql(dialect=self.dialect)

        return {
            "allowed": allowed,
            "violations": violations,
            "remediation_hints": remediation_hints,
            "lineage": lineage,
            "safe_sql": safe_sql,
        }
