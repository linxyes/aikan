#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
盯盘面板免费实时行情服务（零第三方依赖）。

把 providers.py 抓到的免费行情换成面板能直接吃的 /snapshot，并同源托管 index.html，
避免 CORS 与 https 调 http 的混合内容问题。

用法：
    python feed_server.py --codes 600410.SH,588170.SH --port 8899
    python feed_server.py --mock                       # 无网络时验证链路
    python feed_server.py --fundflow --token mysecret  # 开启可选主力资金 + 访问口令

环境变量（便于 Render / Fly.io 部署）：CODES, PORT, TOKEN, INTERVAL, FUNDFLOW
接口：
    GET  /                         -> 面板 index.html（无需令牌）
    GET  /health                   -> 运行状态、当前标的列表（无需令牌）
    GET  /snapshot?token=xxx       -> {"ts":..., "source":..., "items":[...]}
    GET  /history?code=...         -> 当日 1 分钟分时
    POST /refresh                  -> 立即抓取一次并返回最新快照（不等待轮询间隔）
    POST /codes?codes=...          -> 更换盯盘标的、立即抓取并持久化到 config.json

令牌可通过 X-Token 请求头、?token= 参数或 POST JSON body 的 token 字段传入；
未设置 TOKEN 时接口开放。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import providers as P

LOCK = threading.Lock()
CODES: list[str] = []
LATEST: dict[str, dict] = {}
SOURCE = "初始化中"
DEGRADED = False
LAST_OK = 0.0
ARGS = None
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
MOCK_BASE: dict[str, float] = {}
MOCK_PX: dict[str, float] = {}
MOCK_VOL: dict[str, int] = {}


def normalize_codes(raw: str, limit: int = 20) -> list[str]:
    """把逗号/空格/分号分隔的代码规范化为 600410.SH 形式并去重。"""
    out: list[str] = []
    for part in raw.replace(";", ",").replace("，", ",").replace(" ", ",").split(","):
        part = part.strip()
        if not part:
            continue
        code = P.to_panel(part)
        if code not in out:
            out.append(code)
    if not out:
        raise ValueError("没有可用的证券代码")
    if len(out) > limit:
        raise ValueError(f"最多同时盯 {limit} 只标的")
    return out


def _save_codes(codes: list[str]):
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    cfg["codes"] = codes
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def _snapshot_payload() -> dict:
    with LOCK:
        payload = P.snapshot_payload(list(LATEST.values()), SOURCE, degraded=DEGRADED)
        payload["codes"] = list(CODES)
        return payload


def fetch_once(codes: list[str], fundflow: bool, timeout: float = 8.0) -> int:
    """抓一次行情并更新全局缓存；失败时向上抛异常，由调用方决定降级策略。"""
    global SOURCE, DEGRADED, LAST_OK
    items, src, _ = P.fetch_quotes(codes, fundflow=fundflow, timeout=timeout)
    with LOCK:
        # 只保留当前标的，避免切换标的后旧缓存残留
        for c in list(LATEST):
            if c not in CODES:
                del LATEST[c]
        for it in items:
            if it["code"] in CODES:
                LATEST[it["code"]] = it
        SOURCE = src
        DEGRADED = False
        LAST_OK = time.time()
    return len(items)


# ---------------------------------------------------------------- 模拟数据
def _mock_loop():
    global SOURCE
    SOURCE = "模拟行情(仅测试)"
    while True:
        codes = list(CODES)
        for c in list(MOCK_BASE):
            if c not in codes:
                MOCK_BASE.pop(c, None)
                MOCK_PX.pop(c, None)
                MOCK_VOL.pop(c, None)
        for c in codes:
            if c not in MOCK_BASE:
                MOCK_BASE[c] = 20.0 + len(MOCK_BASE) * 7
                MOCK_PX[c] = MOCK_BASE[c]
            base, p = MOCK_BASE[c], MOCK_PX[c]
            p = max(1.0, p * (1 + random.gauss(0, 0.0008)))
            MOCK_PX[c] = p
            etf = P.is_etf(c)
            vol = MOCK_VOL.get(c, 0) + random.randint(400, 900)
            MOCK_VOL[c] = vol
            amount = vol * 100 * ((p + base) / 2)
            item = {
                "code": c, "name": c, "etf": etf,
                "iopv": round(p * (1 - random.gauss(0, 0.0012)), 4) if etf else 0.0,
                "numTrades": int(vol * 100 / (9000 if etf else 1800)),
                "avgTrade": 9000 if etf else 1800,
                "price": round(p, 3), "prevClose": base,
                "high": round(p * 1.004, 3), "low": round(p * 0.996, 3),
                "vwap": round((p + base) / 2, 3),
                "volume": vol, "amount": round(amount, 2),
                "volRatio": round(random.uniform(0.9, 1.4), 2),
                "turnover": 0.0, "netBig": 0.0,
                "ask": [{"p": round(p + 0.01 * i, 3), "v": random.randint(100, 900)} for i in range(1, 6)],
                "bid": [{"p": round(p - 0.01 * i, 3), "v": random.randint(100, 900)} for i in range(1, 6)],
                "ts": time.strftime("%H%M%S"),
            }
            with LOCK:
                LATEST[c] = item
        time.sleep(1)


