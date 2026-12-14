"""沪深主板筛选。历史窗口不含信号当天，价格以当日为基准。"""
from dataclasses import dataclass
import math
import re

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class Rules:
    min_roe: float = 15
    max_debt: float = 60
    min_growth: float = 10
    min_cash_cover: float = 0.8
    max_peg: float = 1.5
    min_volume_multiple: float = 2
    max_base_width: float = 0.35
    min_turnover_k: int = 100_000  # 千元


def eligible(code, name):
    return (bool(re.fullmatch(r"(?:60[0135]\d{3}\.SH|00[0123]\d{3}\.SZ)", code))
            and not re.search("ST|退", name.upper().replace(" ", "")))


def quality(reports, today, rules, industry):
    data = reports.loc[(reports.ann_date < today) & (reports.end_date < today)]
    data = data.sort_values(["end_date", "ann_date"]).drop_duplicates("end_date", keep="last")
    years = data[data.end_date.str.endswith("1231")].tail(4)
    if len(years) != 4 or not industry:
        return None
    base, y, q = years.iloc[0], years.iloc[-1], data.iloc[-1]
    if (int(y.end_date[:4]) - int(base.end_date[:4]) != 3
            or (pd.Timestamp(today) - pd.Timestamp(y.end_date)).days > 490
            or (pd.Timestamp(today) - pd.Timestamp(q.end_date)).days > 210):
        return None
    recent = years.tail(3)
    roe = recent.adj_roe.fillna(recent.roe)
    values = [*years.sales, *years.profit_dedt, *recent.cash, *recent.net, q.profit_dedt, *roe]
    if not all(pd.notna(v) and math.isfinite(v) and v > 0 for v in values):
        return None
    growth = [100 * ((y[k] / base[k]) ** (1 / 3) - 1) for k in ("sales", "profit_dedt")]
    coverage = recent.cash.sum() / recent.net.sum()
    if (roe.mean() < rules.min_roe or min(growth) + 1e-9 < rules.min_growth
            or coverage < rules.min_cash_cover):
        return None
    if "银行" in industry:
        if not (12 <= q.capital <= 100 and 0 <= q.npl <= 2):
            return None
        leverage = f"资本充足率 {q.capital:.1f}%，不良率 {q.npl:.2f}%"
    else:
        if re.search("证券|保险|多元金融|非银金融|信托", industry):
            return None  # No comparable solvency measures in this feed.
        if not 0 <= q.debt_to_assets <= rules.max_debt:
            return None
        leverage = f"负债率 {q.debt_to_assets:.1f}%"
    basis = "扣非" if recent.adj_roe.notna().all() else "扣非缺失年份用加权"
    text = (f"{base.end_date[:4]}–{y.end_date[:4]} 营收、扣非净利年复合增长 {growth[0]:.1f}%、"
            f"{growth[1]:.1f}%。近三年平均 ROE {roe.mean():.1f}%（{basis}），经营现金流逐年为正，"
            f"累计为归母利润 {coverage:.2f} 倍。{q.end_date} {leverage}。")
    return text, growth[1]


@dataclass(frozen=True)
class Quote:
    price: float
    previous: float
    opening: float
    volume: float
    stamp: str
    high: float | None = None
    low: float | None = None


def parse_quote(payload, day, noon):
    f = payload.split("~")
    if len(f) < 41 or f[40].strip() in ("D", "S"):
        return None
    stamp = f[30]
    if len(stamp) != 14 or not stamp.isdigit() or stamp[:8] != day:
        return None
    if not ("113000" <= stamp[8:] < "130000" if noon else stamp[8:] >= "150000"):
        return None
    try:
        values = [float(f[i]) for i in (3, 4, 5, 6)]
    except ValueError:
        return None
    if all(math.isfinite(x) and x > 0 for x in values):
        try:
            high, low = float(f[33]), float(f[34])
        except ValueError:
            high = low = None
        return Quote(*values, stamp, high, low)


def descending_resistance(high):
    """用最近一对有效波峰连线，返回昨日和今日线值。high 不含今天。"""
    n = len(high)
    peaks = [i for i in range(2, n - 2)
             if high[i] > max(high[i-2:i]) and high[i] >= max(high[i+1:i+3])]
    for j in reversed(peaks):
        for i in reversed(peaks):
            if j - i < 5 or high[j] > high[i] * 0.98:
                continue
            slope = (high[j] - high[i]) / (j - i)
            line = high[i] + slope * np.arange(n - i + 1)
            if np.all(high[i:] <= line[:-1] + 1e-8):
                return line[-2], line[-1]
    return None


