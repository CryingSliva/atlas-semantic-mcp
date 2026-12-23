"""确定性生成 100% 脱敏的欧洲跨境营销 4 表 DuckDB 仿真数据集。

数据特征刻意还原真实业务陷阱：
1. 辛普森悖论：高花费核心渠道（DE/google_ads）ROAS 较低（约 2.5~3.5），低花费长尾渠道
   （awin/impact）ROAS 极高（约 8.0~12.0），确保全局 AVG(daily_roas) 与真实加权 ROAS
   偏差 > 15%。
2. 双层真相边界：财务表 net_revenue_eur 与广告归因表 attr_revenue_eur 存在 15%~25% 偏差。
3. 告警触发：至少 2 个国家×月份的营销总费率 > 20%。
4. 粒度错配：dwd_trd_rolling_target_mi 为月粒度，直接 join 日粒度事实表会导致扇出重复统计。
5. 品牌营销边界：brand_marketing_spend_eur 仅存在于财务表，无渠道/活动粒度。
"""

from __future__ import annotations

import csv
import datetime as dt
import random
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

import duckdb

from atlas_mcp.paths import DEFAULT_DB_PATH

COUNTRIES: Tuple[str, ...] = ("DE", "UK", "FR", "NL", "BE", "IT", "ES", "EU_OTHER")

# (channel_code, base_spend_weight, roas_low, roas_high, cvr_base, ctr_base, attr_window_days)
CHANNELS: Tuple[Tuple[str, float, float, float, float, float, int], ...] = (
    ("google_ads", 3.6, 2.4, 3.2, 0.026, 0.028, 7),
    ("meta_ads", 2.8, 2.5, 3.4, 0.022, 0.019, 7),
    ("bing_ads", 1.2, 2.8, 3.6, 0.024, 0.025, 7),
    ("criteo", 0.35, 7.2, 9.8, 0.032, 0.015, 0),  # 0 表示以 GA4 为准
    ("rtb_house", 0.32, 7.8, 10.6, 0.034, 0.014, 0),  # 0 表示以 GA4 为准
    ("amz_sp", 2.6, 2.6, 3.5, 0.055, 0.008, 7),
    ("amz_sb_cpc", 1.1, 2.7, 3.5, 0.042, 0.009, 7),
    ("amz_sb_vcpm", 0.45, 5.8, 7.8, 0.028, 0.006, 14),
    ("amz_sd", 0.40, 6.2, 8.4, 0.030, 0.007, 14),
    ("amz_dsp", 0.55, 5.2, 7.1, 0.018, 0.005, 14),
    ("awin", 0.14, 8.8, 12.2, 0.048, 0.022, 30),
    ("impact", 0.12, 9.2, 12.6, 0.050, 0.024, 30),
)

COUNTRY_WEIGHT: Dict[str, float] = {
    "DE": 2.3,
    "UK": 1.8,
    "FR": 1.25,
    "NL": 0.72,
    "BE": 0.52,
    "IT": 0.90,
    "ES": 0.85,
    "EU_OTHER": 0.65,
}

COUNTRY_CURRENCY: Dict[str, str] = {
    "DE": "EUR",
    "UK": "GBP",
    "FR": "EUR",
    "NL": "EUR",
    "BE": "EUR",
    "IT": "EUR",
    "ES": "EUR",
    "EU_OTHER": "EUR",
}

