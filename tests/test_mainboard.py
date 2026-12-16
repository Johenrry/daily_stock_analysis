from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import os

import pandas as pd

from scripts.mainboard_scan import deliver, diagnose, failure_notice, main, scan
from scripts.mainboard_session import resolve, SCHEDULES
from data_provider import mainboard_free as free
from src.mainboard_rules import Quote, Rules, eligible, parse_quote, quality, technical
from data_provider.mainboard_value import valuation
from src.mainboard_watch import watch_codes
from src.mainboard_research import Research
from src.analyzer import AnalysisResult
from src.search_service import SearchResult, SearchResponse, SearchService
from data_provider.mainboard_news import collect


class TestMainboard(unittest.TestCase):
    def test_scheduled_session_ignores_manual_defaults(self):
        lunch = datetime(2026, 12, 15, 11, 59)
        afternoon = lunch.replace(hour=15, minute=30)
        for cron in ("40 11 * * 1-5", ""):
            self.assertEqual(resolve("schedule", cron, "close", lunch), "noon")
        for cron in ("30 15 * * 1-5", ""):
            self.assertEqual(resolve("schedule", cron, "noon", afternoon), "close")
        # Late noon jobs cannot silently turn into duplicate closing reports.
        self.assertEqual(resolve("schedule", "40 11 * * 1-5", "close", afternoon), "skip")
        self.assertEqual(resolve("schedule", "", "close", lunch.replace(hour=13)), "skip")
        for selection in ("noon", "close", "test-all", "replay"):
            self.assertEqual(resolve("workflow_dispatch", "", selection, lunch), selection)

    def test_early_trigger_and_backup_windows(self):
        morning = datetime(2026, 12, 16, 7, 46)
        for cron in (*SCHEDULES, "40 3 * * 1-5", ""):
            self.assertEqual(resolve("schedule", cron, "close", morning), "skip")
        for cron, slot in SCHEDULES.items():
            minute, hour = map(int, cron.split()[:2])
            start = morning.replace(hour=hour, minute=minute)
            self.assertEqual(resolve("schedule", cron, "", start), slot)
            self.assertEqual(resolve("schedule", cron, "", start.replace(minute=minute-1)), "skip")
            self.assertEqual(resolve("schedule", cron, "", start.replace(day=19)), "skip")
            end = morning.replace(hour=13 if slot == "noon" else 18, minute=0)
            self.assertEqual(resolve("schedule", cron, "", end), "skip")
            self.assertEqual(resolve("schedule", cron, "", end.replace(hour=end.hour-1, minute=59)), slot)

    @patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"})
    @patch("sys.argv", ["mainboard_scan", "noon"])
    @patch("src.notification_sender.feishu_sender.FeishuSender")
    @patch("scripts.mainboard_scan.scan")
    @patch("scripts.mainboard_scan.datetime")
    def test_schedule_skips_without_delivery_after_setup(self, clock, run, sender):
        for hour, minute in ((7, 46), (13, 0), (15, 30)):
            clock.now.return_value = datetime(2026, 12, 16, hour, minute)
            main()
        run.assert_not_called()
        sender.assert_not_called()

    def test_workflow_uses_resolved_session(self):
        import yaml
        path = Path(__file__).resolve().parents[1] / ".github/workflows/mainboard.yml"
        workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.assertEqual({row["cron"] for row in workflow["on"]["schedule"]}, set(SCHEDULES))
        self.assertTrue(all(row["timezone"] == "Asia/Shanghai" for row in workflow["on"]["schedule"]))
        steps = workflow["jobs"]["scan"]["steps"]
        gate = next(step for step in steps if step.get("id") == "gate")
        for session in ("noon", "close"):
            self.assertIn(f"steps.slot.outputs.session == '{session}'", gate["if"])
        slot = next(step for step in steps if step.get("id") == "slot")
        self.assertIn("mainboard_session.py", slot["run"])
        scan_step = next(step for step in steps if "SESSION" in step.get("env", {}))
        self.assertIn("steps.gate.outputs.scan == 'yes'", scan_step["if"])
        self.assertEqual(scan_step["env"]["SESSION"], "${{ steps.slot.outputs.session }}")

    def test_specific_alerts_hide_provider_details(self):
        lunch = datetime(2026, 12, 15, 11, 59)
        notice = failure_notice("close", lunch, RuntimeError("Before close"))
        self.assertIn("11:59", notice)
        self.assertIn("noon", notice)
        self.assertIn("95%", failure_notice("noon", lunch, RuntimeError("Insufficient fresh quotes")))
        self.assertNotIn("secret", failure_notice("noon", lunch, RuntimeError("secret")))

    @patch("data_provider.mainboard_news._read")
    def test_news_source_dates_and_deduplication(self, read):
        service = Mock(is_available=True, format_intel_report=SearchService().format_intel_report)
        a = SearchResult("样本公告", "来源", "https://example.org/a", "样本", "2026-12-14 10:00")
        b = SearchResult("不应出现", "来源", "https://example.org/b", "样本", "2026-12-14 16:00")
        c = SearchResult("过期新闻", "来源", "https://example.org/c", "样本", "2025-12-14")
        read.return_value = [a, b, c]
        service.search_comprehensive_intel.return_value = {"risk_check": SearchResponse("样本", [a], "样本")}
        body, links, n = collect(service, "600519.SH", "样本", datetime(2026, 12, 14, 11, 40))
        self.assertEqual(n, 1)
        self.assertIn("今日要闻", links)
        self.assertIn("样本公告", body)
        self.assertIn("https://example.org/a", links)
        self.assertNotIn("不应出现", body)
        service.search_comprehensive_intel.assert_called_once_with("600519", "样本", max_searches=6)

    @patch.dict(os.environ, {"LLM_DASHSCOPE_API_KEY": "test", "LLM_DASHSCOPE_MODELS": "sample"})
    @patch("src.mainboard_research.get_search_service")
    @patch("src.mainboard_research.collect")
    @patch("src.mainboard_research.GeminiAnalyzer")
    def test_research_delivery_and_failure(self, analyzer, collect_news, service):
        collect_news.return_value = ("公告摘要", "新闻原文", 1)
        analyzer.return_value.analyze.return_value = AnalysisResult(
            code="600519", name="样本", sentiment_score=50, trend_prediction="震荡", operation_advice="观望",
            analysis_summary="假设结论", market_sentiment="谨慎", short_term_outlook="震荡整理",
            medium_term_outlook="等待确认", risk_warning="注意回撤",
            dashboard={"battle_plan": {"action_checklist": ["验证量能"]}})
        research = Research()
        text = research("600519.SH", "样本", {}, "财报数据", "午间")
        for field in ("AI 操作建议", "观望", "新闻原文", "假设结论", "谨慎", "震荡整理", "等待确认", "验证量能", "注意回撤"):
            self.assertIn(field, text)
        self.assertIn("财报数据", analyzer.return_value.analyze.call_args.kwargs["analysis_context_pack_summary"])
        self.assertEqual(analyzer.return_value.analyze.call_args.kwargs["news_context"], "公告摘要")
        analyzer.return_value.analyze.side_effect = TimeoutError()
        collect_news.side_effect = TimeoutError()
        failed = research("000001.SZ", "样本", {}, "", "收盘")
        self.assertIn("舆情暂不判断", failed)
        self.assertIn("研判不可用", failed)

    def setUp(self):
        self.h = pd.DataFrame(dict(close=[10.] * 60, high=10.4, low=9.6, pre_close=10.,
                                   vol=100., amount=120000.))
        self.q = Quote(10.6, 10., 10., 200., "20261214150000")

    def test_universe(self):
        for c in ("600000.SH", "605001.SH", "002001.SZ", "003001.SZ"):
            self.assertTrue(eligible(c, "主板"))
        for c in ("300001.SZ", "688001.SH", "920001.BJ", "900001.SH"):
            self.assertFalse(eligible(c, "其他"))
        self.assertFalse(eligible("600000.SH", "*ST样本"))

    def test_range_and_volume(self):
        result = technical(self.h, self.q, Rules())
        self.assertIn("大区间突破", result)
        self.assertIn("10.80 / 11.20", result)
        for idx in [30, 59]:
            h = self.h.copy()
            h.loc[idx, "vol"] = 101.
            self.assertIsNone(technical(h, self.q, Rules()))

    def test_bottom(self):
        self.h.loc[0, "high"] = 13.
        self.h.loc[59, "close"] = 9.9
        result = technical(self.h, Quote(10.6, 9.9, 10., 201., ""), Rules())
        self.assertIn("底部弱转强", result)
        self.assertNotIn("底部双突破", result)
        self.assertNotIn("大区间突破", result)

    def test_double_breakout(self):
        self.h.loc[[10, 40], "high"] = [13., 11.5]
        result = technical(self.h, self.q, Rules())
        self.assertIn("底部双突破", result)
        self.assertIn("下降趋势线 10.50", result)
        self.assertIn("水平压力位 10.40", result)
        self.assertIn("突破位 10.50", result)
        for price, volume in [(10.45, 200.), (10.5, 200.), (10.6, 199.)]:
            self.assertIsNone(technical(self.h, Quote(price, 10., 10., volume, ""), Rules()))
        self.h.loc[[10, 40], "high"] = [13.1, 11.45]
        self.assertIsNone(technical(self.h, Quote(10.38, 10., 10., 200., ""), Rules()))
        self.assertIn("突破位 10.40", technical(self.h, self.q, Rules()))

    def test_broken_or_rising_line(self):
        self.h.loc[[10, 40], "high"] = [11.5, 13.]
        self.assertIsNone(technical(self.h, self.q, Rules()))
        self.h.loc[[10, 40, 59], "high"] = [13., 11.5, 10.57]
        self.assertIsNone(technical(self.h, self.q, Rules()))

    def test_session(self):
        f = [""] * 41
        f[3:7] = ["10", "9", "9", "200"]
        f[30] = "20261214113001"
        self.assertEqual(parse_quote("~".join(f), "20261214", True).volume, 200)
        self.assertIsNone(parse_quote("~".join(f), "20261214", False))
        self.assertIsNone(parse_quote("~".join(f), "20261215", True))

    def financial(self, roe=15.):
        return pd.DataFrame(dict(end_date=["20221231", "20231231", "20241231", "20251231", "20260930"],
                                 ann_date=["20230301", "20240301", "20250301", "20260301", "20261030"],
                                 roe=roe, adj_roe=roe, cash=80., net=100., sales=[100, 110, 121, 134, 90],
                                 ocfps=1., tr_yoy=6., dt_netprofit_yoy=7., capital=13., npl=1.,
                                 debt_to_assets=45., profit_dedt=[100., 110., 121., 134., 90.]))

    def test_quality(self):
        data = self.financial()
        check = lambda sector: quality(data, "20261214", Rules(), sector)
        self.assertIn("20260930", check("消费")[0])
        for key, value in [("cash", 0), ("cash", 79), ("adj_roe", 14), ("profit_dedt", 130),
                           ("sales", 130), ("ann_date", "20261214"), ("net", float("nan"))]:
            data.loc[3, key] = value
            self.assertIsNone(check("消费"), key)
            data = self.financial()
        data.loc[4, "debt_to_assets"] = 90
        self.assertIsNone(check("消费"))
        self.assertIsNotNone(check("金融-银行"))
        data.loc[4, "npl"] = 3
        self.assertIsNone(check("金融-银行"))

    @patch("data_provider.mainboard_value.heat", return_value="热度")
    @patch("data_provider.mainboard_value.historical_pe", return_value=72)
    def test_valuation(self, rank, activity):
        frame = pd.DataFrame(dict(BOARD_CODE=["016165"] * 4, BOARD_NAME="样本", PE_TTM=15.,
                                  TOTAL_SHARES=5e8, CLOSE_PRICE=10., PB_MRQ=[2., 1., 1., 1.]))

        def check(growth, sector="消费"):
            return valuation(frame, 0, 10., growth, sector, ["20261211"] * 20, Rules())

        self.assertIsNone(check(20))
        frame.loc[0, "TOTAL_SHARES"] += 1000
        self.assertIsNone(check(10))
        self.assertIn("PEG", check(11))
        self.assertIsNone(check(11, "钢铁"))
        rank.return_value = 50
        self.assertIn("PE 满足", check(10))

    def test_pullback(self):
        prices = [10.] * 50 + [10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.8, 11., 10.7, 10.5]
        self.h["close"] = prices
        self.h["pre_close"] = [10.] + prices[:-1]
        self.h["high"] = self.h.close + 0.05
        self.h["low"] = self.h.close - 0.05
        self.h.loc[58:, "vol"] = 60.
        q = Quote(10.9, 10.5, 10.6, 90., self.q.stamp)
        self.assertIn("缩量回调", technical(self.h, q, Rules()))
        self.h.loc[58:, "vol"] = 110.
        self.assertIsNone(technical(self.h, q, Rules()))

    @patch("scripts.mainboard_scan.time.sleep")
    @patch("scripts.mainboard_scan.explain", return_value="")
    def test_all_hits(self, explain, sleep):
        sent = []
        deliver(("扫描", [f"命中{i}" for i in range(16)], 0, ["自选"]), lambda s: sent.append(s) or True)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0].count("命中"), 16)
        self.assertEqual(sent[1], "自选")

    def test_watch_codes(self):
        self.assertEqual(watch_codes("000001"), (["000001.SZ"], 0))
        self.assertEqual(watch_codes("600519，sh600519 000001.sz\n300750,688001,920001,SH000001"),
                         (["600519.SH", "000001.SZ"], 4))
        self.assertEqual(watch_codes(""), ([], 0))

    @patch("scripts.mainboard_scan.time.sleep")
    def test_delivery_marker_tracks_both_cards_even_with_coverage_warning(self, sleep):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "output"
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                result = ("推荐", [], 1, ["自选股"])
                with self.assertRaisesRegex(RuntimeError, "delivery"):
                    deliver(result, Mock(side_effect=[True, False]))
                self.assertFalse(output.exists())
                with self.assertRaisesRegex(RuntimeError, "coverage"):
                    deliver(result, Mock(return_value=True))
                self.assertEqual(output.read_text().strip(), "delivered=yes")

    @patch("scripts.mainboard_scan.time.sleep")
    def test_empty_recommendations_and_failed_first_delivery(self, sleep):
        for ok in (True, False):
            send = Mock(side_effect=[ok, True])
            result = ("无符合条件的股票", [], 0, ["自选股"])
            if ok:
                deliver(result, send)
            else:
                with self.assertRaises(RuntimeError):
                    deliver(result, send)
            self.assertEqual([c.args[0] for c in send.call_args_list], [result[0], "自选股"])

    @patch("data_provider.mainboard_free.requests.get")
    def test_sohu_units_and_dates(self, get):
        get.return_value.json.return_value = [{"status": 0, "code": "cn_600519", "hq": [
            ["2026-12-11", "1538.68", "1542.00", "16.48", "1.08%", "1510.60",
             "1550.00", "49685", "763111.31"],
            ["2026-12-10", "1", "1", "0", "", "1", "1", "100", "1"]]}]
        result = free.sohu_history(["600519.SH"], ["20261211"])
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result.iloc[0].amount, 7631113.1)
        self.assertEqual(result.iloc[0].pre_close, 1525.52)
        self.assertEqual(result.iloc[0].vol, 49685)

    @patch("data_provider.mainboard_free.requests.get")
    def test_sina_units(self, get):
        row = [""] * 33
        row[1:4] = ["10", "9", "11"]
        row[8] = "10000"
        row[30:32] = ["2026-12-11", "15:04:50"]
        get.return_value.content = ('var hq_str_sz000001="' + ",".join(row) + '";').encode()
        self.assertEqual(free.sina_quotes(["sz000001"], "20261211", False)["sz000001"].volume, 100)
        self.assertFalse(free.sina_quotes(["sz000001"], "20261211", True))

    def test_same_period_growth(self):
        dates = pd.date_range("2023-03-31", periods=9, freq="QE")
        data = pd.DataFrame(dict(SECUCODE="600519.SH", REPORT_DATE=dates, NOTICE_DATE=dates,
                                 KCFJCXSYJLR=[50, 70, 80, 100, 60, 90, 115, 150, 72],
                                 TOTALOPERATEREVE=[100, 150, 180, 200, 110, 180, 200, 220, 121],
                                 ROEJQ=12, MGJYXJJE=10, ZCFZL=40))
        last = free.normalize_finance(data, "600519.SH").iloc[-1]
        self.assertAlmostEqual(last.dt_netprofit_yoy, 20.)
        self.assertAlmostEqual(last.tr_yoy, 10.)

    @patch("data_provider.mainboard_free.time.sleep")
    @patch("data_provider.mainboard_free.sohu_history")
    def test_cache(self, sohu, sleep):
        sohu.return_value = pd.DataFrame([["000001.SZ", "20261211", 10, 11, 10, 12, 9, 100, 100]],
                                         columns=free.COLUMNS)
        with tempfile.TemporaryDirectory() as tmp, patch.object(free, "CACHE", Path(tmp)):
            for _ in range(2):
                frame = free.histories(["20261211"], ["000001.SZ"])["20261211"]
                self.assertEqual(frame.iloc[0].trade_date, "20261211")
            self.assertEqual(sohu.call_count, 1)

    @patch("scripts.mainboard_scan.explain", return_value="")
    @patch("scripts.mainboard_scan.check_data", return_value="行情通过")
    def test_diagnostics(self, data, ai):
        send = Mock(return_value=True)
        diagnose("test-data", datetime.now(), send)
        send.assert_not_called()
        ai.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "AI"):
            diagnose("test-all", datetime.now(), send)
        send.assert_called_once()

    @patch("scripts.mainboard_scan.quotes")
    @patch("scripts.mainboard_scan.fetch")
    @patch("scripts.mainboard_scan.snapshot")
    @patch("scripts.mainboard_scan.valuation", return_value="估值")
    def test_full_scan(self, value, snapshot, fetch, quotes):
        codes = [f"{n:06}.SZ" for n in range(1, 2001)]
        snapshot.return_value = pd.DataFrame({"row": 1}, index=codes)
        quiet = Quote(10., 10., 10., 120., self.q.stamp)
        quotes.return_value = {code: self.q if i < 2 else quiet for i, code in enumerate(codes)}

        def fixture(api, method, **params):
            if method == "trade_cal":
                return pd.DataFrame(dict(cal_date=pd.bdate_range(end="20261214", periods=61).strftime("%Y%m%d")))
            if method == "stock_basic":
                return pd.DataFrame(dict(ts_code=codes, name="样本", list_date="20100101", EM2016="消费", MAIN_BUSINESS="饮料"))
            if method == "daily":
                return pd.DataFrame(dict(ts_code=codes, trade_date=params["trade_date"],
                                         **self.h.iloc[0].to_dict()))
            self.assertEqual(method, "fina_indicator")
            return self.financial(15. if params["ts_code"] == codes[0] else 1.)

        fetch.side_effect = fixture
        research = Mock(return_value="模拟深度研判")
        summary, hits, missing, watch = scan(None, datetime(2026, 12, 14, 15, 30), False,
                                             stock_list="000003,300750,688001,000001", research=research)
        self.assertEqual(research.call_count, 2)
        self.assertIn("模拟深度研判", hits[0])
        self.assertIn("trend_analysis", research.call_args.args[2])
        self.assertEqual(research.call_args.args[2]["today"]["volume"], 20000)
        report = "\n".join(watch)
        for value in ("我的自选股", "000003.SZ", "MA60", "MACD", "RSI", "ROE 1.0%", "模拟深度研判"):
            self.assertIn(value, report)
        for value in ("300750", "688001", "持仓", "盈亏"):
            self.assertNotIn(value, report)
        self.assertEqual(missing, 0)
        self.assertEqual(len(hits), 1)
        self.assertIn(codes[0], hits[0])
        self.assertIn("收盘确认", summary)
