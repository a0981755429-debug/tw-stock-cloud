"""收盤提醒（第一版）：交易日傍晚檢查一次，所有觸發合併成「一則」Telegram 訊息。只通知，不下單。

規則（設定在 watchlist.yml，alert_defaults 是每檔的預設值）：
1. 到價：收盤價 ≥ above / ≤ below；持股的停損停利（HOLDINGS secret）也算這類
2. 單日漲跌：漲跌幅（相對參考價）≥ change_pct，預設 ±5%
3. 高點回落：收盤價比近 drawdown_days（預設 60）個交易日的最高收盤價回落 ≥ drawdown_pct（預設 10%），
   歷史價格用還原除權息價，除息當天不會因為扣掉股利就被當成大跌
4. 逢低加碼：add_on 底下的條件全部符合才通知（沒設 add_on 但有 yield_above 的，就用殖利率當條件）
5. ③加碼（加權指數）：距一年高點跌超過門檻就通知，附預備金進度、③還能用多少（個人數字在 FINANCE_GUARD Secret）
6. 個股跌破價：FINANCE_GUARD 的 stop_below（財務平台「個股規則」的跌破價），收盤低於就通知
   個股占比上限：FINANCE_GUARD 的 max_weight（財務平台「個股規則」的占比上限 %），占股票比重超過就通知；
   比重用盤後更新的持股占比（docs/data.json，跟財務平台同一份持股）換成當天收盤價重算，沒有再用 HOLDINGS
7. 資料異常：當天沒抓到資料、某檔沒有收盤價、還原股價抓不到，都會寫進訊息；完全沒資料也會單獨通知

防洗版：同一檔同一條規則觸發後就「關閉」，要等條件不成立（價格回到區間外）才重新啟用；
③加碼另外算：第一次到門檻通知，之後跌幅每再深 5 個百分點、或 Secret 的數字更新（asof 改了）才再通知，
指數回到距高點 10% 以內才重置，
狀態存在 state/eod_alerts.json（只有代號、規則名稱、日期，沒有張數金額）。

資料：證交所 / 櫃買中心 OpenAPI 每日收盤；OpenAPI 沒更新時改用證交所 mis 的收盤價並註明。
假日：證交所休市日表 + mis 加權指數的資料日期雙重確認，休市不發。

本機測試（只印不發）：python -m stockapp.eod_alerts --dry-run --force
"""
from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pandas as pd

import time as _time

from stockapp import config, data, guard, holdings, notify, twse_openapi

log = logging.getLogger("eod_alerts")
TPE = timezone(timedelta(hours=8))
STATE = config.ROOT / "state" / "eod_alerts.json"
HOLIDAY_CACHE = config.ROOT / "state" / "tw_holidays.json"

READY = time(14, 30)     # 這之前跑：看「上一個交易日」
CUTOFF = time(17, 30)    # 這之後 OpenAPI 還沒更新就改用備援 / 發異常通知；之前就等下一次排程
SECTIONS = ["③加碼", "到價", "占比", "單日漲跌", "高點回落", "逢低加碼"]
L3_STEP = 5     # ③加碼：跌幅每再深幾個百分點再通知一次
L3_REARM = 5    # ③加碼：回到「門檻減幾個百分點」以內才重置（15% 門檻 → 10%）
WEEK = "一二三四五六日"


# ---------------------------------------------------------------- 規則判斷（純函式，回放與測試共用）
@dataclass
class DayData:
    id: str
    name: str
    close: float
    change_pct: float | None
    closes: list[float] = field(default_factory=list)   # 還原收盤價，舊→新，最後一筆是當天
    dates: list[str] = field(default_factory=list)
    ttm_dps: float | None = None
    avg_cost: float | None = None


@dataclass
class Cond:
    key: str            # 防洗版狀態用：同檔同 key 觸發後關閉
    section: str
    active: bool | None  # None = 資料不足、無法判斷（狀態不變）
    text: str
    missing: str = ""   # active 是 None 時的原因


def _on(v, default=None):
    """個股沒填用預設；填 0 = 關閉。"""
    v = default if v is None else v
    return v if v else None


