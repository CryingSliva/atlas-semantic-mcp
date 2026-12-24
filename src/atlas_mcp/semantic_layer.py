"""与 Atlas 同源的语义层指标注册表与 5 重 source-confirmed 门禁校验。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from pydantic import BaseModel, Field

from atlas_mcp.paths import DEFAULT_METRICS_PATH

VALID_TRUTH_SOURCES = {"finance_only", "ad_platform", "target_join"}


class MetricDef(BaseModel):
    metric_id: str
    name: str
    version: str
    aliases: List[str] = Field(default_factory=list)
    source_trust: str
    lifecycle: str
    is_finalized: bool
    definition: str
    grain: str
    truth_source: str
    primary_table: str
    sql_formula: str
    forbidden_aggs: List[str] = Field(default_factory=list)
    forbidden_drilldowns: List[str] = Field(default_factory=list)
    caveats: str = ""
    verified_sql_example: str = ""

    def evaluate_confirmation(self) -> Tuple[bool, List[str]]:
        """5 重 source-confirmed 定稿校验门禁（与 Atlas 控制台原则一致）。"""
        reasons: List[str] = []
        if not self.is_finalized or self.lifecycle != "confirmed":
            reasons.append(f"生命周期/定稿未通过 (lifecycle={self.lifecycle}, is_finalized={self.is_finalized})")
        if self.source_trust != "business_original":
            reasons.append(f"来源可信度非业务原始定稿 (source_trust={self.source_trust})")
        if not self.definition.strip() or not self.grain.strip():
            reasons.append("定义或粒度为空")
        joined_text = f"{self.definition} {self.sql_formula} {self.caveats}"
        if any(tok in joined_text for tok in ("TBD", "待确认", "待补充", "待财务确认")):
            reasons.append("存在 TBD/待确认占位字样")
        if self.truth_source not in VALID_TRUTH_SOURCES or not self.sql_formula.strip():
            reasons.append("真相源非法或公式为空")
        return (len(reasons) == 0), reasons

    @property
    def is_source_confirmed(self) -> bool:
        ok, _ = self.evaluate_confirmation()
        return ok


class SemanticRegistry:
    """加载并查询语义层指标注册表。"""

    def __init__(self, metrics_path: Path | None = None) -> None:
        self.metrics_path = Path(metrics_path) if metrics_path else DEFAULT_METRICS_PATH
        raw = yaml.safe_load(self.metrics_path.read_text(encoding="utf-8")) or {}
        self._metrics: List[MetricDef] = [MetricDef(**item) for item in raw.get("metrics", [])]
        self._by_id: Dict[str, MetricDef] = {m.metric_id: m for m in self._metrics}
        self.dimension_enums: Dict[str, Any] = dict(raw.get("dimension_enums", {}))

    @property
    def all_metrics(self) -> List[MetricDef]:
        return list(self._metrics)

    def get(self, metric_id: str) -> Optional[MetricDef]:
        return self._by_id.get(metric_id)

    def list_blocked_unconfirmed(self) -> List[Dict[str, Any]]:
        """显式返回未通过 5 重 source-confirmed 门禁的指标黑名单（与物理表即席探索解耦）。"""
        blocked: List[Dict[str, Any]] = []
        for metric in self._metrics:
            ok, reasons = metric.evaluate_confirmation()
            if not ok:
                blocked.append(
                    {
                        "metric_id": metric.metric_id,
                        "name": metric.name,
                        "aliases": metric.aliases,
                        "lifecycle": metric.lifecycle,
                        "block_reasons": reasons,
                    }
                )
        return blocked

    def list_confirmed(self, truth_source: str | None = None) -> Dict[str, Any]:
        confirmed: List[Dict[str, Any]] = []
        blocked_list = self.list_blocked_unconfirmed()
        for metric in self._metrics:
            if not metric.is_source_confirmed:
                continue
            if truth_source and metric.truth_source != truth_source:
                continue
            confirmed.append(
                {
                    "metric_id": metric.metric_id,
                    "name": metric.name,
                    "version": metric.version,
                    "truth_source": metric.truth_source,
                    "primary_table": metric.primary_table,
                    "grain": metric.grain,
                    "sql_formula": metric.sql_formula,
                }
            )
        return {
            "confirmed_count": len(confirmed),
            "blocked_unconfirmed_count": len(blocked_list),
            "metrics": confirmed,
            "blocked_unconfirmed_metrics": [
                {
                    "metric_id": b["metric_id"],
                    "name": b["name"],
                    "aliases": b["aliases"],
                    "lifecycle": b["lifecycle"],
                }
                for b in blocked_list
            ],
            "dimension_enums": self.dimension_enums,
        }

    def lookup(self, query: str) -> Dict[str, Any]:
        q = query.strip().lower()
        exact = self._by_id.get(q)
        target: Optional[MetricDef] = exact
        if target is None:
            scored: List[Tuple[int, MetricDef]] = []
            for metric in self._metrics:
                score = 0
                if q in metric.metric_id.lower() or metric.metric_id.lower() in q:
                    score += 5
                if q in metric.name.lower() or metric.name.lower() in q:
                    score += 4
                for alias in metric.aliases:
                    al = alias.lower()
                    if q == al:
                        score += 6
                    elif q in al or al in q:
                        score += 3
                if score > 0:
                    scored.append((score, metric))
            if scored:
                scored.sort(key=lambda pair: pair[0], reverse=True)
                target = scored[0][1]

        if target is None:
            return {
                "found": False,
                "confirmed": False,
                "message": f"未在语义层注册表中找到指标 '{query}'。严禁臆造口径，请先联系数据/财务团队澄清。",
            }

        ok, reasons = target.evaluate_confirmation()
        if not ok:
            return {
                "found": True,
                "confirmed": False,
                "metric_id": target.metric_id,
                "name": target.name,
                "lifecycle": target.lifecycle,
                "block_reasons": reasons,
                "message": f"指标 '{target.name}' ({target.metric_id}) 尚未通过 source-confirmed 五重门禁，禁止生成取数 SQL，请向用户礼貌拒答并说明原因。",
            }

        return {
            "found": True,
            "confirmed": True,
            "metric_id": target.metric_id,
            "name": target.name,
            "version": target.version,
            "truth_source": target.truth_source,
            "primary_table": target.primary_table,
            "grain": target.grain,
            "definition": target.definition,
            "sql_formula": target.sql_formula,
            "forbidden_aggs": target.forbidden_aggs,
            "forbidden_drilldowns": target.forbidden_drilldowns,
            "caveats": target.caveats,
            "verified_sql_example": target.verified_sql_example.strip(),
            "safe_join_keys": {
                "dws_fin_eu_payment_ds -> dwd_trd_rolling_target_mi": "必须先在 CTE 按 (STRFTIME(dt, '%Y-%m') AS month_str, country_code) 聚合财务表后再 JOIN",
                "dws_adv_eu_campaign_stat_ds -> dws_fin_eu_payment_ds": "禁止直接行级 JOIN；仅允许在各自 CTE 先聚合到 (month_str, country_code) 后比对差异",
                "dws_adv_eu_campaign_stat_ds -> dim_adv_eu_campaign_baseline": "先按 (STRFTIME(dt, '%Y-%m') AS month_str, country_code, channel_code) 聚合再 JOIN",
            },
        }

    def match_question(self, question: str) -> List[Dict[str, Any]]:
        """仅基于用户自然语言问题匹配相关指标（含已确认与未确认指标），杜绝读取标注字段泄漏。"""
        q = (question or "").strip().lower()
        if not q:
            return []

        scored: List[Tuple[int, MetricDef]] = []
        for metric in self._metrics:
            score = 0
            mid = metric.metric_id.lower()
            mname = metric.name.lower()
            if mid in q:
                score += 12 + len(mid)
            if mname in q:
                score += 6 + len(mname) * 2
            best_alias_pos = -1
            best_alias_score = 0
            for alias in metric.aliases:
                al = alias.lower()
                if not al:
                    continue
                pos = q.find(al)
                if pos != -1:
                    cand = 4 + len(al) * 3
                    if cand > best_alias_score or (cand == best_alias_score and pos > best_alias_pos):
                        best_alias_score = cand
                        best_alias_pos = pos
            score += best_alias_score
            # 补充关键字段名命中（避免仅提英文列名时漏召回）
            if metric.metric_id == "brand_marketing_spend" and "brand_marketing_spend_eur" in q:
                score += 10
            if metric.metric_id == "finance_net_revenue" and "net_revenue_eur" in q:
                score += 6
            if metric.metric_id == "total_marketing_fee_rate" and "fee_rate" in q:
                score += 6
            if score > 0:
                # 中文疑问句的核心主语指标通常位于句末（如“财务净收入目标达成率”→达成率），同分时优先更靠右的命中
                scored.append((score, best_alias_pos, metric))

        scored.sort(key=lambda item: (item[0], item[1], item[2].is_source_confirmed), reverse=True)
        return [self.lookup(metric.metric_id) for _, _, metric in scored]
