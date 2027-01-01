#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
免费 A 股实时行情适配层（零第三方依赖）。

主源：腾讯行情  https://qt.gtimg.cn/q=sh600410,sh588170
备源：新浪行情  https://hq.sinajs.cn/list=sh600410,sh588170  (需 Referer)
分时：腾讯分时  https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=sh600410
增强：东财资金流 https://push2.eastmoney.com/api/qt/ulist.np/get  (可选，失败自动降级)

输出严格对齐盯盘面板的 /snapshot 契约：
{
  "code": "600410.SH", "name": "华胜天成", "etf": false,
  "price": 17.45, "prevClose": 17.61, "high": 18.38, "low": 17.10,
  "vwap": 17.74, "volume": 2348765, "amount": 4167264236.0,
  "volRatio": 0.94, "turnover": 7.27, "netBig": 0.0,
  "iopv": 0, "numTrades": 4087, "avgTrade": 0,
  "ask": [{"p": 17.45, "v": 1271}, ...],   # 卖一 ~ 卖五
  "bid": [{"p": 17.44, "v": 3034}, ...],   # 买一 ~ 买五
  "ts": "20261225161445"
}

合规提示：以上均为第三方公开行情页使用的接口，无 SLA 保障；
仅限个人低频学习研究与自用看盘，请勿高频抓取、转售或商用。
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

CN_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (compatible; intraday-monitor/1.0; personal-use)"
ETF_PREFIXES = {"510", "511", "512", "513", "515", "516", "517", "518",
                "560", "561", "562", "563", "588", "159", "501", "502", "506"}


class DataSourceError(RuntimeError):
    """行情源不可用或返回内容无法解析。"""


# ---------------------------------------------------------------- 代码工具
def to_qq(code: str) -> str:
    """600410.SH / sh600410 / 600410 -> sh600410"""
    c = code.strip().lower()
    m = re.match(r"^(\d{6})\.(sh|sz|bj)$", c)
    if m:
        return m.group(2) + m.group(1)
    c = c.replace(".", "")
    if c.startswith(("sh", "sz", "bj")):
        return c
    digits = re.sub(r"\D", "", c)
    if len(digits) != 6:
        raise ValueError(f"无法识别证券代码: {code}")
    if digits[0] in "569":
        return "sh" + digits
    if digits[0] in "0123":
        return "sz" + digits
    if digits[0] in "48":
        return "bj" + digits
    return "sh" + digits


def to_panel(code: str) -> str:
    """sh600410 / 600410.SH / 600410 -> 600410.SH"""
    q = to_qq(code)
    return q[2:].upper() + "." + q[:2].upper()


def is_etf(code: str) -> bool:
    digits = re.sub(r"\D", "", to_qq(code))
    return digits[:3] in ETF_PREFIXES


def is_index(code: str) -> bool:
    # 必须带交易所前缀精确匹配，否则 sz000001（平安银行）会被误判成 sh000001（上证指数）
    return to_qq(code) in ("sh000001", "sz399001", "sz399006", "sh000300", "sh000688", "bj899050")


def to_secid(code: str) -> str:
    """转东方财富 secid：沪市 1.xxxxxx，深/北 0.xxxxxx"""
    q = to_qq(code)
    return ("1." if q.startswith("sh") else "0.") + q[2:]


def _f(val, default=0.0):
    try:
        s = str(val).strip()
        return float(s) if s and s not in ("-", "None") else default
    except (TypeError, ValueError):
        return default


def _i(val, default=0):
    return int(_f(val, default))


def _http_get(url: str, *, encoding: str = "utf-8", headers=None, timeout: float = 8.0) -> str:
    h = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode(encoding, errors="replace")


def market_session_now(now: datetime | None = None) -> str:
    """返回当前A股时段标签，用于非交易时段降频。"""
    now = now or datetime.now(CN_TZ)
    if now.weekday() >= 5:
        return "closed"
    hm = now.hour * 60 + now.minute
    if 9 * 60 + 15 <= hm < 9 * 60 + 30:
        return "auction"
    if 9 * 60 + 30 <= hm <= 11 * 60 + 30:
        return "morning"
    if 13 * 60 <= hm <= 15 * 60 + 5:
        return "afternoon"
    return "closed"


def is_trading_time(now: datetime | None = None) -> bool:
    return market_session_now(now) in ("auction", "morning", "afternoon")


