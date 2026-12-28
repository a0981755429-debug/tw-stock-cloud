"""每週配息週報（週日晚上 Telegram 私訊）：未來 30 天除息／入帳日曆 + 未來 12 個月領息預估 vs 月領目標。

- 只算自己的持股；借名登記（預設國巨 2327）完全不列入。
- 已公告的配息用公告的除息日、發放日與金額；還沒公告的，用去年同期那次配息往後推一年估計（標「估」）。
- 已除息的款項以核對過的除息資格股數計算；沒有紀錄時不以現有庫存代替。
- 沒有發放日的，暫用除息後 25 天，並標為估計。
- 金額、股數只走 Telegram，不寫進公開網頁、也不印在公開 Actions log。
- 月領目標預設 10,000 元，可用環境變數 DIVIDEND_TARGET 改（GitHub Secret 或 workflow env）。

本機測試：python -m stockapp.income --no-push
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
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
    """產出已公告或推估的除息／發放事件；日期是否估計另行標記。"""
    end = today + timedelta(days=round(months * 30.44))
    out: dict[str, dict] = {}
    for e in events:
        ex = _d(e["ex"])
        pay_est = not e.get("pay")
        pay = ex + timedelta(days=PAY_LAG_DAYS) if pay_est else _d(e["pay"])
        if pay >= today and ex <= end:
            out[ex.isoformat()] = {"ex": ex.isoformat(), "pay": pay.isoformat(),
                                   "dps": e["dps"], "est": False, "pay_est": pay_est}
    known = [_d(k) for k in out]
    for e in events:
        ex = _d(e["ex"])
        if not (today - timedelta(days=365) < ex <= today):
            continue
        nex = _shift_year(ex)
        if not today < nex <= end or any(abs((nex - k).days) <= 20 for k in known):
            continue
        pay = (_shift_year(_d(e["pay"])) if e.get("pay") else nex + timedelta(days=PAY_LAG_DAYS))
        out[nex.isoformat()] = {"ex": nex.isoformat(), "pay": pay.isoformat(),
                                "dps": e["dps"], "est": True, "pay_est": True}
        known.append(nex)
    return [out[k] for k in sorted(out)]


def _entitlements(raw: str) -> dict[str, dict[str, int]]:
    """讀取逐檔逐除息日的已核對股數；明確的 0 與缺漏不同。"""
    value = json.loads(raw or "{}")
    if not isinstance(value, dict):
        raise ValueError("invalid entitlement mapping")
    for sid, entries in value.items():
        if not re.fullmatch(r"[0-9A-Z]{4,12}", sid) or not isinstance(entries, dict):
            raise ValueError("invalid entitlement mapping")
        for ex, shares in entries.items():
            if date.fromisoformat(ex).isoformat() != ex or type(shares) is not int or shares < 0:
                raise ValueError("invalid entitlement entry")
    return value


def build(hs: list[holdings.Holding], events_by_id: dict[str, list[dict]], names: dict[str, str],
          today: date, months: int = 12, *, entitlements: dict[str, dict[str, int]] | None = None,
          excluded: set[str] | None = None, fetch_failed: set[str] | None = None,
          entitlement_error: bool = False) -> dict:
    """已除息待發款項與以目前持股推估的未來配息分開。"""
    entitlements = entitlements or {}
    blocked = (excluded or set()) | {h.id for h in hs if h.nominee}
    own = {h.id: h for h in hs if h.id not in blocked}
    ids = (set(own) | set(entitlements)) - blocked
    failed = (fetch_failed or set()) & ids
    t = today.isoformat()
    rows = []
    for sid in sorted(ids):
        for p in project(events_by_id.get(sid) or [], today, months):
            pending = p["ex"] <= t
            if pending:
                shares = entitlements.get(sid, {}).get(p["ex"])
                if shares == 0:
                    continue
            elif sid in own:
                shares = own[sid].shares
            else:
                continue  # 已賣出的代號只出現在已除息區，不預測未來現金流
            rows.append({**p, "id": sid, "name": names.get(sid, sid), "pending": pending,
                         "amount": round(p["dps"] * shares) if shares is not None else None})
    rows.sort(key=lambda r: (r["pay"], r["id"]))
    end = (today + timedelta(days=round(months * 30.44))).isoformat()
    by_month: dict[str, int] = {}
    pending_this_month = [r for r in rows if r["pending"] and r["pay"][:7] == t[:7]]
    for r in rows:
        if not r["pending"] and r["pay"] <= end:
            month = r["pay"][:7]
            by_month[month] = by_month.get(month, 0) + r["amount"]
    total = sum(by_month.values())
    return {"rows": rows, "by_month": dict(sorted(by_month.items())), "total": total,
            "monthly_avg": round(total / months) if months else 0, "months": months,
            "pending_month_known": sum(r["amount"] for r in pending_this_month
                                       if r["amount"] is not None and not r["pay_est"]),
            "pending_month_partial": (bool(failed) or entitlement_error
                                      or any(r["amount"] is None or r["pay_est"] for r in pending_this_month)),
            "forecast_partial": bool(failed & set(own)), "fetch_failed_count": len(failed),
            "entitlement_error": entitlement_error}


def message(rep: dict, today: date, target: int = DEFAULT_TARGET, days: int = 30) -> str:
    t, end = today.isoformat(), (today + timedelta(days=days)).isoformat()
    lines = [f"💰 配息週報（{today:%m/%d}，私訊）"]

    def add_calendar(title, rows):
        lines.append(f"\n📅 {title}（{days} 天內）")
        if not rows:
            lines.append("配息資料不完整，暫無可列項目。" if rep["fetch_failed_count"] else "目前沒有查到符合的項目。")
        for r in rows:
            parts = []
            if t <= r["ex"] <= end and not r["pending"]:
                parts.append(f"{r['ex'][5:].replace('-', '/')} 除息")
            if t <= r["pay"] <= end:
                label = "估計發放" if r["pay_est"] else "預定發放"
                parts.append(f"{r['pay'][5:].replace('-', '/')} {label}")
            amount = "股數待核對" if r["amount"] is None else f"約 {r['amount']:,} 元"
            tag = "（配息推估）" if r["est"] else ""
            lines.append(f"• {r['id']} {r['name']} {'、'.join(parts)}，每股 {r['dps']:g}，{amount}{tag}")

    add_calendar("已除息、預定發放", [r for r in rep["rows"] if r["pending"] and t <= r["pay"] <= end])
    known = rep["pending_month_known"]
    if known:
        label = "；合計未完整" if rep["pending_month_partial"] else ""
        lines.append(f"\n本月已核對股數及發放日：預計 {known:,} 元{label}")
    else:
        label = "（合計未完整）" if rep["pending_month_partial"] else ""
        lines.append(f"\n本月尚無可核對的待發金額{label}。")
    lines.append("已全數賣出的股票，須有歷史股數紀錄才會納入。")

    add_calendar("未除息（依目前持股估算）", [r for r in rep["rows"] if not r["pending"]
                                             and (t < r["ex"] <= end or t <= r["pay"] <= end)])
    avg = rep["monthly_avg"]
    if rep["forecast_partial"] and not rep["total"]:
        lines.append(f"\n未來 {rep['months']} 個月：資料不完整，暫無可用預估。")
    else:
        label = "（僅含已取得資料）" if rep["forecast_partial"] else ""
        lines.append(f"\n未來 {rep['months']} 個月預估領息 {rep['total']:,} 元，月均 {avg:,} 元{label}")
    if rep["forecast_partial"]:
        lines.append(f"🎯 月領目標 {target:,}：資料不完整，暫不計達成率。")
    elif target > 0:
        pct = avg / target * 100
        lines.append(f"🎯 月領目標 {target:,}：估計達成 {pct:.0f}%"
                     + ("" if avg >= target else f"，還差每月 {target - avg:,} 元"))
    if rep["by_month"]:
        lines.append("\n逐月預估（發放月份）")
        lines.append("  ".join(f"{m[2:4]}/{m[5:]} {v / 1000:.1f}k" for m, v in rep["by_month"].items()))
    if rep["fetch_failed_count"]:
        lines.append(f"\n有 {rep['fetch_failed_count']} 檔配息資料未取得，不視為零配息。")
    if rep["entitlement_error"]:
        lines.append("歷史股數設定格式有誤，未採用。")
    lines.append("發放日若標「估計」，不是公告日期；預定發放不等於已入帳。借名登記（國巨）不列入。")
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

    manual = holdings.load()
    hs, notes = broker.sync(manual)
    blocked = holdings.nominee_ids() | broker.excluded() | {h.id for h in manual + hs if h.nominee}
    own = [h for h in hs if h.id not in blocked]
    entitlement_error = False
    try:
        entitlements = _entitlements(os.environ.get("DIVIDEND_ENTITLEMENTS", ""))
    except ValueError:
        log.warning("歷史股數設定格式有誤，未採用")   # 不記錄內容
        entitlements = {}
        entitlement_error = True
    ids = ({h.id for h in own} | set(entitlements)) - blocked
    if not ids and not entitlement_error:
        log.info("沒有持股或歷史股數資料，略過配息週報")
        return 0
    names = {sid: v["name"] for sid, v in data.stock_info().items()}
    events, failed = {}, set()
    for sid in sorted(ids):
        try:
            events[sid] = data.dividend_events(sid, strict=True)
        except Exception as e:  # noqa: BLE001
            log.warning("配息行事曆抓取失敗：%s", type(e).__name__)   # 不印代號
            failed.add(sid)
    rep = build(own, events, names, today, entitlements=entitlements, excluded=blocked,
                fetch_failed=failed, entitlement_error=entitlement_error)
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
