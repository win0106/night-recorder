# -*- coding: utf-8 -*-
"""雲端夜盤記錄器（GitHub Actions 用）：記錄 SOXX、TSM、NVDA 的美股夜盤報價 → data/night_track_YYYY-MM-DD.csv

為什麼要記：Yahoo 沒有夜盤 K 線，事後補不回來，只能一路存。存下來之後，看盤軟體／圖形程式
就能畫出「前一日正常盤收盤(0%) → 盤後 → 夜盤開盤 → 夜盤到 13:00」整段走勢。

做法（跟山哥電腦上的 night_open.py 的 night_track.csv 欄位一模一樣，兩邊的記錄可以直接合併）：
  * 啟動後一直迴圈，每 ~90 秒抓一次，一直記到台灣時間 13:05 就結束；夜盤還沒開就等，不浪費請求。
  * 報價沒有更新（時間戳相同）就不重複存；抓失敗會重試、連續失敗會放慢，不會讓整個工作掛掉。
  * 每次檢查（不論價格有沒有變）都更新 data/heartbeat.json，並在 data/checks_日期.csv 記一筆檢查時間，
    圖形程式靠它知道「雲端有在工作」，以及哪一段時間是「沒成交」、哪一段是「雲端沒記到」。
  * 每 10 分鐘把 data/ 的變動 commit 回 repo（git push 失敗會重試）。
夜盤 21:00（美東）開盤＝台灣時間冬令 10:00、夏令 09:00（程式自己算美東日光節約，不用手動改）。

用法：
  python cloud_recorder.py                 # 正式：記錄到台灣 13:05
  python cloud_recorder.py --test          # 測試：抓一次、印出所有時段報價，不寫檔、不 commit（確認 Yahoo 連得到）
  python cloud_recorder.py --flush         # 只把 data/ 的變動 commit + push（排程最後一步保險用）
  python cloud_recorder.py --end 12:30     # 改結束時間（台灣時間）
  python cloud_recorder.py --interval 60   # 改抽樣間隔（秒，預設 90）
  python cloud_recorder.py --no-push       # 不做 git（本機試跑用）
"""
import argparse
import csv
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

TW = timezone(timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
HEARTBEAT = os.path.join(DATA_DIR, "heartbeat.json")
SYMBOLS = ("TSM", "SOXX", "NVDA")
TRACK_COLS = ["夜盤開始ts", "代號", "報價ts", "報價時間(台灣)", "夜盤價", "對正常盤收盤%", "正常盤收盤", "盤後收盤價"]
VERSION = "2026-12-11c"

HOSTS = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0",
]
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENTS[0], "Accept": "application/json"})
HTTP_LOG = {"fail": 0}      # 只印前幾次失敗的原因，避免洗版


def log(*a):
    print(datetime.now(TW).strftime("[%H:%M:%S]"), *a, flush=True)


# ----------------------------------------------------------------------------
# 美東時間 / 夜盤時段（與 sox_tw_card.py 的 et_offset、night_start_ts 同一個算法）
# ----------------------------------------------------------------------------
def _nth_sunday(year, month, n):
    d = datetime(year, month, 1, tzinfo=timezone.utc)
    return d + timedelta(days=(6 - d.weekday()) % 7 + 7 * (n - 1))


def et_offset(ts):
    """美東與 UTC 的秒差：3 月第 2 個週日 02:00 ~ 11 月第 1 個週日 02:00 為夏令(-4)，其餘 -5。"""
    t = datetime.fromtimestamp(ts, timezone.utc)
    s = _nth_sunday(t.year, 3, 2) + timedelta(hours=7)
    e = _nth_sunday(t.year, 11, 1) + timedelta(hours=6)
    return -4 * 3600 if s <= t < e else -5 * 3600


