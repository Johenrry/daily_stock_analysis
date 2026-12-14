"""Free mainboard data. Daily volume is in lots, turnover is in thousands of yuan."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import re
import subprocess
import sys
import time

import pandas as pd
import requests

from src.mainboard_rules import parse_quote

CACHE = Path(".mainboard-cache")
COLUMNS = ["ts_code", "trade_date", "open", "close", "pre_close", "high", "low", "vol", "amount"]
ERRORS = (requests.RequestException, ValueError, TypeError, KeyError, IndexError, RuntimeError, OSError)


def table(report, columns, where="", size=5000, sort="SECUCODE", *, first_page=False):
    params = dict(reportName=report, columns=columns, pageSize=size, sortColumns=sort,
                  sortTypes=",".join(["-1"] * len(sort.split(","))), filter=where)
    for base in ("https://datacenter-web.eastmoney.com/api/data/v1/get",
                 "https://datacenter.eastmoney.com/securities/api/data/v1/get"):
        try:
            rows = []
            for page in range(1, 31):
                r = requests.get(base, params=dict(params, pageNumber=page), timeout=12)
                r.raise_for_status()
                result = r.json()["result"]
                rows.extend(result["data"])
                if page >= result["pages"] or first_page or sort == "REPORT_DATE":
                    return pd.DataFrame(rows)
        except ERRORS:
            continue
    raise RuntimeError(f"Cannot read {report}")


def listings(day):
    active = table("RPT_DMSK_TS_STOCKNEW", "SECUCODE,SECURITY_NAME_ABBR,TRADE_DATE")
    active = active.rename(columns={"SECUCODE": "ts_code", "SECURITY_NAME_ABBR": "name"})
    if active.ts_code.duplicated().any() or len(active) < 4500:
        raise RuntimeError("Partial active stock list")
    if (pd.Timestamp(day) - pd.Timestamp(active.TRADE_DATE.max())).days > 15:
        raise RuntimeError("Stale stock list")
    org = table("RPT_F10_BASIC_ORGINFO", "SECUCODE,LISTING_DATE,EM2016,MAIN_BUSINESS",
                '(TRADE_MARKETT in ("深交所主板","上交所主板"))')
    org["list_date"] = pd.to_datetime(org.LISTING_DATE).dt.strftime("%Y%m%d")
    return active.merge(org, left_on="ts_code", right_on="SECUCODE", validate="1:1")


def calendar(day):
    import exchange_calendars as xc
    end = pd.Timestamp(day)
    cal = xc.get_calendar("XSHG")
    dates = cal.sessions_in_range(end - timedelta(days=135), end)
    return pd.DataFrame({"cal_date": dates.strftime("%Y%m%d")})


def sina_quotes(batch, day, noon):
    r = requests.get("https://hq.sinajs.cn/list=" + ",".join(batch),
                     headers={"Referer": "https://finance.sina.com.cn/"}, timeout=10)
    r.raise_for_status()
    out = {}
    for symbol, raw in re.findall(r'hq_str_((?:sh|sz)\d{6})="([^"]+)"', r.content.decode("gbk", "replace")):
        f = raw.split(",")
        if symbol not in batch or len(f) < 32:
            continue
        try:
            fields = [""] * 41
            fields[3:7] = [f[3], f[2], f[1], str(float(f[8]) / 100)]
            fields[30] = f[30].replace("-", "") + f[31].replace(":", "")
            fields[33:35] = f[4:6]
            quote = parse_quote("~".join(fields), day, noon)
            if quote:
                out[symbol] = quote
        except ValueError:
            continue
    return out


def normalize_finance(data, code):
    d = data.loc[data.SECUCODE == code].copy()
    d["end_date"] = pd.to_datetime(d.REPORT_DATE).dt.strftime("%Y%m%d")
    d["ann_date"] = pd.to_datetime(d.NOTICE_DATE).dt.strftime("%Y%m%d")
    d = d.dropna(subset=["ann_date", "end_date"]).sort_values("ann_date").drop_duplicates("end_date", keep="last")
    d = d.rename(columns={"KCFJCXSYJLR": "profit_dedt", "ROEJQ": "roe", "ZCFZL": "debt_to_assets",
                          "MGJYXJJE": "ocfps", "TOTALOPERATEREVE": "sales"})
    extra = {"ROEKCJQ": "adj_roe", "NETCASH_OPERATE_PK": "cash", "PARENTNETPROFIT": "net",
             "NEWCAPITALADER": "capital", "NONPERLOAN": "npl"}
    for source, target in extra.items():
        d[target] = pd.to_numeric(d.get(source), errors="coerce")
    d = d.set_index("end_date").sort_index()
    for col in ["profit_dedt", "roe", "debt_to_assets", "ocfps", "sales"]:
        d[col] = pd.to_numeric(d[col], errors="coerce")
    for col, output in [("sales", "tr_yoy"), ("profit_dedt", "dt_netprofit_yoy")]:
        prev = d[col].rename(index=lambda x: str(int(x[:4]) + 1) + x[4:]).reindex(d.index)
        d[output] = (d[col] - prev) * 100 / prev.abs().replace(0, float("nan"))
    if len(d) < 8:
        raise ValueError("Short financial history")
    return d.reset_index()[["ann_date", "end_date", "profit_dedt", "roe", "debt_to_assets",
                            "ocfps", "tr_yoy", "dt_netprofit_yoy", "sales", *extra.values()]]


def financials(code, *, cache_result=True):
    cache = CACHE / f"fin3-{code}.csv"
    if cache.exists() and datetime.fromtimestamp(cache.stat().st_mtime).date() == datetime.now().date():
        return pd.read_csv(cache, dtype={"ann_date": str, "end_date": str})
    try:
        d = table("RPT_F10_FINANCE_MAINFINADATA", "ALL", f'(SECUCODE="{code}")', 32, "REPORT_DATE")
        data = normalize_finance(d, code)
    except ERRORS:
        r = requests.get("https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew",
                         params={"code": code[-2:] + code[:6], "type": 0}, timeout=10)
        r.raise_for_status()
        data = normalize_finance(pd.DataFrame(r.json()["data"]), code)
    CACHE.mkdir(exist_ok=True)
    if cache_result:
        data.to_csv(cache, index=False)
    return data


def east_history(code, dates):
    params = dict(secid=("1." if code.endswith(".SH") else "0.") + code[:6],
                  klt=101, fqt=0, end=dates[-1], lmt=75,
                  fields1="f1,f2,f3,f4,f5,f6", fields2="f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61")
    r = requests.get("https://push2his.eastmoney.com/api/qt/stock/kline/get", params=params, timeout=9)
    r.raise_for_status()
    data = r.json()["data"]
    if data["code"] != code[:6]:
        raise ValueError("Wrong security")
    rows = []
    for raw in data["klines"]:
        f = raw.split(",")
        date = f[0].replace("-", "")
        if date in dates:
            rows.append([code, date, float(f[1]), float(f[2]), round(float(f[2]) - float(f[9]), 4),
                         float(f[3]), float(f[4]), float(f[5]), float(f[6]) / 1000])
    return pd.DataFrame(rows, columns=COLUMNS)


def read_frame(path):
    return pd.read_csv(path, dtype={"trade_date": str, "list_date": str})


def bao_job(mode, days, timeout):
    # The provider SDK can block on a closed socket. Isolate it from the scheduler.
    try:
        subprocess.run([sys.executable, "-m", "scripts.mainboard_bao", mode, *days],
                       timeout=timeout, check=True)
    except (subprocess.SubprocessError, OSError):
        print(f"BaoStock {mode} unavailable, trying HTTP sources", flush=True)


def sohu_history(codes, dates):
    symbols = {"cn_" + code[:6]: code for code in codes}
    # Ask for an extra session before a single-day gap, then filter to exact trading dates.
    start = (pd.Timestamp(dates[0]) - timedelta(days=3)).strftime("%Y%m%d")
    params = dict(code=",".join(symbols), start=start, end=dates[-1], stat=1, order="D", period="d")
    r = requests.get("https://q.stock.sohu.com/hisHq", params=params, timeout=14,
                     headers={"Referer": "https://q.stock.sohu.com/", "User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    r.encoding = "gbk"
    rows = []
    for item in r.json():
        if item["status"] != 0 or item["code"] not in symbols:
            continue
        for f in item["hq"]:
            date = f[0].replace("-", "")
            if date not in dates:
                continue
            try:
                op, close, change, low, high, vol, wan = [float(f[i]) for i in (1, 2, 3, 5, 6, 7, 8)]
            except (ValueError, TypeError, IndexError):
                continue
            if vol > 0 and low * 0.99 <= wan * 100 / vol <= high * 1.01:
                rows.append([symbols[item["code"]], date, op, close, round(close - change, 4),
                             high, low, vol, wan * 10])
    return pd.DataFrame(rows, columns=COLUMNS)


def histories(days, codes):
    CACHE.mkdir(exist_ok=True)
    for path in CACHE.glob("daily-*.csv"):
        if path.stem[6:] < days[0]:
            path.unlink()
    paths = {day: CACHE / f"daily-{day}.csv" for day in days}
    frames = {day: read_frame(p) for day, p in paths.items() if p.exists()}
    missing = [day for day in days if day not in frames]
    if missing:
        print(f"Requesting {len(missing)} days in batches from Sohu", flush=True)

        def group(batch):
            for delay in (0.9, 4, 9):
                time.sleep(delay)
                try:
                    data = sohu_history(batch, missing)
                    if not data.empty:
                        return data
                except ERRORS:
                    continue
            return pd.DataFrame(columns=COLUMNS)

        groups = [codes[i:i+20] for i in range(0, len(codes), 20)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            chunks = list(pool.map(group, groups[:3]))
            if any(not part.empty for part in chunks):
                for part in pool.map(group, groups[3:]):
                    chunks.append(part)
                    if len(chunks) % 25 == 0:
                        print(f"Daily batches: {len(chunks)}/{len(groups)}", flush=True)
                missed = [code for batch, part in zip(groups, chunks) if part.empty for code in batch]
                if missed and len(missed) < len(codes) // 3:
                    chunks.extend(pool.map(group, [missed[i:i+8] for i in range(0, len(missed), 8)]))
        daily = pd.concat(chunks, ignore_index=True)
        print(f"Sohu coverage: {daily.ts_code.nunique()}/{len(codes)}", flush=True)
        for day, frame in daily.groupby("trade_date"):
            if len(frame) >= len(codes) * 0.95 and not frame.ts_code.duplicated().any():
                frame.to_csv(paths[day], index=False)
                frames[day] = frame
        missing = [day for day in days if day not in frames]
    if missing:
        bao_job("daily", missing, 240)
        frames.update({day: read_frame(paths[day]) for day in missing if paths[day].exists()})
        missing = [day for day in days if day not in frames]
    if missing:
        print(f"Fetching {len(missing)} trading days via Eastmoney", flush=True)

        def single(code):
            for delay in (0.2, 1):
                time.sleep(delay)
                try:
                    return east_history(code, missing)
                except ERRORS:
                    continue
            return None

        with ThreadPoolExecutor(max_workers=5) as pool:
            sample = list(pool.map(single, codes[:15]))
            if not any(x is not None and not x.empty for x in sample):
                raise RuntimeError("Both daily data providers failed")
            batches = sample + list(pool.map(single, codes[15:]))
        for day, frame in pd.concat(batches, ignore_index=True).groupby("trade_date"):
            if len(frame) >= len(codes) * 0.95 and not frame.ts_code.duplicated().any():
                frame.to_csv(paths[day], index=False)
                frames[day] = frame
    if len(frames) != len(days):
        raise RuntimeError("Incomplete free daily data")
    return frames


class FreeMarket:
    def __init__(self, day):
        self.day = day
        CACHE.mkdir(exist_ok=True)

    def query(self, method, **params):
        if method == "trade_cal":
            try:
                return calendar(self.day)
            except (ValueError, KeyError):
                path = CACHE / f"calendar-{self.day}.csv"
                bao_job("calendar", [self.day], 45)
                return pd.read_csv(path, dtype=str)
        if method == "stock_basic":
            try:
                return listings(self.day)
            except ERRORS:
                path = CACHE / f"stocks-{self.day}.csv"
                bao_job("stocks", [self.day], 75)
                return read_frame(path)
        if method == "fina_indicator":
            return financials(params["ts_code"], cache_result=not params.get("private_watch", False))
        raise ValueError("Unknown data request")
