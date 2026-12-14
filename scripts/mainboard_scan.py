"""GitHub Actions 沪深主板午间与收盘扫描。"""
import argparse
from datetime import datetime, timedelta
import os
import time
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from src.mainboard_rules import Rules, eligible, parse_quote, quality, technical


def fetch(api, method, **params):
    for attempt in range(3):
        time.sleep(0.65 * 2**attempt)
        try:
            return api.query(method, **params)
        except Exception as error:
            if attempt == 2:
                raise RuntimeError(f"{method} failed: {type(error).__name__}") from None


def quotes(codes, today, noon):
    from data_provider.tencent_fetcher import TencentFetcher, _QUOTE_ROW, _QUOTE_BATCH_SIZE

    client = TencentFetcher()
    symbols = {c[-2:].lower() + c[:6]: c for c in codes}
    keys = list(symbols)
    result = {}
    for i in range(0, len(keys), _QUOTE_BATCH_SIZE):
        batch = tuple(keys[i:i + _QUOTE_BATCH_SIZE])
        for attempt in range(3):
            try:
                body = client._request_quotes(batch, timeout=10)
            except requests.RequestException:
                time.sleep(1 + attempt)
                continue
            for symbol, payload in _QUOTE_ROW.findall(body):
                if symbol in batch and payload.split("~")[2:3] == [symbol[2:]]:
                    quote = parse_quote(payload, today, noon)
                    if quote:
                        result[symbols[symbol]] = quote
            if any(symbols[key] in result for key in batch):
                break
        time.sleep(0.15)
    if len(result) < len(codes) * 0.95:
        raise RuntimeError("Insufficient fresh quotes")
    return result


def scan(api, now, noon):
    day = now.strftime("%Y%m%d")
    cal = fetch(api, "trade_cal", exchange="SSE", is_open="1",
                start_date=(now - timedelta(days=130)).strftime("%Y%m%d"),
                end_date=day, fields="cal_date")
    days = sorted(set(cal.cal_date))
    if len(days) < 61:
        raise RuntimeError("Incomplete calendar")
    if days[-1] != day:
        return None
    if noon and not 1130 <= now.hour * 100 + now.minute < 1300:
        raise RuntimeError("Outside lunch break")
    if not noon and now.hour < 15:
        raise RuntimeError("Before close")
    stocks = fetch(api, "stock_basic", list_status="L", market="主板",
                   fields="ts_code,name,list_date")
    cutoff = (now - timedelta(days=365)).strftime("%Y%m%d")
    names = {r.ts_code: r.name for r in stocks.itertuples()
             if eligible(r.ts_code, r.name) and r.list_date and r.list_date <= cutoff}
    if len(names) < 2000:
        raise RuntimeError("Incomplete mainboard universe")
    live = quotes(names, day, noon)
    frames = []
    for date in days[-61:-1]:
        frame = fetch(api, "daily", trade_date=date,
                      fields="ts_code,trade_date,close,pre_close,high,low,vol,amount")
        frame = frame[frame.ts_code.isin(live) & (frame.trade_date == date)]
        if frame.ts_code.duplicated().any() or len(frame) < len(live) * 0.95:
            raise RuntimeError("Incomplete history")
        frames.append(frame)
    rules = Rules()
    hits = []
    missing = 0
    complete = 0
    for code, h in pd.concat(frames).groupby("ts_code"):
        complete += int(len(h) == 60)
        q = live[code]
        signal = technical(h, q, rules)
        if not signal:
            continue
        # 只为可能入选的股票请求财报，基本面始终拥有否决权。
        try:
            reports = fetch(api, "fina_indicator", ts_code=code,
                            start_date=(now - timedelta(days=1300)).strftime("%Y%m%d"),
                            end_date=day,
                            fields="ann_date,end_date,profit_dedt,roe,ocfps,debt_to_assets,tr_yoy,dt_netprofit_yoy")
        except RuntimeError:
            missing += 1
            continue
        if reports.empty:
            missing += 1
            continue
        facts = quality(reports.dropna(subset=["ann_date", "end_date"]), day, rules)
        if facts:
            hits.append(f"**{names[code]} {code}**　{q.price:.2f} 元（{q.stamp[8:10]}:{q.stamp[10:12]}）"
                        f"\n{facts}\n{signal}")
    title = "午间观察 · 未收盘，待复核" if noon else "收盘确认"
    summary = (f"**{day} 沪深主板 · {title}**\n基础池 {len(names)}，有效快照 {len(live)}，"
               f"完整60日历史 {complete}，通过 {len(hits)} 只。")
    if complete < len(names):
        summary += "\n停牌、快照过期或历史不足的股票未参加筛选。"
    if missing:
        summary += f"\n⚠️ {missing} 只财报请求失败或为空，结果不完整，请检查 Tushare 权限。"
    elif not hits:
        summary += "\n有效数据范围内无符合全部条件的股票。"
    return summary, hits, missing