def night_start_ts(ts):
    """ts 所在的美股夜盤時段的開始時間（美東 21:00 的 timestamp）；不在 21:00~04:00（美東）就回傳 None。"""
    off = et_offset(ts)
    loc = ts + off
    day, minute = loc // 86400, (loc % 86400) // 60
    if minute >= 1260:
        st = day * 86400 + 21 * 3600
    elif minute < 240:
        st = (day - 1) * 86400 + 21 * 3600
    else:
        return None
    return st - off


# ----------------------------------------------------------------------------
# Yahoo 抓資料（邏輯同 us_market.py；多了失敗原因記錄、換 User-Agent）
# ----------------------------------------------------------------------------
def fetch_chart(symbol, interval, rng, prepost=False):
    params = {"interval": interval, "range": rng, "includePrePost": "true" if prepost else "false"}
    for attempt in range(4):
        host = HOSTS[attempt % 2]
        url = "https://%s/v8/finance/chart/%s" % (host, quote(symbol, safe=""))
        why = ""
        try:
            r = SESSION.get(url, params=params, timeout=15)
            if r.status_code == 200:
                result = (r.json().get("chart") or {}).get("result")
                return result[0] if result else None
            if r.status_code == 404:
                return None
            why = "HTTP %s" % r.status_code
        except (requests.RequestException, ValueError) as ex:
            why = type(ex).__name__
        if HTTP_LOG["fail"] < 8:
            HTTP_LOG["fail"] += 1
            log("Yahoo 抓取失敗：", symbol, interval, why, "（第 %d 次重試）" % (attempt + 1))
        if "429" in why or "403" in why:
            SESSION.headers["User-Agent"] = random.choice(USER_AGENTS)
        time.sleep(1.5 * (attempt + 1))
    return None


def get_daily(symbol):
    r = fetch_chart(symbol, "1d", "1mo")
    if not r:
        return None
    ts = r.get("timestamp") or []
    closes = (r["indicators"]["quote"][0].get("close")) or []
    return r["meta"], [(t, c) for t, c in zip(ts, closes) if c is not None]


ETF_SYMBOLS = {"SOXX", "SPY", "QQQ", "DIA", "IWM"}
NIGHT_MAX_MOVE = {"etf": 0.08, "stock": 0.15}   # 夜盤相對正常盤收盤的合理最大漲跌幅，超過視為壞報價
_ON_GOOD, _ON_PEND = {}, {}                      # 每個標的：上一個可信夜盤價、待確認的突然大跳
_ON_PRICE_RE = re.compile(r'overnightMarketPrice\\+"\s*:\s*\{\\+"raw\\+"\s*:\s*(-?[0-9.]+)')
_ON_TIME_RE = re.compile(r'overnightMarketTime\\+"\s*:\s*(\d+)')
_SYM_RE = re.compile(r'\\+"symbol\\+"\s*:\s*\\+"([A-Za-z0-9.^=\-]+)\\+"')


def _pick_overnight(html, symbol):
    prices = [(m.start(), float(m.group(1))) for m in _ON_PRICE_RE.finditer(html)]
    times = [(m.start(), int(m.group(1))) for m in _ON_TIME_RE.finditer(html)]
    if not prices or not times:
        return None
    syms = [(m.start(), m.group(1).upper()) for m in _SYM_RE.finditer(html)]
    want = symbol.upper()
    best = None
    for pos, price in prices:
        near = min(((abs(sp - pos), s) for sp, s in syms if abs(sp - pos) <= 8000), default=None)
        if near is None or near[1] != want:
            continue
        tm = min(((abs(tp - pos), t) for tp, t in times if abs(tp - pos) <= 800), default=None)
        if tm is not None and (best is None or tm[1] > best[1]):
            best = (price, tm[1])
    if best:
        return best
    pos, price = prices[0]
    return (price, min(times, key=lambda x: abs(x[0] - pos))[1])


