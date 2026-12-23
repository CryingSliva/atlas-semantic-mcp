"""测试 MCP Server 4 个只读工具注册与调用链路。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from atlas_mcp.data_gen import init_database
from atlas_mcp.mcp_server import SemanticMCPService, create_mcp_server


def test_mcp_server_registers_four_tools(tmp_path: Path) -> None:
    db = tmp_path / "eu_marketing.duckdb"
    init_database(db_path=db, seed=202603)
    server = create_mcp_server(db_path=db)

    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert names == {
        "list_confirmed_metrics",
        "get_metric_lineage_and_boundary",
        "analyze_sql_lineage_and_guard",
        "execute_readonly_sql_with_guard",
    }


def test_mcp_service_tools_end_to_end(tmp_path: Path) -> None:
    db = tmp_path / "eu_marketing.duckdb"
    init_database(db_path=db, seed=202603)
    svc = SemanticMCPService(db_path=db)

    listed = svc.list_confirmed_metrics("finance_only")
    assert listed["confirmed_count"] >= 2
    assert listed["blocked_unconfirmed_count"] == 2

    meta = svc.get_metric_lineage_and_boundary("roas")
    assert meta["confirmed"] is True

    blocked = svc.execute_readonly_sql_with_guard(
        "SELECT AVG(daily_roas) AS bad_roas FROM dws_adv_eu_campaign_stat_ds",
        intent_metric="roas",
    )
    assert blocked["allowed"] is False
    assert blocked["executed"] is False
    assert blocked["remediation_hints"]

    ok = svc.execute_readonly_sql_with_guard(
        "SELECT country_code, ROUND(SUM(attr_revenue_eur)/NULLIF(SUM(spend_eur),0), 4) AS roas "
        "FROM dws_adv_eu_campaign_stat_ds GROUP BY 1 ORDER BY roas DESC",
        intent_metric="roas",
    )
    assert ok["allowed"] is True
    assert ok["executed"] is True
    assert ok["row_count"] == 8
    assert ok["columns"] == ["country_code", "roas"]