def effective(stock: config.Stock, defaults: dict) -> dict:
    add_on = stock.add_on
    if add_on is None and stock.yield_above:
        add_on = {"yield_above": stock.yield_above}
    return {
        "above": stock.above, "below": stock.below,
        "change_pct": _on(stock.change_pct, defaults.get("change_pct", 5)),
        "drawdown_pct": _on(stock.drawdown_pct, defaults.get("drawdown_pct", 10)),
        "drawdown_days": int(stock.drawdown_days or defaults.get("drawdown_days") or 60),
        "add_on": {k: v for k, v in (add_on or {}).items() if v} or None,
    }


def drawdown(d: DayData, days: int) -> tuple[float, float, str] | None:
    """(回落 %, 高點, 高點日期)；歷史不足 days 天回傳 None。"""
    if len(d.closes) < days:
        return None
    win = d.closes[-days:]
    hi = max(win)
    i = len(d.closes) - days + win.index(hi)
    return (1 - d.closes[-1] / hi) * 100, hi, (d.dates[i] if i < len(d.dates) else "")


def _md(s: str) -> str:
    return f"{int(s[5:7])}/{int(s[8:10])}" if len(s) >= 10 else s


def conditions(d: DayData, cfg: dict, holding: holdings.Holding | None = None,
               stop_below: float | None = None) -> list[Cond]:
    out: list[Cond] = []
    tag = f"{d.id} {d.name}".strip()
    c = d.close
    if cfg.get("above") is not None:
        out.append(Cond("above", "到價", c >= cfg["above"], f"📈 {tag} 收 {c:g}，到達你設定的 {cfg['above']:g} 以上"))
    if cfg.get("below") is not None:
        out.append(Cond("below", "到價", c <= cfg["below"], f"📉 {tag} 收 {c:g}，到達你設定的 {cfg['below']:g} 以下"))
    if holding is not None:
        if holding.stop_loss is not None:
            out.append(Cond("H:stop", "到價", c <= holding.stop_loss, f"🛑 停損：{tag} 收 {c:g}，跌破 {holding.stop_loss:g}"))
        if holding.take_profit is not None:
            out.append(Cond("H:take", "到價", c >= holding.take_profit, f"💰 停利：{tag} 收 {c:g}，達到 {holding.take_profit:g}"))
    if stop_below is not None:   # 跟財務平台「個股規則」一樣：收盤「低於」才算跌破
        out.append(Cond("P:below", "到價", c < stop_below,
                        f"⚠️ {tag} 收 {c:g}，跌破你在個股規則設的 {stop_below:g}，照財務平台「個股規則」的做法處理"))

    thr = cfg.get("change_pct")
    if thr:
        chg = d.change_pct
        miss = "" if chg is not None else "沒有漲跌資料"
        out.append(Cond("chg_up", "單日漲跌", None if chg is None else chg >= thr,
                        f"🔺 {tag} 收 {c:g}，今日上漲 {abs(chg or 0):.2f}%（門檻 {thr:g}%）", miss))
        out.append(Cond("chg_dn", "單日漲跌", None if chg is None else chg <= -thr,
                        f"🔻 {tag} 收 {c:g}，今日下跌 {abs(chg or 0):.2f}%（門檻 {thr:g}%）", miss))

    days = cfg.get("drawdown_days", 60)
    thr = cfg.get("drawdown_pct")
    if thr:
        dd = drawdown(d, days)
        if dd is None:
            out.append(Cond("dd", "高點回落", None, "", "還原股價抓不到" if len(d.closes) <= 1 else f"還原股價不足 {days} 天"))
        else:
            out.append(Cond("dd", "高點回落", dd[0] >= thr,
                            f"↘️ {tag} 收 {c:g}，比近 {days} 日高點 {dd[1]:g}（{_md(dd[2])}，還原價）回落 {dd[0]:.1f}%（門檻 {thr:g}%）"))

    add = cfg.get("add_on")
    if add:
        out.append(add_on_cond(d, add, days, holding))
    return out


