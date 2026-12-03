#!/usr/bin/env python3
"""株価・指標取得（標準ライブラリのみ・pip不要） 拡張版

tickers.txt の各行 "コード,市場" の日足を Yahoo Finance chart API から取得し、
選定基準書§9の定義で指標を計算して data/prices_latest.csv に上書き、
data/prices_history.csv（基本9列）に追記する。

市場の書き方
  JP  : 東証。コードに .T を付けて取得（例 9101,JP）
  US  : 米国株。そのまま（例 AAPL,US）
  RAW : Yahoo記号をそのまま使う（例 ^N225,RAW / USDJPY=X,RAW / CL=F,RAW）

計算の定義（選定基準書§9）
  ma25/ma75/ma200 : 当日を含む終値の単純平均
  atr14           : Wilder式（TR=max(高-安, |高-前終|, |安-前終|)、初期値=最初の14本の単純平均）
  ret60_pct       : 当日終値÷60営業日前の終値−1
  high60_close    : 当日を含む直近60営業日の終値の最高値（場中高値は使わない）
  drawdown60_pct  : 当日終値÷high60_close−1
  rs60_vs_1348_pp : JP銘柄のみ。ret60 − 1348のret60（ポイント差）
  vol_ratio20     : 当日出来高÷当日を除く直近20日の平均出来高
  株価は分割調整のみ・配当は調整しない（Yahooの close を使用。adjclose は使わない）

note 列: INTRADAY=取引時間中の未確定足 / JUMP=前日比±25%超（分割等の確認用） /
         yahoo:xxx=取得失敗 / FAILED=取得不能
取得できない銘柄が1つでもあれば、CSV出力後に終了コード1で終わる。
"""
import csv
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (price-fetch)"}
TIMEOUT = 20
JUMP_PCT = 25.0
RANGE = "2y"   # ATR(Wilder)の収束と200日線に十分な本数

HERE = os.path.dirname(os.path.abspath(__file__))
TICKERS = os.path.join(HERE, "tickers.txt")
LATEST = os.path.join(HERE, "data", "prices_latest.csv")
HISTORY = os.path.join(HERE, "data", "prices_history.csv")

CORE_FIELDS = ["ticker", "market", "date", "close", "prev_close",
               "change_pct", "source", "fetched_at_jst", "note"]
EXT_FIELDS = ["open", "high", "low", "volume", "ma25", "ma75", "ma200",
              "atr14", "ret60_pct", "high60_close", "drawdown60_pct",
              "rs60_vs_1348_pp", "vol_ratio20"]
LATEST_FIELDS = CORE_FIELDS + EXT_FIELDS
HIST_FIELDS = CORE_FIELDS  # 既存の履歴ファイルと列を揃える


