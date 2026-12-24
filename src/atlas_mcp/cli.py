"""命令行入口：init-db / verify-golden / run-eval / serve-mcp。"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from atlas_mcp.data_gen import init_database
from atlas_mcp.eval_runner import run_ablation_eval, verify_golden_suite
from atlas_mcp.llm_providers import build_provider
from atlas_mcp.mcp_server import create_mcp_server


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Atlas-Semantic-MCP & Text2SQL 50题评测基准")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="确定性生成 4 表 DuckDB 脱敏仿真数据库")
    sub.add_parser("verify-golden", help="校验 50 题黄金基准与 5 大语义护栏对抗压测")

    p_eval = sub.add_parser("run-eval", help="使用真实模型运行 A/B/C 三组消融对照评测")
    p_eval.add_argument("--provider", choices=("openai", "codex"), default="openai")
    p_eval.add_argument("--arms", default="raw_ddl,plain_rag,atlas_semantic_mcp")
    p_eval.add_argument("--limit", type=int, default=50)
    p_eval.add_argument("--workers", type=int, default=1)
    p_eval.add_argument("--qids", default="", help="可选：逗号分隔题号（如 Q05,Q09），用于定点回归验证")

    sub.add_parser("serve-mcp", help="以 stdio 模式启动 Atlas-Semantic-MCP Server")

    args = parser.parse_args(argv)

    if args.command == "init-db":
        counts = init_database()
        print(json.dumps({"status": "ok", "tables": counts}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "verify-golden":
        report = verify_golden_suite()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["all_ok"] else 1

    if args.command == "run-eval":
        provider = build_provider(args.provider)
        arms = [a.strip() for a in args.arms.split(",") if a.strip()]
        qids = [q.strip().upper() for q in args.qids.split(",") if q.strip()] if args.qids else None
        result = run_ablation_eval(provider=provider, arms=arms, limit=args.limit, workers=args.workers, qids=qids)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "serve-mcp":
        server = create_mcp_server()
        server.run(transport="stdio")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
