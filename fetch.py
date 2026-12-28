#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ETF 每日份额 / 估算净申赎 / 股指期货持仓 —— 数据抓取脚本

同一个脚本既做每日增量，也做历史回补（都是"把缺的日子补齐"，重复运行安全）：

    python fetch.py                # 补齐最近 30 个交易日（日常更新用这个）
    python fetch.py --years 2      # 回补最近 2 年历史
    python fetch.py --days 120     # 补齐最近 120 个交易日
    python fetch.py --no-futures   # 只补份额和行情，跳过期货持仓
    python fetch.py --reset        # 清空重来
    python fetch.py --demo         # 生成示例数据（预览界面用）

数据来源（全部公开）：
    交易日历   东方财富 上证指数日 K
    上交所份额 https://query.sse.com.cn/commonQuery.do (sqlId=...ETFGM_SEARCH_L, STAT_DATE=)
    深交所份额 https://www.szse.cn/api/report/ShowReport (CATALOGID=scsj_fund_jjgm, xlsx, 单次≤6个月)
    行情/均价  东方财富 日 K（成交额÷成交量=当日成交均价）
    期货持仓   中金所 http://www.cffex.com.cn/sj/ccpm/YYYYMM/DD/PROD.xml

只想看效果、不想等回补？python fetch.py --demo
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import io
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta, timezone

TZ_CN = timezone(timedelta(hours=8))
ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(ROOT, "config.json")
DATA_DIR = os.path.join(ROOT, "data")
DATA_FILE = os.path.join(DATA_DIR, "data.json")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
EXCEL_EPOCH = date(1899, 12, 30)

SSE_URL = ("https://query.sse.com.cn/commonQuery.do?isPagination=true&pageHelp.pageSize=10000"
           "&pageHelp.pageNo=1&pageHelp.beginPage=1&pageHelp.cacheSize=1&pageHelp.endPage=1"
           "&sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L&STAT_DATE=")
SSE_REF = "https://www.sse.com.cn/assortment/fund/etf/list/scale/"
SZSE_URL = "https://www.szse.cn/api/report/ShowReport"
SZSE_REF = "https://www.szse.cn/market/fund/volume/etf/index.html"
EM_REF = "https://quote.eastmoney.com/"
CFFEX_REF = "http://www.cffex.com.cn/"


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def log(msg: str) -> None:
    print(msg, flush=True)


def http_get(url, referer=None, timeout=60, retries=3, encoding="utf-8"):
    headers = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9"}
    if referer:
        headers["Referer"] = referer
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            return raw if encoding is None else raw.decode(encoding, "replace")
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code == 404:
                break
            if exc.code == 403:
                time.sleep(1.5 + attempt)
                continue
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.8 + attempt * 0.8)
    raise RuntimeError(f"请求失败 {url[:120]} ({last})")


