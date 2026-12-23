"""Atlas-Semantic-MCP 标准 MCP Server 与可复用的纯函数工具层。

暴露 4 个只读工具：
1. list_confirmed_metrics
2. get_metric_lineage_and_boundary
3. analyze_sql_lineage_and_guard
4. execute_readonly_sql_with_guard
"""

from __future__ import annotations

import datetime as dt
import decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb
from mcp.server import MCPServer

from atlas_mcp.paths import DEFAULT_DB_PATH, DEFAULT_METRICS_PATH
from atlas_mcp.semantic_layer import SemanticRegistry
from atlas_mcp.sql_guard import SQLGuard


def _json_safe(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, float):
        return round(value, 6)
    return value


class SemanticMCPService:
    """无状态只读服务核心（便于 FastMCP 与 pytest / 评测引擎共用）。"""

    def __init__(
        self,
        db_path: Path | None = None,
        metrics_path: Path | None = None,
        default_limit: int = 200,
    ) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.registry = SemanticRegistry(metrics_path or DEFAULT_METRICS_PATH)
        self.guard = SQLGuard(dialect="duckdb", default_limit=default_limit)

    def list_confirmed_metrics(self, domain_or_truth_source: Optional[str] = None) -> Dict[str, Any]:
        ts = domain_or_truth_source.strip() if domain_or_truth_source else None
        return self.registry.list_confirmed(truth_source=ts)

    def get_metric_lineage_and_boundary(self, metric_query: str) -> Dict[str, Any]:
        return self.registry.lookup(metric_query)

    def analyze_sql_lineage_and_guard(self, sql: str, intent_metric: Optional[str] = None) -> Dict[str, Any]:
        return self.guard.analyze(sql, intent_metric=intent_metric)

    def execute_readonly_sql_with_guard(self, sql: str, intent_metric: Optional[str] = None) -> Dict[str, Any]:
        check = self.guard.analyze(sql, intent_metric=intent_metric)
        if not check["allowed"]:
            return {
                "allowed": False,
                "executed": False,
                "violations": check["violations"],
                "remediation_hints": check["remediation_hints"],
                "lineage": check["lineage"],
            }

        safe_sql = check["safe_sql"]
        try:
            with duckdb.connect(str(self.db_path), read_only=True) as con:
                cursor = con.execute(safe_sql)
                columns = [desc[0] for desc in (cursor.description or [])]
                raw_rows = cursor.fetchall()
        except Exception as exc:
            return {
                "allowed": True,
                "executed": False,
                "error": f"DuckDB 只读执行失败: {exc}",
                "safe_sql": safe_sql,
                "lineage": check["lineage"],
            }

        rows: List[List[Any]] = [[_json_safe(cell) for cell in row] for row in raw_rows]
        return {
            "allowed": True,
            "executed": True,
            "safe_sql": safe_sql,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "lineage": check["lineage"],
        }


def create_mcp_server(
    db_path: Path | None = None,
    metrics_path: Path | None = None,
) -> MCPServer:
    """构建标准 MCPServer 实例（mcp 2.x API）并注册 4 个只读工具。"""
    service = SemanticMCPService(db_path=db_path, metrics_path=metrics_path)
    mcp = MCPServer("atlas-semantic-mcp")

    @mcp.tool()
    def list_confirmed_metrics(domain_or_truth_source: Optional[str] = None) -> Dict[str, Any]:
        """仅返回通过 source-confirmed 五重门禁的已定稿指标清单，自动屏蔽 draft/TBD 指标。"""
        return service.list_confirmed_metrics(domain_or_truth_source)

    @mcp.tool()
    def get_metric_lineage_and_boundary(metric_query: str) -> Dict[str, Any]:
        """按指标 ID 或中英文关键词查询权威公式、真相源、禁止聚合/下钻边界与安全关联键。"""
        return service.get_metric_lineage_and_boundary(metric_query)

    @mcp.tool()
    def analyze_sql_lineage_and_guard(sql: str, intent_metric: Optional[str] = None) -> Dict[str, Any]:
        """使用 sqlglot AST 提取表/列级血缘并执行 5 大语义防幻觉护栏检查。"""
        return service.analyze_sql_lineage_and_guard(sql, intent_metric=intent_metric)

    @mcp.tool()
    def execute_readonly_sql_with_guard(sql: str, intent_metric: Optional[str] = None) -> Dict[str, Any]:
        """经只读沙箱与 5 大语义护栏校验放行后，在 DuckDB 仿真库执行查询并返回结果与血缘。"""
        return service.execute_readonly_sql_with_guard(sql, intent_metric=intent_metric)

    return mcp
