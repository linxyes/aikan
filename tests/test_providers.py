#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线单测：不依赖网络，用真实接口样本验证字段映射。"""
import sys
import unittest
from datetime import datetime

sys.path.insert(0, "..")
import providers as P  # noqa: E402

# 2026-12-25 收盘腾讯快照样本（关键下标与实测一致）
SAMPLE_QQ = [
    "1", "华胜天成", "600410", "17.45", "17.61", "17.51", "2348765", "1195761", "1153004",
    "17.44", "3034", "17.43", "8405", "17.42", "1450", "17.41", "1481", "17.40", "2243",
    "17.45", "1271", "17.46", "1111", "17.47", "745", "17.48", "629", "17.49", "605",
    "", "20261225161445", "-0.16", "-0.91", "18.38", "17.10", "17.45/2348765/4167264236",
    "2348765", "416726", "21.42", "-32.44", "", "18.38", "17.10", "7.27", "191.34", "191.34",
    "4.73", "19.37", "15.85", "0.94", "12252", "17.74", "-55.37", "690.89", "", "",
    "1.92", "416726.4236", "713.1815", "4087", "   A", "GP-A",
] + [""] * 12 + ["1096494683"]

SAMPLE_ETF = [
    "1", "科创半导体ETF华夏", "588170", "0.702", "0.737", "0.731", "133748057", "57602519", "76145538",
    "0.702", "20260", "0.701", "406719", "0.700", "1114008", "0.699", "152402", "0.698", "137496",
    "0.703", "130968", "0.704", "292796", "0.705", "110567", "0.706", "89605", "0.707", "62698",
    "", "20261225161500", "-0.035", "-4.75", "0.741", "0.700", "0.702/133748057/9579228930",
    "133748057", "957923", "14.48",
] + [""] * 10 + ["0.99", "1144251", "0.716"] + [""] * 7 + ["378353"] + [""] * 18 + ["0.7042"]


class ProvidersTest(unittest.TestCase):
    def test_code_normalization(self):
        self.assertEqual(P.to_qq("600410.SH"), "sh600410")
        self.assertEqual(P.to_qq("000001.SZ"), "sz000001")
        self.assertEqual(P.to_qq("588170"), "sh588170")
        self.assertEqual(P.to_panel("sh600410"), "600410.SH")
        self.assertEqual(P.to_secid("600410.SH"), "1.600410")
        self.assertTrue(P.is_etf("588170.SH"))
        self.assertFalse(P.is_etf("600410.SH"))

    def test_parse_tencent_stock(self):
        raw = 'v_sh600410="' + "~".join(SAMPLE_QQ) + '";'
        items = P.parse_tencent(raw)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["code"], "600410.SH")
        self.assertEqual(it["price"], 17.45)
        self.assertEqual(it["prevClose"], 17.61)
        self.assertEqual(it["amount"], 4167264236.0)
        self.assertAlmostEqual(it["vwap"], 17.742, places=3)
        self.assertEqual(it["volRatio"], 0.94)
        self.assertEqual(it["turnover"], 21.42)
        self.assertEqual(it["ask"][0], {"p": 17.45, "v": 1271})
        self.assertEqual(it["bid"][0], {"p": 17.44, "v": 3034})
        self.assertEqual(it["numTrades"], 0)  # 个股不输出存疑笔数字段

    def test_parse_tencent_etf(self):
        raw = 'v_sh588170="' + "~".join(SAMPLE_ETF) + '";'
        it = P.parse_tencent(raw)[0]
        self.assertTrue(it["etf"])
        self.assertEqual(it["iopv"], 0.7042)
        self.assertEqual(it["numTrades"], 378353)
        self.assertEqual(it["ask"][0], {"p": 0.703, "v": 130968})

    def test_parse_sina(self):
        raw = ('var hq_str_sh600410="华胜天成,17.51,17.61,17.45,18.38,17.10,'
               '17.44,303400,17.43,840500,17.42,145000,17.41,148100,17.40,224300,'
               '17.45,127100,17.46,111100,17.47,74500,17.48,62900,17.49,60500,'
               ',15:00:00,2026-12-25,00,234876500,4167264236,0,0,0,0,0,'
               '0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0";')
        it = P.parse_sina(raw)[0]
        self.assertEqual(it["code"], "600410.SH")
        self.assertEqual(it["price"], 17.45)
        self.assertEqual(it["volume"], 2348765)
        self.assertEqual(it["bid"][0], {"p": 17.44, "v": 3034})
        self.assertEqual(it["ask"][0], {"p": 17.45, "v": 1271})
        self.assertEqual(it["ts"], "20261225150000")

    def test_session(self):
        self.assertEqual(P.market_session_now(datetime(2026, 12, 28, 10, 0)), "morning")  # 周一
        self.assertEqual(P.market_session_now(datetime(2026, 12, 28, 14, 0)), "afternoon")
        self.assertEqual(P.market_session_now(datetime(2026, 12, 28, 12, 0)), "closed")
        self.assertEqual(P.market_session_now(datetime(2026, 12, 27, 10, 0)), "closed")  # 周日


class MarketPoolsTest(unittest.TestCase):
    """离线验证四个市场候选池解析口径（与 hots 仓库接口一致）。"""

    def test_ths_hot(self):
        orig = P._pool_http
        P._pool_http = lambda url, **kw: {"data": {"stock_list": [
            {"order": 1, "code": "002086", "name": "东方海洋", "rise_and_fall": -10.0567, "rate": "764685.0"},
            {"order": 2, "code": "600410", "name": "*ST测试", "rise_and_fall": 5.0, "rate": "100"},
        ]}}
        try:
            rows = P._ths_hot("hour")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["c"], "002086.SZ")
            self.assertEqual(rows[0]["p"], -10.06)
            self.assertEqual(rows[0]["r"], 1)
        finally:
            P._pool_http = orig

    def test_em_hot_and_zt(self):
        orig, orig_names = P._pool_http, P._tencent_names
        P._pool_http = lambda url, **kw: (
            {"data": [{"sc": "SZ002212", "rk": 1}, {"sc": "SH600410", "rk": 2}]}
            if "getAllCurrentList" in url else
            {"data": {"info": [{"code": "002212", "name": "天融信", "change_rate": 10.04,
                                "high_days": "3天3板", "reason_type": "量子科技+网络安全",
                                "first_limit_up_time": 1798440489}]}}
        )
        P._tencent_names = lambda codes: {"002212.SZ": ("天融信", 10.04), "600410.SH": ("华胜天成", -0.5)}
        try:
            em = P._em_hot()
            self.assertEqual(em[0]["c"], "002212.SZ")
            self.assertEqual(em[0]["n"], "天融信")
            zt = P._zt_pool()
            self.assertEqual(zt[0]["c"], "002212.SZ")
            self.assertEqual(zt[0]["b"], 3)
            self.assertEqual(zt[0]["w"], "量子科技")
        finally:
            P._pool_http, P._tencent_names = orig, orig_names


if __name__ == "__main__":
    unittest.main()
