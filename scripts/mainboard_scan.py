"""GitHub Actions 沪深主板午间与收盘扫描。"""
import argparse
from datetime import datetime, timedelta
import os
import time
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from data_provider.mainboard_value import snapshot, valuation
from data_provider.mainboard_free import ERRORS, FreeMarket
from scripts.mainboard_session import active_slot
from src.mainboard_rules import Quote, Rules, eligible, parse_quote, quality, technical
from src.mainboard_watch import describe, watch_codes


def fetch(api, method, **params):
    for attempt in range(3):
        time.sleep(0.65 * 2**attempt)
        try:
            return api.query(method, **params)
        except Exception as error:
            if attempt == 2:
                raise RuntimeError(f"{method} failed: {type(error).__name__}") from None


def quotes(codes, today, noon):
    from data_provider.mainboard_free import sina_quotes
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
        pending = [s for s in batch if symbols[s] not in result]
        if pending:
            try:
                for symbol, quote in sina_quotes(pending, today, noon).items():
                    result[symbols[symbol]] = quote
            except requests.RequestException:
                pass
        time.sleep(0.15)
    if len(result) < len(codes) * 0.95:
        raise RuntimeError("Insufficient fresh quotes")
    return result


def scan(api, now, noon, replay=False, stock_list="", *, research=None):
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
    if not replay and not noon and now.hour < 15:
        raise RuntimeError("Before close")
    stocks = fetch(api, "stock_basic", list_status="L", market="主板",
                   fields="ts_code,name,list_date")
    cutoff = (now - timedelta(days=365)).strftime("%Y%m%d")
    names = {r.ts_code: r.name for r in stocks.itertuples()
             if eligible(r.ts_code, r.name) and r.list_date and r.list_date <= cutoff}
    if len(names) < 2000:
        raise RuntimeError("Incomplete mainboard universe")
    watched, skipped = watch_codes(stock_list)
    listed = {r.ts_code: r.name for r in stocks.itertuples()
              if eligible(r.ts_code, "") and r.list_date and r.list_date <= day}
    universe = set(names) | (set(watched) & listed.keys())
    live = {} if replay else quotes(sorted(universe), day, noon)
    from data_provider.mainboard_free import histories
    history = None
    if isinstance(api, FreeMarket):
        history = histories(days[-61:] if replay else days[-61:-1], sorted(listed))
    if replay:
        current = history[day]
        live = {r.ts_code: Quote(r.close, r.pre_close, r.open, r.vol, day + "150000", r.high, r.low)
                for r in current.itertuples() if r.ts_code in universe and r.vol > 0}
        if len(live) < len(names) * 0.95:
            raise RuntimeError("Insufficient replay data")
    frames = []
    for date in days[-61:-1]:
        frame = history[date] if history is not None else fetch(api, "daily", trade_date=date,
                      fields="ts_code,trade_date,close,pre_close,high,low,vol,amount")
        frame = frame[frame.ts_code.isin(live) & (frame.trade_date == date)]
        if frame.ts_code.duplicated().any() or len(frame) < len(live) * 0.95:
            raise RuntimeError("Incomplete history")
        frames.append(frame)
    rules = Rules()
    picks = {}
    missing = 0
    complete = 0
    groups = pd.concat(frames).groupby("ts_code")
    financial = {}
    finance_api = api if isinstance(api, FreeMarket) else FreeMarket(day)
    profiles = stocks.set_index("ts_code").fillna("")
    if "EM2016" not in profiles and finance_api is not api:
        profiles = finance_api.query("stock_basic").set_index("ts_code").fillna("")
    if "EM2016" not in profiles or "MAIN_BUSINESS" not in profiles:
        missing += 1
    try:
        values = snapshot(days[-2])
    except ERRORS:
        values = pd.DataFrame()
        missing += 1

    def report_for(code, private=False):
        if code not in financial:
            try:
                financial[code] = fetch(
                    finance_api, "fina_indicator", ts_code=code, private_watch=private,
                ).dropna(subset=["ann_date", "end_date"])
            except (RuntimeError, KeyError):
                financial[code] = pd.DataFrame()
        return financial[code]

    for code, h in groups:
        if code not in names:
            continue
        complete += int(len(h) == 60)
        q = live[code]
        signal = technical(h, q, rules)
        if not signal:
            continue
        if values.empty:
            continue
        if code not in values.index or code not in profiles.index:
            missing += 1
            continue
        industry = profiles.loc[code].get("EM2016", "")
        business = profiles.loc[code].get("MAIN_BUSINESS", "")
        if not industry or not business:
            missing += 1
            continue
        reports = report_for(code)
        if reports.empty or not reports.cash.notna().any() or not reports.net.notna().any():
            missing += 1
            continue
        passed = quality(reports, day, rules, industry)
        if not passed:
            continue
        facts, growth = passed
        try:
            metrics = valuation(values, code, q.price, growth, industry, days[:-1], rules)
        except ERRORS:
            missing += 1
            continue
        if metrics:
            business = business[:100] + ("…" if len(business) > 100 else "")
            picks[code] = (f"**{names[code]} {code}**　{q.price:.2f} 元（{q.stamp[8:10]}:{q.stamp[10:12]}）"
                           f"\n行业 {industry}。主营 {business}\n{facts}\n{metrics}\n{signal}")
    active = len(names.keys() & live.keys())
    if complete < active * 0.85:
        raise RuntimeError("Too few complete 60-day histories")
    title = "历史回放 · 按当前上市名单，非实时信号" if replay else ("午间观察 · 未收盘，待复核" if noon else "收盘确认")
    summary = (f"## 主板推荐 · {title}\n{day}　基础池 {len(names)}，有效快照 {active}，"
               f"完整60日历史 {complete}，通过 {len(picks)} 只。")
    if complete < len(names):
        summary += "\n停牌、快照过期或历史不足的股票未参加筛选。"
    if values.empty:
        summary += "\n⚠️ 估值快照不可用，本次无法确认推荐名单。"
    elif missing:
        summary += f"\n⚠️ 财报、行业或估值数据存在 {missing} 项缺失，推荐结果不完整。"
    elif not picks:
        summary += "\n有效数据范围内无符合全部条件的股票。"
    watch = [f"## 我的自选股 · {title}\n{day}　沪深主板自选 {len(watched)} 只"]
    if replay:
        notice = "回放仅使用历史行情和财报，跳过实时新闻及 AI 研判。"
        summary += "\n" + notice
        watch.append(notice)

    def analyze(code):
        bars = groups.get_group(code) if code in groups.groups else None
        context = {}
        item = describe(code, listed[code], live.get(code), bars,
                        report_for(code, private=True) if code in live else None, day, context=context)
        detail = ""
        if research and not replay and code in live:
            facts = item + "\n" + picks.get(code, "")
            try:
                detail = research(code, listed[code], context, facts, title)
            except Exception as exc:
                print(f"Research skipped: {type(exc).__name__}", flush=True)
                detail = "深度研判服务异常，保留已核实数据。"
        return item, detail

    details = {}
    if skipped:
        watch.append(f"已忽略 {skipped} 个非沪深主板或格式不符的代码。")
    if not watched:
        watch.append("没有有效的自选股，请检查仓库 Secrets 中的 STOCK_LIST。")
    for code in watched:
        if code not in listed:
            watch.append(f"{code}　未在当期上市名单中找到。")
            continue
        try:
            item, details[code] = analyze(code)
            watch.append((item + "\n\n" + details[code]).strip())
        except (ValueError, TypeError, KeyError, IndexError, ArithmeticError):
            watch.append(f"{code}　数据异常，无法生成该股分析。")
    hits = []
    for code, entry in picks.items():
        if code not in details and research and not replay:
            try:
                _, details[code] = analyze(code)
            except (ValueError, TypeError, KeyError, IndexError, ArithmeticError):
                details[code] = "暂时无法生成该股深度报告。"
        if "**AI 操作建议**" not in details.get(code, "") or "护城河" not in details[code]:
            entry += "\n行业景气阶段、竞争格局与护城河暂无可靠结论。"
        hits.append((entry + "\n\n" + details.get(code, "")).strip())
    return summary, hits, missing, watch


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
    summary, hits, missing, watch = result
    failed = False
    parts = [summary, *hits]
    if hits:
        parts.append("目标依据区间高度或前高推算，无到达保证。注意假突破及回撤风险。")
    # FeishuSender 按实际请求字节数处理超长消息，不再固定每五只分页。
    if not send("\n\n".join(parts)):
        failed = True
    time.sleep(1.2)
    if not send("\n\n".join(watch)):
        failed = True
    if failed:
        raise RuntimeError("Incomplete delivery")
    # A coverage warning still counts as two delivered cards for scheduled retries.
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("delivered=yes", file=output)
    if missing:
        raise RuntimeError("Incomplete financial coverage")