def explain(text):
    key, model = os.getenv("LLM_DASHSCOPE_API_KEY"), os.getenv("LLM_DASHSCOPE_MODELS")
    if not key or not model:
        return ""
    base = os.getenv("LLM_DASHSCOPE_BASE_URL") or "https://dashscope.aliyuncs.com/compatible-mode/v1"
    if not base.startswith("https://"):
        return "百炼地址须使用 HTTPS。"
    try:
        response = requests.post(
            base.rstrip("/") + "/chat/completions", timeout=35,
            headers={"Authorization": f"Bearer {key}"},
            json={"model": model.split(",")[0].strip(), "messages": [
                {"role": "system", "content": "用一句中文解释该信号的主要风险，限60字。仅用输入事实，"
                 "禁止给出数字、新闻、预测或指令。"},
                {"role": "user", "content": text}]})
        response.raise_for_status()
        note = response.json()["choices"][0]["message"]["content"].strip()
        if note and not any(ch.isdigit() for ch in note):
            return "百炼风险提示（AI）：" + note[:120]
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError):
        pass
    return "百炼解读不可用，以上为规则结果。"


def deliver(result, send):
    summary, hits, missing = result
    pages = [hits[i:i + 5] for i in range(0, len(hits), 5)] or [[]]
    failed = False
    deadline = time.monotonic() + 240
    for i, page in enumerate(pages, 1):
        parts = [f"{summary}（{i}/{len(pages)}）"]
        for hit in page:
            note = explain(summary + "\n" + hit) if time.monotonic() < deadline else "百炼解读超时，保留规则报告。"
            parts.append((hit + "\n" + note).strip())
        parts.append("目标按区间高度推算，无到达保证。注意假突破及回撤风险。")
        if not send("\n\n".join(parts)):
            failed = True
        if i < len(pages):
            time.sleep(1.2)
    if failed or missing:
        raise RuntimeError("Incomplete financial coverage or delivery")


def main():
    from data_provider.tushare_fetcher import _TushareHttpClient
    from src.config import get_config
    from src.notification_sender.feishu_sender import FeishuSender

    parser = argparse.ArgumentParser()
    parser.add_argument("session", choices=["noon", "close"])
    args = parser.parse_args()
    config = get_config()
    if not config.feishu_webhook_url:
        raise RuntimeError("Missing FEISHU_WEBHOOK_URL")
    send = FeishuSender(config).send_to_feishu
    try:
        api = _TushareHttpClient(os.environ["TUSHARE_TOKEN"], api_url="https://api.tushare.pro")
        result = scan(api, datetime.now(ZoneInfo("Asia/Shanghai")), args.session == "noon")
    except Exception as error:
        send("主板扫描失败，无法确认本期名单。请检查运行时段、行情覆盖和数据权限。")
        raise RuntimeError(f"Scan failed: {error if isinstance(error, RuntimeError) else type(error).__name__}") from None
    if result:
        deliver(result, send)


if __name__ == "__main__":
    main()
