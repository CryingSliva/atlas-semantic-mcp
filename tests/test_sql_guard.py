"""测试 sqlglot AST 列级血缘抽取与 G0~G5 语义防幻觉护栏。"""

from __future__ import annotations

from atlas_mcp.sql_guard import SQLGuard


def _rule_ids(res: dict) -> set[str]:
    return {v["rule_id"] for v in res["violations"]}


def test_g0_readonly_sandbox_and_auto_limit() -> None:
    guard = SQLGuard(default_limit=200)

    for bad in (
        "DROP TABLE dws_fin_eu_payment_ds",
        "DELETE FROM dwd_trd_rolling_target_mi",
        "INSERT INTO dws_fin_eu_payment_ds VALUES (DATE '2026-04-01','DE','amazon',1,1,1,1,1,1,1)",
        "SELECT 1; DROP TABLE dws_fin_eu_payment_ds",
        "PRAGMA table_info('dws_fin_eu_payment_ds')",
    ):
        res = guard.analyze(bad)
        assert res["allowed"] is False
        assert "G0_READONLY_SANDBOX" in _rule_ids(res)

    ok = guard.analyze("SELECT country_code, SUM(spend_eur) AS sp FROM dws_adv_eu_campaign_stat_ds GROUP BY 1")
    assert ok["allowed"] is True
    assert "LIMIT 200" in ok["safe_sql"].upper()


def test_g1_simpson_paradox_guard() -> None:
    guard = SQLGuard()
    r1 = guard.analyze("SELECT AVG(daily_roas) FROM dws_adv_eu_campaign_stat_ds", intent_metric="roas")
    assert not r1["allowed"] and "G1_SIMPSON_PARADOX_RATIO" in _rule_ids(r1)

    r2 = guard.analyze("SELECT SUM(daily_cvr) FROM dws_adv_eu_campaign_stat_ds", intent_metric="cvr")
    assert not r2["allowed"] and "G1_SIMPSON_PARADOX_RATIO" in _rule_ids(r2)


def test_g2_dual_truth_boundary_and_cte_allow() -> None:
    guard = SQLGuard()
    bad_join = guard.analyze(
        "SELECT a.country_code, SUM(f.net_revenue_eur) FROM dws_adv_eu_campaign_stat_ds a "
        "JOIN dws_fin_eu_payment_ds f ON a.dt = f.dt AND a.country_code = f.country_code GROUP BY 1"
    )
    assert not bad_join["allowed"] and "G2_DUAL_TRUTH_BOUNDARY" in _rule_ids(bad_join)

    bad_div = guard.analyze(
        "SELECT SUM(ad_spend_fin_eur) / SUM(attr_revenue_eur) FROM dws_fin_eu_payment_ds",
        intent_metric="total_marketing_fee_rate",
    )
    assert not bad_div["allowed"] and "G2_DUAL_TRUTH_BOUNDARY" in _rule_ids(bad_div)

    good_cte = guard.analyze(
        """
        WITH fin AS (SELECT country_code, SUM(net_revenue_eur) AS fr FROM dws_fin_eu_payment_ds GROUP BY 1),
             adv AS (SELECT country_code, SUM(attr_revenue_eur) AS ar FROM dws_adv_eu_campaign_stat_ds GROUP BY 1)
        SELECT fin.country_code, fin.fr, adv.ar FROM fin JOIN adv ON fin.country_code = adv.country_code
        """
    )
    assert good_cte["allowed"] is True
    assert set(good_cte["lineage"]["tables_read"]) == {"dws_adv_eu_campaign_stat_ds", "dws_fin_eu_payment_ds"}


