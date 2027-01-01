#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitHub Actions 定时快照任务：抓免费实时行情 → 写 data.json 供 GitHub Pages 读取。

与面板的静态快照模式配合：
  面板先试 /snapshot（常驻服务），没有就退到 ./data.json（本脚本产出）。
  本脚本同时输出最近 N 分钟的分时帧（history），修复原方案「刷新后图是空的」问题。

注意：GitHub Actions 定时最短 5 分钟且高峰期可能延迟；它是「准实时兜底」，
不是秒级行情服务。要秒级请看 README 的常驻服务/云托管方案。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

import providers as P

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
OUT = os.path.join(HERE, "data.json")
FOLLOW_POOLS = ("ths_hour", "ths_day", "em_hot", "zt")
FOLLOW_DEFAULT = "ths_hour"
FOLLOW_N = 8
SNAP_KEEP_DAYS = 5   # 仓库只保留最近 5 个交易日的收盘快照，循环覆盖


def snap_dir() -> str:
    return os.path.join(os.path.dirname(OUT), "snapshots")


def parse_codes(raw: str) -> list[str]:
    out = []
    for c in str(raw or "").split(","):
        c = c.strip()
        if c:
            pc = P.to_panel(c)
            if pc and pc not in out:
                out.append(pc)
    return out


def save_config(cfg: dict) -> None:
    clean = {k: v for k, v in cfg.items() if not k.startswith("_")}
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)


def load_config() -> dict:
    cfg = {}
    if os.path.exists(CONFIG):
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    # workflow_dispatch 传入的 codes 优先（整表替换），并写回 config.json 让后续定时快照沿用
    input_codes = os.environ.get("CODES", "").strip()
    add_input = os.environ.get("ADD_CODES", "").strip()
    follow_in = os.environ.get("FOLLOW", "").strip().lower()
    if input_codes or add_input:
        # 手动指定/添加标的 → 退出自动跟随热榜（点网页「跟随热榜前N」再开回来）
        cfg["follow"] = ""
    elif follow_in in FOLLOW_POOLS:
        cfg["follow"] = follow_in
    elif follow_in in ("off", "0", "false"):
        cfg["follow"] = ""
    elif "follow" not in cfg:
        cfg["follow"] = FOLLOW_DEFAULT   # 默认跟随同花顺 1 小时热榜前 8
    cfg.setdefault("follow_n", FOLLOW_N)
    if not input_codes and not add_input and (follow_in in FOLLOW_POOLS or follow_in in ("off", "0", "false")):
        save_config(cfg)   # 跟随开关变化立即写回 config.json
    if input_codes:
        codes = parse_codes(input_codes)
        if not codes:
            raise SystemExit("CODES 中没有可用代码")
        cfg["codes"] = codes
        save_config(cfg)
    elif add_input:
        # 增量添加：只把新增的票抓一遍，其余标的沿用现有快照里的数据
        adds = parse_codes(add_input)
        cur = list(cfg.get("codes") or [])
        if not cur:
            cur = parse_codes(os.environ.get("VARS_CODES", "")) or ["600410.SH", "588170.SH"]
        new_codes = [c for c in adds if c not in cur]
        cfg["codes"] = cur + new_codes
        cfg["_add_codes"] = new_codes
        cfg["_save_codes"] = True   # 拿到行情后再写 config.json，避免无效代码落盘
    elif not cfg.get("codes"):
        cfg["codes"] = parse_codes(os.environ.get("VARS_CODES", "")) or ["600410.SH", "588170.SH"]
    cfg["history_minutes"] = int(os.environ.get("HISTORY_MINUTES", cfg.get("history_minutes", 250)))
    cfg["fundflow"] = os.environ.get("FUNDFLOW", "").lower() in ("1", "true") or bool(cfg.get("fundflow", False))
    return cfg


def in_snapshot_window(now: datetime | None = None) -> bool:
    """只在北京时间 09:30–11:30、13:00–15:00 且工作日产出快照。"""
    now = now or datetime.now(P.CN_TZ)
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 30 <= hm <= 11 * 60 + 30) or (13 * 60 <= hm <= 15 * 60)