# ---------------------------------------------------------------- 腾讯主源
def fetch_tencent_raw(codes: list[str], timeout: float = 8.0) -> str:
    """一次请求最多 60 只，避免 URL 过长被 414。"""
    qq = [to_qq(c) for c in codes]
    chunks = []
    for i in range(0, len(qq), 60):
        url = "https://qt.gtimg.cn/q=" + ",".join(qq[i:i + 60])
        chunks.append(_http_get(url, encoding="gbk", timeout=timeout))
    return "\n".join(chunks)


def parse_tencent(raw: str, codes: list[str] | None = None) -> list[dict]:
    """解析腾讯 ~ 分隔快照。字段下标以 2026-12 实测为准，见 README 字段映射表。"""
    items = []
    for line in raw.splitlines():
        line = line.strip()
        if "=" not in line or '"' not in line:
            continue
        key, payload = line.split("=", 1)
        qcode = key.strip().replace("v_", "").lower()
        f = payload.strip().rstrip(";").strip('"').split("~")
        if len(f) < 52 or _f(f[3]) <= 0:
            continue  # 停牌/未上市/无效帧，跳过，绝不输出 0 元价格

        price = _f(f[3])
        prev = _f(f[4]) or price
        high = _f(f[33]) or price
        low = _f(f[34]) or price
        volume = _f(f[6])                       # 手
        # f[35] 形如 "17.45/2348765/4167264236"，第三段是精确到元的成交额；
        # f[37] 只有万元精度，优先用 f[35]。
        amount = _f(f[35].split("/")[2]) if "/" in f[35] and len(f[35].split("/")) > 2 else _f(f[37]) * 1e4
        vwap = amount / (volume * 100.0) if volume > 0 else _f(f[51], price)
        if is_index(to_panel(qcode)):
            vwap = _f(f[51], price)  # 指数成交量与成交额口径不同，均价取行情自带字段
        if vwap <= 0:
            vwap = price

        # 腾讯：f[9..18] 买一~买五，f[19..28] 卖一~卖五；量单位手
        bid = [{"p": round(_f(f[9 + i * 2]), 3), "v": _i(f[10 + i * 2])} for i in range(5)]
        ask = [{"p": round(_f(f[19 + i * 2]), 3), "v": _i(f[20 + i * 2])} for i in range(5)]

        code = to_panel(qcode)
        etf = is_etf(code)
        num_trades = _i(f[59]) if len(f) > 59 else 0
        # f[59] 在 ETF 上与成交额/笔数量级合理，个股上明显偏大；
        # 面板只在 ETF 评分里使用 numTrades / avgTrade，个股不输出以免误导。
        if not etf:
            num_trades = 0
        # ETF 的 f[78] 为 IOPV；折溢价在 f[77]。个股 f[78] 不是 IOPV，勿用。
        iopv = round(_f(f[78]), 4) if etf and len(f) > 78 else 0.0

        items.append({
            "code": code,
            "name": f[1] if len(f) > 1 and f[1] else code,
            "etf": etf,
            "iopv": iopv,
            "numTrades": num_trades,
            "avgTrade": round(amount / num_trades, 1) if num_trades > 0 else 0.0,
            "price": round(price, 3),
            "prevClose": round(prev, 3),
            "open": round(_f(f[5]) or prev, 3),
            "high": round(high, 3),
            "low": round(low, 3),
            "vwap": round(vwap, 3),
            "volume": round(volume),
            "amount": round(amount, 2),
            "volRatio": round(_f(f[49], 1.0), 2) if len(f) > 49 else 1.0,
            "turnover": round(_f(f[38]), 2) if len(f) > 38 else 0.0,
            "netBig": 0.0,          # L1 免费快照无主力资金；可由东财资金流补全
            "limitUp": round(_f(f[47]), 3) if len(f) > 47 else 0.0,
            "limitDown": round(_f(f[48]), 3) if len(f) > 48 else 0.0,
            "ask": ask,
            "bid": bid,
            "ts": f[30] if len(f) > 30 else "",
        })
    return items


# ---------------------------------------------------------------- 新浪备源
def fetch_sina_raw(codes: list[str], timeout: float = 8.0) -> str:
    url = "https://hq.sinajs.cn/list=" + ",".join(to_qq(c) for c in codes)
    return _http_get(url, encoding="gb18030",
                     headers={"Referer": "https://finance.sina.com.cn"}, timeout=timeout)


