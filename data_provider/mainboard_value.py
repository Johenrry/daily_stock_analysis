"""Public valuations as of the previous completed trading session."""
from functools import lru_cache
import math
import re

import pandas as pd

from data_provider.mainboard_free import ERRORS, table

REPORT = "RPT_VALUEANALYSIS_DET"


def snapshot(day):
    date = pd.Timestamp(day).date()
    frame = table(REPORT, "SECUCODE,TRADE_DATE,BOARD_NAME,BOARD_CODE,TOTAL_SHARES,CLOSE_PRICE,PE_TTM,PB_MRQ",
                  f"(TRADE_DATE='{date}')")
    if (len(frame) < 4500 or frame.SECUCODE.duplicated().any()
            or not frame.TRADE_DATE.str.startswith(str(date)).all()):
        raise RuntimeError("Incomplete valuation coverage")
    for col in ("TOTAL_SHARES", "CLOSE_PRICE", "PE_TTM", "PB_MRQ"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    return frame.set_index("SECUCODE")


def historical_pe(code, day, pe):
    date = pd.Timestamp(day).date()
    data = table(REPORT, "SECUCODE,TRADE_DATE,PE_TTM", f'''(SECUCODE="{code}")(TRADE_DATE<='{date}')''',
                 250, "TRADE_DATE", first_page=True)
    values = pd.to_numeric(data.loc[(data.SECUCODE == code) & (data.TRADE_DATE.str[:10] <= str(date))]
                           .drop_duplicates("TRADE_DATE").PE_TTM, errors="coerce")
    values = values[values > 0]
    if len(values) >= 120:
        return (values <= pe).mean() * 100
    return None


@lru_cache(maxsize=128)
def heat(board, start, end):
    first, last = pd.Timestamp(start).date(), pd.Timestamp(end).date()
    data = table(REPORT, "SECUCODE,TRADE_DATE,CHANGE_RATE",
                 f'''(BOARD_CODE="{board}")(TRADE_DATE>='{first}')(TRADE_DATE<='{last}')''',
                 sort="TRADE_DATE,SECUCODE")
    daily = data.pivot(index="TRADE_DATE", columns="SECUCODE", values="CHANGE_RATE")
    daily = daily.apply(pd.to_numeric, errors="coerce").dropna(axis=1)
    if len(daily) != 20 or len(daily.columns) < 3:
        return "行业热度样本不足"
    returns = ((daily / 100 + 1).prod() - 1) * 100
    gain, breadth = returns.median(), (returns > 0).mean()
    label = "偏热" if gain >= 5 and breadth >= 0.65 else "偏冷" if gain <= -5 and breadth <= 0.35 else "中性或分化"
    return (f"截至 {end} 近20交易日同业 A 股热度{label}（{len(returns)} 只，"
            f"涨幅中位数 {gain:+.1f}%，上涨占比 {breadth:.0%}）")


def valuation(frame, code, price, growth, industry, days, rules):
    row = frame.loc[code]
    if not all(math.isfinite(v) and v > 0 for v in
               (row.CLOSE_PRICE, row.TOTAL_SHARES, row.PE_TTM, row.PB_MRQ, price, growth)):
        return None
    cap = price * row.TOTAL_SHARES / 1e8
    if cap <= 50 or not re.fullmatch(r"\d+", str(row.BOARD_CODE)):
        return None
    ratio = price / row.CLOSE_PRICE
    pe, pb = row.PE_TTM * ratio, row.PB_MRQ * ratio
    peg = pe / growth
    peers = frame[(frame.BOARD_CODE == row.BOARD_CODE) & (frame.index != code)]
    positives = peers.PE_TTM[peers.PE_TTM > 0]
    median = positives.median() if len(positives) >= 3 else None
    conservative = re.search("银行|房地产|地产开发|煤炭|钢铁|有色|石油|化工|水泥|航运", industry)
    if conservative:
        books = peers.PB_MRQ[peers.PB_MRQ > 0]
        if len(books) < 3 or pb > books.median():
            return None
    try:
        rank = historical_pe(code, days[-1], pe)
    except ERRORS:
        if peg >= rules.max_peg:
            raise
        rank = None
    reasonable = median is not None and rank is not None and pe <= median and rank <= 50
    if not reasonable and peg >= rules.max_peg:
        return None
    try:
        activity = heat(row.BOARD_CODE, days[-20], days[-1])
    except ERRORS:
        activity = "行业热度数据不可用"
    benchmark = f"{median:.1f}" if median else "样本不足"
    percentile = f"{rank:.0f}%" if rank is not None else "不足"
    basis = "PE 满足行业与自身分位" if reasonable else "历史增长 PEG 达标"
    if conservative:
        basis += "，PB 不高于同业中位"
    return (f"按 {days[-1]} 股本和估值基数估算，总市值 {cap:.2f} 亿元，PE(TTM) {pe:.2f}，"
            f"PB {pb:.2f}，PEG {peg:.2f}（扣非历史增速）。{row.BOARD_NAME} 同业 PE 中位 {benchmark}，"
            f"自身近250日正 PE 分位 {percentile}，{basis}。\n{activity}。")