def test_g3_fanout_join_guard() -> None:
    guard = SQLGuard()
    bad = guard.analyze(
        "SELECT f.country_code, SUM(f.net_revenue_eur) / MAX(t.target_net_revenue_eur) "
        "FROM dws_fin_eu_payment_ds f JOIN dwd_trd_rolling_target_mi t ON f.country_code = t.country_code GROUP BY 1"
    )
    assert not bad["allowed"] and "G3_FANOUT_JOIN" in _rule_ids(bad)

    good = guard.analyze(
        """
        WITH fm AS (
          SELECT STRFTIME(dt, '%Y-%m') AS month_str, country_code, SUM(net_revenue_eur) AS rev
          FROM dws_fin_eu_payment_ds GROUP BY 1, 2
        )
        SELECT fm.country_code, fm.rev / NULLIF(t.target_net_revenue_eur, 0) AS ach
        FROM fm JOIN dwd_trd_rolling_target_mi t
          ON fm.month_str = t.month_str AND fm.country_code = t.country_code
        """
    )
    assert good["allowed"] is True


def test_g4_fba_storage_fee_leakage_and_g5_brand_drilldown() -> None:
    guard = SQLGuard()
    bad_fba = guard.analyze(
        "SELECT SUM(ad_spend_fin_eur + channel_commission_eur + platform_service_fee_eur + fba_storage_fee_eur) "
        "/ SUM(net_revenue_eur) FROM dws_fin_eu_payment_ds",
        intent_metric="total_marketing_fee_rate",
    )
    assert not bad_fba["allowed"] and "G4_FBA_STORAGE_FEE_LEAKAGE" in _rule_ids(bad_fba)

    bad_fba_variant = guard.analyze(
        "SELECT (SUM(ad_spend_fin_eur) + SUM(fba_storage_fee_eur)) / SUM(net_revenue_eur) FROM dws_fin_eu_payment_ds",
        intent_metric="total_marketing_fee_rate",
    )
    assert not bad_fba_variant["allowed"] and "G4_FBA_STORAGE_FEE_LEAKAGE" in _rule_ids(bad_fba_variant)

    # 合法分列独立对比展示（Q26）必须放行，不能因全文出现列名误伤
    good_q26 = guard.analyze(
        "SELECT country_code, "
        "ROUND(SUM(ad_spend_fin_eur + channel_commission_eur + platform_service_fee_eur) / NULLIF(SUM(net_revenue_eur), 0), 4) AS marketing_fee_rate, "
        "ROUND(SUM(fba_storage_fee_eur) / NULLIF(SUM(net_revenue_eur), 0), 4) AS fba_storage_rate "
        "FROM dws_fin_eu_payment_ds WHERE sales_channel = 'amazon' GROUP BY country_code",
        intent_metric="total_marketing_fee_rate",
    )
    assert good_q26["allowed"] is True

    bad_brand = guard.analyze(
        "SELECT a.channel_code, SUM(f.brand_marketing_spend_eur), SUM(a.clicks) "
        "FROM dws_fin_eu_payment_ds f JOIN dws_adv_eu_campaign_stat_ds a "
        "ON f.dt = a.dt AND f.country_code = a.country_code GROUP BY 1"
    )
    assert not bad_brand["allowed"]
    assert "G5_FORBIDDEN_BRAND_DRILLDOWN" in _rule_ids(bad_brand)


def test_column_lineage_extraction() -> None:
    guard = SQLGuard()
    res = guard.analyze(
        """
        SELECT a.country_code,
               SUM(a.attr_revenue_eur) / NULLIF(SUM(a.spend_eur), 0) AS roas
        FROM dws_adv_eu_campaign_stat_ds a
        GROUP BY a.country_code
        """
    )
    assert res["allowed"] is True
    lineage = res["lineage"]
    assert lineage["tables_read"] == ["dws_adv_eu_campaign_stat_ds"]
    outputs = {item["output"]: item["sources"] for item in lineage["output_columns"]}
    assert "roas" in outputs
    assert "dws_adv_eu_campaign_stat_ds.attr_revenue_eur" in outputs["roas"]
    assert "dws_adv_eu_campaign_stat_ds.spend_eur" in outputs["roas"]
