#!/usr/bin/env python3
"""株価取得（標準ライブラリのみ・pip不要）

tickers.txt の各行 "コード,市場" （市場は JP か US）の最新終値を取得し、
data/prices_latest.csv に上書き、data/prices_history.csv に追記する。

取得元（どちらも非公式の無料エンドポイント。仕様変更で止まる可能性あり）
  1. Stooq CSV
  2. Yahoo Finance chart API
両方取れた場合は終値を照合し、0.5%超の差があれば note に MISMATCH を記録。
どちらも取れない銘柄がある場合は、CSV出力後に終了コード1で終わる
（GitHub Actionsが失敗通知を出す）。
"""
import csv
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (price-fetch)"}
TIMEOUT = 20
MISMATCH_PCT = 0.5

HERE = os.path.dirname(os.path.abspath(__file__))
TICKERS = os.path.join(HERE, "tickers.txt")
LATEST = os.path.join(HERE, "data", "prices_latest.csv")
HISTORY = os.path.join(HERE, "data", "prices_history.csv")
FIELDS = ["ticker", "market", "date", "close", "prev_close",
          "change_pct", "source", "fetched_at_jst", "note"]


def http_get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read().decode("utf-8", errors="replace")


def parse_stooq(text):
    """Stooq CSV -> (date, close, prev_close)。失敗時は例外。"""
    rows = [r for r in csv.DictReader(text.strip().splitlines())
            if r.get("Close") not in (None, "", "null")]
    if not rows:
        raise ValueError("stooq: no rows")
    last = rows[-1]
    prev = float(rows[-2]["Close"]) if len(rows) >= 2 else None
    return last["Date"], float(last["Close"]), prev


def parse_yahoo(text):
    """Yahoo chart JSON -> (date, close, prev_close)。失敗時は例外。"""
    res = json.loads(text)["chart"]["result"][0]
    ts = res["timestamp"]
    closes = res["indicators"]["quote"][0]["close"]
    off = res["meta"].get("gmtoffset", 0)
    pts = [(t, c) for t, c in zip(ts, closes) if c is not None]
    if not pts:
        raise ValueError("yahoo: no points")
    t, c = pts[-1]
    d = (datetime.fromtimestamp(t, timezone.utc) + timedelta(seconds=off)).date()
    prev = pts[-2][1] if len(pts) >= 2 else None
    return d.isoformat(), float(c), prev


def stooq_symbol(code, market):
    return f"{code.lower()}.{'jp' if market == 'JP' else 'us'}"


def yahoo_symbol(code, market):
    return f"{code}.T" if market == "JP" else code.upper()


def fetch_stooq(code, market):
    url = f"https://stooq.com/q/d/l/?s={stooq_symbol(code, market)}&i=d"
    return parse_stooq(http_get(url))


def fetch_yahoo(code, market):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{yahoo_symbol(code, market)}?range=5d&interval=1d")
    return parse_yahoo(http_get(url))


def load_tickers():
    out = []
    with open(TICKERS, encoding="utf-8") as f:
        for line in f:
            line = line.split("#")[0].strip()
            if not line:
                continue
            code, market = [x.strip() for x in line.split(",")]
            out.append((code, market.upper()))
    return out


def get_one(code, market, now):
    results, errors = {}, []
    for name, fn in (("stooq", fetch_stooq), ("yahoo", fetch_yahoo)):
        try:
            results[name] = fn(code, market)
        except Exception as e:  # 取得元ごとの失敗は握りつぶして記録
            errors.append(f"{name}:{type(e).__name__}")
    row = {"ticker": code, "market": market, "fetched_at_jst": now,
           "date": "", "close": "", "prev_close": "", "change_pct": "",
           "source": "", "note": ""}
    if not results:
        row["note"] = "FAILED " + ";".join(errors)
        return row, False
    src = "stooq" if "stooq" in results else "yahoo"
    d, c, p = results[src]
    row.update(date=d, close=c, source=src)
    if p:
        row["prev_close"] = p
        row["change_pct"] = round((c / p - 1) * 100, 2)
    notes = list(errors)
    if len(results) == 2:
        (d2, c2, _) = results["yahoo" if src == "stooq" else "stooq"]
        if d2 != d:
            notes.append(f"DATE_DIFF {d2}")
        elif abs(c2 / c - 1) * 100 > MISMATCH_PCT:
            notes.append(f"MISMATCH other={c2}")
    row["note"] = ";".join(notes)
    return row, True


def main():
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    rows, ok_all = [], True
    for code, market in load_tickers():
        row, ok = get_one(code, market, now)
        rows.append(row)
        ok_all &= ok
        print(row["ticker"], row["date"], row["close"], row["source"], row["note"])

    os.makedirs(os.path.dirname(LATEST), exist_ok=True)
    with open(LATEST, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        w.writerows(rows)

    # 履歴: (date, ticker) の重複は追記しない
    seen = set()
    if os.path.exists(HISTORY):
        with open(HISTORY, encoding="utf-8") as f:
            seen = {(r["date"], r["ticker"]) for r in csv.DictReader(f)}
    new = [r for r in rows if r["date"] and (r["date"], r["ticker"]) not in seen]
    is_new_file = not os.path.exists(HISTORY)
    with open(HISTORY, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS)
        if is_new_file:
            w.writeheader()
        w.writerows(new)

    sys.exit(0 if ok_all else 1)


if __name__ == "__main__":
    main()