# ---------------------------------------------------------------- 实时抓取
def _poll_loop(interval: float, fundflow: bool):
    global SOURCE, DEGRADED
    while True:
        codes = list(CODES)
        session = P.market_session_now()
        # 交易时段按 interval 刷新；非交易时段 60 秒一次（仅更新收盘快照）
        wait = max(3.0, interval) if session != "closed" else 60.0
        try:
            n = fetch_once(codes, fundflow)
            print(f"[{time.strftime('%H:%M:%S')}] {SOURCE} 更新 {n} 只 (session={session})", flush=True)
        except Exception as e:
            with LOCK:
                DEGRADED = bool(LATEST)
                SOURCE = f"缓存 · {e}"[:80]
            print(f"[{time.strftime('%H:%M:%S')}] 抓取失败：{e}", flush=True)
        time.sleep(wait)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")

    def _json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if n <= 0 or n > 65536:
            return {}
        raw = self.rfile.read(n).decode("utf-8", errors="replace")
        try:
            if "application/x-www-form-urlencoded" in (self.headers.get("Content-Type") or "").lower():
                return {k: v[0] for k, v in parse_qs(raw).items()}
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _token_ok(self, q: dict, body: dict | None = None) -> bool:
        if not ARGS.token:
            return True
        supplied = self.headers.get("X-Token") or q.get("token", [""])[0]
        if not supplied and body:
            supplied = str(body.get("token", ""))
        return supplied == ARGS.token

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method: str):
        global SOURCE, DEGRADED
        u = urlparse(self.path)
        q = parse_qs(u.query)

        if u.path in ("/", "/index.html", "/panel") and method == "GET":
            path = os.path.join(ARGS.static, ARGS.panel)
            if not os.path.exists(path):
                return self._json(404, {"ok": False, "error": f"找不到面板文件 {path}"})
            with open(path, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            return self.wfile.write(body)

        if u.path == "/health":
            with LOCK:
                return self._json(200, {
                    "ok": True, "codes": list(CODES), "source": SOURCE,
                    "session": P.market_session_now(), "degraded": DEGRADED,
                    "mock": ARGS.mock, "last_ok": int(LAST_OK),
                    "token_required": bool(ARGS.token),
                })

        body = self._body() if method == "POST" else {}
        if not self._token_ok(q, body):
            return self._json(401, {"ok": False, "error": "bad token"})

        if u.path == "/refresh":
            try:
                if ARGS.mock:
                    time.sleep(0.05)   # 给模拟线程一个 tick
                else:
                    fetch_once(list(CODES), ARGS.fundflow)
                return self._json(200, _snapshot_payload())
            except Exception as e:
                with LOCK:
                    DEGRADED = bool(LATEST)
                    SOURCE = f"缓存 · {e}"[:80]
                return self._json(502, {"ok": False, "error": str(e)})

        if u.path == "/codes":
            raw = (q.get("codes", [""])[0] or str(body.get("codes", ""))).strip()
            try:
                new_codes = normalize_codes(raw)
            except ValueError as e:
                return self._json(400, {"ok": False, "error": str(e)})
            with LOCK:
                CODES[:] = new_codes
                LATEST.clear()
                SOURCE = "抓取中"
                DEGRADED = False
            if not ARGS.mock:
                _save_codes(new_codes)
            try:
                if ARGS.mock:
                    time.sleep(0.05)
                else:
                    fetch_once(new_codes, ARGS.fundflow)
            except Exception as e:
                with LOCK:
                    SOURCE = f"缓存 · {e}"[:80]
                    DEGRADED = True
                return self._json(502, {"ok": False, "error": f"标的已切换但抓取失败：{e}", "codes": new_codes})
            return self._json(200, _snapshot_payload())

        if u.path == "/history" and method == "GET":
            code = q.get("code", [""])[0]
            if not code:
                return self._json(400, {"ok": False, "error": "需要 code 参数"})
            try:
                rows = P.fetch_minute(code)
                return self._json(200, {"ok": True, "code": P.to_panel(code), "rows": rows})
            except Exception as e:
                return self._json(502, {"ok": False, "error": str(e)})

        if u.path != "/snapshot" or method != "GET":
            return self._json(404, {"ok": False, "error": "not found"})

        return self._json(200, _snapshot_payload())

    def log_message(self, *a):
        pass


def main():
    global ARGS
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default=None,
                    help="盯盘标的，逗号分隔；未指定时优先读 config.json 的 codes")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8899")))
    ap.add_argument("--interval", type=float, default=float(os.environ.get("INTERVAL", "3.0")),
                    help="交易时段轮询秒数，建议 >=3，避免触发限流")
    ap.add_argument("--token", default=os.environ.get("TOKEN", ""))
    ap.add_argument("--fundflow", action="store_true", default=os.environ.get("FUNDFLOW", "").lower() in ("1", "true"))
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--static", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--panel", default="index.html")
    ARGS = ap.parse_args()

    raw = ARGS.codes if ARGS.codes is not None else os.environ.get("CODES", "")
    if not raw and os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg = json.load(f)
            raw = ",".join(cfg.get("codes", []))
        except Exception:
            raw = ""
    CODES[:] = normalize_codes(raw or "600410.SH,588170.SH")

    target = _mock_loop if ARGS.mock else lambda: _poll_loop(ARGS.interval, ARGS.fundflow)
    threading.Thread(target=target, daemon=True).start()

    srv = ThreadingHTTPServer(("0.0.0.0", ARGS.port), Handler)
    print(f"[ok] http://127.0.0.1:{ARGS.port}/  "
          f"(codes={CODES}, interval={ARGS.interval}s, fundflow={ARGS.fundflow}, "
          f"token={'on' if ARGS.token else 'off'}, mock={ARGS.mock})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