def parse_sina(raw: str, codes: list[str] | None = None) -> list[dict]:
    """新浪备源：成交量/五档量单位为股，统一换算为手；只有一档时其余档补 0。"""
    items = []
    for line in raw.splitlines():
        line = line.strip()
        if "=" not in line or '"' not in line:
            continue
        key, payload = line.split("=", 1)
        qcode = key.strip().replace("var hq_str_", "").lower()
        f = payload.strip().rstrip(";").strip('"').split(",")
        if len(f) < 32 or _f(f[3]) <= 0:
            continue
        price = _f(f[3])
        prev = _f(f[2]) or price
        high = _f(f[4]) or price
        low = _f(f[5]) or price
        volume_shares = _f(f[30])
        amount = _f(f[31])
        volume = volume_shares / 100.0
        vwap = amount / volume_shares if volume_shares > 0 else price

        bid = [{"p": round(_f(f[6 + i * 2]), 3), "v": int(_f(f[7 + i * 2]) / 100)} for i in range(5)]
        ask = [{"p": round(_f(f[16 + i * 2]), 3), "v": int(_f(f[17 + i * 2]) / 100)} for i in range(5)]
        # 常见布局：f[30]=成交量(股), f[31]=成交额(元)；
        # 用正则从整行尾部找 YYYY-MM-DD 与 HH:MM:SS，避免下标漂移。
        m_date = re.search(r"(20\d{2}-\d{2}-\d{2})", payload)
        m_time = re.search(r"(\d{2}:\d{2}:\d{2})", payload)
        ts = (m_date.group(1).replace("-", "") + m_time.group(1).replace(":", "")) if (m_date and m_time) else ""

        code = to_panel(qcode)
        items.append({
            "code": code, "name": f[0], "etf": is_etf(code),
            "iopv": 0.0, "numTrades": 0, "avgTrade": 0.0,
            "price": round(price, 3), "prevClose": round(prev, 3),
            "open": round(_f(f[1]) or prev, 3), "high": round(high, 3), "low": round(low, 3),
            "vwap": round(vwap, 3), "volume": round(volume), "amount": round(amount, 2),
            "volRatio": 1.0, "turnover": 0.0, "netBig": 0.0,
            "limitUp": 0.0, "limitDown": 0.0, "ask": ask, "bid": bid, "ts": ts,
        })
    return items


# ---------------------------------------------------------------- 东财资金流（可选增强）
def fetch_fundflow(codes: list[str], timeout: float = 5.0) -> dict[str, float]:
    """返回 {code: 主力净流入(元)}；任何失败都返回空字典，由调用方填 0。"""
    try:
        secids = ",".join(to_secid(c) for c in codes)
        url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
               "&fields=f12,f13,f62&secids=" + urllib.parse.quote(secids, safe=".,"))
        data = json.loads(_http_get(url, timeout=timeout))
        out = {}
        for row in (data.get("data") or {}).get("diff") or []:
            num = str(row.get("f12", ""))
            mkt = str(row.get("f13", ""))
            if not num or row.get("f62") in (None, "-"):
                continue
            code = num + (".SH" if mkt == "1" else ".SZ")
            out[code] = _f(row["f62"])
        return out
    except Exception:
        return {}


# ---------------------------------------------------------------- 腾讯分时
def fetch_minute(code: str, timeout: float = 6.0) -> list[dict]:
    """当日 1 分钟分时，返回 [{t:'0930', price, vol(累计手), amount(累计元), vwap}]"""
    q = to_qq(code)
    url = "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=" + q
    data = None
    for attempt in range(3):
        try:
            data = json.loads(_http_get(url, timeout=timeout))
            break
        except Exception:
            if attempt == 2:
                raise
            time.sleep(0.4 * (attempt + 1))
    node = (data.get("data") or {}).get(q) or {}
    rows = ((node.get("data") or {}).get("data")) or []
    out = []
    for row in rows:
        p = row.split()
        if len(p) < 3:
            continue
        t, price, vol = p[0], _f(p[1]), _f(p[2])
        amount = _f(p[3]) if len(p) > 3 else vol * 100 * price
        out.append({
            "t": t, "price": round(price, 3),
            "vol": round(vol), "amount": round(amount, 2),
            "vwap": round(amount / (vol * 100.0), 3) if vol > 0 else round(price, 3),
        })
    return out


