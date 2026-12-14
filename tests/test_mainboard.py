from datetime import datetime
import unittest
from unittest.mock import patch

import pandas as pd

from scripts.mainboard_scan import deliver, scan
from src.mainboard_rules import Quote, Rules, eligible, parse_quote, quality, technical


class TestMainboard(unittest.TestCase):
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

    def test_quality(self):
        data = pd.DataFrame(dict(end_date=["20241231", "20251231", "20260930", "20261231"],
                                 ann_date=["20250301", "20260301", "20261030", "20270301"],
                                 roe=15., ocfps=1., tr_yoy=6., dt_netprofit_yoy=7.,
                                 debt_to_assets=45., profit_dedt=[100., 110., 90., -1.]))
        self.assertIn("20260930", quality(data, "20261214", Rules()))
        data.loc[2, "debt_to_assets"] = 61
        self.assertIsNone(quality(data, "20261214", Rules()))

    @patch("scripts.mainboard_scan.time.sleep")
    @patch("scripts.mainboard_scan.explain", return_value="")
    def test_all_hits(self, explain, sleep):
        sent = []
        deliver(("扫描", [f"命中{i}" for i in range(16)], 0), lambda s: sent.append(s) or True)
        self.assertEqual(len(sent), 4)
        self.assertEqual("".join(sent).count("命中"), 16)

    @patch("scripts.mainboard_scan.quotes")
    @patch("scripts.mainboard_scan.fetch")
    def test_full_scan(self, fetch, quotes):
        codes = [f"{n:06}.SZ" for n in range(1, 2001)]
        quiet = Quote(10., 10., 10., 120., self.q.stamp)
        quotes.return_value = {code: self.q if i < 2 else quiet for i, code in enumerate(codes)}

        def fixture(api, method, **params):
            if method == "trade_cal":
                return pd.DataFrame(dict(cal_date=pd.bdate_range(end="20261214", periods=61).strftime("%Y%m%d")))
            if method == "stock_basic":
                return pd.DataFrame(dict(ts_code=codes, name="样本", list_date="20100101"))
            if method == "daily":
                return pd.DataFrame(dict(ts_code=codes, trade_date=params["trade_date"],
                                         **self.h.iloc[0].to_dict()))
            self.assertEqual(method, "fina_indicator")
            return pd.DataFrame(dict(end_date=["20241231", "20251231", "20260930"],
                                     ann_date=["20250301", "20260301", "20261030"],
                                     roe=15. if params["ts_code"] == codes[0] else 1.,
                                     ocfps=1., tr_yoy=6., dt_netprofit_yoy=7.,
                                     debt_to_assets=45., profit_dedt=100.))

        fetch.side_effect = fixture
        summary, hits, missing = scan(None, datetime(2026, 12, 14, 15, 30), False)
        self.assertEqual(missing, 0)
        self.assertEqual(len(hits), 1)
        self.assertIn(codes[0], hits[0])
        self.assertIn("收盘确认", summary)