SCHEMA_DDL = """
CREATE OR REPLACE TABLE dws_adv_eu_campaign_stat_ds (
    dt DATE NOT NULL,
    country_code VARCHAR NOT NULL,
    channel_code VARCHAR NOT NULL,
    ad_type VARCHAR NOT NULL,
    campaign_id VARCHAR NOT NULL,
    campaign_name VARCHAR NOT NULL,
    currency_code VARCHAR NOT NULL,
    spend_eur DOUBLE NOT NULL,
    impressions BIGINT NOT NULL,
    clicks BIGINT NOT NULL,
    add_to_cart BIGINT NOT NULL,
    orders BIGINT NOT NULL,
    attr_revenue_eur DOUBLE NOT NULL,
    attribution_window_days INTEGER NOT NULL,
    daily_roas DOUBLE,
    daily_cvr DOUBLE
);

CREATE OR REPLACE TABLE dws_fin_eu_payment_ds (
    dt DATE NOT NULL,
    country_code VARCHAR NOT NULL,
    sales_channel VARCHAR NOT NULL,
    net_revenue_eur DOUBLE NOT NULL,
    ad_spend_fin_eur DOUBLE NOT NULL,
    brand_marketing_spend_eur DOUBLE NOT NULL,
    channel_commission_eur DOUBLE NOT NULL,
    platform_service_fee_eur DOUBLE NOT NULL,
    fba_storage_fee_eur DOUBLE NOT NULL,
    gross_profit_eur DOUBLE NOT NULL
);

CREATE OR REPLACE TABLE dwd_trd_rolling_target_mi (
    month_str VARCHAR NOT NULL,
    country_code VARCHAR NOT NULL,
    target_net_revenue_eur DOUBLE NOT NULL,
    target_marketing_fee_rate DOUBLE NOT NULL,
    target_roas DOUBLE NOT NULL
);

CREATE OR REPLACE TABLE dim_adv_eu_campaign_baseline (
    month_str VARCHAR NOT NULL,
    country_code VARCHAR NOT NULL,
    channel_code VARCHAR NOT NULL,
    prev_month_avg_roas DOUBLE NOT NULL,
    prev_month_avg_cvr DOUBLE NOT NULL,
    ltv_cac_health_line DOUBLE NOT NULL,
    fee_rate_alert_threshold DOUBLE NOT NULL
);
"""


def _iter_dates(start: dt.date, days: int) -> List[dt.date]:
    return [start + dt.timedelta(days=offset) for offset in range(days)]