def http_get(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:
            last = e
            time.sleep(1.5 * (i + 1))
    raise last


def yahoo_symbol(code, market):
    if market == "JP":
        return f"{code}.T"
    if market == "US":
        return code.upper()
    return code


def parse_yahoo(text, now_ts):
    """Yahoo chart JSON -> (bars, intraday)。bars は日付昇順・同日重複なし。"""
    res = json.loads(text)["chart"]["result"][0]
    ts = res["timestamp"]
    q = res["indicators"]["quote"][0]
    off = res["meta"].get("gmtoffset", 0)
    by_date = {}
    for i, t in enumerate(ts):
        c = q["close"][i]
        if c is None:
            continue
        d = (datetime.fromtimestamp(t, timezone.utc)
             + timedelta(seconds=off)).date().isoformat()
        h = q["high"][i] if q["high"][i] is not None else c
        l = q["low"][i] if q["low"][i] is not None else c
        o = q["open"][i] if q["open"][i] is not None else c
        by_date[d] = {"date": d, "o": o, "h": h, "l": l, "c": float(c),
                      "v": q["volume"][i]}
    bars = [by_date[k] for k in sorted(by_date)]
    if not bars:
        raise ValueError("no bars")
    reg = (res["meta"].get("currentTradingPeriod") or {}).get("regular") or {}
    intraday = bool(reg and reg.get("start", 0) <= now_ts < reg.get("end", 0))
    return bars, intraday


def sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


def atr_wilder(bars, n=14):
    if len(bars) < n + 1:
        return None
    trs = []
    for i in range(1, len(bars)):
        pc = bars[i - 1]["c"]
        trs.append(max(bars[i]["h"] - bars[i]["l"],
                       abs(bars[i]["h"] - pc), abs(bars[i]["l"] - pc)))
    atr = sum(trs[:n]) / n
    for tr in trs[n:]:
        atr = (atr * (n - 1) + tr) / n
    return atr


def indicators(bars):
    closes = [b["c"] for b in bars]
    vols = [b["v"] for b in bars]
    out = {"ma25": sma(closes, 25), "ma75": sma(closes, 75),
           "ma200": sma(closes, 200), "atr14": atr_wilder(bars)}
    if len(closes) >= 61:
        out["ret60_pct"] = (closes[-1] / closes[-61] - 1) * 100
        hi = max(closes[-60:])
        out["high60_close"] = hi
        out["drawdown60_pct"] = (closes[-1] / hi - 1) * 100
    prev20 = [v for v in vols[-21:-1] if v is not None]
    # 当日出来高が0またはなし（指数・為替など出来高を持たない商品）は空欄にする
    if len(prev20) == 20 and vols[-1] and sum(prev20) > 0:
        out["vol_ratio20"] = vols[-1] / (sum(prev20) / 20)
    return out


def fmt(x, nd=4):
    return "" if x is None else round(x, nd)


def build_row(code, market, now_str, bars, intraday):
    last = bars[-1]
    prev = bars[-2]["c"] if len(bars) >= 2 else None
    row = {k: "" for k in LATEST_FIELDS}
    row.update(ticker=code, market=market, date=last["date"],
               close=fmt(last["c"]), prev_close=fmt(prev), source="yahoo",
               fetched_at_jst=now_str, open=fmt(last["o"]), high=fmt(last["h"]),
               low=fmt(last["l"]), volume=last["v"] if last["v"] is not None else "")
    notes = []
    if prev:
        chg = (last["c"] / prev - 1) * 100
        row["change_pct"] = round(chg, 2)
        if abs(chg) > JUMP_PCT:
            notes.append(f"JUMP {chg:.1f}%")
    if intraday:
        notes.append("INTRADAY")
    ind = indicators(bars)
    for k in ("ma25", "ma75", "ma200"):
        row[k] = fmt(ind.get(k), 2)
    row["atr14"] = fmt(ind.get("atr14"), 2)
    for k in ("ret60_pct", "drawdown60_pct", "vol_ratio20"):
        row[k] = fmt(ind.get(k), 2)
    row["high60_close"] = fmt(ind.get("high60_close"), 2)
    row["note"] = ";".join(notes)
    return row, ind


def load_tickers():
    """(有効な(コード,市場)のリスト, 書式エラーの行のリスト)。重複は除く。"""
    out, bad = [], []
    with open(TICKERS, encoding="utf-8") as f:
        for line in f:
            line = line.split("#")[0].strip()
            if not line:
                continue
            parts = [x.strip() for x in line.split(",")]
            if len(parts) != 2 or not parts[0] or parts[1].upper() not in ("JP", "US", "RAW"):
                bad.append(line)
                continue
            item = (parts[0], parts[1].upper())
            if item not in out:
                out.append(item)
    return out, bad


def main():
    now = datetime.now(JST)
    now_str = now.strftime("%Y-%m-%d %H:%M")
    now_ts = int(now.timestamp())
    rows, rets, ok_all = [], {}, True
    tickers, bad_lines = load_tickers()
    for line in bad_lines:  # 書式エラーの行は他の銘柄に影響させず、失敗行として記録する
        ok_all = False
        row = {k: "" for k in LATEST_FIELDS}
        row.update(ticker=line, fetched_at_jst=now_str,
                   note="BAD_LINE tickers.txtの書式を確認（コード,JP または コード,US）")
        rows.append(row)
    for code, market in tickers:
        sym = yahoo_symbol(code, market)
        try:
            url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
                   f"{sym}?range={RANGE}&interval=1d")
            bars, intraday = parse_yahoo(http_get(url), now_ts)
            row, ind = build_row(code, market, now_str, bars, intraday)
            rets[(code, market)] = ind.get("ret60_pct")
        except Exception as e:
            ok_all = False
            row = {k: "" for k in LATEST_FIELDS}
            row.update(ticker=code, market=market, fetched_at_jst=now_str,
                       note=f"FAILED yahoo:{type(e).__name__}")
        rows.append(row)
        time.sleep(0.3)

    # 相対的な強さ：JP銘柄の60営業日騰落率 − 1348 の同騰落率（ポイント差）
    topix = rets.get(("1348", "JP"))
    for r in rows:
        k = (r["ticker"], r["market"])
        if r["market"] == "JP" and topix is not None and rets.get(k) is not None:
            r["rs60_vs_1348_pp"] = round(rets[k] - topix, 2)

    for r in rows:
        print(r["ticker"], r["date"], r["close"], r["ma25"], r["atr14"], r["note"])

    os.makedirs(os.path.dirname(LATEST), exist_ok=True)
    with open(LATEST, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, LATEST_FIELDS)
        w.writeheader()
        w.writerows(rows)

    # 履歴（基本9列）: (date, ticker) の重複と、未確定足(INTRADAY)・失敗行は追記しない
    seen = set()
    if os.path.exists(HISTORY):
        with open(HISTORY, encoding="utf-8") as f:
            seen = {(r["date"], r["ticker"]) for r in csv.DictReader(f)}
    new = [r for r in rows if r["date"] and "INTRADAY" not in r["note"]
           and (r["date"], r["ticker"]) not in seen]
    is_new_file = not os.path.exists(HISTORY)
    with open(HISTORY, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, HIST_FIELDS, extrasaction="ignore")
        if is_new_file:
            w.writeheader()
        w.writerows(new)

    sys.exit(0 if ok_all else 1)


if __name__ == "__main__":
    main()