def add_on_cond(d: DayData, add: dict, days: int, holding: holdings.Holding | None) -> Cond:
    ok, why, miss = True, [], []
    for k, v in add.items():
        if k == "below":
            hit, txt = d.close <= v, f"收盤 ≤ {v:g}"
        elif k == "drawdown_pct":
            dd = drawdown(d, days)
            if dd is None:
                miss.append(f"還原股價不足 {days} 天")
                continue
            hit, txt = dd[0] >= v, f"距 {days} 日高點回落 {dd[0]:.1f}% ≥ {v:g}%"
        elif k == "drop_pct":            # 當天跌幅 ≥ v%
            if d.change_pct is None:
                miss.append("沒有漲跌資料")
                continue
            hit, txt = d.change_pct <= -v, f"今日跌 {max(0, -d.change_pct):.2f}% ≥ {v:g}%"
        elif k == "below_ma":            # 收盤低於 N 日均線（還原價）
            n = int(v)
            if len(d.closes) < n:
                miss.append(f"還原股價不足 {n} 天")
                continue
            ma = sum(d.closes[-n:]) / n
            hit, txt = d.closes[-1] < ma, f"收盤低於 {n} 日均線 {ma:.2f}"
        elif k == "yield_above":
            if not d.ttm_dps:
                miss.append("沒有近一年配息資料")
                continue
            y = d.ttm_dps / d.close * 100
            hit, txt = y >= v, f"殖利率 {y:.2f}% ≥ {v:g}%"
        elif k == "below_cost_pct":      # 比持股均價低 v% 以上（成本只在 Secrets，訊息只寫 %）
            if holding is None or not holding.avg_cost:
                miss.append("HOLDINGS 沒有這檔的成本")
                continue
            p = (1 - d.close / holding.avg_cost) * 100
            hit, txt = p >= v, f"低於持股均價 {p:.1f}% ≥ {v:g}%"
        else:
            miss.append(f"看不懂的加碼條件「{k}」")
            continue
        ok = ok and hit
        why.append(txt)
    if miss:
        return Cond("add", "逢低加碼", None, "", "、".join(miss))
    return Cond("add", "逢低加碼", ok, f"🟢 {d.id} {d.name} 收 {d.close:g}，符合加碼條件：" + "；".join(why))


def _n(v: float) -> str:
    return f"{v:,.0f}"