def generate_rows(seed: int = 202603) -> Dict[str, List[Tuple[Any, ...]]]:
    rng = random.Random(seed)
    dates = _iter_dates(dt.date(2026, 1, 1), 90)  # 2026-01-01 ~ 2026-03-31

    adv_rows: List[Tuple[Any, ...]] = []
    fin_rows: List[Tuple[Any, ...]] = []

    # 按 (month_str, country_code, channel_code) 聚合生成基准表
    cc_month_agg: Dict[Tuple[str, str, str], List[float]] = {}
    # 按 (month_str, country_code) 汇总财务收入以派生合理滚动目标
    fin_month_rev: Dict[Tuple[str, str], float] = {}
    fin_month_spend: Dict[Tuple[str, str], float] = {}
    adv_month_rev: Dict[Tuple[str, str], float] = {}
    adv_month_spend: Dict[Tuple[str, str], float] = {}

    for day in dates:
        month_str = day.strftime("%Y-%m")
        dow_factor = 1.12 if day.weekday() in (4, 5, 6) else 0.96
        month_growth = {"2026-01": 0.95, "2026-02": 1.0, "2026-03": 1.08}[month_str]

        for country in COUNTRIES:
            c_weight = COUNTRY_WEIGHT[country]
            currency = COUNTRY_CURRENCY[country]
            daily_country_adv_spend = 0.0
            daily_country_attr_rev = 0.0

            for ch_code, ch_weight, roas_lo, roas_hi, cvr_base, ctr_base, attr_win in CHANNELS:
                # 控制总行数约 10,000+（90 * 8 * 12 = 8,640 销售行 + 额外品牌活动行）
                spend = round(
                    rng.uniform(320.0, 520.0) * c_weight * ch_weight * dow_factor * month_growth,
                    2,
                )
                cpc = rng.uniform(0.55, 1.35) * (1.15 if ch_code in ("google_ads", "bing_ads") else 0.85)
                clicks = max(12, int(round(spend / cpc)))
                ctr = max(0.003, ctr_base * rng.uniform(0.85, 1.18))
                impressions = max(clicks * 10, int(round(clicks / ctr)))
                cvr = max(0.005, cvr_base * rng.uniform(0.82, 1.18))
                orders = max(1, int(round(clicks * cvr)))
                atc = max(orders, int(round(clicks * min(0.35, cvr * rng.uniform(2.6, 3.8)))))
                roas = rng.uniform(roas_lo, roas_hi)
                attr_rev = round(spend * roas, 2)
                daily_roas = round(attr_rev / spend, 4) if spend > 0 else None
                daily_cvr = round(orders / clicks, 4) if clicks > 0 else None

                camp_id = f"CMP_{country}_{ch_code.upper()}_CV01"
                camp_name = f"{country}|{ch_code}|cv|sales_main"
                adv_rows.append(
                    (
                        day,
                        country,
                        ch_code,
                        "sales_ad",
                        camp_id,
                        camp_name,
                        currency,
                        spend,
                        impressions,
                        clicks,
                        atc,
                        orders,
                        attr_rev,
                        attr_win,
                        daily_roas,
                        daily_cvr,
                    )
                )
                daily_country_adv_spend += spend
                daily_country_attr_rev += attr_rev

                key_cc = (month_str, country, ch_code)
                bucket = cc_month_agg.setdefault(key_cc, [0.0, 0.0, 0.0, 0.0])
                bucket[0] += attr_rev
                bucket[1] += spend
                bucket[2] += orders
                bucket[3] += clicks

                key_mc = (month_str, country)
                adv_month_rev[key_mc] = adv_month_rev.get(key_mc, 0.0) + attr_rev
                adv_month_spend[key_mc] = adv_month_spend.get(key_mc, 0.0) + spend

            # 每周三、日为核心 4 国增加少量 brand_ad 曝光行，使广告表共约 9,000+ 行
            if day.weekday() in (2, 6) and country in ("DE", "UK", "FR", "NL"):
                b_spend = round(rng.uniform(450.0, 850.0) * c_weight * 0.35, 2)
                b_impr = int(round(b_spend * rng.uniform(180, 260)))
                b_clicks = max(20, int(round(b_impr * rng.uniform(0.008, 0.015))))
                b_atc = max(2, int(round(b_clicks * 0.04)))
                b_orders = max(1, int(round(b_clicks * 0.006)))
                b_rev = round(b_spend * rng.uniform(0.9, 1.5), 2)
                adv_rows.append(
                    (
                        day,
                        country,
                        "meta_ads",
                        "brand_ad",
                        f"CMP_{country}_META_BRD01",
                        f"{country}|meta|brand_awareness",
                        currency,
                        b_spend,
                        b_impr,
                        b_clicks,
                        b_atc,
                        b_orders,
                        b_rev,
                        7,
                        round(b_rev / b_spend, 4),
                        round(b_orders / b_clicks, 4),
                    )
                )
                daily_country_adv_spend += b_spend
                daily_country_attr_rev += b_rev

            # 财务表：按 amazon (62%) / shopify (38%) 拆两行，共 90 * 8 * 2 = 1,440 行
            # 刻意构造双层真相偏差（财务净收入低于广告归因收入约 15%~25%，模拟退货/未税/折扣与重归因）
            rev_discount_ratio = rng.uniform(0.76, 0.84)
            # 刻意让 IT 和 ES 在 2026-02 / 2026-03 总费率 > 20%（触发营销总费率告警）
            is_high_fee_alert = (country in ("IT", "ES") and month_str in ("2026-02", "2026-03"))
            country_net_rev = daily_country_attr_rev * rev_discount_ratio
            if is_high_fee_alert:
                country_net_rev *= 0.80  # 收入偏低导致费率推升至 > 20%

            for sales_ch, share in (("amazon", 0.62), ("shopify", 0.38)):
                s_rev = round(country_net_rev * share, 2)
                ad_fin = round(daily_country_adv_spend * share * rng.uniform(0.88, 0.96), 2)
                brand_fin = round(s_rev * (0.018 if not is_high_fee_alert else 0.032), 2)
                if sales_ch == "amazon":
                    commission = round(s_rev * (0.075 if not is_high_fee_alert else 0.095), 2)
                    service_fee = round(s_rev * 0.012, 2)
                    # FBA 仓储费刻意显著（约 4%~6%），误算入分子会导致费率严重虚高
                    fba_storage = round(s_rev * rng.uniform(0.045, 0.062), 2)
                else:
                    commission = round(s_rev * 0.022, 2)
                    service_fee = round(s_rev * 0.016, 2)
                    fba_storage = 0.0

                if is_high_fee_alert:
                    ad_fin = round(ad_fin * 1.18, 2)

                gross_profit = round(
                    s_rev * 0.48 - ad_fin - brand_fin - commission - service_fee - fba_storage,
                    2,
                )
                fin_rows.append(
                    (
                        day,
                        country,
                        sales_ch,
                        s_rev,
                        ad_fin,
                        brand_fin,
                        commission,
                        service_fee,
                        fba_storage,
                        gross_profit,
                    )
                )
                key_mc = (month_str, country)
                fin_month_rev[key_mc] = fin_month_rev.get(key_mc, 0.0) + s_rev
                fin_month_spend[key_mc] = fin_month_spend.get(key_mc, 0.0) + ad_fin

    # 月度目标表：24 行（3 * 8）
    target_rows: List[Tuple[Any, ...]] = []
    for month_str in ("2026-01", "2026-02", "2026-03"):
        for country in COUNTRIES:
            actual_rev = fin_month_rev[(month_str, country)]
            # 刻意让不同国家有超额达成与未达成两种情况
            factor = rng.uniform(0.92, 1.12)
            target_rev = round(actual_rev * factor, 2)
            target_fee_rate = 0.16 if country in ("DE", "UK", "FR") else 0.18
            target_roas = round(
                adv_month_rev[(month_str, country)] / adv_month_spend[(month_str, country)] * rng.uniform(0.95, 1.08),
                2,
            )
            target_rows.append((month_str, country, target_rev, target_fee_rate, target_roas))

    # 基准表：288 行（3 * 8 * 12）
    baseline_rows: List[Tuple[Any, ...]] = []
    months = ("2026-01", "2026-02", "2026-03")
    for idx, month_str in enumerate(months):
        prev_month = months[idx - 1] if idx > 0 else "2026-01"
        for country in COUNTRIES:
            for ch_code, *_ in CHANNELS:
                rev_sum, sp_sum, ord_sum, clk_sum = cc_month_agg[(prev_month, country, ch_code)]
                prev_roas = round(rev_sum / sp_sum, 4) if sp_sum > 0 else 0.0
                prev_cvr = round(ord_sum / clk_sum, 4) if clk_sum > 0 else 0.0
                # 1 月无真实上月时加轻微扰动模拟上月均值
                if idx == 0:
                    prev_roas = round(prev_roas * rng.uniform(0.92, 1.06), 4)
                    prev_cvr = round(prev_cvr * rng.uniform(0.92, 1.06), 4)
                baseline_rows.append((month_str, country, ch_code, prev_roas, prev_cvr, 3.0, 0.20))

    return {
        "dws_adv_eu_campaign_stat_ds": adv_rows,
        "dws_fin_eu_payment_ds": fin_rows,
        "dwd_trd_rolling_target_mi": target_rows,
        "dim_adv_eu_campaign_baseline": baseline_rows,
    }


def init_database(db_path: Path | None = None, seed: int = 202603) -> Dict[str, int]:
    """初始化或重建 DuckDB 仿真数据库并返回各表行数。"""
    target = Path(db_path) if db_path else DEFAULT_DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()

    rows_by_table = generate_rows(seed=seed)
    counts: Dict[str, int] = {}

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        with duckdb.connect(str(target)) as con:
            con.execute(SCHEMA_DDL)
            for table_name, rows in rows_by_table.items():
                csv_path = tmp_root / f"{table_name}.csv"
                with csv_path.open("w", encoding="utf-8", newline="") as fh:
                    writer = csv.writer(fh)
                    writer.writerows(rows)
                posix_csv = csv_path.as_posix()
                con.execute(f"COPY {table_name} FROM '{posix_csv}' (FORMAT CSV, HEADER FALSE)")
                counts[table_name] = int(con.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0])

    return counts