def check_data(now):
    from data_provider.mainboard_free import FreeMarket, east_history, sohu_history, ERRORS
    from data_provider.mainboard_news import collect
    from src.search_service import SearchService

    day = now.strftime("%Y%m%d")
    api = FreeMarket(day)
    stocks = api.query("stock_basic")
    codes = ["600519.SH", "000001.SZ"]
    if len(stocks) < 2000 or not set(codes).issubset(set(stocks.ts_code)):
        raise RuntimeError("Missing mainboard listings")
    dates = sorted(d for d in api.query("trade_cal").cal_date if d < day)[-60:]
    if len(dates) != 60:
        raise RuntimeError("Incomplete calendar")
    for delay in (0, 4, 10):
        time.sleep(delay)
        try:
            frame = sohu_history(codes, dates)
            if len(frame) == 120:
                break
        except ERRORS:
            continue
    else:
        frame = pd.concat([east_history(code, dates) for code in codes])
    lines = [f"主板名单 {len(stocks)} 条，历史日线截至 {dates[-1]}。"]
    valuation_frame = snapshot(dates[-1])
    if not set(codes).issubset(valuation_frame.index) or "MAIN_BUSINESS" not in stocks:
        raise RuntimeError("Missing profiles or valuations")
    lines.append(f"估值快照覆盖 {len(valuation_frame)} 只。")
    for code in codes:
        bars = frame[frame.ts_code == code].sort_values("trade_date")
        if bars.trade_date.tolist() != dates or not (bars.vol > 0).all():
            raise RuntimeError("Incomplete sample history")
        reports = fetch(api, "fina_indicator", ts_code=code)
        report = reports[reports.ann_date < day].iloc[-1]
        if not pd.notna(report.profit_dedt) or reports.cash.notna().sum() < 4:
            raise RuntimeError("No disclosed financials")
        lines.append(f"{code} 收盘 {bars.iloc[-1].close:.2f} 元，财报期 {report.end_date}。")
    if day in set(api.query("trade_cal").cal_date) and (now.hour >= 15 or 1130 <= now.hour * 100 + now.minute < 1300):
        live = quotes(codes, day, now.hour < 13)
        lines.append(f"当日快照通过 {len(live)} 只。")
    else:
        lines.append("当前不在午休或盘后，仅检测历史日线和财报。")
    try:
        _, _, count = collect(SearchService(), codes[0], "贵州茅台", now)
        lines.append(f"公开新闻、公告和研报样本共 {count} 条。")
    except Exception:
        lines.append("公开资讯样本暂不可用，正式扫描仍保留行情和财报。")
    return "\n".join(lines)