def loan3_check(idx: dict | None, day: date, g: guard.Guard, st: dict) -> tuple[Cond | None, dict, str | None]:
    """③加碼：回傳 (要通知的 Cond 或 None, 新狀態, 資料異常)。只通知，不下單、不改規則。

    狀態只存跌幅級距、開始日、Secret 的 asof，不存任何金額。
    """
    if not idx or idx.get("date") != day.isoformat() or idx.get("dd_pct") is None:
        return None, st, "加權指數一年高點抓不到（或不是當天資料），③加碼沒檢查"
    dd, thr = -float(idx["dd_pct"]), g.index_dd
    if dd < thr - L3_REARM:
        return None, {}, None                       # 回到距高點門檻減 5% 以內：重置
    if dd < thr:
        return None, st, None                       # 在重置線和門檻之間：維持原狀
    band = int((dd - thr) // L3_STEP)
    prev = st.get("band")
    notify = prev is None or band > prev or st.get("asof", "") != g.asof
    new = {"band": band if prev is None else max(band, prev), "since": st.get("since") or day.isoformat(),
           "asof": g.asof}
    if not notify:
        return None, new, None

    lines = [f"📉 加權指數 {_n(idx['close'])}（{_md(idx['date'])}）距一年高點 {_n(idx['high_1y'])}"
             f"（{_md(idx.get('high_date', ''))}）跌 {dd:.1f}%，到達③加碼門檻 {thr:g}%"]
    ef_ok = room_ok = None
    if g.reserve is not None:
        ef_ok = g.reserve >= g.reserve_min
        lines.append(f"・預備金 {_n(g.reserve)}／門檻 {_n(g.reserve_min)}：{'已到' if ef_ok else '還沒到'}")
    if g.room is not None:
        room_ok = g.room > 0
        left = g.loan3_limit - g.loan3_used
        lines.append(f"・③剩 {_n(left)}，保留 {_n(g.keep)} 後可用 {_n(g.room)}")
    if ef_ok is None or room_ok is None:
        lines.append("→ 預備金或③額度沒設定（FINANCE_GUARD），請開財務平台「貸款」分頁的③加碼守門卡確認。")
    elif ef_ok and room_ok:
        lines.append(f"→ 三項都過：這次最多動用③ {_n(min(g.each, g.room))}，只買 ETF。要不要買由你決定。")
    else:
        why = "、".join(t for t, ok in (("預備金還沒到門檻", ef_ok), ("③沒有可用額度", room_ok)) if not ok)
        lines.append(f"→ {why}，照規則先不動用③。")
    if g.configured and g.asof:
        lines.append(f"（預備金、③是 {g.asof} 的數字，有變動請更新 Secret）")
    lines.append(f"跌幅每再深 {L3_STEP} 個百分點或 Secret 數字更新會再通知；距高點回到 {thr - L3_REARM:g}% 以內才重置。")
    return Cond("loan3", "③加碼", True, "\n".join(lines)), new, None


def weights_today(rows: list[dict], closes: dict[str, float]) -> dict[str, float]:
    """公開持股占比（百分比＋當時價格）換成當天收盤價重算；借名登記、沒有占比的不算。"""
    vals = {}
    for r in rows or []:
        w, p0 = r.get("weight"), r.get("price")
        if w is None or r.get("nominee"):
            continue
        p1 = closes.get(str(r["id"]))
        vals[str(r["id"])] = w * (p1 / p0 if p0 and p1 else 1)
    tot = sum(vals.values())
    return {k: v / tot * 100 for k, v in vals.items()} if tot else {}


def weights_from_holdings(hs: list[holdings.Holding], closes: dict[str, float]) -> dict[str, float]:
    vals = {h.id: h.shares * closes[h.id] for h in hs if not h.nominee and h.id in closes}
    tot = sum(vals.values())
    return {k: v / tot * 100 for k, v in vals.items()} if tot else {}


def weight_conds(weights: dict[str, float], limits: dict[str, float], names: dict[str, str]) -> dict[str, Cond]:
    out = {}
    for sid, lim in limits.items():
        w = weights.get(sid)
        if w is None:
            continue
        tag = f"{sid} {names.get(sid, '')}".strip()
        out[sid] = Cond("P:maxw", "占比", w > lim,
                        f"⚖️ {tag} 占股票 {w:.1f}%，超過你在個股規則設的上限 {lim:g}%，照財務平台「個股規則」的做法處理")
    return out


def step(stock_id: str, conds: list[Cond], off: dict, day: str) -> list[Cond]:
    """防洗版：條件成立且目前「啟用」才通知，通知後關閉；條件不成立就重新啟用。"""
    hits = []
    for c in conds:
        k = f"{stock_id}:{c.key}"
        if c.active is None:
            continue
        if c.active:
            if k not in off:
                hits.append(c)
                off[k] = day
        else:
            off.pop(k, None)
    return hits


def build_message(day: date, hits: list[Cond], anomalies: list[str], checked: int,
                  summary: bool = True) -> str | None:
    head = f"📊 台股收盤提醒 {day.month}/{day.day}（{WEEK[day.weekday()]}）"
    parts = []
    for sec in SECTIONS:
        rows = [h.text for h in hits if h.section == sec]
        if rows:
            parts.append(f"【{sec}】\n" + "\n".join(rows))
    if anomalies:
        parts.append("【資料異常】\n" + "\n".join(f"⚠️ {a}" for a in anomalies))
    if not parts:
        if not summary:
            return None
        parts.append(f"✅ 今天沒有觸發（檢查 {checked} 檔）")
    tail = "只是提醒，不會自動下單。同一條件觸發過，要等價格回到區間外才會再通知。"
    return head + "\n\n" + "\n\n".join(parts) + "\n\n" + tail


# ---------------------------------------------------------------- 狀態 / 休市日
def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def save_json(obj: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def load_holidays(path: Path = HOLIDAY_CACHE) -> set[date]:
    """證交所休市日（抓到就更新快取；抓不到用快取，再不行只看週末，另有 mis 指數日期把關）。"""
    cache = load_json(path)
    try:
        got = twse_openapi.holidays()
        if got:
            for d, name in got.items():
                cache.setdefault(str(d.year), {})[d.isoformat()] = name
            save_json(cache, path)
    except twse_openapi.SourceError as e:
        log.warning("休市日表抓不到，用快取：%s", e)
    return {date.fromisoformat(d) for yr in cache.values() for d in yr}


def is_trading_day(d: date, hol: set[date]) -> bool:
    return d.weekday() < 5 and d not in hol


def prev_trading_day(d: date, hol: set[date]) -> date:
    d -= timedelta(days=1)
    while not is_trading_day(d, hol):
        d -= timedelta(days=1)
    return d


def target_day(now: datetime, hol: set[date]) -> date:
    """要檢查哪一天的收盤：今天是交易日且已過 14:30 → 今天，否則上一個交易日。"""
    today = now.date()
    if is_trading_day(today, hol) and now.time() >= READY:
        return today
    return prev_trading_day(today, hol)


# ---------------------------------------------------------------- 抓資料（測試會 monkeypatch）
def fetch_closes() -> tuple[dict[str, twse_openapi.Close], list[str]]:
    return twse_openapi.day_all()


def fetch_mis(ids_markets: list[tuple[str, str]]) -> dict[str, data.Quote]:
    return data.live_quotes(ids_markets + [("t00", "twse")])


def fetch_index(day: date) -> dict | None:
    """加權指數收盤與一年高點（data.index_stats）；抓不到當天的改用盤後存的 docs/data.json。"""
    try:
        idx = data.index_stats(day)
    except Exception as e:  # noqa: BLE001
        log.warning("加權指數一年高點失敗：%s", e)
        idx = None
    if idx and idx.get("date") == day.isoformat():
        return idx
    cached = load_json(config.DOCS / "data.json").get("index")
    if cached and cached.get("date") == day.isoformat():
        return cached
    return idx


def fetch_adjusted(stock_id: str, market: str) -> pd.Series:
    """還原除權息收盤價（index = 日期）。yfinance auto_adjust，失敗改 FinMind 還原股價。"""
    h = data._history_yfinance(stock_id, market)
    if not h.empty:
        return h["close"]
    start = (date.today() - timedelta(days=200)).isoformat()
    df = data.finmind("TaiwanStockPriceAdj", stock_id, start)
    if not df.empty and "close" in df:
        return pd.Series(df["close"].astype(float).values, index=pd.to_datetime(df["date"]))
    # 最後備援：昨天盤後存的 docs/data.json 日 K（也是還原價；今天若除息，with_history 會再用參考價還原）
    for it in load_json(config.DOCS / "data.json").get("stocks", []):
        if it.get("id") == stock_id and it.get("chart"):
            rows = [r for r in it["chart"] if r and r[1] is not None]
            return pd.Series([float(r[1]) for r in rows], index=pd.to_datetime([r[0] for r in rows]))
    return pd.Series(dtype=float)


def mis_close(q: data.Quote | None, day: date) -> twse_openapi.Close | None:
    if q is None or not q.is_live or q.date != day.strftime("%Y%m%d"):
        return None
    chg = q.price - q.prev_close if q.prev_close else None
    return twse_openapi.Close(q.stock_id, q.name, q.price, chg, day, "mis")


def with_history(c: twse_openapi.Close, hist: pd.Series, day: date) -> tuple[list[float], list[str]]:
    """還原價歷史（到前一天）＋當天官方收盤。除權息當天若歷史還沒還原，用參考價自己還原一次。"""
    hist = hist[hist.index < pd.Timestamp(day)].dropna()
    if hist.empty:
        return [], []
    ref = c.ref_price
    last = float(hist.iloc[-1])
    if ref and last and abs(ref / last - 1) > 0.002:
        hist = hist * (ref / last)
    closes = [float(x) for x in hist.values] + [c.close]
    dates = [i.strftime("%Y-%m-%d") for i in hist.index] + [day.isoformat()]
    return closes, dates


def _ttm_dps() -> dict[str, float]:
    out = {}
    cached = load_json(config.DOCS / "data.json")
    for it in cached.get("stocks", []):
        etf = (it.get("signal") or {}).get("etf") or {}
        if etf.get("ttm_dps"):
            out[it["id"]] = etf["ttm_dps"]
    return out


def _markets() -> dict[str, str]:
    cached = load_json(config.DOCS / "data.json")
    return {it["id"]: ("tpex" if it.get("market") == "上櫃" else "twse") for it in cached.get("stocks", [])}


def send(text: str) -> bool:
    """Telegram（TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID，跟其他推播共用）。失敗隔幾秒重試一次。"""
    for i in range(2):
        if notify.telegram(text):
            return True
        if i == 0:
            _time.sleep(10)
    return False


# ---------------------------------------------------------------- 主流程
def run(now: datetime, *, force: bool = False, dry_run: bool = False,
        state_path: Path = STATE, holiday_path: Path = HOLIDAY_CACHE) -> tuple[int, str | None]:
    """回傳 (exit code, 這次要送出的訊息)。"""
    settings = config.load()
    hs = {h.id: h for h in holdings.load()}
    g = guard.load()
    state = load_json(state_path)
    hol = load_holidays(holiday_path)
    day = target_day(now, hol)
    if not force and state.get("last_done", "") >= day.isoformat():
        log.info("%s 已處理過，結束", day)
        return 0, None

    stocks = list(settings.stocks)
    for sid in list(hs) + list(g.stop_below):
        if sid not in {s.id for s in stocks}:
            stocks.append(config.Stock(id=sid))
    markets = _markets()
    pairs = [(s.id, markets.get(s.id, "twse")) for s in stocks]
    late = now.date() > day or now.time() >= CUTOFF or force

    try:
        closes, errors = fetch_closes()
    except Exception as e:  # noqa: BLE001
        closes, errors = {}, [f"OpenAPI 抓取失敗（{type(e).__name__}）"]
    fresh = {k: v for k, v in closes.items() if v.date == day}
    anomalies = list(errors)

    need_mis = len([s for s in stocks if s.id not in fresh]) > 0
    mis = fetch_mis(pairs) if need_mis else {}
    if not fresh:
        idx = mis.get("t00")
        if idx is not None and idx.date and idx.date < day.strftime("%Y%m%d"):
            log.info("證交所指數最後資料日 %s < %s：休市（假日 / 颱風假），不發", idx.date, day)
            state["last_done"] = day.isoformat()
            if not dry_run:
                save_json(state, state_path)
            return 0, None
        if not late:
            log.info("OpenAPI 還沒有 %s 的資料，等下一次排程", day)
            return 0, None
        if not any(mis_close(mis.get(s.id), day) for s in stocks):
            msg = (f"❗ 台股收盤提醒 {day.month}/{day.day}：今天沒有抓到收盤資料，提醒都沒有檢查。\n"
                   + "\n".join(f"⚠️ {a}" for a in (anomalies or ["OpenAPI 沒有當天資料"]))
                   + ("\n⚠️ 證交所 mis 也連不上" if not mis else "\n⚠️ 證交所 mis 也沒有當天收盤價")
                   + "\n稍後排程會再試；抓到資料會再發一則正常提醒。")
            if state.get("anomaly_sent") == day.isoformat() and not force:
                return 0, None
            if dry_run:
                return 0, msg
            if send(msg):
                state["anomaly_sent"] = day.isoformat()
                save_json(state, state_path)
                return 0, msg
            return 1, msg
        anomalies.append("OpenAPI 沒有當天收盤資料，改用證交所即時報價系統（mis）的收盤價")
    elif need_mis and not late:
        log.info("OpenAPI 有部分代號沒資料，等下一次排程再補")
        return 0, None

    ttm = _ttm_dps()
    off = state.get("off", {})
    seen_keys: set[str] = set()
    hits: list[Cond] = []
    skipped: dict[tuple[str, str], list[str]] = {}
    checked = 0
    for s in stocks:
        c = fresh.get(s.id)
        if c is None:
            c = mis_close(mis.get(s.id), day)
            if c is not None and fresh:
                anomalies.append(f"{s.id} OpenAPI 沒資料，改用 mis 收盤價")
        if c is None:
            anomalies.append(f"{s.id} 今天沒有收盤價（停牌、沒成交或代號錯），這檔沒檢查")
            continue
        checked += 1
        cfg = effective(s, settings.alert_defaults)
        h = hs.get(s.id)
        closes_hist, dates = [], []
        if cfg["drawdown_pct"] or cfg["add_on"]:
            try:
                closes_hist, dates = with_history(c, fetch_adjusted(s.id, markets.get(s.id, "twse")), day)
            except Exception as e:  # noqa: BLE001
                log.warning("%s 還原股價失敗：%s", s.id, e)
        d = DayData(s.id, c.name if c.name != s.id else "", c.close, c.change_pct, closes_hist, dates,
                    ttm.get(s.id), h.avg_cost if h else None)
        conds = conditions(d, cfg, h, g.stop_below.get(s.id))
        for cd in conds:
            seen_keys.add(f"{s.id}:{cd.key}")
            if cd.active is None and cd.missing:
                skipped.setdefault((cd.section, cd.missing), []).append(s.id)
        hits += step(s.id, conds, off, day.isoformat())
    if g.max_weight:
        px = {k: v.close for k, v in fresh.items()}
        for s in stocks:     # OpenAPI 沒有、改用 mis 的代號
            q = mis_close(mis.get(s.id), day) if s.id not in px else None
            if q is not None:
                px[s.id] = q.close
        rows = (load_json(config.DOCS / "data.json").get("portfolio") or {}).get("rows") or []
        weights = weights_today(rows, px) or weights_from_holdings(list(hs.values()), px)
        names = {**{str(r["id"]): r.get("name", "") for r in rows}, **{k: v.name for k, v in fresh.items()}}
        wc = weight_conds(weights, g.max_weight, names)
        for sid, cd in wc.items():
            seen_keys.add(f"{sid}:{cd.key}")
            hits += step(sid, [cd], off, day.isoformat())
        for sid in g.max_weight:     # 這次算不到的先保留原本的防洗版狀態
            seen_keys.add(f"{sid}:P:maxw")
        if not weights:
            anomalies.append("持股占比抓不到，個股占比上限沒檢查")
        elif missing := [k for k in g.max_weight if k not in wc]:
            anomalies.append(f"占比上限沒檢查（不在持股裡）：{'、'.join(missing)}")
    # 同一個原因合併成一行，避免二十幾行「沒檢查」
    for (sec, why), ids in skipped.items():
        anomalies.append(f"{sec}沒檢查（{why}）：{'、'.join(dict.fromkeys(ids))}")
    # 刪掉已經不存在的規則（改設定 / 刪股票），之後重新設定時會重新啟用
    state["off"] = {k: v for k, v in off.items() if k in seen_keys}
    l3, state["loan3"], l3_err = loan3_check(fetch_index(day), day, g, state.get("loan3") or {})
    if l3 is not None:
        hits.insert(0, l3)
    if l3_err:
        anomalies.append(l3_err)
    msg = build_message(day, hits, anomalies, checked, settings.alert_daily_summary)
    log.info("%s：檢查 %d 檔、觸發 %d 則（③加碼 %s）、異常 %d 則", day, checked, len(hits),
             "有" if l3 else "無", len(anomalies))
    if dry_run:
        return 0, msg
    if msg and not send(msg):
        log.error("Telegram 送不出去，狀態不更新，下次排程重試")
        return 1, msg
    state["last_done"] = day.isoformat()
    save_json(state, state_path)
    return 0, msg


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--force", action="store_true", help="今天處理過也重跑（測試用，會真的推播）")
    p.add_argument("--dry-run", action="store_true", help="只在本機印出訊息，不推播、不存狀態")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    now = datetime.now(TPE)
    try:
        code, msg = run(now, force=args.force, dry_run=args.dry_run)
    except Exception as e:  # noqa: BLE001
        log.exception("收盤提醒程式錯誤")
        if not args.dry_run:
            send(f"❗ 台股收盤提醒 {now:%m/%d} 程式出錯（{type(e).__name__}），今天的提醒沒有檢查，請看 GitHub Actions 紀錄。")
        return 1
    if args.dry_run and msg:
        print(msg)      # 只在本機用；GitHub Actions 的 log 是公開的，不印內容
    return code


if __name__ == "__main__":
    raise SystemExit(main())
