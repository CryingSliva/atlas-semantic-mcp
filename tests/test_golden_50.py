"""测试 50 题黄金基准全量真值与对抗拦截率。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from atlas_mcp.data_gen import init_database
from atlas_mcp.eval_runner import load_golden_questions, verify_golden_suite
from atlas_mcp.rag_baseline import SimpleRAGRetriever


def test_golden_50_structure_and_execution(tmp_path: Path) -> None:
    questions = load_golden_questions()
    assert len(questions) == 50

    cat_counts = Counter(q["category"] for q in questions)
    assert cat_counts == {
        "basic_agg": 10,
        "simpson_paradox": 10,
        "dual_truth": 10,
        "fanout_and_baseline": 8,
        "attribution_and_semantics": 6,
        "refusal_and_security": 6,
    }

    db = tmp_path / "eu_marketing.duckdb"
    init_database(db_path=db, seed=202603)
    report = verify_golden_suite(db_path=db)
    assert report["all_ok"] is True, f"校验失败: {report['failures']}"
    assert report["sql_passed"] == 44
    assert report["refuse_blocked"] == 6
    assert report["extra_traps_blocked"] == 6


def test_rag_baseline_retrieves_relevant_chunks() -> None:
    rag = SimpleRAGRetriever()
    chunks = rag.retrieve("营销总费率能不能包含 FBA 仓储费", top_k=2)
    assert chunks
    assert any("fba_storage_fee_eur" in c for c in chunks)
