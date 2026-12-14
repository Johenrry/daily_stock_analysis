"""沪深主板自选股报告。自选股不受放量策略和财务门槛限制。"""
import math
import re

import numpy as np
import pandas as pd

from src.mainboard_rules import adjustment_factors, eligible
from src.stock_analyzer import StockTrendAnalyzer


def watch_codes(raw):
    codes = []
    skipped = 0
    for token in re.split(r"[,，;；\s]+", raw.upper().strip()):
        if not token:
            continue
        match = re.fullmatch(r"(?:(SH|SZ)\.?)?(\d{6})(?:\.?(SH|SZ))?", token)
        if match:
            prefix, number, suffix = match.groups()
            market = "SH" if number.startswith("6") else "SZ"
            code = f"{number}.{market}"
            if eligible(code, "") and (prefix or market) == (suffix or market) == market:
                if code not in codes:
                    codes.append(code)
                continue
        skipped += 1
    return codes, skipped


def fundamentals(reports, day):
    if reports is None or reports.empty:
        return "财报数据暂缺。"
    known = reports[(reports.ann_date < day) & (reports.end_date < day)].sort_values(["end_date", "ann_date"])
    if known.empty:
        return "暂无此前已披露的财报。"
    latest = known.iloc[-1]
    metrics = []
    for label, key in (("总营收同比", "tr_yoy"), ("扣非利润同比", "dt_netprofit_yoy"),
                       ("资产负债率", "debt_to_assets")):
        value = latest[key]
        if pd.notna(value) and math.isfinite(value):
            metrics.append(f"{label} {value:.1f}%")
    annual = known[known.end_date.str.endswith("1231")]
    if not annual.empty and pd.notna(annual.iloc[-1].roe):
        metrics.append(f"{annual.iloc[-1].end_date[:4]} 年 ROE {annual.iloc[-1].roe:.1f}%")
    return f"财报期 {latest.end_date}　" + ("，".join(metrics) or "指标暂缺")


def levels(values):
    return "、".join(dict.fromkeys(f"{v:.2f}" for v in values)) or "暂未识别"


def describe(code, name, quote, history, reports, day, *, context=None):
    title = f"**{name} {code}**"
    if not quote:
        return title + "　无有效快照，可能停牌或行情延迟。"
    change = (quote.price / quote.previous - 1) * 100
    if context is not None:
        context.update(code=code[:6], stock_name=name, date=str(pd.Timestamp(day).date()),
                       yesterday={"close": quote.previous},
                       today=dict(open=quote.opening, close=quote.price, high=quote.high, low=quote.low,
                                  pct_chg=round(change, 2), volume=quote.volume * 100))
    parts = [f"{title}　{quote.price:.2f} 元（{change:+.2f}%）"
             f"　{quote.stamp[8:10]}:{quote.stamp[10:12]}"]
    if history is None or len(history) != 60:
        parts.append("此前 60 个交易日行情不完整，暂不计算技术指标。")
    else:
        bars = history.sort_values("trade_date").reset_index(drop=True)
        values = bars[["close", "pre_close", "high", "low", "vol"]].to_numpy(dtype=float)
        if not np.isfinite(values).all() or values.min() <= 0:
            parts.append("日线存在无效价格或成交量，暂不计算技术指标。")
        else:
            factor = adjustment_factors(values[:, 0], values[:, 1], quote)
            data = pd.DataFrame({"date": bars.trade_date, "close": values[:, 0] * factor,
                                 "high": values[:, 2] * factor, "low": values[:, 3] * factor,
                                 "volume": values[:, 4]})
            data.loc[len(data)] = [day, quote.price, quote.high, quote.low, quote.volume]
            trend = StockTrendAnalyzer().analyze(data, code)
            if context is not None:
                context.update(trend_analysis=trend.to_dict(), ma_status=trend.ma_alignment)
                context["today"].update({k: round(getattr(trend, k), 2) for k in ("ma5", "ma10", "ma20", "ma60")})
            v20, v30 = (quote.volume / values[-n:, 4].mean() for n in (20, 30))
            parts.extend([
                f"趋势 {trend.trend_status.value}　成交量为前20日均量 {v20:.2f} 倍、前30日 {v30:.2f} 倍",
                f"MA5 {trend.ma5:.2f}　MA10 {trend.ma10:.2f}　MA20 {trend.ma20:.2f}　MA60 {trend.ma60:.2f}",
                f"MACD {trend.macd_status.value}　RSI(12) {trend.rsi_12:.1f}",
                f"参考支撑 {levels(trend.support_levels)}　参考压力 {levels(trend.resistance_levels)}",
            ])
    parts.append(fundamentals(reports, day))
    return "\n".join(parts)