def _accept_overnight(symbol, price, ts, ref):
    """夜盤報價把關（同 us_market.py）：超出合理漲跌幅丟掉；15 分鐘內突然大跳 3% 要連續兩次一致才採信。"""
    if not ref or price is None or price <= 0:
        return None
    lim = NIGHT_MAX_MOVE["etf" if symbol in ETF_SYMBOLS else "stock"]
    if abs(price / ref - 1) > lim:
        return None
    now = time.time()
    good = _ON_GOOD.get(symbol)
    if good and now - good[2] < 900 and abs(price / good[0] - 1) > 0.03:
        pend = _ON_PEND.get(symbol)
        if not (pend and abs(price / pend - 1) < 0.01):
            _ON_PEND[symbol] = price
            return (good[0], good[1])
    _ON_PEND.pop(symbol, None)
    _ON_GOOD[symbol] = (price, ts, now)
    return (price, ts)


def overnight_from_page(symbol):
    """公開報價頁內嵌的 overnightMarketPrice / overnightMarketTime。回傳 (價格, 時間戳) 或 None。"""
    try:
        r = SESSION.get("https://finance.yahoo.com/quote/%s/" % quote(symbol, safe=""),
                        headers={"Accept": "text/html,application/xhtml+xml",
                                 "Accept-Language": "en-US,en;q=0.9"}, timeout=15)
        if r.status_code == 200:
            return _pick_overnight(r.text, symbol)
        if HTTP_LOG["fail"] < 8:
            HTTP_LOG["fail"] += 1
            log("Yahoo 報價頁失敗：", symbol, "HTTP", r.status_code)
    except requests.RequestException as ex:
        if HTTP_LOG["fail"] < 8:
            HTTP_LOG["fail"] += 1
            log("Yahoo 報價頁失敗：", symbol, type(ex).__name__)
    return None


