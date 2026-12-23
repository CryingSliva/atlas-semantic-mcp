"""项目默认路径配置。"""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "eu_marketing.duckdb"
DEFAULT_METRICS_PATH = PROJECT_ROOT / "semantic" / "metrics.yaml"
DEFAULT_DOCS_PATH = PROJECT_ROOT / "semantic" / "docs_kb_chunks.md"
DEFAULT_GOLDEN_PATH = PROJECT_ROOT / "eval" / "golden_50.yaml"
DEFAULT_REPORTS_DIR = PROJECT_ROOT / "reports"
