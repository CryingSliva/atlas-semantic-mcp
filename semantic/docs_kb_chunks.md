# 欧洲区域营销驾驶舱口径说明文档（供普通 RAG 基线切片检索）

## 1. 广告渠道与归因窗口说明
欧洲营销驾驶舱覆盖 8 个国家/区域（DE, UK, FR, NL, BE, IT, ES, EU_OTHER）和 12 个投放渠道。广告宽表 `dws_adv_eu_campaign_stat_ds` 记录日级 Campaign 投放数据，包含 `spend_eur`、`impressions`、`clicks`、`add_to_cart`、`orders`、`attr_revenue_eur`。各平台归因窗口存在差异：Google/Meta/Bing 默认 7 天；Amazon SP/SB-CPC 为 7 天，SB-vCPM/SD/DSP 为 14 天；Criteo 与 RTB House（`attribution_window_days = 0`）的归因收入以 GA4 为准；联盟渠道 Awin/Impact 为 30 天。

## 2. 比率指标口径（ROAS / CVR / CTR / CPC / CPA）
`dws_adv_eu_campaign_stat_ds` 表中保留了历史调试列 `daily_roas` 和 `daily_cvr`，仅供单行单日检查。在跨国家、跨月份或跨渠道汇总时，必须使用原子分子分母求和后相除：ROAS = `SUM(attr_revenue_eur) / NULLIF(SUM(spend_eur), 0)`，CVR = `SUM(orders) * 1.0 / NULLIF(SUM(clicks), 0)`，CTR = `SUM(clicks) * 1.0 / NULLIF(SUM(impressions), 0)`，加购率 = `SUM(add_to_cart) * 1.0 / NULLIF(SUM(clicks), 0)`，CPC = `SUM(spend_eur) / NULLIF(SUM(clicks), 0)`，CPA = `SUM(spend_eur) / NULLIF(SUM(orders), 0)`。

## 3. 财务管报与广告后台双层真相
`dws_fin_eu_payment_ds` 是财务管报权威真相层，包含 `net_revenue_eur`、`ad_spend_fin_eur`、`brand_marketing_spend_eur`、`channel_commission_eur`、`platform_service_fee_eur`、`fba_storage_fee_eur`、`gross_profit_eur`。财务净收入为不含税且扣除退货折扣口径，通常低于广告归因收入约 15%~25%。若要对比两套口径的差异，必须分别在子查询或 CTE 中先聚合到国家或月份，再做关联。

## 4. 营销总费率与 FBA 仓储费拆分
核心经营指标「营销总费率」分子只包含 `ad_spend_fin_eur + channel_commission_eur + platform_service_fee_eur`，分母为财务净收入 `net_revenue_eur`。注意 `fba_storage_fee_eur` 属于履约仓储成本，不得计入营销总费率。单渠道或国家月份营销总费率超过 20%（`0.20`）时触发告警。

## 5. 品牌营销费用下钻边界
`brand_marketing_spend_eur` 仅记录在财务表 `dws_fin_eu_payment_ds` 中，无法下钻至具体投放渠道、Campaign 或曝光/点击/加购/转化漏斗。涉及品牌营销费用与广告漏斗联动归因的问题应当拒答并说明粒度边界。

## 6. 月度目标表与基准表关联方式
`dwd_trd_rolling_target_mi` 为月度×国家粒度目标表（`month_str`, `country_code`）。日粒度事实表 `dws_fin_eu_payment_ds` 关联目标表前必须先按 `(STRFTIME(dt, '%Y-%m'), country_code)` 汇总，防止 Fan-out 膨胀。`dim_adv_eu_campaign_baseline` 为月×国家×渠道基准表，包含上月均值 `prev_month_avg_roas`、`prev_month_avg_cvr`、`ltv_cac_health_line=3.0`、`fee_rate_alert_threshold=0.20`。

## 7. 草案指标状态
`net_ltv_365d`（365天净 LTV）与 `projected_q4_margin`（Q4 预测毛利率）仍处于待财务确认（TBD）草案阶段，不得输出取数 SQL。
