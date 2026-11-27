#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
收盘后自动处理"当日股指期货涨停/跌停"的基差修正。

逻辑：
1. 取当日 IM 当月合约的中金所结算价（用新浪日报价的昨结）、当日分钟线、以及中证1000 分钟线
2. 判断当日是否"封死"（收盘价贴住涨跌停价）
3. 如果封死：找出第一次触板的那一分钟，用**那一分钟的现货点位**重算基差，
   写入 config.json 的 basis_overrides，然后重跑 fetch.py
4. 没封死：什么都不做，只打印日志
"""

import json, os, re, sys, time, urllib.request
from datetime import datetime, date, timedelta

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(ROOT, "config.json")
UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}


def get(url, headers=None, enc="utf-8"):
    h = headers or UA
    for i in range(4):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=25).read().decode(enc, "replace")
        except Exception:
            time.sleep(2)
    return ""


def sina_futures(code):
    """返回 (最新价, 最高, 最低, 昨结) —— 新浪期货快照"""
    txt = get(f"https://hq.sinajs.cn/list={code}", enc="gbk")
    m = re.search(r'"([^"]*)"', txt)
    if not m:
        return None
    f = m.group(1).split(",")
    try:
        return float(f[3]), float(f[1]), float(f[2]), float(f[14])
    except (IndexError, ValueError):
        return None


def minute_series():
    """期货与指数当日分钟线 -> ({时间: 期货价}, {时间: 指数})"""
    fut, idx = {}, {}
    # 期货
    txt = get("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_x=/InnerFuturesNewService.getMinLine?symbol=IM2612")
    m = re.search(r"\((\[.*\])\)", txt, re.S)
    if m:
        for r in json.loads(m.group(1)):
            fut[r[0]] = float(r[1])
    # 指数（东财当日分时）
    txt = get("https://push2.eastmoney.com/api/qt/stock/trends2/get?secid=1.000852&fields1=f1,f2,f3,f4&fields2=f51,f53&iscr=0",
              headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"})
    try:
        for x in (json.loads(txt).get("data") or {}).get("trends") or []:
            d, v = x.split(",")
            idx[d.split(" ")[1]] = float(v)
    except Exception:
        pass
    return fut, idx


def main():
    today = date.today().isoformat()
    snap = sina_futures("nf_IM2612")
    if not snap:
        print("拿不到期货快照，退出")
        return 1
    price, high, low, prev_settle = snap
    up, dn = round(prev_settle * 1.1, 1), round(prev_settle * 0.9, 1)
    print(f"{today}  IM2612 收盘 {price}  最高 {high}  最低 {low}  昨结 {prev_settle}")
    print(f"  涨停价 {up}  跌停价 {dn}")
    limit = up if abs(price - up) <= 0.6 else (dn if abs(price - dn) <= 0.6 else None)
    if limit is None:
        print("  未封板，不需要修正")
        return 0

    fut, idx = minute_series()
    # 找第一次贴住板价的分钟
    # 容差给 1 点：交易所板价是四舍五入到 0.1，而实际成交可能差 0.1~0.5
    hits = [t for t in sorted(fut) if abs(fut[t] - limit) <= 1.0 and t in idx]
    if not hits:
        # 兜底：取当日最高（涨停）或最低（跌停）所在的那一分钟
        src = max(fut, key=lambda k: fut[k]) if limit == up else min(fut, key=lambda k: fut[k])
        hits = [src] if src in idx else []
        print(f"  无精确匹配，改用极值分钟 {src}")
    if not hits:
        print("  分钟线里没找到触板时刻，跳过")
        return 1
    first = hits[0]
    spot = idx[first]
    pts = round(limit - spot, 2)
    print(f"  封板（{('涨停' if limit == up else '跌停')}）：首次触板 {first}，当时指数 {spot:.2f}")
    print(f"  → 修正基差 = {limit} − {spot:.2f} = {pts:+.2f} 点")

    with open(CFG, encoding="utf-8") as fh:
        cfg = json.load(fh)
    ov = cfg.setdefault("basis_overrides", {})
    ov[today] = {
        "points": pts,
        "note": f"{first} IM2612 封{'涨停' if limit == up else '跌停'} {limit}，中证1000 {spot:.2f}",
    }
    with open(CFG, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
    print(f"  已写入 config.basis_overrides[{today}]")

    os.system(f'python "{os.path.join(ROOT, "fetch.py")}"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