def gate_skip(data_file: str | None = None, now: datetime | None = None, min_age: int = 240) -> bool:
    """定时/外部门铃/前端自动补抓的去重闸门。

    非交易时段直接跳过；交易时段内距上次快照不足 min_age 秒也跳过，
    这样 2 分钟一次的门铃巡检不会把抓取频率顶到 2 分钟，仍保持约 5 分钟一档。
    手动「立即刷新」带 force、切换关注/换标的不走这个闸门（工作流里按 inputs 判断）。
    """
    now = now or datetime.now(P.CN_TZ)
    if not in_snapshot_window(now):
        return True
    try:
        with open(data_file or OUT, encoding="utf-8") as f:
            ts = float(json.load(f).get("ts") or 0)
        if now.timestamp() - ts < min_age:
            return True
    except Exception:
        pass
    return False


def pick_follow_codes(market: dict | None, pool: str = FOLLOW_DEFAULT, n: int = FOLLOW_N) -> list[str]:
    """按市场热榜顺序取前 N 只（过滤指数/ST/无效代码，去重）。"""
    rows = (market or {}).get(pool) or []
    out: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw = str(row.get("c") or "").strip()
        if not raw:
            continue
        try:
            c = P.to_panel(raw)
        except Exception:
            continue
        if not c or P.is_index(c) or c in out:
            continue
        out.append(c)
        if len(out) >= max(1, n):
            break
    return out


def save_day_snapshot(payload: dict) -> None:
    """把当前快照写入 snapshots/交易日.json，只保留最近 5 个交易日循环。"""
    try:
        items = payload.get("items") or []
        ts0 = str((items[0] if items else {}).get("ts") or "")
        if len(ts0) >= 8 and ts0[:8].isdigit():
            day = ts0[:4] + "-" + ts0[4:6] + "-" + ts0[6:8]
        else:
            day = datetime.now(P.CN_TZ).strftime("%Y-%m-%d")
        d = snap_dir()
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, day + ".json"), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        names = sorted(x for x in os.listdir(d) if len(x) == 15 and x.endswith(".json"))
        for old in names[:-SNAP_KEEP_DAYS]:
            try:
                os.remove(os.path.join(d, old))
            except OSError:
                pass
    except Exception as e:
        print(f"[warn] 保存交易日快照失败: {e}", flush=True)


def build_history(code: str, minutes: int) -> list[dict]:
    """取当日 1m 分时帧（只保留 09:30-15:00 连续竞价），供前端重建分时与分时量。"""
    try:
        rows = [r for r in P.fetch_minute(code) if r["t"] <= "1500"]
        return [{"t": r["t"], "p": r["price"], "v": r["vwap"], "q": r["vol"]}
                for r in rows[-minutes:]]
    except Exception as e:
        print(f"[warn] 分时历史失败 {code}: {e}", flush=True)
        return []