def diagnose(mode, now, send):
    lines = [f"## 配置自检 · {mode}", "本次仅测试配置。正式双报告请新建运行，午休选 noon，收盘后选 close。"]
    failed = []
    if mode in ("test-all", "test-data"):
        try:
            lines.append(check_data(now))
        except Exception as exc:
            lines.append(f"免费数据检测失败（{type(exc).__name__}）")
            failed.append("data")
    if mode in ("test-all", "test-ai"):
        note = explain("配置测试。只用中文简述假突破风险。")
        if not note.startswith("百炼风险提示"):
            failed.append("AI")
        lines.append(note or "未配置百炼密钥或模型。")
    if mode in ("test-feishu", "test-all"):
        if not send("\n".join(lines + ["飞书测试消息。"])):
            failed.append("Feishu")
    print("\n".join(lines), flush=True)
    if failed:
        raise RuntimeError("Failed checks: " + ", ".join(failed))


def failure_notice(session, now, error):
    reasons = {
        "Before close": "交易尚未收盘。午休请选 noon，收盘报告请在 15:00 后运行。",
        "Outside lunch break": "已超出午间窗口（11:30 至 13:00 前），无法还原午间快照。",
        "Insufficient fresh quotes": "符合本时段的行情快照不足 95%，未使用过期价格。",
        "Incomplete calendar": "交易日历覆盖不足，无法核对交易日。",
        "Incomplete mainboard universe": "主板名单不完整。",
        "Insufficient replay data": "回放日行情覆盖不足。",
        "Too few complete 60-day histories": "连续 60 日行情覆盖不足 85%。",
        "Replay date is not a trading day": "指定回放日期不是交易日。",
    }
    key = str(error)
    if key in ("Incomplete history", "Incomplete free daily data", "Both daily data providers failed"):
        reason = "历史日线获取失败或覆盖不足。"
    elif key.startswith("trade_cal failed:"):
        reason = "交易日历读取失败。"
    elif key.startswith("stock_basic failed:"):
        reason = "主板名单读取失败。"
    else:
        reason = reasons.get(key, "无法确认本期名单，请查看本次 Actions 运行日志。")
    return f"主板扫描失败（{session}，北京时间 {now:%m-%d %H:%M}）。{reason}"