# ---------------------------------------------------------------- 统一入口
def fetch_quotes(codes: list[str], *, fundflow: bool = False,
                 timeout: float = 8.0) -> tuple[list[dict], str, bool]:
    """主源腾讯 → 备源新浪；返回 (items, source, degraded)。"""
    try:
        items = parse_tencent(fetch_tencent_raw(codes, timeout), codes)
        if not items:
            raise DataSourceError("腾讯返回空快照")
        source = "腾讯行情"
    except Exception as e1:
        try:
            items = parse_sina(fetch_sina_raw(codes, timeout), codes)
            if not items:
                raise DataSourceError("新浪返回空快照")
            source = "新浪行情(备源)"
        except Exception as e2:
            raise DataSourceError(f"全部行情源失败：腾讯={e1}；新浪={e2}") from e2

    if fundflow:
        flow = fetch_fundflow([it["code"] for it in items])
        for it in items:
            if not it["etf"]:
                it["netBig"] = round(flow.get(it["code"], 0.0), 2)
    return items, source, False


def snapshot_payload(items: list[dict], source: str, *, degraded: bool = False,
                     history: dict | None = None, market: dict | None = None) -> dict:
    return {
        "ts": int(time.time()),
        "source": source,
        "degraded": degraded,
        "items": items,
        **({"history": history} if history is not None else {}),
        **({"market": market} if market is not None else {}),
    }


# ---------------------------------------------------------------- 市场热榜 / 涨停池
# 接口口径与 linxyes/hots 仓库 fetch_market.py 保持一致（同花顺热榜 / 东财人气 / 同花顺涨停池），
# 均为第三方公开页面接口，失败逐源降级，不影响盯盘行情快照。

def _is_st(name: str) -> bool:
    return bool(re.match(r"^(?:S?\*?ST|SST)", str(name or "").strip()))


def _pool_http(url: str, *, headers=None, payload=None, timeout: float = 6.0):
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
         "Accept": "*/*"}
    if headers:
        h.update(headers)
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _tencent_names(codes: list[str]) -> dict:
    """批量补名称与涨跌幅（轻量解析，不抓五档）。"""
    out = {}
    try:
        raw = fetch_tencent_raw(codes, timeout=10)
        for line in raw.splitlines():
            if "=" not in line or '"' not in line:
                continue
            k, v = line.split("=", 1)
            qc = k.strip().replace("v_", "").lower()
            f = v.strip().rstrip(";").strip('"').split("~")
            price, prev = _f(f[3]), _f(f[4])
            if len(f) > 4 and price > 0 and prev > 0:
                out[to_panel(qc)] = (f[1], round((price / prev - 1) * 100, 2))
    except Exception:
        pass
    return out


def _ths_hot(kind: str, limit: int = 100) -> list[dict]:
    """同花顺热榜：kind=hour(1小时) / day(24小时)，与 hots 仓库同接口。"""
    url = ("https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock"
           f"?stock_type=a&type={kind}&list_type=normal")
    j = _pool_http(url, headers={"Referer": "https://eq.10jqka.com.cn/"})
    rows = ((j.get("data") or {}).get("stock_list") or [])[:limit]
    out = []
    for i, x in enumerate(rows):
        name = str(x.get("name") or "")
        if not x.get("code") or _is_st(name):
            continue
        try:
            code = to_panel(str(x["code"]))
        except ValueError:
            continue
        out.append({"c": code, "n": name, "r": int(x.get("order") or i + 1),
                    "p": round(_f(x.get("rise_and_fall")), 2),
                    "h": int(_f(x.get("rate")))})
    return out


def _em_hot(limit: int = 100) -> list[dict]:
    """东方财富人气 hot100，与 hots 仓库同接口；名称/涨跌幅用腾讯批量补齐。"""
    j = _pool_http("https://emappdata.eastmoney.com/stockrank/getAllCurrentList",
                   headers={"User-Agent": UA, "Content-Type": "application/json"},
                   payload={"appId": "appId01", "globalId": "786e4c21-70dc-435a-93bb-38",
                            "marketType": "", "pageNo": 1, "pageSize": 100})
    rows = j.get("data") or []
    out = []
    for x in rows[:limit]:
        sc = str(x.get("sc") or "")
        if len(sc) < 8:
            continue
        try:
            code = to_panel(sc[2:])
        except ValueError:
            continue
        out.append({"c": code, "n": "", "r": int(x.get("rk") or 0), "p": 0})
    out.sort(key=lambda z: z["r"])
    names = _tencent_names([x["c"] for x in out]) if out else {}
    for x in out:
        nm, pct = names.get(x["c"], ("", 0))
        x["n"], x["p"] = nm, pct
    return [x for x in out if x["n"] and not _is_st(x["n"])]