def load_prev_payload() -> dict:
    try:
        with open(OUT, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def run_incremental_add(cfg: dict) -> int:
    """增量添加：只抓新增标的的行情与分时，合并进现有 data.json，旧标的不重新抓。"""
    adds = cfg.get("_add_codes") or []
    prev = load_prev_payload()
    prev_items = {it.get("code"): it for it in (prev.get("items") or []) if isinstance(it, dict) and it.get("code")}
    if not adds:
        if cfg.get("_save_codes"):
            save_config(cfg)
        print("[skip] 新增标的已在盯盘中，无需重复抓取", flush=True)
        return 0

    new_items, source, degraded = P.fetch_quotes(adds, fundflow=cfg["fundflow"])
    new_items = [it for it in new_items if not P.is_index(it["code"])]
    new_map = {it["code"]: it for it in new_items}
    found = [c for c in adds if c in new_map]
    missing = [c for c in adds if c not in new_map]
    if not found:
        raise SystemExit("新增标的未取到行情：" + ",".join(adds))
    if missing:
        print("[warn] 部分新增标的未取到行情，已忽略：" + ",".join(missing), flush=True)

    # 只把真正拿到行情的新增代码写回 config.json，新标的排在最前面
    cfg["codes"] = found + [c for c in cfg["codes"] if c not in adds]
    save_config(cfg)

    items = []
    for c in cfg["codes"]:
        it = new_map.get(c) or prev_items.get(c)
        if it:
            items.append(it)
    if not items:
        raise SystemExit("合并后没有可用标的")

    prev_hist = prev.get("history") or {}
    history = {}
    for c in cfg["codes"]:
        if c in new_map:
            history[c] = build_history(c, cfg["history_minutes"])
        elif c in prev_hist:
            history[c] = prev_hist[c]

    market = prev.get("market")
    if not isinstance(market, dict):
        market = P.fetch_market_pools()   # 旧快照没有榜单时才补抓

    payload = P.snapshot_payload(items, source or prev.get("source") or "免费行情",
                                 degraded=degraded, history=history, market=market)
    payload["codes"] = [it["code"] for it in items]
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    save_day_snapshot(payload)
    print(f"[ok] 增量添加 {','.join(found)}，写入 {OUT}  items={len(items)}  "
          f"history={ {k: len(v) for k, v in history.items()} }", flush=True)
    return 0


def main():
    cfg = load_config()
    force = os.environ.get("FORCE_SNAPSHOT", "").lower() in ("1", "true")
    if not force and not in_snapshot_window():
        print("[skip] 非交易时段，跳过本次快照（不写 data.json）", flush=True)
        return 0
    if not cfg["codes"]:
        raise SystemExit("没有配置标的 codes")
    if "_add_codes" in cfg:
        return run_incremental_add(cfg)

    follow = str(cfg.get("follow") or "")
    follow_n = int(cfg.get("follow_n") or FOLLOW_N)
    market = None
    if follow in FOLLOW_POOLS:
        # 自动跟随热榜：每轮先抓榜单，按当前榜单前 N 名更新盯盘标的（随热榜变化自动切换）
        market = P.fetch_market_pools()
        picked = pick_follow_codes(market, follow, follow_n)
        if picked:
            if picked != list(cfg.get("codes") or []):
                print(f"[follow] {follow} 前{follow_n}：{','.join(picked)}"
                      f"（原 {','.join(cfg.get('codes') or [])}）", flush=True)
                cfg["codes"] = picked
                save_config(cfg)
            else:
                cfg["codes"] = picked
        else:
            print("[warn] 热榜为空，本轮沿用上次标的", flush=True)

    items, source, degraded = P.fetch_quotes(cfg["codes"], fundflow=cfg["fundflow"])
    # 过滤指数：指数五档全 0，面板用不到，避免污染 STOCKS
    items = [it for it in items if not P.is_index(it["code"])]
    if not items:
        raise SystemExit("行情源没有返回可用标的")
    # 严格按 config.json 的标的顺序输出（跟随热榜时即热榜排名顺序）
    order = {c: i for i, c in enumerate(cfg["codes"])}
    items.sort(key=lambda it: order.get(it["code"], 999))

    history = {it["code"]: build_history(it["code"], cfg["history_minutes"]) for it in items}
    if market is None:
        market = P.fetch_market_pools()   # 同花顺1h/24h热榜100 + 东财人气100 + 全市场涨停（逐源容错）
    payload = P.snapshot_payload(items, source, degraded=degraded, history=history, market=market)
    payload["codes"] = [it["code"] for it in items]
    if follow in FOLLOW_POOLS:
        payload["follow"] = {"pool": follow, "n": follow_n}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    save_day_snapshot(payload)
    print(f"[ok] 写入 {OUT}  source={source}  items={len(items)}  "
          f"history={ {k: len(v) for k, v in history.items()} }  "
          f"market={ {k: len(v) for k, v in market.items() if isinstance(v, list)} }", flush=True)
    return 0


if __name__ == "__main__":
    if "--gate" in sys.argv:
        sk = gate_skip()
        line = "skip=1" if sk else "skip=0"
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        print("[gate] " + line, flush=True)
        sys.exit(0)
    sys.exit(main())