def main():
    from data_provider.mainboard_free import FreeMarket
    from src.config import get_config
    from src.notification_sender.feishu_sender import FeishuSender
    from src.mainboard_research import Research

    parser = argparse.ArgumentParser()
    parser.add_argument("session", choices=["noon", "close", "test-all", "test-data",
                                            "test-feishu", "test-ai", "replay"])
    parser.add_argument("--date", default="")
    args = parser.parse_args()
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    # Setup and dependency installation can cross a session boundary.
    if os.getenv("GITHUB_EVENT_NAME") == "schedule" and active_slot(now) != args.session:
        print(f"Skipping scheduled {args.session} outside its start window (Shanghai {now:%F %T})")
        return
    if os.getenv("LLM_DASHSCOPE_API_KEY") and os.getenv("LLM_DASHSCOPE_MODELS"):
        os.environ["LLM_CHANNELS"] = "dashscope"
        os.environ["LLM_DASHSCOPE_PROTOCOL"] = "openai"
        if not os.getenv("LLM_DASHSCOPE_BASE_URL"):
            os.environ["LLM_DASHSCOPE_BASE_URL"] = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    config = get_config()
    if args.session not in ("test-data", "test-ai") and not config.feishu_webhook_url:
        raise RuntimeError("Missing FEISHU_WEBHOOK_URL")
    send = FeishuSender(config).send_to_feishu
    if args.session.startswith("test-"):
        diagnose(args.session, now, send)
        return
    replay = args.session == "replay"
    if replay:
        target = datetime.strptime(args.date, "%Y-%m-%d").date()
        if not 1 <= (now.date() - target).days <= 180:
            raise ValueError("Choose a completed trading date within the previous 180 days")
        now = datetime.combine(target, datetime.min.time(), tzinfo=now.tzinfo)
    try:
        api = FreeMarket(now.strftime("%Y%m%d"))
        if os.getenv("MAINBOARD_USE_TUSHARE") == "true" and not replay:
            from data_provider.tushare_fetcher import _TushareHttpClient
            api = _TushareHttpClient(os.environ["TUSHARE_TOKEN"], api_url="https://api.tushare.pro")
        result = scan(api, now, args.session == "noon", replay, os.getenv("STOCK_LIST", ""),
                      research=Research() if not replay else None)
        if replay and result is None:
            raise RuntimeError("Replay date is not a trading day")
    except Exception as error:
        send(failure_notice(args.session, now, error))
        raise RuntimeError(f"Scan failed: {error if isinstance(error, RuntimeError) else type(error).__name__}") from None
    if result:
        deliver(result, send)


if __name__ == "__main__":
    main()
