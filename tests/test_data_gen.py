"""测试脱敏仿真数据集生成与业务陷阱分布特征。"""

from __future__ import annotations

from pathlib import Path

import duckdb

from atlas_mcp.data_gen import init_database


def test_data_gen_tables_and_traps(tmp_path: Path) -> None:
    db = tmp_path / "eu_marketing.duckdb"
    counts = init_database(db_path=db, seed=202603)

    assert set(counts.keys()) == {
        "dws_adv_eu_campaign_stat_ds",
        "dws_fin_eu_payment_ds",
        "dwd_trd_rolling_target_mi",
        "dim_adv_eu_campaign_baseline",
    }
    assert sum(counts.values()) > 10_000

    with duckdb.connect(str(db), read_only=True) as con:
        # 1. 辛普森悖论断言：AVG(daily_roas) 与加权 ROAS 偏差 > 15%
        avg_roas, weighted_roas = con.execute(
            """
            SELECT AVG(daily_roas),
                   SUM(attr_revenue_eur) / NULLIF(SUM(spend_eur), 0)
            FROM dws_adv_eu_campaign_stat_ds
            """
        ).fetchone()
        rel_gap = abs(avg_roas - weighted_roas) / weighted_roas
        assert rel_gap > 0.15, f"期望辛普森悖论偏差 > 15%，实际 {rel_gap:.2%}"

        # 2. 营销总费率告警断言：至少 2 个国家×月份 > 20%
        alert_rows = con.execute(
            """
            SELECT country_code, STRFTIME(dt, '%Y-%m') AS m,
                   SUM(ad_spend_fin_eur + channel_commission_eur + platform_service_fee_eur) / SUM(net_revenue_eur) AS rate
            FROM dws_fin_eu_payment_ds
            GROUP BY 1, 2
            HAVING rate > 0.20
            """
        ).fetchall()
        assert len(alert_rows) >= 2

        # 3. 双层真相差异断言：财务净收入与广告归因收入明显不等
        fin_rev = con.execute("SELECT SUM(net_revenue_eur) FROM dws_fin_eu_payment_ds").fetchone()[0]
        adv_rev = con.execute("SELECT SUM(attr_revenue_eur) FROM dws_adv_eu_campaign_stat_ds").fetchone()[0]
        assert abs(fin_rev - adv_rev) / adv_rev > 0.10