def adjustment_factors(close, previous, quote):
    # 每日除权参考价与实际前收的比例，向前累积
    return np.cumprod((np.r_[previous[1:], quote.previous] / close)[::-1])[::-1]


def pullback(c, low, volume, quote):
    p = quote.price
    series = np.r_[c, p]
    ma = [series[-n:].mean() for n in (5, 10, 20, 60)]
    if not (p >= ma[0] > ma[1] > ma[2] > ma[3] and p <= ma[2] * 1.10):
        return None
    if any(p <= c[-n] for n in (5, 10, 20, 60)):
        return None
    # A fresh bullish alignment, followed by a 1–5 session retracement.
    peak = len(c) - 6 + int(c[-6:].argmax())
    length = len(c) - 1 - peak
    if not length or not 0.02 <= 1 - c[-1] / c[peak] <= 0.08:
        return None

    def aligned(end):
        return c[end-5:end].mean() > c[end-10:end].mean() > c[end-20:end].mean()

    if not aligned(peak + 1) or all(aligned(i) for i in range(41, peak + 2)):
        return None
    floor = low[peak+1:].min()
    support = c[-10:].mean()
    if not c[-20:].mean() * 0.98 <= floor <= support * 1.02:
        return None
    avg = volume[peak+1:].mean()
    if avg > 0.8 * volume[peak-4:peak+1].mean() or quote.volume < avg * 1.2:
        return None
    return (f"趋势初期缩量回调（MA5/10/20/60 多头向上，回调 {length} 日后放量收复短均线）。"
            f"回调低点 {floor:.2f} 元，收盘跌破则失效。参考目标为前期收盘高点 {c[peak]:.2f} 元。"
            if p < c[peak] else None)


def technical(h, quote, rules):
    # h 按交易日从早到晚排列，要求连续 60 个交易日有效
    if len(h) != 60:
        return None
    raw = h[["close", "pre_close", "high", "low", "vol", "amount"]].to_numpy(dtype=float)
    if not np.isfinite(raw).all() or raw.min() <= 0 or raw[-20:, 5].mean() < rules.min_turnover_k:
        return None
    v20, v30 = (quote.volume / raw[-n:, 4].mean() for n in (20, 30))
    factor = adjustment_factors(raw[:, 0], raw[:, 1], quote)
    c, high, low = raw[:, :1].ravel() * factor, raw[:, 2] * factor, raw[:, 3] * factor
    p = quote.price
    if p <= max(quote.previous, quote.opening):
        return None
    retrace = pullback(c, low, raw[:, 4], quote)
    if retrace:
        return retrace + f" 当日量为前20/30日均量 {v20:.2f}/{v30:.2f} 倍。"
    if min(v20, v30) < rules.min_volume_multiple:
        return None
    bottom, roof = low.min(), high.max()
    if roof <= bottom:
        return None
    base = (c[-1] - bottom) / (roof - bottom) <= 0.35
    patterns = []
    trend = descending_resistance(high) if base else None
    horizontal = high[-10:].max()
    if trend is not None:
        yesterday, today = trend
        level = max(today, horizontal)
        if c[-1] <= min(yesterday, horizontal) and p > level:
            why = f"放量突破下降趋势线 {today:.2f} 元和前10日水平压力位 {horizontal:.2f} 元"
            patterns.append(("底部双突破", why, level, low[-10:].min()))
    if (base and c[-1] < c[-6] and c[-1] <= c[-5:].mean()
            and p > max(high[-3:].max(), (c[-4:].sum() + p) / 5)):
        patterns.append(("底部弱转强", "前5日走弱后收复 MA5 并突破前3日高点", high[-3:].max(), low[-5:].min()))
    if p > roof and roof / bottom - 1 <= rules.max_base_width:
        patterns.append(("大区间突破", "突破前60日箱体上沿", roof, bottom))
    if not patterns:
        return None
    _, _, level, floor = patterns[0]
    width = level - floor
    targets = [level + k * width for k in (0.5, 1) if level + k * width > p + 0.005]
    goal = " / ".join(f"{x:.2f}" for x in targets) or "已越过量度目标，不外推"
    reason = "；".join(f"{name}（{why}）" for name, why, _, _ in patterns)
    return (f"{reason}。\n成交量 {quote.volume:,.0f} 手，为前20日均量 {v20:.2f} 倍、"
            f"前30日 {v30:.2f} 倍。\n按{patterns[0][0]}测算，突破位 {level:.2f}，"
            f"区间低点 {floor:.2f}，参考目标（元）{goal}。收盘跌回突破位下方，信号失效。")
