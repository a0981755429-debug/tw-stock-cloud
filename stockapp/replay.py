"""收盤提醒回放：用 docs/data.json 裡的日 K（yfinance 還原權值收盤價）一天一天重跑規則，
含防洗版狀態，列出每天會觸發什麼。用來跟手算比對。

python -m stockapp.replay              # 最近 60 個交易日，印表格
python -m stockapp.replay --csv out.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import sys

from stockapp import config
from stockapp.eod_alerts import DayData, conditions, effective, step


def series_from_data(path=config.DOCS / "data.json") -> dict[str, dict]:
    d = json.loads(path.read_text(encoding="utf-8"))
    out = {}
    for it in d.get("stocks", []):
        rows = [r for r in it.get("chart") or [] if r and r[1] is not None]
        etf = (it.get("signal") or {}).get("etf") or {}
        out[it["id"]] = {"name": it.get("name", ""), "dates": [r[0] for r in rows],
                         "closes": [float(r[1]) for r in rows], "ttm_dps": etf.get("ttm_dps")}
    return out


def replay(series: dict[str, dict], settings: config.Settings, days: int = 60) -> list[dict]:
    """回傳觸發列表（日期、代號、規則、訊息）。持股停損停利在 Secrets，回放不含。"""
    rows = []
    for s in settings.stocks:
        sr = series.get(s.id)
        if not sr or len(sr["closes"]) < 2:
            continue
        cfg = effective(s, settings.alert_defaults)
        off: dict = {}
        closes, dates = sr["closes"], sr["dates"]
        for i in range(max(1, len(closes) - days), len(closes)):
            d = DayData(s.id, sr["name"], closes[i], (closes[i] / closes[i - 1] - 1) * 100,
                        closes[:i + 1], dates[:i + 1], sr.get("ttm_dps"))
            for h in step(s.id, conditions(d, cfg), off, dates[i]):
                rows.append({"date": dates[i], "id": s.id, "name": sr["name"], "rule": h.key,
                             "section": h.section, "close": closes[i], "text": h.text})
    rows.sort(key=lambda r: (r["date"], r["id"], r["rule"]))
    return rows


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=60)
    p.add_argument("--csv")
    a = p.parse_args(argv)
    rows = replay(series_from_data(), config.load(), a.days)
    if a.csv:
        with open(a.csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["date", "id", "name", "section", "rule", "close", "text"])
            w.writeheader()
            w.writerows(rows)
    else:
        for r in rows:
            sys.stdout.write(f"{r['date']}  {r['section']}  {r['text']}\n")
    sys.stdout.write(f"共 {len(rows)} 則\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