def _parse_boards(pop: str, chg: float) -> int:
    m = re.search(r"(\d+)天(\d+)板", (pop or "").strip())
    if m:
        return int(m.group(2)) if m.group(1) == m.group(2) else 1
    if "首板" in (pop or "") or "连板" in (pop or ""):
        m2 = re.search(r"(\d+)连板", pop)
        return int(m2.group(1)) if m2 else 1
    return 1 if chg >= 9.8 else 0


def _zt_pool() -> list[dict]:
    """全市场非 ST 涨停池：同花顺 limit_up_pool 主，东财 getTopicZTPool 备。"""
    ds = datetime.now(CN_TZ).strftime("%Y%m%d")
    field = "199112,10,9001,330323,330324,330325,9002,330329,133971,133970,1968584,3475914,9003,9004"
    url = ("https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool"
           f"?page=1&limit=200&field={field}&filter=HS,GEM2STAR&order_field=330324&order_type=0&date={ds}")
    try:
        j = _pool_http(url, headers={"Referer": "https://q.10jqka.com.cn/", "User-Agent": "Mozilla/5.0"})
        rows = ((j.get("data") or {}).get("info") or [])
        out = []
        for x in rows:
            name = str(x.get("name") or "")
            if not x.get("code") or _is_st(name):
                continue
            try:
                code = to_panel(str(x["code"]))
            except ValueError:
                continue
            chg = round(_f(x.get("change_rate")), 2)
            reason = str(x.get("reason_type") or "").split("+")[0].split("＋")[0].strip()
            out.append({"c": code, "n": name, "r": 0, "p": chg,
                        "b": _parse_boards(x.get("high_days"), chg),
                        "w": reason, "t": int(_f(x.get("first_limit_up_time")))})
        out.sort(key=lambda z: (-z["b"], z["t"]))
        for i, x in enumerate(out, 1):
            x["r"] = i
            del x["t"]
        if out:
            return out
    except Exception as e:
        print(f"[warn] 同花顺涨停池失败，切东财备源: {e}", flush=True)
    # 备源：东财涨停池
    em_url = ("https://push2ex.eastmoney.com/getTopicZTPool"
              f"?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt&Pageindex=0&pagesize=200&sort=fbt%3Aasc&date={ds}")
    j = _pool_http(em_url, headers={"Referer": "https://quote.eastmoney.com/"})
    pool = ((j.get("data") or {}).get("pool") or [])
    out = []
    for x in pool:
        name = str(x.get("n") or "")
        if not x.get("c") or _is_st(name):
            continue
        try:
            code = to_panel(str(x["c"]))
        except ValueError:
            continue
        out.append({"c": code, "n": name, "r": 0, "p": round(_f(x.get("zdp")), 2),
                    "b": int(_f(x.get("lbc"), 1))})
    out.sort(key=lambda z: (-z["b"], -z["p"]))
    for i, x in enumerate(out, 1):
        x["r"] = i
    return out


def fetch_market_pools() -> dict:
    """自动抓四个市场候选池，供前端随时切换盯盘标的。分组并发 + 逐源容错。
    同花顺两榜同线程串行，避免同域并发触发 403；东财人气与涨停池并行，缩短快照耗时。"""
    from concurrent.futures import ThreadPoolExecutor
    out = {"ts": int(time.time()), "ths_hour": [], "ths_day": [], "em_hot": [], "zt": []}

    def ths_pair():
        res = {}
        for k, kind in (("ths_hour", "hour"), ("ths_day", "day")):
            try:
                res[k] = _ths_hot(kind)
            except Exception as e:
                print(f"[warn] 市场榜单 {k} 失败: {e}", flush=True)
        return res

    jobs = {
        "ths": ths_pair,
        "em_hot": lambda: {"em_hot": _em_hot()},
        "zt": lambda: {"zt": _zt_pool()},
    }
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = {name: ex.submit(fn) for name, fn in jobs.items()}
        for name, fut in futs.items():
            try:
                out.update(fut.result())
            except Exception as e:
                print(f"[warn] 市场榜单组 {name} 失败: {e}", flush=True)
    return out