def parse_num(value):
    """' 483.43 ' / '1,383,861.66' → float；'#######' 之类返回 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("+", "")
    if not NUM_RE.match(text):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def norm_date(value):
    """把 '2026-11-17' / '20261117' / Excel 序列数字统一成 YYYY-MM-DD。"""
    if value is None:
        return None
    text = str(value).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        return text
    if re.match(r"^\d{8}$", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    num = parse_num(text)
    if num is not None and 30000 < num < 60000:      # Excel 日期序列
        return (EXCEL_EPOCH + timedelta(days=int(num))).isoformat()
    return None


# --------------------------------------------------------------------------
# 1. 交易日历（上证指数日 K）
# --------------------------------------------------------------------------
def tx_daily(symbol: str, beg: str, end: str):
    """腾讯行情日 K 备用通道。返回 {date: {"close": float, "vwap": float}}。

    腾讯这个接口不给成交额，所以 vwap 只能退回收盘价（差异通常在 0.5% 以内）。
    """
    span = (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(beg, "%Y-%m-%d")).days
    count = max(30, min(800, int(span * 1.7) + 20))
    url = (f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline"
           f"?param={symbol},day,{beg},{end},{count}")
    payload = json.loads(http_get(url, timeout=30))
    block = ((payload.get("data") or {}).get(symbol) or {}).get("day") or []
    out = {}
    for row in block:
        if len(row) < 5:
            continue
        day = norm_date(row[0])
        close = parse_num(row[2])          # [date, open, close, high, low, volume]
        if day and close is not None:
            out[day] = {"close": close, "vwap": close}
    return out


def tx_realtime(symbol: str):
    """腾讯实时快照 → (日期, 当日成交均价)。

    收盘后 成交额÷成交量 就是当天真实均价；用它补上 K 线缺的 amount。
    """
    try:
        text = http_get(f"https://qt.gtimg.cn/q={symbol}", encoding="gbk", timeout=20, retries=2)
        fields = text.split('"')[1].split("~")
        day = norm_date(fields[30][:8]) if len(fields) > 30 else None
        volume = parse_num(fields[6])          # 手
        amount = parse_num(fields[37])         # 万元
        if day and volume and amount and volume > 0:
            return day, round(amount * 10000.0 / (volume * 100.0), 4)
    except Exception:  # noqa: BLE001
        pass
    return None, None


def fetch_trading_days(beg: str, end: str):
    try:
        url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=1.000001&klt=101&fqt=0"
               f"&beg={beg.replace('-', '')}&end={end.replace('-', '')}"
               "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57")
        payload = json.loads(http_get(url, referer=EM_REF, retries=2))
        klines = (payload.get("data") or {}).get("klines") or []
        days = [line.split(",")[0] for line in klines]
        if days:
            log(f"  · 交易日历 {len(days)} 天  {days[0]} ~ {days[-1]}（东财）")
            return days
    except Exception as exc:  # noqa: BLE001
        log(f"  ! 东财交易日历失败（{str(exc)[:60]}），改用腾讯")
    days = sorted(tx_daily("sh000001", beg, end).keys())
    log(f"  · 交易日历 {len(days)} 天  {days[0] if days else '-'} ~ {days[-1] if days else '-'}（腾讯）")
    return days


# --------------------------------------------------------------------------
# 2. 行情历史：收盘价 + 当日成交均价
# --------------------------------------------------------------------------
def fetch_klines(etf, beg: str, end: str):
    secid = ("1." if etf["exch"] == "SH" else "0.") + etf["code"]
    url = (f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}&klt=101&fqt=0"
           f"&beg={beg.replace('-', '')}&end={end.replace('-', '')}"
           "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57")
    try:
        payload = json.loads(http_get(url, referer=EM_REF, retries=2))
        out = {}
        for line in (payload.get("data") or {}).get("klines") or []:
            parts = line.split(",")
            if len(parts) < 7:
                continue
            day, close = parts[0], parse_num(parts[2])
            volume, amount = parse_num(parts[5]), parse_num(parts[6])
            if close is None:
                continue
            vwap = close
            if volume and amount and volume > 0:
                calc = amount / (volume * 100.0)          # 成交量单位：手
                if 0.5 <= calc / close <= 2.0:
                    vwap = calc
            out[day] = {"close": close, "vwap": round(vwap, 4)}
        if out:
            return etf["code"], out, "eastmoney"
    except Exception:  # noqa: BLE001
        pass
    # 备用：腾讯（K 线只有收盘价，但实时快照带成交额，最新一天能算出精确均价）
    symbol = ("sh" if etf["exch"] == "SH" else "sz") + etf["code"]
    try:
        rows = tx_daily(symbol, beg, end)
        rt_day, rt_vwap = tx_realtime(symbol)
        if rows and rt_day in rows and rt_vwap:
            rows[rt_day]["vwap"] = rt_vwap
    except Exception as exc:  # noqa: BLE001
        log(f"  ! {etf['code']} 行情全失败: {str(exc)[:60]}")
        rows = {}
    return etf["code"], rows, ("tencent" if rows else "none")


def fetch_all_klines(etfs, beg, end, workers=6):
    result, sources = {}, {}
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for code, rows, src in pool.map(lambda e: fetch_klines(e, beg, end), etfs):
            result[code] = rows
            sources[src] = sources.get(src, 0) + 1
    ok = sum(1 for v in result.values() if v)
    log(f"  · 行情历史 {ok}/{len(etfs)} 只  " +
        "  ".join(f"{k}:{v}" for k, v in sources.items()))
    if sources.get("tencent"):
        log("  ! 有标的走了腾讯备用通道，当日成交均价用收盘价代替（误差通常 <0.5%）")
    return result


# --------------------------------------------------------------------------
# 2.5 指数估值（中证指数公司：指数点位 + 滚动市盈率历史）
# --------------------------------------------------------------------------
CSINDEX_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
CSINDEX_REF = "https://www.csindex.com.cn/"


def _csindex_year(code: str, year: int):
    url = f"{CSINDEX_URL}?indexCode={code}&startDate={year}0101&endDate={year}1231"
    payload = json.loads(http_get(url, referer=CSINDEX_REF, timeout=90, retries=2))
    out = {}
    for row in payload.get("data") or []:
        day = norm_date(row.get("tradeDate"))
        close = parse_num(row.get("close"))
        pe = parse_num(row.get("peg"))      # 中证口径的滚动市盈率
        if day and close is not None:
            out[day] = (round(close, 2), round(pe, 2) if pe is not None else None)
    return out


def fetch_valuation(code: str, existing=None, start_year: int = 2015):
    """拉取指数点位 + 滚动市盈率。已有数据时只刷新最近两年。"""
    merged = {}
    if existing and existing.get("dates"):
        for i, day in enumerate(existing["dates"]):
            close = existing["close"][i] if i < len(existing["close"]) else None
            pe = existing["pe"][i] if i < len(existing.get("pe") or []) else None
            if close is not None:
                merged[day] = (close, pe)

    now_year = datetime.now(TZ_CN).year
    if merged:
        years = [now_year - 1, now_year]                    # 日常：只刷最近两年
    else:
        years = list(range(start_year, now_year + 1))       # 首次：从 2015 起
    got = 0
    for year in years:
        try:
            block = _csindex_year(code, year)
        except Exception as exc:  # noqa: BLE001
            log(f"  ! 估值 {year} 年失败: {str(exc)[:60]}")
            continue
        merged.update(block)
        got += len(block)
        time.sleep(0.2)
    if not merged:
        return None
    days = sorted(merged)
    log(f"  · 估值 {code} {len(days)} 个交易日（本次新增/更新 {got}）  {days[0]} ~ {days[-1]}")
    return {
        "code": code,
        "dates": days,
        "close": [merged[d][0] for d in days],
        "pe": [merged[d][1] for d in days],
    }


# --------------------------------------------------------------------------
# 2.6 IM 基差 / 贴水（当月合约 vs 中证1000 现货）
# --------------------------------------------------------------------------
SINA_IM_URL = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sym}="
               "/InnerFuturesNewService.getDailyKLine?symbol={sym}")
ROLL_DTE = 7          # 剩余自然日 ≤ 7 天就换到次月（避免交割周失真）


def _third_friday(year: int, month: int):
    out = []
    for d in range(1, 32):
        try:
            day = date(year, month, d)
        except ValueError:
            continue
        if day.weekday() == 4:
            out.append(day)
    return out[2] if len(out) >= 3 else None


def _im_symbol(year: int, month: int) -> str:
    return f"IM{year % 100:02d}{month:02d}"


def fetch_im_contract(symbol: str):
    """新浪内盘期货日 K，返回 {date: 收盘价}。"""
    try:
        txt = http_get(SINA_IM_URL.format(sym=symbol), timeout=25, retries=2)
    except Exception:  # noqa: BLE001
        return {}
    m = re.search(r"\((\[.*\])\)", txt, re.S)
    if not m:
        return {}
    try:
        rows = json.loads(m.group(1))
    except json.JSONDecodeError:
        return {}
    out = {}
    for row in rows:
        day = norm_date(row.get("d"))
        close = parse_num(row.get("c"))
        if day and close is not None:
            out[day] = close
    return out


def sina_index_close(symbol="sh000852"):
    """当日指数收盘价。仅当行情源已收盘（时间 >= 15:00）才返回，避免把盘中价当收盘。"""
    try:
        txt = http_get(f"https://hq.sinajs.cn/list={symbol}", referer="https://finance.sina.com.cn/", encoding="gbk", timeout=20, retries=2)
        f = txt.split('"')[1].split(",")
        day, tm = norm_date(f[30]), f[31]
        close = parse_num(f[3])
        if day and close and tm >= "15:00":
            return day, close
    except Exception:  # noqa: BLE001
        pass
    return None, None


def sina_futures_close(symbol):
    """合约当日收盘（行情源已收盘才返回）。用于合约日 K 尚未更新时的当日补位。"""
    try:
        txt = http_get(f"https://hq.sinajs.cn/list=nf_{symbol}",
                       referer="https://finance.sina.com.cn/", encoding="gbk", timeout=20, retries=2)
        f = txt.split('"')[1].split(",")
        price = parse_num(f[3])
        day, tm = norm_date(f[36][:10]) if len(f) > 36 else None, (f[37] if len(f) > 37 else "")
        if price and day and tm >= "15:00":
            return day, price
    except Exception:  # noqa: BLE001
        pass
    return None, None


def front_months(today: date):
    """返回 (当月, 下月) 的 (年, 月)。交割日（第三个周五）之后算下月。"""
    y, m = today.year, today.month
    exp = _third_friday(y, m)
    if exp and today > exp:
        m += 1
        if m > 12:
            y, m = y + 1, 1
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return (y, m), (ny, nm)


def fetch_basis(index_map, existing=None, months_back=40, overrides=None):
    """overrides: {日期: {"points": 基差点数, "note": "..."}} —— 用来人工修正涨跌停等失真日。"""
    """返回两条曲线：
    raw   —— 当月合约基差率(%)，不加工；交割日那天强制记 0（按交割规则必然收敛）
    ann   —— 剩余天数 ≤ ROLL_DTE 就换次月后的年化贴水率(%)
    """
    today = datetime.now(TZ_CN).date()
    # 月份序列：往前 months_back 个月，再往后 2 个月（次月/下月合约也要拉，否则最近几天没有候选）
    abs_now = today.year * 12 + (today.month - 1)
    months = [((abs_now - k) // 12, (abs_now - k) % 12 + 1)
              for k in range(months_back - 1, -3, -1)]
    if existing and existing.get("dates"):
        # 已有数据时只刷新最近几个月，其余沿用
        recent = set(existing["dates"][-90:])
        keep_from = min(recent) if recent else None
        if keep_from:
            fy, fm = int(keep_from[:4]), int(keep_from[5:7])
            months = [(yy, mm) for yy, mm in months if (yy, mm) >= (fy, fm)]

    raw = {}      # date -> [(dte, rate, symbol)]
    for y, m in months:
        sym = _im_symbol(y, m)
        expiry = _third_friday(y, m)
        if expiry is None:
            continue
        closes = fetch_im_contract(sym)
        if not closes:
            continue
        for day, close in closes.items():
            spot = index_map.get(day)
            if not spot:
                continue
            dte = (expiry - date.fromisoformat(day)).days
            if dte < 0 or dte > 75:
                continue          # 保留当月 + 次月：0~32 天是当月，32~62 天是次月
            raw.setdefault(day, []).append((dte, (close - spot) / spot * 100.0, sym, close - spot))
        time.sleep(0.05)

    # 当日补位：合约日 K 更新滞后时，用实时快照拼出今天的当月/下月
    today = datetime.now(TZ_CN).date()
    today_s = today.isoformat()
    if today_s in index_map and today_s not in raw:
        spot = index_map[today_s]
        added = []
        for i, (yy, mm) in enumerate(front_months(today)):
            sym = _im_symbol(yy, mm)
            exp = _third_friday(yy, mm)
            if exp is None:
                continue
            dte = (exp - today).days
            day_q, price = sina_futures_close(sym)
            if day_q != today_s or price is None or not (0 <= dte <= 75):
                continue
            raw.setdefault(today_s, []).append((dte, (price - spot) / spot * 100.0, sym, price - spot))
            added.append(f"{sym}(剩{dte}天)")
        if added:
            log(f"  · 当日合约补位 {today_s}：{'、'.join(added)}")

    if not raw:
        return existing

    # 与已有数据合并（增量刷新只覆盖最近几个月，老数据保留）
    # orig = 未经人工修正的原始点数，用来保证"撤销覆盖后能还原"
    merged = {}
    orig = {}
    if existing and existing.get("dates"):
        for i, day in enumerate(existing["dates"]):
            try:
                pts = (existing.get("raw_points") or [None] * len(existing["dates"]))[i]
                base = (existing.get("orig_points") or existing.get("raw_points")
                        or [None] * len(existing["dates"]))[i]
                merged[day] = (existing["raw"][i], pts, existing["raw_symbol"][i],
                               existing["ann"][i], existing["ann_symbol"][i], existing["dte"][i])
                orig[day] = base if base is not None else pts
            except (KeyError, IndexError):
                continue

    updated = 0
    for day in sorted(raw):
        cands = sorted(raw[day])                      # 按 dte 升序
        front = cands[0]                              # 当月
        pick = next((c for c in cands if c[0] > ROLL_DTE), cands[-1])
        ann_val = round(pick[1] * 365.0 / pick[0], 2) if pick[0] > 0 else None
        pts = 0.0 if front[0] == 0 else round(front[3], 2)
        merged[day] = (
            0.0 if front[0] == 0 else round(front[1], 4),   # 交割日按交割规则必然收敛到 0
            pts,                                            # 基差点数（IM − 指数）
            front[2],
            ann_val,
            pick[2],
            pick[0],
        )
        orig[day] = pts
        updated += 1

    # 人工修正（涨跌停等）：基于原始点数落覆盖，撤掉覆盖即自动还原
    fixed = []
    for day, ov in (overrides or {}).items():
        if day not in merged or not isinstance(ov, dict):
            continue
        rate, _, sym, _, ann_sym, dte = merged[day]
        base_pts = orig.get(day)
        pts = parse_num(ov.get("points"))
        if pts is None:
            pts = base_pts
        spot = index_map.get(day)
        if pts is None or not spot:
            continue
        rate = round(pts / spot * 100.0, 4)
        ann_val = round(rate * 365.0 / dte, 2) if dte and dte > 0 else None
        merged[day] = (rate, round(pts, 2), sym, ann_val, ann_sym, dte)
        if base_pts is not None and abs(pts - base_pts) > 1e-9:
            fixed.append(f"{day}({base_pts:+.0f}→{pts:+.0f}点)")
    if fixed:
        log(f"  · 人工修正 {len(fixed)} 天：{', '.join(fixed)}")

    notes = {}
    for day, ov in (overrides or {}).items():
        if isinstance(ov, dict) and (ov.get("note") or "").strip() and day in merged:
            notes[day] = str(ov["note"]).strip()

    dates = sorted(merged)

    # 位置分位：指数收盘在「过去 250 个交易日区间」中的百分位（0=年内最低，100=最高）
    # 用来区分「山顶贴水」和「谷底贴水」
    ordered = sorted(index_map.items())
    ovals = [c for _, c in ordered]
    oidx = {k: i for i, (k, _) in enumerate(ordered)}
    pos_pct = []
    for d_ in dates:
        i = oidx.get(d_)
        if i is None:
            pos_pct.append(None)
            continue
        w = ovals[max(0, i - 250): i + 1]
        pos_pct.append(round(sum(1 for x in w if x <= ovals[i]) / len(w) * 100, 1))

    log(f"  · IM 贴水 {len(dates)} 个交易日  {dates[0]} ~ {dates[-1]}  （本次更新 {updated} 天）"
        f"  当日 {merged[dates[-1]][4]}（剩余 {merged[dates[-1]][5]} 天）年化 {merged[dates[-1]][3]}%")
    return {
        "dates": dates,
        "raw": [merged[d][0] for d in dates],
        "raw_points": [merged[d][1] for d in dates],
        "orig_points": [orig.get(d) for d in dates],
        "raw_symbol": [merged[d][2] for d in dates],
        "ann": [merged[d][3] for d in dates],
        "pos_pct": pos_pct,
        "overrides": notes,
        "ann_symbol": [merged[d][4] for d in dates],
        "dte": [merged[d][5] for d in dates],
    }


# --------------------------------------------------------------------------
# 3. 上交所每日份额（按日期查询，单位：万份）
# --------------------------------------------------------------------------
def _sse_one(day, wanted):
    payload = json.loads(http_get(SSE_URL + day, referer=SSE_REF, timeout=40))
    rows = payload.get("result") or []
    if not rows:
        return day, {}
    if norm_date(rows[0].get("STAT_DATE")) != day:
        return day, {}                       # 该日无披露（非交易日 / 未更新）
    out = {}
    for row in rows:
        code = (row.get("SEC_CODE") or "").strip()
        if code not in wanted:
            continue
        value = parse_num(row.get("TOT_VOL"))
        if value is not None:
            out[code] = round(value / 10000.0, 4)     # 万份 → 亿份
    return day, out


def fetch_sse_shares(days, wanted, workers=6):
    result, done, fail = {}, 0, 0
    total = len(days)

    def job(day):
        try:
            return _sse_one(day, wanted)
        except Exception as exc:  # noqa: BLE001
            log(f"    ! 上交所 {day} 失败: {exc}")
            return day, None

    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for day, mapping in pool.map(job, days):
            done += 1
            if mapping is None:
                fail += 1
            elif mapping:
                result[day] = mapping
            if done % 50 == 0 or done == total:
                log(f"    上交所进度 {done}/{total}  命中 {len(result)} 天  失败 {fail}")
    return result


# --------------------------------------------------------------------------
# 4. 深交所份额（区间报表，xlsx，单次最多约 6 个月）
# --------------------------------------------------------------------------
def read_xlsx_rows(data: bytes):
    """零依赖读取 xlsx 第一张表，返回二维列表。"""
    zf = zipfile.ZipFile(io.BytesIO(data))
    names = zf.namelist()

    shared = []
    if "xl/sharedStrings.xml" in names:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
        for si in root:
            shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))

    sheet_name = next((n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)), None)
    if not sheet_name:
        return []
    root = ET.fromstring(zf.read(sheet_name))

    def col_index(ref: str) -> int:
        letters = re.match(r"([A-Z]+)", ref or "A").group(1)
        idx = 0
        for ch in letters:
            idx = idx * 26 + (ord(ch) - 64)
        return idx - 1

    rows = []
    for node in root.iter():
        if not node.tag.endswith("}row"):
            continue
        cells = {}
        for cell in node:
            if not cell.tag.endswith("}c"):
                continue
            kind = cell.get("t")
            value = None
            if kind == "s":
                raw = next((c.text for c in cell if c.tag.endswith("}v")), None)
                if raw is not None and raw.strip().isdigit():
                    pos = int(raw)
                    value = shared[pos] if pos < len(shared) else None
            elif kind == "inlineStr":
                value = "".join(t.text or "" for t in cell.iter() if t.tag.endswith("}t"))
            else:
                value = next((c.text for c in cell if c.tag.endswith("}v")), None)
            cells[col_index(cell.get("r") or "A")] = value
        if cells:
            rows.append([cells.get(i) for i in range(max(cells) + 1)])
    return rows


def fetch_szse_shares(beg: str, end: str, wanted, chunk_days=80, delay=0.4):
    result = {}
    cursor = datetime.strptime(beg, "%Y-%m-%d").date()
    stop = datetime.strptime(end, "%Y-%m-%d").date()
    while cursor <= stop:
        chunk_end = min(cursor + timedelta(days=chunk_days), stop)
        url = (f"{SZSE_URL}?SHOWTYPE=xlsx&CATALOGID=scsj_fund_jjgm&TABKEY=tab1"
               f"&txtStart={cursor.isoformat()}&txtEnd={chunk_end.isoformat()}"
               f"&jjlb=ETF&random={random.random()}")
        try:
            rows = read_xlsx_rows(http_get(url, referer=SZSE_REF, timeout=180, encoding=None))
        except Exception as exc:  # noqa: BLE001
            log(f"    ! 深交所 {cursor}~{chunk_end} 失败: {exc}")
            cursor = chunk_end + timedelta(days=1)
            continue
        count = 0
        for row in rows[1:]:
            if len(row) < 4:
                continue
            day = norm_date(row[0])
            code = (str(row[1]).strip() if row[1] else "")
            value = parse_num(row[3])
            if not day or code not in wanted or value is None:
                continue
            result.setdefault(day, {})[code] = round(value / 1e8, 4)   # 份 → 亿份
            count += 1
        log(f"    深交所 {cursor}~{chunk_end}: {len(rows) - 1} 行 → 采用 {count} 条")
        cursor = chunk_end + timedelta(days=1)
        time.sleep(delay)
    return result


# --------------------------------------------------------------------------
# 5. 中金所会员成交持仓排名
# --------------------------------------------------------------------------
def _cffex_product(day: date, product: str, keywords):
    url = f"http://www.cffex.com.cn/sj/ccpm/{day:%Y%m}/{day:%d}/{product}.xml"
    text = http_get(url, referer=CFFEX_REF, timeout=40, retries=2)
    if "<positionRank" not in text:
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    contracts = {}
    for node in root.iter("data"):
        fields = {child.tag: (child.text or "").strip() for child in node}
        shortname = fields.get("shortname", "")
        if not any(key in shortname for key in keywords):
            continue
        name = fields.get("instrumentid", "")
        kind = fields.get("datatypeid", "")
        volume = parse_num(fields.get("volume")) or 0.0
        delta = parse_num(fields.get("varvolume")) or 0.0
        slot = contracts.setdefault(name, {"vol": 0.0, "dvol": 0.0, "long": 0.0,
                                           "dlong": 0.0, "short": 0.0, "dshort": 0.0})
        # 中金所 XML：1=成交量 2=持买单量 0=持卖单量
        if kind == "1":
            slot["vol"] += volume
            slot["dvol"] += delta
        elif kind == "2":
            slot["long"] += volume
            slot["dlong"] += delta
        elif kind in ("0", "3"):
            slot["short"] += volume
            slot["dshort"] += delta
    return contracts or None


def _cffex_one(day_str, products, keywords):
    day = datetime.strptime(day_str, "%Y-%m-%d").date()
    raw = {}
    for product in products:
        try:
            got = _cffex_product(day, product, keywords)
        except Exception:  # noqa: BLE001
            return day_str, None
        if got is None:
            return day_str, None
        raw[product] = got
    return day_str, raw


def fetch_futures(days, cfg_futures, workers=6):
    products = cfg_futures.get("products") or ["IH", "IF", "IC", "IM"]
    keywords = cfg_futures.get("member_keywords") or ["中信期货"]
    result, done, miss = {}, 0, 0
    total = len(days)

    def job(day):
        try:
            return _cffex_one(day, products, keywords)
        except Exception:  # noqa: BLE001
            return day, None

    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for day, raw in pool.map(job, days):
            done += 1
            if raw:
                result[day] = normalize_futures(raw)
            else:
                miss += 1
            if done % 50 == 0 or done == total:
                log(f"    中金所进度 {done}/{total}  命中 {len(result)} 天  缺失 {miss}")
    return result


def normalize_futures(raw):
    contracts, totals = {}, {}
    for product, slot in raw.items():
        rows = []
        for name in sorted(slot):
            c = slot[name]
            rows.append([name,
                         int(round(c["vol"])), int(round(c["dvol"])),
                         int(round(c["long"])), int(round(c["dlong"])),
                         int(round(c["short"])), int(round(c["dshort"]))])
        contracts[product] = rows
        agg = {k: int(round(sum(c[k] for c in slot.values())))
               for k in ("vol", "long", "short", "dlong", "dshort")}
        agg["net"] = agg["short"] - agg["long"]
        agg["dnet"] = agg["dshort"] - agg["dlong"]
        totals[product] = agg
    return contracts, totals


# --------------------------------------------------------------------------
# 6. 历史合并 & 输出
# --------------------------------------------------------------------------
def load_existing():
    if not os.path.exists(DATA_FILE):
        return None
    try:
        with open(DATA_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return None


def blank_slot():
    return {"shares": [], "flow": [], "close": [], "vwap": []}


def recompute_flows(dates, series, etfs):
    """净流入(亿元) = 份额变动(亿份) × 当日成交均价(元)。"""
    for etf in etfs:
        slot = series.get(etf["code"])
        if not slot:
            continue
        shares = slot.get("shares") or []
        price = slot.get("vwap") or []
        flows = []
        for i in range(len(shares)):
            if i == 0 or shares[i] is None or shares[i - 1] is None:
                flows.append(None)
                continue
            ref = price[i] if i < len(price) else None
            if ref is None:
                ref = next((p for p in reversed(price[:i]) if p), None)
            flows.append(None if ref is None else round((shares[i] - shares[i - 1]) * ref, 4))
        slot["flow"] = flows


def upsert_day(dates, series, day, etfs, row, limit):
    """写入某一天。新日期插到中间/开头时，已有序列必须同位补 None，否则日期与数值会错位。"""
    is_new = day not in dates
    if not is_new:
        idx = dates.index(day)
    else:
        dates.append(day)
        dates.sort()
        idx = dates.index(day)
        for slot in series.values():
            for key in ("shares", "flow", "close", "vwap"):
                values = slot.setdefault(key, [])
                while len(values) < len(dates) - 1:
                    values.append(None)
                values.insert(idx, None)
    for etf in etfs:
        slot = series.setdefault(etf["code"], blank_slot())
        for key in ("shares", "close", "vwap"):
            values = slot.setdefault(key, [])
            while len(values) < len(dates):
                values.append(None)
            values[idx] = row.get(etf["code"], {}).get(key)
    if len(dates) > limit:
        cut = len(dates) - limit
        del dates[:cut]
        for slot in series.values():
            for key in ("shares", "flow", "close", "vwap"):
                if key in slot:
                    del slot[key][:cut]
    return is_new


def upsert_futures(futures, day, contracts, totals, limit):
    dates = futures.setdefault("dates", [])
    series = futures.setdefault("series", {})
    if day in dates:
        idx = dates.index(day)
    else:
        dates.append(day)
        dates.sort()
        idx = dates.index(day)
        for slot in series.values():
            for key in ("long", "short", "net", "vol"):
                values = slot.setdefault(key, [])
                while len(values) < len(dates) - 1:
                    values.append(None)
                values.insert(idx, None)
    for product in totals:
        slot = series.setdefault(product, {"long": [], "short": [], "net": [], "vol": []})
        for key in ("long", "short", "net", "vol"):
            values = slot.setdefault(key, [])
            while len(values) < len(dates):
                values.append(None)
            values[idx] = totals[product][key]
    if len(dates) > limit:
        cut = len(dates) - limit
        del dates[:cut]
        for slot in series.values():
            for key in ("long", "short", "net", "vol"):
                if key in slot:
                    del slot[key][:cut]
    futures["latest"] = {"date": day, "contracts": contracts, "totals": totals}


def build_payload(cfg, dates, series, futures, sample=False, valuation=None, basis=None):
    baseline = cfg.get("baseline") or {}
    return {
        "sample": bool(sample),
        "updated": datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M"),
        "tz": "北京时间",
        "date": dates[-1] if dates else None,
        "title": cfg.get("title", "ETF 动向"),
        "subtitle": cfg.get("subtitle", ""),
        "sources": {
            "shares": "上交所 / 深交所 每日披露",
            "quotes": "东方财富历史行情",
            "futures": "中金所每日会员成交持仓排名",
        },
        "futures_meta": {
            "member": "、".join((cfg.get("futures") or {}).get("member_keywords") or []),
            "products": (cfg.get("futures") or {}).get("products") or [],
            "names": (cfg.get("futures") or {}).get("product_names") or {},
        },
        "baseline": baseline,
        "etfs": [{k: e.get(k) for k in ("code", "name", "full", "exch", "index", "gjd_note")}
                 for e in cfg["etfs"]],
        "dates": dates,
        "series": series,
        "futures": futures,
        "valuation": valuation,
        "basis": basis,
    }


def write_output(payload):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, DATA_FILE)
    log(f"  ✓ 已写入 {os.path.relpath(DATA_FILE, ROOT)}  ({os.path.getsize(DATA_FILE)/1024:.0f} KB)")


# --------------------------------------------------------------------------
# 7. 示例数据
# --------------------------------------------------------------------------
def build_demo(cfg):
    log("生成示例数据（120 个交易日）……")
    etfs = cfg["etfs"]
    days, day = [], datetime.now(TZ_CN)
    while len(days) < 120:
        if day.weekday() < 5:
            days.append(day.strftime("%Y-%m-%d"))
        day -= timedelta(days=1)
    days.reverse()

    rng = random.Random(20261118)
    dates, series, state = [], {}, {}
    for etf in etfs:
        base = {"510300": 470, "588000": 1030, "159915": 460}.get(etf["code"], rng.uniform(20, 300))
        state[etf["code"]] = {"shares": base, "price": rng.uniform(0.9, 4.2)}
    for d in days:
        row = {}
        for etf in etfs:
            st = state[etf["code"]]
            scale = max(0.05, st["shares"] / 100.0)
            pulse = 0.0 if rng.random() > 0.16 else rng.gauss(0, scale * 1.5)
            st["shares"] = max(1.0, st["shares"] + rng.gauss(0, scale * 0.16) + pulse)
            st["price"] = max(0.3, st["price"] * (1 + rng.gauss(0, 0.011)))
            row[etf["code"]] = {"shares": round(st["shares"], 4),
                                "close": round(st["price"], 3),
                                "vwap": round(st["price"] * (1 + rng.gauss(0, 0.002)), 4)}
        upsert_day(dates, series, d, etfs, row, cfg.get("history_limit", 800))

    fu = {"dates": [], "series": {}, "latest": None}
    products = (cfg.get("futures") or {}).get("products") or ["IH", "IF", "IC", "IM"]
    base_net = {"IH": 8600, "IF": 22000, "IC": 24000, "IM": 42000}
    for d in days:
        contracts, totals = {}, {}
        for product in products:
            net = base_net.get(product, 10000) + rng.gauss(0, 900)
            long_side = int(net * 0.55 + 3000)
            short_side = long_side + int(net)
            totals[product] = {"vol": int(rng.uniform(6000, 60000)), "long": long_side,
                               "short": short_side, "dlong": int(rng.gauss(0, 300)),
                               "dshort": int(rng.gauss(0, 300)),
                               "net": short_side - long_side, "dnet": int(rng.gauss(0, 400))}
            contracts[product] = []
        upsert_futures(fu, d, contracts, totals, cfg.get("history_limit", 800))

    recompute_flows(dates, series, etfs)
    return build_payload(cfg, dates, series, fu, sample=True)


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="ETF 份额 / 资金流 / 期货持仓 抓取")
    parser.add_argument("--days", type=int, default=30, help="补齐最近多少个交易日（默认 30）")
    parser.add_argument("--years", type=float, help="按年回补，例如 2 表示最近 2 年")
    parser.add_argument("--start", help="指定起始日期 YYYY-MM-DD，优先级最高")
    parser.add_argument("--no-futures", action="store_true", help="跳过股指期货持仓")
    parser.add_argument("--repair", action="store_true", help="只重抓有缺口的日子（某只 ETF 份额为空）")
    parser.add_argument("--demo", action="store_true", help="生成示例数据用于预览")
    parser.add_argument("--reset", action="store_true", help="清空历史后重新开始")
    parser.add_argument("--dry-run", action="store_true", help="只抓取不写文件")
    parser.add_argument("--workers", type=int, default=6, help="并发请求数（默认 6）")
    args = parser.parse_args()

    with open(CONFIG_FILE, encoding="utf-8") as fh:
        cfg = json.load(fh)
    etfs = cfg["etfs"]
    limit = int(cfg.get("history_limit") or 800)

    if args.demo:
        write_output(build_demo(cfg))
        return 0

    existing = None if args.reset else load_existing()
    if existing and existing.get("sample"):
        log("检测到示例数据，已丢弃，改为抓取真实数据。")
        existing = None
    dates = list((existing or {}).get("dates") or [])
    series = (existing or {}).get("series") or {}
    fut = (existing or {}).get("futures") or {"dates": [], "series": {}, "latest": None}

    today = datetime.now(TZ_CN).date()

    gap_dates = []
    if args.repair:
        for idx, day in enumerate(dates):
            for etf in etfs:
                values = (series.get(etf["code"]) or {}).get("shares") or []
                if idx >= len(values) or values[idx] is None:
                    gap_dates.append(day)
                    break
        if not gap_dates:
            log("没有发现缺口，无需修复。")
            return 0
        log(f"[修复] 发现 {len(gap_dates)} 个有缺口的日子：{gap_dates[0]} ~ {gap_dates[-1]}")

    if args.repair:
        beg = (datetime.strptime(min(gap_dates), "%Y-%m-%d") - timedelta(days=60)).date().isoformat()
        end = max(gap_dates)
    elif args.start:
        beg = args.start
    elif args.years:
        beg = (today - timedelta(days=int(args.years * 365.25))).isoformat()
    else:
        beg = (today - timedelta(days=max(args.days * 2, 60))).isoformat()
    if not args.repair:
        end = today.isoformat()

    log(f"[1/5] 交易日历  {beg} ~ {end}   (已有 {len(dates)} 个交易日)")
    calendar = fetch_trading_days(beg, end)
    if not calendar:
        log("  ! 没取到交易日历，退出。")
        return 1

    # 份额只补"日历里有、但数据里还没有"的日子；重复运行会从缺口继续
    if args.repair:
        missing = gap_dates
    else:
        have = set(dates)
        missing = [d for d in calendar if d not in have]
        # 自愈：窗口内已经有、但某只 ETF 份额是空的日子（例如上次某个交易所还没披露）也要重抓
        stale = []
        for idx, day in enumerate(dates):
            if not (beg <= day <= end):
                continue
            for etf in etfs:
                values = (series.get(etf["code"]) or {}).get("shares") or []
                if idx >= len(values) or values[idx] is None:
                    stale.append(day)
                    break
        if stale:
            log(f"  · 发现 {len(stale)} 个日子数据不完整，一并重抓：{', '.join(stale[:5])}"
                + (" …" if len(stale) > 5 else ""))
            missing = sorted(set(missing) | set(stale))
    log(f"  需要补 {len(missing)} 个交易日")
    if not missing:
        log("  · 历史已是最新，没有要补的日子（想整段重抓请加 --reset）")

    wanted_sh = {e["code"] for e in etfs if e["exch"] == "SH"}
    wanted_sz = {e["code"] for e in etfs if e["exch"] == "SZ"}

    log("[2/5] 行情历史（收盘价 / 成交均价）")
    klines = fetch_all_klines(etfs, beg, end, workers=args.workers)

    val_cfg = cfg.get("valuation") or {}
    valuation = None
    if val_cfg.get("code"):
        valuation = fetch_valuation(
            val_cfg["code"],
            (existing or {}).get("valuation"),
            int(val_cfg.get("start_year") or 2015),
        )

    basis = None
    if valuation and valuation.get("dates"):
        index_map = {d: c for d, c in zip(valuation["dates"], valuation["close"])}
        # 中证指数官网当日数据常常滞后一天，用行情源的当日收盘补位，保证贴水序列当天就能更新
        d_now, c_now = sina_index_close()
        if d_now and c_now and d_now not in index_map:
            index_map[d_now] = c_now
            log(f"  · 指数当日收盘补位 {d_now} {c_now:.2f}")
        basis = fetch_basis(index_map, (existing or {}).get("basis"), overrides=cfg.get("basis_overrides"))

    log("[3/5] 交易所份额")
    sse = {}
    if wanted_sh:
        sse = fetch_sse_shares(missing, wanted_sh, workers=args.workers)
        log(f"  · 上交所 命中 {len(sse)} 天")
    szse = {}
    if wanted_sz:
        if missing:
            szse = fetch_szse_shares(min(missing), max(missing), wanted_sz)
        log(f"  · 深交所 命中 {len(szse)} 天")

    # 组装每天的记录（份额缺失的日子直接跳过，不写脏数据）
    built, no_share, pending = 0, 0, 0
    for day in missing:
        # 两个交易所是各自披露的，只要有一个还没出，这一天就整体等一等，
        # 否则当天合计净流入只统计到部分市场，会明显偏低。
        if (wanted_sh and not sse.get(day)) or (wanted_sz and not szse.get(day)):
            pending += 1
            continue
        share_map = {**sse.get(day, {}), **szse.get(day, {})}
        if not share_map:
            no_share += 1
            continue
        row = {}
        for etf in etfs:
            code = etf["code"]
            shares = share_map.get(code)
            bar = klines.get(code, {}).get(day)
            if shares is None:
                continue
            row[code] = {"shares": shares,
                         "close": (bar or {}).get("close"),
                         "vwap": (bar or {}).get("vwap")}
        if not row:
            no_share += 1
            continue
        upsert_day(dates, series, day, etfs, row, limit)
        built += 1
    log(f"  · 写入 {built} 天"
        + (f"，跳过 {no_share} 天（无份额披露）" if no_share else "")
        + (f"，等待 {pending} 天（有交易所尚未披露，稍后重跑会自动补上）" if pending else ""))
    if built and not args.dry_run:
        # 先落盘一次：万一后面期货这一步出问题，份额历史不会白抓
        recompute_flows(dates, series, etfs)
        write_output(build_payload(cfg, dates, series, fut, sample=False, valuation=valuation, basis=basis))

    log("[4/5] 中金所期货持仓")
    if not args.no_futures:
        have_fut = set(fut.get("dates") or [])
        # 只给"份额已经齐了"的日子补期货，避免期货比份额多跑一天，页面口径打架
        done_days = set(dates)
        need_fut = [d for d in (missing or calendar[-1:]) if d not in have_fut and d in done_days]
        if need_fut:
            got = fetch_futures(need_fut, cfg.get("futures") or {}, workers=args.workers)
            for day, (contracts, totals) in got.items():
                upsert_futures(fut, day, contracts, totals, limit)
            log(f"  · 期货 写入 {len(got)}/{len(need_fut)} 天")
        else:
            log("  · 期货历史已完整")
    else:
        log("  · 已按参数跳过")

    log("[5/5] 合并历史并写出")
    recompute_flows(dates, series, etfs)
    log(f"  · 数据区间 {dates[0] if dates else '-'} ~ {dates[-1] if dates else '-'}（{len(dates)} 个交易日）")
    if args.dry_run:
        log("  (--dry-run，未写入文件)")
        return 0
    write_output(build_payload(cfg, dates, series, fut, sample=False, valuation=valuation, basis=basis))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已中断。已抓到的数据未写入；重跑会从缺口继续。")
        sys.exit(130)
