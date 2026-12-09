"""每週配息週報（週日晚上 Telegram 私訊）：未來 30 天除息／入帳日曆 + 未來 12 個月領息預估 vs 月領目標。

- 只算自己的持股；借名登記（預設國巨 2327）完全不列入。
- 已公告的配息用公告的除息日、發放日與金額；還沒公告的，用去年同期那次配息往後推一年估計（標「估」）。
- 沒有發放日的，假設除息後約 25 天入帳（台股 ETF／個股常見間隔）。
- 金額、股數只走 Telegram，不寫進公開網頁、也不印在公開 Actions log。
- 月領目標預設 10,000 元，可用環境變數 DIVIDEND_TARGET 改（GitHub Secret 或 workflow env）。

本機測試：python -m stockapp.income --no-push
"""
from __future__ import annotations

import argparse
import logging
import os
from datetime import date, datetime, timedelta, timezone

from stockapp import broker, data, holdings, notify

log = logging.getLogger("income")
TPE = timezone(timedelta(hours=8))
PAY_LAG_DAYS = 25
DEFAULT_TARGET = 10_000


def _d(s: str) -> date:
    return date.fromisoformat(s[:10])


def _shift_year(d: date) -> date:
    try:
        return d.replace(year=d.year + 1)
    except ValueError:           # 2/29
        return d.replace(year=d.year + 1, day=28)


def project(events: list[dict], today: date, months: int = 12) -> list[dict]:
    """某一檔的未來配息（每股）：已公告的照公告；未公告的用一年前同期那次推估。

    回傳 [{"ex", "pay", "dps", "est": bool}]，ex 在今天之後、months 個月內，依 ex 排序。
    「已入帳但還沒除息」不會發生；「已除息、還沒入帳」也算進來（今天之後才入帳的錢）。
    """
    end = today + timedelta(days=round(months * 30.44))
    out: dict[str, dict] = {}
    for e in events:
        ex = _d(e["ex"])
        pay = _d(e["pay"]) if e.get("pay") else ex + timedelta(days=PAY_LAG_DAYS)
        if pay > today and ex <= end:
            out[ex.isoformat()] = {"ex": ex.isoformat(), "pay": pay.isoformat(), "dps": e["dps"], "est": False}
    # 推估：一年前（過去 365 天內除息）的每一次，往後推一年；附近 ±20 天已有公告的就不重複
    known = [_d(k) for k in out]
    for e in events:
        ex = _d(e["ex"])
        if not (today - timedelta(days=365) < ex <= today):
            continue
        nex = _shift_year(ex)
        if nex > end or any(abs((nex - k).days) <= 20 for k in known):
            continue
        pay = (_shift_year(_d(e["pay"])) if e.get("pay") else nex + timedelta(days=PAY_LAG_DAYS))
        out[nex.isoformat()] = {"ex": nex.isoformat(), "pay": pay.isoformat(), "dps": e["dps"], "est": True}
        known.append(nex)
    return [out[k] for k in sorted(out)]


def build(hs: list[holdings.Holding], events_by_id: dict[str, list[dict]], names: dict[str, str],
          today: date, months: int = 12) -> dict:
    """彙整所有自己的持股：逐筆配息、依入帳月份加總。借名登記不列入。"""
    rows = []
    for h in hs:
        if h.nominee:
            continue
        for p in project(events_by_id.get(h.id) or [], today, months):
            rows.append({**p, "id": h.id, "name": names.get(h.id, h.id),
                         "amount": round(p["dps"] * h.shares)})
    rows.sort(key=lambda r: (r["pay"], r["id"]))
    by_month: dict[str, int] = {}
    for r in rows:
        if r["pay"] <= (today + timedelta(days=round(months * 30.44))).isoformat():
            by_month[r["pay"][:7]] = by_month.get(r["pay"][:7], 0) + r["amount"]
    total = sum(by_month.values())
    return {"rows": rows, "by_month": dict(sorted(by_month.items())), "total": total,
            "monthly_avg": round(total / months) if months else 0}


def message(rep: dict, today: date, target: int = DEFAULT_TARGET, days: int = 30) -> str:
    t, end = today.isoformat(), (today + timedelta(days=days)).isoformat()
    lines = [f"💰 配息週報（{today:%m/%d}，私訊）"]
    cal = [r for r in rep["rows"] if (t < r["ex"] <= end) or (t < r["pay"] <= end)]
    if cal:
        lines.append(f"\n📅 未來 {days} 天")
        for r in cal:
            tag = "（估）" if r["est"] else ""
            parts = []
            if t < r["ex"] <= end:
                parts.append(f"{r['ex'][5:].replace('-', '/')} 除息")
            if t < r["pay"] <= end:
                parts.append(f"{r['pay'][5:].replace('-', '/')} 入帳")
            lines.append(f"• {r['id']} {r['name']} {'、'.join(parts)}，每股 {r['dps']:g}，約 {r['amount']:,} 元{tag}")
    else:
        lines.append(f"\n📅 未來 {days} 天沒有除息或入帳")

    this_m = today.strftime("%Y-%m")
    lines.append(f"\n本月預計還會入帳：{rep['by_month'].get(this_m, 0):,} 元")
    avg = rep["monthly_avg"]
    pct = avg / target * 100 if target else 0
    lines.append(f"未來 12 個月預估領息 {rep['total']:,} 元，月均 {avg:,} 元")
    lines.append(f"🎯 月領目標 {target:,}：達成 {pct:.0f}%" + ("" if avg >= target else f"，還差每月 {target - avg:,} 元"))
    if rep["by_month"]:
        lines.append("\n逐月（入帳月份）")
        lines.append("  ".join(f"{m[2:4]}/{m[5:]} {v / 1000:.1f}k" for m, v in rep["by_month"].items()))
    if any(r["est"] for r in rep["rows"]):
        lines.append("\n標「估」的是還沒公告、用去年同期配息推估的；實際以公告為準。")
    lines.append("借名登記（國巨）不列入。")
    return "\n".join(lines)


def _target() -> int:
    try:
        return int(float(os.environ.get("DIVIDEND_TARGET") or DEFAULT_TARGET))
    except ValueError:
        return DEFAULT_TARGET


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--no-push", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    today = datetime.now(TPE).date()

    hs, notes = broker.sync(holdings.load())
    own = [h for h in hs if not h.nominee]
    if not own:
        log.info("沒有持股資料，略過配息週報")
        return 0
    info = data.stock_info()
    names = {sid: v["name"] for sid, v in info.items()}
    events = {}
    for h in own:
        try:
            events[h.id] = data.dividend_events(h.id)
        except Exception as e:  # noqa: BLE001
            log.warning("配息行事曆抓取失敗：%s", type(e).__name__)   # 不印代號
            events[h.id] = []
    rep = build(own, events, names, today)
    msg = message(rep, today, _target())
    if notes:
        msg += "\n\n🏦 永豐庫存同步\n" + "\n".join(notes)
    if args.no_push:
        log.info("--no-push：不推播（內容含金額，不印在 log）")
        return 0
    notify.telegram(msg)
    log.info("配息週報已處理")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
