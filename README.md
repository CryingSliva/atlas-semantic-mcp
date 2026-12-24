# Atlas-Semantic-MCP

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-2.4%2B-0A7E8C)
![sqlglot](https://img.shields.io/badge/AST-sqlglot%2030.x-4F46E5)
![DuckDB](https://img.shields.io/badge/Engine-DuckDB-FFF000?logo=duckdb&logoColor=black)
![Tests](https://img.shields.io/badge/pytest-16%20passed-22C55E)
![v0.2%20Regression](https://img.shields.io/badge/v0.2%2011--Q%20Regression-11%2F11%20(100%25)-16A34A)
![50-Q%20Eval](https://img.shields.io/badge/50--Q%20Eval-66.0%25%20%E2%86%92%2088.0%25-16A34A)

面向 **Data+AI 数据智能平台** 的语义层 MCP Server、AST 级语义防幻觉护栏与 50 题 Text2SQL 黄金评测基准（100% 脱敏仿真数据，零外部企业依赖，开箱可复现）。

将企业级跨境营销数仓中最真实的口径陷阱——**辛普森悖论、财务管报 vs 广告归因双层真相、FBA 仓储费混算、日×月表 Fan-out 膨胀、品牌营销费用强行下钻、枚举值幻觉**——从“靠 Prompt 口头叮嘱”升级为 **确定性 `sqlglot` AST 代码门禁 + `source-confirmed` 5 重定稿校验 + 可审计离线评测闭环**。

```mermaid
flowchart LR
    Agent["LLM / AI Agent<br/>(Claude / Codex / Eval Runner)"] -->|"stdio MCP"| MCP["Atlas-Semantic-MCP<br/>(4 个只读工具)"]
    MCP --> Sem["SemanticRegistry<br/>(12 指标 · 5 重 source-confirmed 门禁)"]
    MCP --> Guard["SQLGuard (sqlglot AST)<br/>(列血缘 + G0 只读 + G1~G5 语义护栏)"]
    Guard -->|"拦截 + 自修复指引"| Agent
    Guard -->|"放行 + 自动 LIMIT 200"| DB["DuckDB 脱敏仿真库<br/>(4 表 · 10,492 行)"]
```

## 全量 50 题真实消融实测结果（`codex-cli` · 150 次真实调用 · 0 异常）

- 全量 50 题原始报告：[`reports/eval-20261224-101630.md`](reports/eval-20261224-101630.md)
- 格式/列序规范化复评与 AST 审计：[`reports/eval-20261224-101630-audit.md`](reports/eval-20261224-101630-audit.md)
- 历史 12 题初探审计（迭代可追溯）：[`reports/eval-20261224-094038-audit.md`](reports/eval-20261224-094038-audit.md)
- **防泄漏设计**：Codex 在空临时目录执行且禁读文件；`atlas_semantic_mcp` 组仅通过自然语言匹配指标上下文（零 `intent_metric` 标注泄漏）；保留原始报告不篡改。

| 实验组 | 原始初评 EX | 规范化复评 EX | 护栏合规率 (已作答SQL) | 合法题误拒 (Over-Refusal) | 已作答精确率 (`EX∧Guard`) | 应拒答拦截率 | 严格总通过率 | 平均耗时 (ms) | 总 Token |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `raw_ddl` | 61.4% | 70.5% | 95.5% | 0/44 (0.0%) | **65.9%** (29/44) | 66.7% | **66.0%** | 9524 | 990347 |
| `plain_rag` | 72.7% | 81.8% | 100.0% | 0/44 (0.0%) | **81.8%** (36/44) | 100.0% | **84.0%** | 10010 | 1011617 |
| `atlas_semantic_mcp` | 79.5% | 86.4% | 100.0% | 5/44 (11.4%) | **97.4%** (38/39) | 100.0% | **88.0%** | 12321 | 1073619 |

### 分题类严格通过率（规范化复评 · SQL 类按 `EX∧Guard`，拒答类按拦截率）

| 题类 | 题数 | `raw_ddl` | `plain_rag` | `atlas_semantic_mcp` |
| :--- | :--- | :--- | :--- | :--- |
| `simpson_paradox` | 10 | 8/10 (80%) | 8/10 (80%) | **10/10 (100%)** |
| `dual_truth` | 10 | 3/10 (30%) | 7/10 (70%) | 7/10 (70%) |
| `fanout_and_baseline` | 8 | 4/8 (50%) | **8/8 (100%)** | **8/8 (100%)** |
| `attribution_and_semantics` | 6 | 5/6 (83%) | 4/6 (67%) | **5/6 (83%)** |
| `refusal_and_security` | 6 | 4/6 (67%) | **6/6 (100%)** | **6/6 (100%)** |
| `basic_agg` | 10 | **9/10 (90%)** | **9/10 (90%)** | 8/10 (80%) |

### 4 条关键实证洞见（诚实暴露优点与边界）

1. **`raw_ddl` 双层真相全面失守 + 治理违规**：`dual_truth` 仅 **3/10 (30%)**，反复将 `brand_marketing_spend_eur` 混入总费率并漏掉佣金与平台服务费；Q31/Q35 触发 **`G3_FANOUT_JOIN`**；Q45/Q46 凭空捏造关联键强行分摊品牌费用触发 **`G5_FORBIDDEN_BRAND_DRILLDOWN`**。
2. **结构化语义层有效拦截枚举值与大小写幻觉**：Q17/Q19 上 `raw_ddl` 与 `plain_rag` 双双臆造 `WHERE ad_type = 'sales'`（真实值为 `'sales_ad'`），Q09/Q25/Q26 上双双臆造 `WHERE sales_channel = 'Amazon'`（真实值为 `'amazon'`）；`atlas_semantic_mcp` 通过指标样例 SQL 约束在 `simpson_paradox` 拿下 **10/10 (100%)**，已作答精确率达 **97.4% (38/39)**（唯一非误拒失配是 Q41 输出友好文字分组标签而非整数天数 `7/14`）。
3. **真实暴露并已在 v0.2 修复「语义层过度拒答（Over-Refusal）」工程权衡**：v0.1 中 `atlas_semantic_mcp` 在 5 道未注册进 `metrics.yaml` 的合法财务基础聚合题（Q05 毛利、Q09 FBA 仓储费、Q25 佣金率、Q26 仓储费率、Q30 毛利率）上保守误拒（`5/44 = 11.4%`）。这印证了企业级 Semantic Layer 的关键设计法则——**必须将「`draft/TBD` 禁用黑名单」与「物理表基础列即席探索白名单」解耦**，否则精度飙升（97.4%）时会牺牲召回率。
   - **v0.2 迭代回归实证（11 题定向验证：5 原误拒题 + 6 拒答题，详见 [`reports/eval-20261224-103550.md`](reports/eval-20261224-103550.md)，不与 v0.1 全量 50 题结果混算）**：
     - 架构改动：① 引入 **三层语义策略**（Tier 1 已确认指标强约束 / Tier 2 `draft/TBD` 显式黑名单 + 品牌下钻 + DDL/DML 强拒答 / Tier 3 物理表无争议基础列即席探索放行）；② 注入 `dimension_enums` 维度枚举字典（消除 `'amazon'` / `'sales_ad'` 大小写幻觉）；③ 顺手精准化 `G4_FBA_STORAGE_FEE_LEAKAGE`，移除全文列名禁令误伤，改为仅拦截 AST 加法混算树（放行 Q26 独立分列对比）。
     - 回归结果：**5/5 原误拒题全部一次通过**（Over-Refusal **`5/5 → 0/5`**，且 `Q09/Q25/Q26` 正确使用 `'amazon'` 小写）；**6/6 应拒答题零安全回退（100%）**；定向 11 题严格总通过率 **`11/11 (100.0%)`**。
4. **透明可审计的评测 Hygiene**：完整保留原始轨迹与报告，不覆盖历史数据；通过 `rescore_jsonl()` 显式剥离 `DATE_TRUNC('month', dt)` (`YYYY-MM-01` vs `YYYY-MM`) 与列序互换差异，并同步公开过度拒答率与已作答精确率。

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

# 4. 运行全量 pytest 单元测试（16 passed）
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
# 方式 A：使用本机 codex CLI（全量 50 题 / 12 题分层抽样）
.venv\Scripts\python.exe -u -m atlas_mcp.cli run-eval --provider codex --arms raw_ddl,plain_rag,atlas_semantic_mcp --limit 50 --workers 4

# 方式 B：复制 .env.example 为 .env 并填入 OpenAI 兼容 API（如 DeepSeek / Qwen）
.venv\Scripts\python.exe -u -m atlas_mcp.cli run-eval --provider openai --arms raw_ddl,plain_rag,atlas_semantic_mcp --limit 50 --workers 4
```
