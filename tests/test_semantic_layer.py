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
