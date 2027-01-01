#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线单测：增量添加标的只抓新增的票，并合并进现有快照。"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, "..")
import snapshot_job as SJ  # noqa: E402
import providers as P  # noqa: E402


class IncrementalAddTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_cfg, self.old_out = SJ.CONFIG, SJ.OUT
        SJ.CONFIG = os.path.join(self.tmp, "config.json")
        SJ.OUT = os.path.join(self.tmp, "data.json")
        with open(SJ.CONFIG, "w", encoding="utf-8") as f:
            json.dump({"codes": ["002474.SZ"], "history_minutes": 250}, f)
        self.old_item = {"code": "002474.SZ", "name": "榕基软件", "price": 6.5, "ts": "20261229100000"}
        self.old_hist = {"002474.SZ": [{"t": "0930", "p": 6.4, "v": 6.4, "q": 10}]}
        with open(SJ.OUT, "w", encoding="utf-8") as f:
            json.dump({"ts": 100, "source": "腾讯行情", "items": [self.old_item],
                       "history": self.old_hist,
                       "market": {"ths_hour": [{"c": "600410.SH", "n": "华胜天成"}]}}, f)

    def tearDown(self):
        SJ.CONFIG, SJ.OUT = self.old_cfg, self.old_out

    def test_add_only_fetches_new_and_keeps_old(self):
        calls = []

        def fake_fetch(codes, **kw):
            calls.append(list(codes))
            return ([{"code": "600410.SH", "name": "华胜天成", "price": 17.5, "ts": "20261229101500"}],
                    "腾讯行情", False)

        env = {"ADD_CODES": "600410.SH,600410.SH", "FORCE_SNAPSHOT": "1", "CODES": ""}
        with mock.patch.object(P, "fetch_quotes", side_effect=fake_fetch), \
             mock.patch.object(SJ, "build_history", return_value=[{"t": "0930", "p": 17.5, "v": 17.5, "q": 5}]), \
             mock.patch.dict(os.environ, env):
            rc = SJ.main()
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["600410.SH"]])       # 只抓新增的票
        with open(SJ.CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        with open(SJ.OUT, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(cfg["codes"], ["600410.SH", "002474.SZ"])    # 新添加的排最前
        self.assertEqual([x["code"] for x in data["items"]], ["600410.SH", "002474.SZ"])
        self.assertEqual(data["items"][1], self.old_item)              # 旧标的原样保留
        self.assertEqual(data["history"]["002474.SZ"], self.old_hist["002474.SZ"])
        self.assertIn("600410.SH", data["history"])
        self.assertEqual(data["market"]["ths_hour"][0]["c"], "600410.SH")   # 旧榜单沿用
        self.assertGreater(data["ts"], 100)

    def test_existing_code_not_refetched(self):
        env = {"ADD_CODES": "002474.SZ", "FORCE_SNAPSHOT": "1", "CODES": ""}
        with open(SJ.OUT, encoding="utf-8") as f:
            before = json.load(f)
        with mock.patch.object(P, "fetch_quotes", side_effect=AssertionError("不应重抓")), \
             mock.patch.dict(os.environ, env):
            rc = SJ.main()
        self.assertEqual(rc, 0)
        with open(SJ.OUT, encoding="utf-8") as f:
            after = json.load(f)
        self.assertEqual(after["ts"], before["ts"])    # 没新增时不写 data.json


class FollowHotAndRollingSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_cfg, self.old_out = SJ.CONFIG, SJ.OUT
        SJ.CONFIG = os.path.join(self.tmp, "config.json")
        SJ.OUT = os.path.join(self.tmp, "data.json")
        with open(SJ.CONFIG, "w", encoding="utf-8") as f:
            json.dump({"codes": ["002474.SZ"] * 1, "history_minutes": 250}, f)

    def tearDown(self):
        SJ.CONFIG, SJ.OUT = self.old_cfg, self.old_out

    def _market(self, codes):
        return {"ts": 1, "ths_hour": [{"c": c, "n": c, "r": i + 1} for i, c in enumerate(codes)],
                "ths_day": [], "em_hot": [], "zt": []}

    def _fake_quotes(self, codes, **kw):
        return ([{"code": c, "name": c, "price": 10.0, "ts": "20261231100000"} for c in codes],
                "腾讯行情", False)

    def test_follow_ths_hour_top8(self):
        pool = [f"60{i:04d}.SH" for i in range(1, 13)]
        with mock.patch.object(P, "fetch_market_pools", return_value=self._market(pool)), \
             mock.patch.object(P, "fetch_quotes", side_effect=self._fake_quotes), \
             mock.patch.object(SJ, "build_history", return_value=[{"t": "0930", "p": 1, "v": 1, "q": 1}]), \
             mock.patch.dict(os.environ, {"FORCE_SNAPSHOT": "1", "FOLLOW": "ths_hour", "CODES": "", "ADD_CODES": ""}):
            rc = SJ.main()
        self.assertEqual(rc, 0)
        with open(SJ.CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        with open(SJ.OUT, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(cfg["follow"], "ths_hour")
        self.assertEqual(cfg["codes"], pool[:8])                 # 跟随热榜前 8
        self.assertEqual(data["codes"], pool[:8])
        self.assertEqual([x["code"] for x in data["items"]], pool[:8])
        self.assertEqual(data["follow"], {"pool": "ths_hour", "n": 8})
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "snapshots", "2026-12-31.json")))

    def test_manual_codes_turns_follow_off(self):
        with open(SJ.CONFIG, "w", encoding="utf-8") as f:
            json.dump({"follow": "ths_hour", "follow_n": 8, "codes": ["002474.SZ"]}, f)
        with mock.patch.object(P, "fetch_market_pools", return_value=self._market(["600410.SH"])), \
             mock.patch.object(P, "fetch_quotes", side_effect=self._fake_quotes) as fq, \
             mock.patch.object(SJ, "build_history", return_value=[]), \
             mock.patch.dict(os.environ, {"FORCE_SNAPSHOT": "1", "CODES": "002474.SZ", "FOLLOW": "", "ADD_CODES": ""}):
            rc = SJ.main()
        self.assertEqual(rc, 0)
        with open(SJ.CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg["follow"], "")
        self.assertEqual(cfg["codes"], ["002474.SZ"])
        self.assertEqual(fq.call_args[0][0], ["002474.SZ"])   # 按手动指定标的抓，不按热榜

    def test_snapshot_keeps_last_5_trading_days(self):
        for i in range(1, 8):
            day = f"2026-12-{i:02d}"
            payload = {"ts": 1, "items": [{"code": "600410.SH", "ts": day.replace("-", "") + "100000"}]}
            SJ.save_day_snapshot(payload)
        files = sorted(os.listdir(SJ.snap_dir()))
        self.assertEqual(files, [f"2026-12-{i:02d}.json" for i in range(3, 8)])


class GateTest(unittest.TestCase):
    """定时/门铃/前端自动补抓的去重闸门：非交易时段或 4 分钟内已有快照就跳过。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.data = os.path.join(self.tmp, "data.json")
        self.tz = timezone(timedelta(hours=8))

    def _put(self, ts):
        with open(self.data, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "items": []}, f)

    def test_out_of_session_skips(self):
        now = datetime(2026, 12, 31, 15, 30, tzinfo=self.tz)   # 收盘后
        self._put(now.timestamp() - 3600)
        self.assertTrue(SJ.gate_skip(self.data, now))

    def test_weekend_skips(self):
        now = datetime(2027, 1, 2, 10, 0, tzinfo=self.tz)      # 周六
        self._put(now.timestamp() - 3600)
        self.assertTrue(SJ.gate_skip(self.data, now))

    def test_fresh_snapshot_skips(self):
        now = datetime(2026, 12, 31, 10, 0, tzinfo=self.tz)
        self._put(now.timestamp() - 120)                       # 2 分钟前刚抓过
        self.assertTrue(SJ.gate_skip(self.data, now))

    def test_stale_snapshot_runs(self):
        now = datetime(2026, 12, 31, 10, 0, tzinfo=self.tz)
        self._put(now.timestamp() - 300)                       # 5 分钟前，该抓了
        self.assertFalse(SJ.gate_skip(self.data, now))

    def test_missing_data_runs(self):
        now = datetime(2026, 12, 31, 10, 0, tzinfo=self.tz)
        self.assertFalse(SJ.gate_skip(os.path.join(self.tmp, "none.json"), now))


if __name__ == "__main__":
    unittest.main()