def extended_quote(symbol):
    """正常盤 / 盤前 / 盤後 / 夜盤（與 us_market.py extended_quote 相同；取不到 Yahoo 資料回傳 None）。"""
    d = get_daily(symbol)
    r = fetch_chart(symbol, "1m", "5d", prepost=True)
    if not r:
        return None
    meta = r["meta"]
    off = meta.get("gmtoffset", -18000)
    daily_by_day = {(t + off) // 86400: c for t, c in (d[1] if d else [])}
    ts = r.get("timestamp") or []
    closes = (r["indicators"]["quote"][0].get("close")) or []
    last_pre = last_post = last_night = None
    first_night, reg_last = {}, {}
    for t, c in zip(ts, closes):
        if c is None:
            continue
        local = t + off
        day, minute = local // 86400, (local % 86400) // 60
        if 240 <= minute < 570:
            last_pre = (t, c, day)
        elif 570 <= minute < 960:
            reg_last[day] = (t, c)
        elif 960 <= minute < 1200:
            last_post = (t, c, day)
        elif minute >= 1260 or minute < 240:
            nd_ = day if minute >= 1260 else day - 1
            last_night = (t, c, nd_)
            first_night.setdefault(nd_, (t, c))
    close_by_day = {}
    for day, (t, c1) in reg_last.items():
        dc = daily_by_day.get(day)
        close_by_day[day] = dc if dc and abs(dc / c1 - 1) < 0.005 else c1
    days_sorted = sorted(close_by_day)
    reg_day = max(reg_last) if reg_last else 0

    out = {"reg": None, "pre": None, "post": None, "night": None}
    if reg_day:
        earlier = [x for x in days_sorted if x < reg_day]
        if earlier:
            price, prev = close_by_day[reg_day], close_by_day[earlier[-1]]
            out["reg"] = {"price": price, "prev": prev, "pct": (price / prev - 1) * 100, "ts": reg_last[reg_day][0]}
    if last_pre and last_pre[2] >= reg_day:
        t, c, day = last_pre
        earlier = [x for x in days_sorted if x < day]
        if earlier:
            ref = close_by_day[earlier[-1]]
            out["pre"] = {"price": c, "pct": (c / ref - 1) * 100, "ts": t}
    if last_post and last_post[2] >= reg_day:
        t, c, day = last_post
        ref = close_by_day.get(day)
        if ref:
            out["post"] = {"price": c, "pct": (c / ref - 1) * 100, "ts": t}
    if last_night and last_night[2] >= reg_day:
        t, c, nd = last_night
        refs = [x for x in days_sorted if x <= nd]
        if refs:
            ref = close_by_day[refs[-1]]
            ok = _accept_overnight(symbol, c, t, ref)
            if ok:
                out["night"] = {"price": ok[0], "pct": (ok[0] / ref - 1) * 100, "ts": ok[1]}
                fo = first_night.get(nd)
                if fo and fo[0] < ok[1]:
                    out["night"]["open"] = fo[1]
                    out["night"]["open_ts"] = fo[0]
    if out["night"] is None and reg_day:
        on = overnight_from_page(symbol)
        if on and on[1] > reg_last[reg_day][0]:
            ref = close_by_day[reg_day]
            ok = _accept_overnight(symbol, on[0], on[1], ref)
            if ok:
                out["night"] = {"price": ok[0], "pct": (ok[0] / ref - 1) * 100, "ts": ok[1]}
    return out


# ----------------------------------------------------------------------------
# 記錄檔
# ----------------------------------------------------------------------------
def track_path(st):
    return os.path.join(DATA_DIR, "night_track_%s.csv" % datetime.fromtimestamp(st, TW).strftime("%Y-%m-%d"))


def load_last(st):
    """讀今天已存的記錄 → {代號: 最後一筆報價ts}，重跑或當機後接著記，不會重複。"""
    last = {}
    p = track_path(st)
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8-sig", newline="") as fh:
                for r in csv.DictReader(fh):
                    if r.get("夜盤開始ts") == str(st):
                        last[r["代號"]] = max(last.get(r["代號"], 0), int(r["報價ts"]))
        except (OSError, ValueError, KeyError):
            pass
    return last


def append_rows(st, rows):
    os.makedirs(DATA_DIR, exist_ok=True)
    p = track_path(st)
    exist = os.path.exists(p) and os.path.getsize(p) > 0
    with open(p, "a", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        if not exist:
            w.writerow(TRACK_COLS)
        w.writerows(rows)


def checks_path(st):
    return os.path.join(DATA_DIR, "checks_%s.csv" % datetime.fromtimestamp(st, TW).strftime("%Y-%m-%d"))


def append_check(st, ok):
    """每次抽樣（不論價格有沒有變）記一筆「幾點檢查過、成功與否」→ 圖形程式靠它分辨
    「這段時間沒有成交（價格不動）」與「雲端沒在記錄（缺資料）」。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    p = checks_path(st)
    exist = os.path.exists(p) and os.path.getsize(p) > 0
    with open(p, "a", encoding="utf-8", newline="") as fh:
        if not exist:
            fh.write("ts,ok\n")
        fh.write("%d,%d\n" % (time.time(), 1 if ok else 0))


def write_heartbeat(hb):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = HEARTBEAT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(hb, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, HEARTBEAT)


def sample(st, last, hb):
    """抓一次 TSM、SOXX、NVDA。回傳新增的記錄列。抓不到 Yahoo 資料算失敗（hb 會記）。"""
    rows, any_ok = [], False
    for sym in SYMBOLS:
        try:
            e = extended_quote(sym)
        except Exception as ex:              # 任何意外都不能讓迴圈死掉
            log(sym, "處理報價時出錯：", type(ex).__name__, ex)
            e = None
        if e is None:
            hb["fail_count"] += 1
            continue
        any_ok = True
        n = e.get("night")
        info = hb["symbols"].setdefault(sym, {})
        info["checked_ts"] = int(time.time())
        if not n or not n.get("ts") or n.get("price") is None or n["ts"] < st:
            info["note"] = "夜盤尚無報價"
            continue
        info.update({"quote_ts": n["ts"], "price": round(n["price"], 4),
                     "pct": None if n.get("pct") is None else round(n["pct"], 3), "note": "ok"})
        if n["ts"] <= last.get(sym, 0):
            continue                          # 報價沒更新，不重複存
        reg, post = e.get("reg") or {}, e.get("post") or {}
        pct = n.get("pct")
        rows.append([st, sym, n["ts"], datetime.fromtimestamp(n["ts"], TW).strftime("%Y-%m-%d %H:%M"),
                     "%.4f" % n["price"], "" if pct is None else "%.3f" % pct,
                     "" if reg.get("price") is None else "%.4f" % reg["price"],
                     "" if post.get("price") is None else "%.4f" % post["price"]])
        last[sym] = n["ts"]
    if any_ok:
        hb["ok_count"] += 1
        hb["last_ok_ts"] = int(time.time())
        hb["fail_streak"] = 0
    else:
        hb["fail_streak"] += 1
    return rows


# ----------------------------------------------------------------------------
# git（只有在 GitHub Actions 裡或明確要求才做）
# ----------------------------------------------------------------------------
def _git(*args, check=False):
    return subprocess.run(["git"] + list(args), cwd=HERE, capture_output=True, text=True, check=check)


def git_push(msg):
    """把 data/ 的變動 commit 並 push；失敗重試 3 次，仍失敗只記錄，不中斷記錄工作。"""
    try:
        _git("config", "user.name", "night-recorder[bot]")
        _git("config", "user.email", "night-recorder@users.noreply.github.com")
        _git("add", "-A", "data")
        if _git("diff", "--cached", "--quiet").returncode == 0:
            return True                       # 沒有變動
        c = _git("commit", "-m", msg)
        if c.returncode != 0:
            log("git commit 失敗：", (c.stderr or c.stdout).strip()[:200])
            return False
        branch = (_git("rev-parse", "--abbrev-ref", "HEAD").stdout or "main").strip()
        if branch == "HEAD":
            branch = "main"
        for i in range(3):
            _git("pull", "--rebase", "-X", "theirs", "origin", branch)
            p = _git("push", "origin", "HEAD:" + branch)
            if p.returncode == 0:
                log("已 push 到 GitHub")
                return True
            log("git push 失敗（第 %d 次）：" % (i + 1), (p.stderr or p.stdout).strip()[:200])
            time.sleep(5 * (i + 1))
    except Exception as ex:
        log("git 操作出錯：", type(ex).__name__, ex)
    return False


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def fmt_ts(ts):
    return datetime.fromtimestamp(ts, TW).strftime("%m-%d %H:%M:%S") if ts else "-"


def run_test():
    log("測試模式：抓一次 Yahoo 報價，不寫檔、不 commit。")
    now = int(time.time())
    st = night_start_ts(now)
    log("現在台灣時間", datetime.now(TW).strftime("%Y-%m-%d %H:%M"), "；",
        "夜盤進行中（開始於 %s）" % fmt_ts(st) if st else "目前不是夜盤時段（美東 21:00~04:00），夜盤欄位為空是正常的")
    good = 0
    for sym in SYMBOLS:
        e = extended_quote(sym)
        if e is None:
            log(sym, "★ 抓不到資料（Yahoo 可能擋了這個主機的連線，看上面的失敗原因）")
            continue
        good += 1
        parts = []
        for k, name in (("reg", "正常盤"), ("pre", "盤前"), ("post", "盤後"), ("night", "夜盤")):
            q = e.get(k)
            parts.append("%s %s" % (name, "無" if not q else "%.2f（%+.2f%%，%s）" % (q["price"], q["pct"], fmt_ts(q["ts"]))))
        log(sym, "→", "；".join(parts))
    if good == len(SYMBOLS):
        log("✔ 測試通過：Yahoo 連得到，TSM、SOXX、NVDA 都抓得到報價。")
        return 0
    log("✘ 測試失敗：%d 檔抓不到。" % (len(SYMBOLS) - good))
    return 1


def run(args):
    end_h, end_m = [int(x) for x in args.end.split(":")]
    now_dt = datetime.fromtimestamp(time.time(), TW)
    end_ts = now_dt.replace(hour=end_h, minute=end_m, second=0, microsecond=0).timestamp()
    if time.time() >= end_ts:
        log("已超過今天的記錄結束時間 %s（台灣），不需要記錄。" % args.end)
        return 0
    do_git = args.push
    hb = {"version": VERSION, "run_started_ts": int(time.time()), "end_ts": int(end_ts), "ok_count": 0,
          "fail_count": 0, "fail_streak": 0, "last_ok_ts": 0, "rows_saved": 0, "symbols": {},
          "status": "啟動", "night_start_ts": None, "updated_ts": 0, "interval": args.interval}
    log("雲端夜盤記錄器啟動；每 %d 秒抽樣，記到台灣 %s。" % (args.interval, args.end))
    last, cur_st, dirty, last_push = {}, None, False, 0
    while time.time() < end_ts:
        t0 = time.time()
        st = night_start_ts(int(t0))
        if st is None:
            hb["status"] = "等待夜盤開盤（美東 21:00）"
            wait = 60
        else:
            if st != cur_st:
                cur_st, last = st, load_last(st)
                log("夜盤時段 %s 開始（台灣時間），已記錄的標的：%s" % (fmt_ts(st), dict(last) or "無"))
            hb["night_start_ts"] = st
            rows = sample(st, last, hb)
            try:
                append_check(st, hb["fail_streak"] == 0)
            except OSError as ex:
                log("寫檢查紀錄失敗：", ex)
            dirty = True
            if rows:
                append_rows(st, rows)
                hb["rows_saved"] += len(rows)
                for r in rows:
                    log(r[1], "夜盤", r[4], "（對正常盤收盤 %s%%，報價時間 %s）" % (r[5], r[3]))
            hb["status"] = "記錄中" if hb["fail_streak"] == 0 else "Yahoo 連續失敗 %d 次" % hb["fail_streak"]
            wait = args.interval
            if hb["fail_streak"] >= 3:       # 連續失敗：放慢，最多 5 分鐘一次
                wait = min(300, args.interval * (hb["fail_streak"] - 1))
        hb["updated_ts"] = int(time.time())
        write_heartbeat(hb)
        if do_git and st is not None and time.time() - last_push >= args.push_every:
            if git_push("夜盤記錄 %s" % datetime.now(TW).strftime("%m-%d %H:%M")):
                last_push, dirty = time.time(), False
            else:
                last_push = time.time() - args.push_every + 60     # 失敗 1 分鐘後再試
        wait = max(5, wait - (time.time() - t0)) + random.uniform(0, 5)
        time.sleep(min(wait, max(1, end_ts - time.time())))
    hb["status"] = "已結束（到達結束時間）"
    hb["updated_ts"] = int(time.time())
    write_heartbeat(hb)
    log("到達結束時間，共存 %d 筆，檢查成功 %d 次、失敗 %d 次。" % (hb["rows_saved"], hb["ok_count"], hb["fail_count"]))
    if do_git:
        git_push("夜盤記錄（結束）%s" % datetime.now(TW).strftime("%m-%d %H:%M"))
    return 0


def main():
    ap = argparse.ArgumentParser(description="雲端夜盤記錄器")
    ap.add_argument("--end", default="13:05", help="結束時間（台灣時間 HH:MM），預設 13:05")
    ap.add_argument("--interval", type=int, default=90, help="抽樣間隔（秒），預設 90")
    ap.add_argument("--push-every", type=int, default=600, help="幾秒 commit/push 一次，預設 600")
    ap.add_argument("--test", action="store_true", help="測試：抓一次並印出，不寫檔")
    ap.add_argument("--flush", action="store_true", help="只 commit + push data/ 的變動")
    ap.add_argument("--no-push", action="store_true", help="不做 git（本機試跑）")
    args = ap.parse_args()
    args.push = (os.environ.get("GITHUB_ACTIONS") == "true") and not args.no_push
    if args.test:
        return run_test()
    if args.flush:
        if args.push:
            git_push("夜盤記錄（補存）%s" % datetime.now(TW).strftime("%m-%d %H:%M"))
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
