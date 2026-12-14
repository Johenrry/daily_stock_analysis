"""Bounded BaoStock batch worker. Do not store credentials in the cache."""
import socket
import sys
import time

import baostock as bs
import pandas as pd

from data_provider.mainboard_free import CACHE, COLUMNS


def rows(result):
    records = []
    while result.error_code == "0" and result.next():
        records.append(result.get_row_data())
    if result.error_code != "0" or not records:
        raise RuntimeError(f"BaoStock unavailable: {result.error_code}")
    frame = pd.DataFrame(records, columns=result.fields)
    if "code" in frame:
        frame["ts_code"] = frame.code.str[3:] + "." + frame.code.str[:2].str.upper()
    return frame


def daily(day):
    raw = rows(bs.query_daily_history_k_AStock(str(pd.Timestamp(day).date())))
    raw.columns = raw.columns.str.lower()
    raw["trade_date"] = raw.date.str.replace("-", "", regex=False)
    raw["pre_close"] = raw.preclose
    raw["vol"] = pd.to_numeric(raw.volume, errors="coerce") / 100
    raw["amount"] = pd.to_numeric(raw.amount, errors="coerce") / 1000
    if "adjustflag" in raw and not raw.adjustflag.astype(str).eq("3").all():
        raise ValueError("Unexpected adjustment")
    raw = raw[(raw.trade_date == day) & (raw.vol > 0) & (raw.amount > 0)]
    if len(raw) < 4000 or raw.ts_code.duplicated().any():
        raise ValueError("Incomplete BaoStock day")
    return raw[COLUMNS]


def run(mode, days):
    socket.setdefaulttimeout(25)
    if bs.login().error_code != "0":
        raise RuntimeError("BaoStock login failed")
    for day in days:
        if mode == "daily":
            frame = daily(day)
        elif mode == "stocks":
            frame = rows(bs.query_stock_basic())
            frame = frame[(frame.type == "1") & (frame.status == "1")].copy()
            frame["list_date"] = frame.ipoDate.str.replace("-", "", regex=False)
            frame["name"] = frame.code_name
        elif mode == "calendar":
            start = (pd.Timestamp(day) - pd.Timedelta(days=135)).date()
            frame = rows(bs.query_trade_dates(str(start), str(pd.Timestamp(day).date())))
            frame = frame[frame.is_trading_day == "1"].copy()
            frame["cal_date"] = frame.calendar_date.str.replace("-", "", regex=False)
        else:
            raise ValueError("Unsupported task")
        path = CACHE / f"{mode}-{day}.csv"
        tmp = path.with_suffix(".tmp")
        frame.to_csv(tmp, index=False)
        tmp.replace(path)
        time.sleep(0.5)
    bs.logout()


if __name__ == "__main__":
    run(sys.argv[1], sys.argv[2:])
