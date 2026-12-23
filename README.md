# Atlas-Semantic-MCP — 语义层 MCP Server 与跨境营销 50 题 Text2SQL 评测基准

面向 **Data+AI 数据智能平台** 的最小可运行工程 PoC：将 **欧洲多渠道营销驾驶舱** 的真实口径陷阱（辛普森悖论、财务 vs 广告双层真相、FBA 仓储费拆分、日×月表 Fan-out 膨胀、品牌营销下钻边界）与 **Atlas 控制台** 的 `source-confirmed` 5 重防幻觉门禁，封装为标准 **MCP Server + `sqlglot` AST 列级血缘与 5 大语义护栏 + 50 题黄金评测基准**。

```mermaid
flowchart LR
    Agent["LLM / AI Agent<br/>(Claude / Codex / 评测引擎)"] -->|"stdio MCP"| MCP["Atlas-Semantic-MCP<br/>(4 个只读工具)"]
    MCP --> Sem["SemanticRegistry<br/>(12 指标 · 5 重 source-confirmed 门禁)"]
    MCP --> Guard["SQLGuard (sqlglot AST)<br/>(列血缘 + G0 只读 + G1~G5 语义护栏)"]
    Guard -->|"拦截 + 修复建议"| Agent
    Guard -->|"放行 + 自动 LIMIT 200"| DB["DuckDB 仿真库<br/>(4 表 · 100% 脱敏)"]
```

## 快速启动（1 分钟）

```powershell
# 1. 创建隔离环境并安装
uv venv .venv
uv pip install --python .venv\Scripts\python.exe sqlglot duckdb mcp pydantic pyyaml httpx openai pytest
uv pip install --python .venv\Scripts\python.exe --no-deps -e .

# 2. 确定性生成 4 表 DuckDB 脱敏仿真数据集
.venv\Scripts\python.exe -m atlas_mcp.cli init-db

# 3. 离线校验 50 题黄金真值基准与 6 类对抗陷阱护栏
.venv\Scripts\python.exe -m atlas_mcp.cli verify-golden

# 4. 运行全量 pytest 单元测试
.venv\Scripts\python.exe -m pytest -v
```

## 启动标准 MCP Server（`stdio` 模式）

```json
{
  "mcpServers": {
    "atlas-semantic-mcp": {
      "command": "E:\\project\\atlas-semantic-mcp\\.venv\\Scripts\\python.exe",
      "args": ["-m", "atlas_mcp.cli", "serve-mcp"]
    }
  }
}
```

暴露 4 个只读工具：
1. `list_confirmed_metrics`：仅返回通过 5 重 `source-confirmed` 门禁的指标，自动屏蔽 `draft/TBD` 指标。
2. `get_metric_lineage_and_boundary`：返回官方公式、真相源、禁止聚合/下钻边界与安全连接键。
3. `analyze_sql_lineage_and_guard`：`sqlglot` AST 提取表/列血缘并执行 `G0~G5` 护栏检查。
4. `execute_readonly_sql_with_guard`：校验放行后以 `read_only=True` 执行 DuckDB 查询，拦截时返回自修复指引。

## 运行真实模型 3 组消融评测（绝不内置伪造分数的假模型）

```powershell
# 方式 A：使用本机 codex CLI（分层抽样 12 题）
.venv\Scripts\python.exe -m atlas_mcp.cli run-eval --provider codex --arms raw_ddl,plain_rag,atlas_semantic_mcp --limit 12

# 方式 B：复制 .env.example 为 .env 并填入 OpenAI 兼容 API（如 DeepSeek / Qwen），跑全量 50 题
.venv\Scripts\python.exe -m atlas_mcp.cli run-eval --provider openai --arms raw_ddl,plain_rag,atlas_semantic_mcp --limit 50
```

评测报告自动输出至 `reports/eval-<timestamp>.md` 与 `reports/eval-<timestamp>.jsonl`。
