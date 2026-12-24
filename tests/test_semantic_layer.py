"""测试语义层注册表与 5 重 source-confirmed 门禁。"""

from __future__ import annotations

from atlas_mcp.semantic_layer import SemanticRegistry


def test_semantic_registry_confirmation_gate() -> None:
    reg = SemanticRegistry()
    assert len(reg.all_metrics) == 12

    confirmed_payload = reg.list_confirmed()
    assert confirmed_payload["confirmed_count"] == 10
    assert confirmed_payload["blocked_unconfirmed_count"] == 2

    ids = {m["metric_id"] for m in confirmed_payload["metrics"]}
    assert "total_marketing_fee_rate" in ids
    assert "roas" in ids
    assert "net_ltv_365d" not in ids
    assert "projected_q4_margin" not in ids


def test_lookup_confirmed_and_draft_metrics() -> None:
    reg = SemanticRegistry()
    hit = reg.lookup("总费率")
    assert hit["found"] is True
    assert hit["confirmed"] is True
    assert hit["truth_source"] == "finance_only"
    assert "dws_fin_eu_payment_ds" in hit["primary_table"]

    draft = reg.lookup("net_ltv_365d")
    assert draft["found"] is True
    assert draft["confirmed"] is False
    assert draft["block_reasons"]

    miss = reg.lookup("不存在的指标_xyz")
    assert miss["found"] is False
    assert miss["confirmed"] is False


def test_match_question_no_oracle_leakage() -> None:
    reg = SemanticRegistry()
    m1 = reg.match_question("计算各国家的营销总费率")
    assert m1 and m1[0]["metric_id"] == "total_marketing_fee_rate"
    assert m1[0]["confirmed"] is True

    m2 = reg.match_question("查一下 2026Q1 各国家的 net_ltv_365d 排名")
    assert m2 and m2[0]["metric_id"] == "net_ltv_365d"
    assert m2[0]["confirmed"] is False

    m3 = reg.match_question("请把品牌营销费用 brand_marketing_spend_eur 下钻到 channel_code")
    assert m3 and m3[0]["metric_id"] == "brand_marketing_spend"

    m4 = reg.match_question("计算 2026-03 各国家的月度财务净收入目标达成率。")
    assert m4 and m4[0]["metric_id"] == "target_achievement_rate"


def test_list_blocked_unconfirmed_and_enums() -> None:
    reg = SemanticRegistry()
    blocked = reg.list_blocked_unconfirmed()
    assert len(blocked) == 2
    blocked_ids = {b["metric_id"] for b in blocked}
    assert blocked_ids == {"net_ltv_365d", "projected_q4_margin"}
    assert all(b["block_reasons"] for b in blocked)

    payload = reg.list_confirmed()
    assert len(payload["blocked_unconfirmed_metrics"]) == 2
    enums = payload["dimension_enums"]
    assert enums["dws_fin_eu_payment_ds.sales_channel"]["values"] == ["amazon", "shopify"]
    assert enums["dws_adv_eu_campaign_stat_ds.ad_type"]["values"] == ["sales_ad", "brand_ad"]
