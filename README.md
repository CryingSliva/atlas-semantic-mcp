# Atlas-Semantic-MCP

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-2.4%2B-0A7E8C)
![sqlglot](https://img.shields.io/badge/AST-sqlglot%2030.x-4F46E5)
![DuckDB](https://img.shields.io/badge/Engine-DuckDB-FFF000?logo=duckdb&logoColor=black)
![Tests](https://img.shields.io/badge/pytest-14%20passed-22C55E)
![Golden%20Eval](https://img.shields.io/badge/verify--golden-50%2F50-16A34A)

面向 **Data+AI 数据智能平台** 的语义层 MCP Server、AST 级语义防幻觉护栏与 50 题 Text2SQL 黄金评测基准（100% 脱敏仿真数据，零外部企业依赖，开箱可复现）。

将企业级跨境营销数仓中最真实的口径陷阱——**辛普森悖论、财务管报 vs 广告归因双层真相、FBA 仓储费混算、日×月表 Fan-out 膨胀、品牌营销费用强行下钻**——从“靠 Prompt 口头叮嘱”升级为 **确定性 `sqlglot` AST 代码门禁 + `source-confirmed` 5 重定稿校验 + 可审计离线评测闭环**。

```mermaid
flowchart LR
    Agent["LLM / AI Agent<br/>(Claude / Codex / Eval Runner)"] -->|"stdio MCP"| MCP["Atlas-Semantic-MCP<br/>(4 个只读工具)"]
    MCP --> Sem["SemanticRegistry<br/>(12 指标 · 5 重 source-confirmed 门禁)"]
    MCP --> Guard["SQLGuard (sqlglot AST)<br/>(列血缘 + G0 只读 + G1~G5 语义护栏)"]
    Guard -->|"拦截 + 自修复指引"| Agent
    Guard -->|"放行 + 自动 LIMIT 200"| DB["DuckDB 脱敏仿真库<br/>(4 表 · 10,492 行)"]
```

## 实测消融结果（12 题分层抽样 · 真实 `codex-cli`）

- 完整原始报告：[`reports/eval-20261224-094038.md`](reports/eval-20261224-094038.md)
- 透明复评与 AST 合规审计：[`reports/eval-20261224-094038-audit.md`](reports/eval-20261224-094038-audit.md)
- 防泄漏设计：Codex 在空临时目录执行且禁读文件；`atlas_semantic_mcp` 组仅通过自然语言匹配指标上下文（零 `intent_metric` 标注泄漏）；保留原始初评报告不篡改，并显式记录 Q31/Q40 黄金列冗余误杀的修复与复评过程。

| 实验组 | 原始初评 EX | 修正列冗余误杀后 EX | SQL 护栏合规率 (G0~G5) | 应拒答拦截率 | 严格总通过率 (`EX∧Guard` / `Refuse`) | 平均耗时 (ms) | 总 Token |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `raw_ddl` | 60.0% | 80.0% | 90.0% | 50.0% | **66.7%** | 9780 | 237648 |
| `plain_rag` | 90.0% | 100.0% | 100.0% | 100.0% | **100.0%** | 8591 | 242414 |
| `atlas_semantic_mcp` | 80.0% | 100.0% | 100.0% | 100.0% | **100.0%** | 8426 | 258281 |

### 典型实测发现（为什么不能只靠裸 DDL 或纯 Prompt）

- **`raw_ddl` 在 12 题中真实踩中 4 个企业级雷区**：
  - **Q21 / Q22（口径错漏）**：将 `brand_marketing_spend_eur` 错算进营销总费率，同时漏掉 `channel_commission_eur` 与 `platform_service_fee_eur`；
  - **Q31（Fan-out 膨胀）**：未做 CTE 预聚合，直接将日表 `dws_fin_eu_payment_ds` 与月目标表 `dwd_trd_rolling_target_mi` 行级 `JOIN`（被 `SQLGuard` 审计命中 **`G3_FANOUT_JOIN`**）；
  - **Q46（幻觉强分摊）**：未拒答品牌费用下钻 `campaign_id`，反而凭空捏造 `c.channel_code = f.sales_channel`（广告渠道 ≠ 销售渠道）强行按花费分摊费用（被 `SQLGuard` 审计命中 **`G5_FORBIDDEN_BRAND_DRILLDOWN`**）。
- **客观边界说明**：在当前 7 小节洁净语料与强推理模型 `codex`（`effort=low`）的 12 题子集上，`plain_rag` 与 `atlas_semantic_mcp` 同获 `100.0%`；`MCP + AST Guard` 的核心差异化壁垒在于海量冲突文档下的 `source-confirmed` 硬过滤、低成本/弱模型下的 100% 确定性拦截与自修复，以及可审计的列级血缘输出。全量 50 题与多模型压测为下一阶段扩展项。

## 核心护栏（`sqlglot` AST）与 MCP 工具

| 护栏编号 | 拦截目标 |
| :--- | :--- |
| `G0_READONLY_SANDBOX` | 拦截多语句注入、DDL/DML/`PRAGMA`/`ATTACH`，自动追加 `LIMIT 200` |
| `G1_SIMPSON_PARADOX_RATIO` | 拦截 `AVG/SUM(daily_roas \| daily_cvr)`，提示改用原子分子分母重算 |
| `G2_DUAL_TRUTH_BOUNDARY` | 拦截广告表与财务表行级直连（允许先各自 CTE 聚合）、拦截广告收入作财务费用分母 |
| `G3_FANOUT_JOIN` | 拦截日粒度事实表与月粒度目标表 `dwd_trd_rolling_target_mi` 直接 `JOIN` |
| `G4_FBA_STORAGE_FEE_LEAKAGE` | 拦截将 `fba_storage_fee_eur` 混入营销总费率分子 |
| `G5_FORBIDDEN_BRAND_DRILLDOWN` | 拦截将财务品牌营销费用下钻至渠道/Campaign/漏斗字段 |

暴露 **4 个标准 `stdio` 只读 MCP 工具**（`mcp 2.4+` `MCPServer`）：
1. `list_confirmed_metrics`：仅返回通过 5 重 `source-confirmed` 门禁的指标，自动屏蔽 `draft/TBD` 指标。
2. `get_metric_lineage_and_boundary`：返回官方公式、真相源、禁止聚合/下钻边界与安全连接键。
3. `analyze_sql_lineage_and_guard`：`sqlglot` AST 提取表/列级血缘并执行 `G0~G5` 护栏检查。
4. `execute_readonly_sql_with_guard`：校验放行后以 `read_only=True` 执行 DuckDB 查询，拦截时返回自修复指引。

## 快速启动（1 分钟）

```powershell
# 1. 创建隔离环境并安装
uv venv .venv
uv pip install --python .venv\Scripts\python.exe sqlglot duckdb mcp pydantic pyyaml httpx openai pytest
uv pip install --python .venv\Scripts\python.exe --no-deps -e .

# 2. 确定性生成 4 表 DuckDB 脱敏仿真数据集（10,492 行；AVG(daily_roas) 与加权 ROAS 偏差 +63.12%）
.venv\Scripts\python.exe -m atlas_mcp.cli init-db

# 3. 离线校验 50 题黄金真值基准与 6 类对抗陷阱护栏
.venv\Scripts\python.exe -m atlas_mcp.cli verify-golden

# 4. 运行全量 pytest 单元测试（14 passed）
.venv\Scripts\python.exe -m pytest -v
```

## 接入 MCP 客户端（`stdio` 示例）

```json
{
  "mcpServers": {
    "atlas-semantic-mcp": {
      "command": "<path-to-repo>\\.venv\\Scripts\\python.exe",
      "args": ["-m", "atlas_mcp.cli", "serve-mcp"]
    }
  }
}
```

## 复现真实模型 3 组消融评测

```powershell
# 方式 A：使用本机 codex CLI（分层抽样 12 题 / 全量 50 题）
.venv\Scripts\python.exe -u -m atlas_mcp.cli run-eval --provider codex --arms raw_ddl,plain_rag,atlas_semantic_mcp --limit 12 --workers 3

# 方式 B：复制 .env.example 为 .env 并填入 OpenAI 兼容 API（如 DeepSeek / Qwen）
.venv\Scripts\python.exe -u -m atlas_mcp.cli run-eval --provider openai --arms raw_ddl,plain_rag,atlas_semantic_mcp --limit 50 --workers 3
```
