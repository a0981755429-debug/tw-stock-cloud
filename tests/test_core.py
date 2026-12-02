import json

import numpy as np
import pandas as pd
import pytest

from stockapp import alerts, config, daily, data, holdings, intraday
from stockapp.indicators import kd, rsi, sma
from stockapp.signals import analyze


def make_hist(closes):
    idx = pd.bdate_range("2026-01-01", periods=len(closes))
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c * 1.01, "low": c * 0.99, "close": c,
                         "volume": 1000.0}, index=idx)


def test_indicators_basic():
    s = pd.Series(range(1, 31), dtype=float)
    assert sma(s, 5).iloc[-1] == 28
    assert rsi(s).iloc[-1] == 100            # 只漲不跌
    k = kd(s * 1.01, s * 0.99, s)
    assert k["k"].iloc[-1] > 80


def test_uptrend_is_bullish_and_downtrend_bearish():
    wiggle = np.tile([0, 2, -1, 1, -2, 0], 20)  # 有漲有跌，避免 RSI 卡在 0 / 100
    up = analyze(make_hist(np.linspace(100, 140, 120) + wiggle))
    down = analyze(make_hist(np.linspace(140, 100, 120) + wiggle))
    assert up.label == "偏多" and up.score > 0
    assert down.label == "偏空" and down.score < 0
    assert any("多頭排列" in r for r in up.reasons)


def test_short_history():
    assert analyze(make_hist([100] * 10)).label == "資料不足"


def test_golden_cross_event():
    closes = list(np.linspace(120, 100, 80)) + [100, 101, 103, 106, 110, 115]
    found = False
    for n in range(81, len(closes) + 1):
        if any("黃金交叉" in e for e in analyze(make_hist(closes[:n])).events):
            found = True
    assert found


def test_parse_mis_fallbacks():
    q = data.parse_mis({"c": "2330", "n": "台積電", "z": "1050.0000", "y": "1000.0000", "d": "20261112", "t": "10:00:00"})
    assert q.price == 1050 and q.is_live and round(q.change_pct, 2) == 5.0
    q = data.parse_mis({"c": "2330", "z": "-", "a": "1051.0000_1052.0000_", "b": "1049.0000_1048.0000_", "y": "1000"})
    assert q.price == 1050 and q.is_live
    q = data.parse_mis({"c": "2330", "z": "-", "a": "-", "b": "-", "y": "1000"})
    assert q.price == 1000 and not q.is_live


def _q(price, prev=1000.0, live=True):
    return data.Quote("2330", "台積電", price, prev, None, None, None, None, "10:00:00", "20261112", live)


def test_alerts_once_per_day():
    stocks = [config.Stock("2330", below=950, above=1100, change_pct=5)]
    state = {}
    msgs = alerts.check(stocks, {"2330": _q(940)}, {"2330": "台積電"}, state, "20261112")
    assert len(msgs) == 2  # 跌破 + 跌幅 6%
    assert alerts.check(stocks, {"2330": _q(930)}, {}, state, "20261112") == []
    # 隔天重新計算
    assert len(alerts.check(stocks, {"2330": _q(930)}, {}, state, "20261113")) == 2
    assert list(state) == ["20261113"]


def test_alerts_ignore_stale_quote():
    stocks = [config.Stock("2330", below=950)]
    assert alerts.check(stocks, {"2330": _q(900, live=False)}, {}, {}, "20261112") == []


def test_load_watchlist(tmp_path):
    p = tmp_path / "w.yml"
    p.write_text('stocks:\n  - id: "2330"\n    alert:\n      below: 900\n  - "0050"\n  - id: 2330\n', encoding="utf-8")
    s = config.load(p)
    assert [x.id for x in s.stocks] == ["2330", "0050"]
    assert s.stocks[0].below == 900 and s.stocks[1].below is None


def test_repo_watchlist_is_valid():
    s = config.load()
    assert s.stocks and all(x.id for x in s.stocks)


def test_daily_build(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "price_history", lambda sid, m: make_hist(np.linspace(100, 150, 130)))
    monkeypatch.setattr(data, "fundamentals", lambda sid: {"eps": [], "revenue": []})
    monkeypatch.setattr(data, "stock_info", lambda: {"2330": {"name": "台積電", "market": "twse", "industry": "半導體業"}})
    monkeypatch.setattr(config, "DOCS", tmp_path)
    monkeypatch.setattr(config, "load", lambda: config.Settings([config.Stock("2330")]))
    monkeypatch.setattr(data, "live_quotes", lambda pairs: {})
    monkeypatch.setattr(holdings, "load", lambda: [])
    sent = []
    monkeypatch.setattr(daily.notify, "telegram", lambda t: sent.append(t) or True)
    assert daily.main([]) == 0
    out = json.loads((tmp_path / "data.json").read_text(encoding="utf-8"))
    st = out["stocks"][0]
    assert st["name"] == "台積電" and st["close"] == 150 and len(st["chart"]) == 120
    assert sent and "台積電" in sent[0]


def test_intraday_flow(monkeypatch, tmp_path):
    (tmp_path / "data.json").write_text(json.dumps({"stocks": [{"id": "2330", "name": "台積電", "market": "上市"}]}), encoding="utf-8")
    monkeypatch.setattr(config, "DOCS", tmp_path)
    monkeypatch.setattr(config, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(config, "load", lambda: config.Settings([config.Stock("2330", below=950)]))
    monkeypatch.setattr(config, "load_state", lambda: {})
    saved = {}
    monkeypatch.setattr(config, "save_state", lambda s: saved.update(s))
    monkeypatch.setattr(data, "live_quotes", lambda pairs: {"2330": _q(940)})
    monkeypatch.setattr(holdings, "load", lambda: [holdings.Holding("2330", 1000, 1_000_000, 945, None)])
    sent = []
    monkeypatch.setattr(intraday.notify, "telegram", lambda t: sent.append(t) or True)
    assert intraday.main(["--force"]) == 0
    assert sent and "跌到 940" in sent[0] and "停損提醒" in sent[0]
    assert any("2330:below" in v for v in saved.values())
    q = json.loads((tmp_path / "quotes.json").read_text(encoding="utf-8"))
    assert q["quotes"]["2330"]["price"] == 940


def test_daily_uses_official_close(monkeypatch, tmp_path):
    from datetime import datetime
    monkeypatch.setattr(data, "price_history", lambda sid, m: make_hist(np.linspace(100, 150, 130)))
    monkeypatch.setattr(data, "fundamentals", lambda sid: {})
    monkeypatch.setattr(data, "stock_info", lambda: {})
    monkeypatch.setattr(config, "DOCS", tmp_path)
    monkeypatch.setattr(config, "load", lambda: config.Settings([config.Stock("2330")], signal_notify=False))
    today = datetime.now(daily.TPE).strftime("%Y%m%d")
    q = data.Quote("2330", "", 147.0, 150.0, None, None, None, None, "13:30:00", today, True)
    monkeypatch.setattr(data, "live_quotes", lambda pairs: {"2330": q})
    monkeypatch.setattr(holdings, "load", lambda: [holdings.Holding("2330", 1000, 100_000, None, None)])
    assert daily.main(["--no-push"]) == 0
    st = json.loads((tmp_path / "data.json").read_text(encoding="utf-8"))["stocks"][0]
    assert st["close"] == 147.0 and st["change_pct"] == -2.0
    pf = json.loads((tmp_path / "data.json").read_text(encoding="utf-8"))["portfolio"]
    assert pf["total_pl_pct"] == 47.0 and pf["rows"][0]["weight"] == 100.0 and "total_value" not in pf


def test_holdings_file_and_portfolio(tmp_path):
    p = tmp_path / "h.yml"
    p.write_text('holdings:\n  - id: "2317"\n    shares: 1000\n    cost: 200000\n    stop_loss: 180\n'
                 '  - id: "00878"\n    shares: 2000\n    avg_cost: 20\n  - id: bad\n', encoding="utf-8")
    hs = holdings.load(p)
    assert [h.id for h in hs] == ["2317", "00878"]
    assert hs[1].cost == 40000 and hs[1].stop_loss is None
    pf = holdings.portfolio(hs, {"2317": 250, "00878": 30}, {"2317": "鴻海"})
    assert pf["total_value"] == 310000 and pf["total_pl"] == 70000
    assert pf["rows"][0]["id"] == "2317" and pf["rows"][0]["weight"] == 80.6
    assert pf["warnings"] and "鴻海" in pf["warnings"][0]
    assert "合計 310,000" in holdings.summary_text(pf)


def test_check_stops_dedupe_and_shared_state():
    hs = [holdings.Holding("2330", 1000, 1_000_000, 950, 1100)]
    state = {}
    alerts.check([config.Stock("2330", below=960)], {"2330": _q(940)}, {}, state, "20261112")
    m = holdings.check_stops(hs, {"2330": _q(940)}, {}, state, "20261112")
    assert len(m) == 1 and "停損" in m[0]
    assert set(state["20261112"]) == {"2330:below", "H:2330:stop"}
    assert holdings.check_stops(hs, {"2330": _q(930)}, {}, state, "20261112") == []
    # 價格提醒再跑一次不會把停損紀錄洗掉
    alerts.check([config.Stock("2330", below=960)], {"2330": _q(930)}, {}, state, "20261112")
    assert "H:2330:stop" in state["20261112"]


def test_holdings_not_committed():
    import subprocess
    tracked = subprocess.run(["git", "ls-files", "holdings.yml"], capture_output=True, text=True, cwd=config.ROOT).stdout
    assert tracked.strip() == "", "holdings.yml 不可以放進公開 repo"


def test_holdings_from_secret_env(monkeypatch):
    monkeypatch.setenv("HOLDINGS", 'holdings:\n  - id: "2317"\n    shares: 100\n    cost: 20000\n')
    hs = holdings.load()
    assert len(hs) == 1 and hs[0].avg_cost == 200
    monkeypatch.setenv("HOLDINGS", "::: not yaml [")
    assert holdings.load() == []


def test_public_view_hides_amounts():
    hs = [holdings.Holding("2317", 1000, 200000, 180, 300)]
    pv = holdings.public_view(holdings.portfolio(hs, {"2317": 250}, {"2317": "鴻海"}))
    text = json.dumps(pv)
    for leak in ("shares", "cost", "value", "avg_cost", "stop_loss", "200000", "250000"):
        assert leak not in text
    assert pv["rows"][0]["pl_pct"] == 25.0 and pv["total_pl_pct"] == 25.0


def test_etf_skips_technical_signal(monkeypatch):
    monkeypatch.setattr(data, "price_history", lambda sid, m: make_hist(np.linspace(40, 30, 130)))
    monkeypatch.setattr(data, "dividends", lambda sid, m: {"ttm_dps": 3.0, "last_dps": 1.0, "last_ex": "2026-08-18", "count": 4})
    st = config.Stock("00878", next_ex="2026-11-17", next_dps=1.25, yield_above=9)
    it = daily.build_stock(st, {}, {"00878": {"nav": 29.8, "premium_pct": 0.67}})
    sig = it["signal"]
    assert sig["label"] == "ETF" and sig["events"] == [] and sig["etf"]["yield"] == 10.0
    assert any("2026-11-17" in r for r in sig["reasons"]) and any("+0.67%" in r for r in sig["reasons"])
    assert not any("空頭" in r for r in sig["reasons"])


def test_yield_alert():
    stocks = [config.Stock("00878", yield_above=9)]
    q = data.Quote("00878", "國泰永續高股息", 30.0, 30.2, None, None, None, None, "10:00:00", "20261112", True)
    m = alerts.check(stocks, {"00878": q}, {}, {}, "20261112", {"00878": 3.0})
    assert len(m) == 1 and "殖利率 10.0%" in m[0]
    assert alerts.check(stocks, {"00878": q}, {}, {}, "20261112", {"00878": 2.0}) == []


# ---- 交易紀錄提醒 ----
def _encrypt_vault(obj, password, iterations=1000):
    import base64, os as _os
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    salt, iv = _os.urandom(16), _os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, json.dumps(obj).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iter": iterations, "salt": b(salt), "iv": b(iv), "ct": b(ct)}


def test_journal_decrypt_and_reminders(tmp_path, monkeypatch):
    from datetime import date
    from stockapp import journal
    trades = [
        {"sid": "2317", "name": "鴻海", "thesis": "AI 伺服器出貨放量", "wrongIf": "跌破季線", "stop": 205,
         "nextReview": "2026-11-10", "fills": [{"date": "2026-10-01", "side": "買", "shares": 1000, "price": 220}]},
        {"sid": "00878", "name": "國泰永續高股息", "nextReview": "2026-12-30",
         "fills": [{"date": "2026-03-01", "side": "買", "shares": 1000, "price": 20}]},
        {"sid": "2330", "name": "台積電", "nextReview": "2026-11-01", "stop": 900,   # 已結案：不提醒
         "fills": [{"date": "2026-09-01", "side": "買", "shares": 1000, "price": 1000},
                   {"date": "2026-10-01", "side": "賣", "shares": 1000, "price": 950}]},
    ]
    p = tmp_path / "vault.json"
    p.write_text(json.dumps(_encrypt_vault({"trades": trades}, "pw123456")), encoding="utf-8")
    monkeypatch.setenv("JOURNAL_PASS", "wrong")
    assert journal.load(p) is None
    monkeypatch.setenv("JOURNAL_PASS", "pw123456")
    jd = journal.load(p)
    assert journal.to_watch(jd) == ["2317"]
    msg = journal.reminders(jd, {"2317": 200.0, "00878": 21.0}, date(2026, 11, 12))
    assert "2317 鴻海 現價 200 ≤ 停損 205" in msg
    assert "2317 鴻海（持有 42 天）" in msg
    assert "00878" not in msg and "2330" not in msg
    assert journal.reminders(jd, {"2317": 230.0}, date(2026, 11, 1)) == ""


# ---- FinMind 進階：配息、籌碼、財務體質 ----
from datetime import date as _date

from stockapp import insights


def _policy():
    return pd.DataFrame([
        {"date": "2026-11-18", "stock_id": "00878", "CashEarningsDistribution": 1.25, "CashStatutorySurplus": 0,
         "CashExDividendTradingDate": "2026-11-17", "CashDividendPaymentDate": "2026-12-12"},
        {"date": "2026-08-19", "stock_id": "00878", "CashEarningsDistribution": 0.4, "CashStatutorySurplus": 0,
         "CashExDividendTradingDate": "2026-08-18", "CashDividendPaymentDate": ""},
        {"date": "2026-01-01", "stock_id": "00878", "CashEarningsDistribution": 0, "CashStatutorySurplus": 0,
         "CashExDividendTradingDate": "", "CashDividendPaymentDate": ""},
    ])


def _result():
    return pd.DataFrame([
        {"date": "2026-05-19", "stock_or_cache_dividend": "息", "stock_and_cache_dividend": 0.5},
        {"date": "2026-08-18", "stock_or_cache_dividend": "息", "stock_and_cache_dividend": 0.4},   # 跟政策表重複
        {"date": "2025-07-01", "stock_or_cache_dividend": "權息", "stock_and_cache_dividend": 3.0},  # 混股票股利，不算
    ])


def test_dividend_events_merge_and_next():
    ev = insights.dividend_events(_policy(), _result())
    assert [e["ex"] for e in ev] == ["2026-05-19", "2026-08-18", "2026-11-17"]
    nxt = insights.next_dividend(ev, _date(2026, 11, 14))
    assert nxt == {"ex": "2026-11-17", "dps": 1.25, "pay": "2026-12-12"}
    assert insights.ttm_dps(ev, _date(2026, 11, 14)) == 0.9
    assert insights.received(ev, "2026-05-19", _date(2026, 11, 14)) == (0.4, 1)   # 除息當天才買 → 領不到


def test_etf_uses_announced_dividend(monkeypatch):
    monkeypatch.setattr(data, "price_history", lambda sid, m: make_hist(np.linspace(30, 33, 130)))
    monkeypatch.setattr(data, "dividends", lambda sid, m: {})
    monkeypatch.setattr(data, "dividend_events", lambda sid: insights.dividend_events(_policy(), _result()))
    monkeypatch.setattr(daily, "date", type("D", (), {"today": staticmethod(lambda: _date(2026, 11, 14))}))
    it = daily.build_stock(config.Stock("00878", next_ex="2026-12 中（未公告）"), {})
    etf = it["signal"]["etf"]
    assert etf["next_ex"] == "2026-11-17" and etf["next_dps"] == 1.25 and etf["next_src"] == "自動"
    assert etf["ttm_dps"] == 0.9 and etf["last_ex"] == "2026-08-18"    # Yahoo 沒資料時改用 FinMind


def test_portfolio_total_return_with_dividends():
    ev = {"00878": insights.dividend_events(_policy(), _result())}
    hs = [holdings.Holding("00878", 10000, 250000, None, None, since="2026-01-01")]
    pf = holdings.portfolio(hs, {"00878": 30}, {}, ev, _date(2026, 11, 14))
    r = pf["rows"][0]
    assert r["div_received"] == 9000 and r["div_count"] == 2
    assert r["pl_pct"] == 20.0 and r["total_pl_pct"] == 23.6
    assert r["annual_income"] == 9000 and r["next_div"]["amount"] == 12500
    assert pf["total_return_pct"] == 23.6
    pv = json.dumps(holdings.public_view(pf))
    for leak in ("9000", "12500", "250000", "shares", "amount", "div_received"):
        assert leak not in pv
    txt = holdings.summary_text(pf)
    assert "已領息 9,000" in txt and "含息總報酬" in txt
    rem = holdings.dividend_reminders(pf, [], _date(2026, 11, 14))
    assert "11-17 除息" in rem and "預計領 12,500" in rem
    # 沒填 since 也沒填 dividends → 不亂猜
    pf2 = holdings.portfolio([holdings.Holding("00878", 10000, 250000, None, None)], {"00878": 30}, {}, ev, _date(2026, 11, 14))
    assert pf2["rows"][0]["total_pl_pct"] is None and pf2["total_return_pct"] is None


def _inst(days):
    rows = []
    for i, (f, t) in enumerate(days):
        d = f"2026-10-{i + 1:02d}"
        rows += [{"date": d, "name": "Foreign_Investor", "buy": max(f, 0) * 1000, "sell": max(-f, 0) * 1000},
                 {"date": d, "name": "Investment_Trust", "buy": max(t, 0) * 1000, "sell": max(-t, 0) * 1000},
                 {"date": d, "name": "Dealer_self", "buy": 0, "sell": 0}]
    return pd.DataFrame(rows)


def test_institutional_streaks():
    x = insights.institutional(_inst([(-100, 5), (200, -5), (300, -5), (400, 10)]))
    assert x["foreign"]["streak"] == 3 and x["foreign"]["sum5"] == 800 and x["trust"]["streak"] == 1
    assert x["events"] == ["外資連續買超 3 天（累計 +900 張）"]
    assert insights.institutional(_inst([(-1, 0)] * 4))["events"] == []  # 4 天不是里程碑
    assert "外資今日" in insights.institutional_reasons(x)[0]


def test_margin_hot_once():
    bal = [1000] * 21 + [1200]
    df = pd.DataFrame({"date": [f"d{i:02d}" for i in range(len(bal))], "MarginPurchaseTodayBalance": bal,
                       "ShortSaleTodayBalance": [60] * len(bal), "MarginPurchaseLimit": [10000] * len(bal)})
    m = insights.margin(df)
    assert m["hot"] and m["change_20d_pct"] == 20.0 and m["usage_pct"] == 12.0 and m["short_ratio_pct"] == 5.0
    assert m["events"]
    df2 = pd.concat([df, df.tail(1).assign(date="d99")])   # 隔天還是過熱 → 不重複推播
    assert insights.margin(df2)["hot"] and insights.margin(df2)["events"] == []


def test_foreign_cashflow_balance():
    f = insights.foreign_holding(pd.DataFrame({"date": [f"d{i:02d}" for i in range(25)],
                                               "ForeignInvestmentSharesRatio": [40 + i * 0.1 for i in range(25)]}))
    assert f["ratio"] == 42.4 and f["change_20d"] == 2.0 and f["change_60d"] is None
    cf = []
    for d, ocf, cap in [("2025-12-31", 400, -200), ("2026-03-31", 100, -30), ("2026-06-30", 250, -80),
                        ("2026-09-30", 300, -120), ("2025-09-30", 280, -150)]:
        cf += [{"date": d, "type": "CashFlowsFromOperatingActivities", "value": ocf * 1e8},
               {"date": d, "type": "PropertyAndPlantAndEquipment", "value": cap * 1e8}]
    c = insights.cash_flow(pd.DataFrame(cf))
    assert [q["quarter"] for q in c["quarters"]] == ["2025Q4", "2026Q1", "2026Q2", "2026Q3"]  # 2025Q3 缺 Q2 無法拆單季
    assert c["quarters"][-1] == {"quarter": "2026Q3", "ocf": 50.0, "capex": -40.0, "fcf": 10.0}
    assert c["ttm"] == {"ocf": 420.0, "capex": -170.0, "fcf": 250.0}
    bs = insights.balance(pd.DataFrame([
        {"date": "2026-09-30", "type": "TotalAssets", "value": 1000, "origin_name": "資產總計"},
        {"date": "2026-09-30", "type": "Liabilities", "value": 550, "origin_name": "負債總計"},
        {"date": "2026-09-30", "type": "Liabilities_per", "value": 55, "origin_name": "負債總計"},
        {"date": "2026-09-30", "type": "CurrentAssets", "value": 600, "origin_name": "流動資產合計"},
        {"date": "2026-09-30", "type": "CurrentLiabilities", "value": 400, "origin_name": "流動負債合計"},
        {"date": "2026-06-30", "type": "TotalAssets", "value": 1, "origin_name": "資產總計"},
    ]))
    assert bs == {"date": "2026-09-30", "debt_ratio": 55.0, "current_ratio": 150.0}
    assert any("自由現金流 +250.0 億" in s for s in insights.health_reasons(c, bs))


def test_stock_chip_events_pushed(monkeypatch):
    monkeypatch.setattr(data, "price_history", lambda sid, m: make_hist(np.linspace(100, 150, 130)))
    monkeypatch.setattr(data, "fundamentals", lambda sid: {"eps": [], "revenue": []})
    monkeypatch.setattr(data, "chips", lambda sid: {"institutional": insights.institutional(_inst([(-1, 0), (5, 0), (5, 0), (5, 0)]))})
    it = daily.build_stock(config.Stock("2317"), {})
    assert any("外資連續買超 3 天" in e for e in it["signal"]["events"])
    assert it["chip_reasons"] and "chips" in it
    assert "外資連續買超" in daily.summary_message([it], "11/14")


def test_daily_official_close_on_weekend(monkeypatch, tmp_path):
    hist = make_hist(np.linspace(100, 150, 130))  # 最後一天在 2026-07
    last = hist.index[-1]
    newer = (last + pd.Timedelta(days=1)).strftime("%Y%m%d")
    monkeypatch.setattr(data, "price_history", lambda sid, m: hist)
    monkeypatch.setattr(data, "fundamentals", lambda sid: {})
    monkeypatch.setattr(data, "stock_info", lambda: {})
    monkeypatch.setattr(config, "DOCS", tmp_path)
    monkeypatch.setattr(config, "load", lambda: config.Settings([config.Stock("2330")], signal_notify=False))
    monkeypatch.setattr(holdings, "load", lambda: [])
    q = data.Quote("2330", "", 152.0, 150.0, None, None, None, 10.0, "13:30:00", newer, True)
    monkeypatch.setattr(data, "live_quotes", lambda pairs: {"2330": q})
    assert daily.main(["--no-push"]) == 0
    st = json.loads((tmp_path / "data.json").read_text(encoding="utf-8"))["stocks"][0]
    assert st["close"] == 152.0 and st["date"].replace("-", "") == newer and st["chart"][-1][1] == 152.0


def test_broker_merge_and_disabled(monkeypatch):
    from stockapp import broker
    from stockapp.holdings import Holding
    manual = [Holding(id="9999", shares=1000, cost=50000, stop_loss=40, take_profit=None, since="2025-01-01"),
              Holding(id="8888", shares=500, cost=10000, stop_loss=None, take_profit=None)]
    pos = {"9999": (1500.0, 76000.0), "7777": (200.0, 4000.0), "6666": (100.0, 999.0)}
    out, notes = broker.merge(manual, pos, {"6666"})
    by = {h.id: h for h in out}
    assert set(by) == {"9999", "7777"}                      # 8888 已賣出、6666 排除
    assert by["9999"].shares == 1500 and by["9999"].cost == 76000
    assert by["9999"].stop_loss == 40 and by["9999"].since == "2025-01-01"
    assert by["7777"].avg_cost == 20
    assert any("8888" in n for n in notes)
    # 股數沒變就沿用手填成本
    out2, _ = broker.merge(manual[:1], {"9999": (1000.0, 49000.0)}, set())
    assert out2[0].cost == 50000
    monkeypatch.delenv("SJ_API_KEY", raising=False)
    assert broker.sync(manual) == (manual, [])
    monkeypatch.setenv("HOLDINGS", "holdings: []\nexclude: ['6666', 5555]")
    assert broker.excluded() == {"6666", "5555"}


# ---------------------------------------------------------------- 分析師觀點
from stockapp import analysts  # noqa: E402

_RSS = """<?xml version="1.0"?><rss><channel>
<item><title>大摩喊鴻海目標價從250調升至320元 - 經濟日報</title><link>https://example.com/a</link>
<pubDate>Fri, 13 Nov 2026 02:00:00 GMT</pubDate><source url="https://money.udn.com">經濟日報</source></item>
<item><title>高盛調降鴻海評等至中立 目標價210 - 鉅亨網</title><link>https://example.com/b</link>
<pubDate>Thu, 12 Nov 2026 02:00:00 GMT</pubDate><source url="https://cnyes.com">鉅亨網</source></item>
<item><title>鴻海舉辦科技日 - 自由時報</title><link>https://example.com/c</link>
<pubDate>Thu, 12 Nov 2026 01:00:00 GMT</pubDate><source url="https://ltn.com.tw">自由時報</source></item>
</channel></rss>"""


def test_analyst_title_parsing():
    assert analysts.target_of("大摩喊鴻海目標價從250調升至320元") == 320
    assert analysts.target_of("小摩：台積電目標價上看1,500元, 維持加碼") == 1500
    assert analysts.target_of("鴻海法說會") is None
    assert analysts.target_of("法人最新目標價差卻逾3倍」2,350元進場") is None
    assert analysts.target_of("鴻海目標價1表評》EPS達5.51元") is None
    assert analysts.target_of("目標價喊3828元 外資挺台積電") == 3828
    assert not analysts.mentions("大摩下修輝達目標價", "2317", "鴻海")
    assert analysts.broker_of("大摩喊鴻海") == "摩根士丹利"
    assert analysts.stance_of("外資調升評等至買進") == "bull"
    assert analysts.stance_of("高盛調降評等") == "bear"
    items = analysts.parse_rss(_RSS)
    v = analysts.parse_view(items[0]["title"], items[0]["link"], items[0]["source"], items[0]["date"])
    assert v["title"].endswith("320元") and v["source"] == "經濟日報" and v["date"] == "2026-11-13"


_EV878 = [{"ex": "2025-11-18", "dps": 0.4}, {"ex": "2026-02-26", "dps": 0.42}, {"ex": "2026-05-19", "dps": 0.66},
          {"ex": "2026-08-18", "dps": 1.01}, {"ex": "2026-11-17", "dps": 1.25}]


def test_etf_yields_matches_manual_math():
    """老牛 00878 試算：1.25/33.6=3.72%、×4=14.88%；近四次 3.34 元 ≈ 9.94%。"""
    y = analysts.etf_yields({"next_dps": 1.25, "count": 4, "ttm_dps": 2.49}, 33.6, _EV878, _date(2026, 11, 15))
    assert y["single_pct"] == 3.72 and y["annualized_pct"] == 14.88
    assert y["recent_dps"] == 3.34 and y["recent_pct"] == 9.94 and y["recent_incl_next"]
    assert analysts.etf_yields(None, 33.6) is None


def test_repo_analyst_notes_valid():
    notes = analysts.load_notes()
    assert all(n["title"] or n["summary"] for n in notes)


def test_analysts_main(monkeypatch, tmp_path):
    (tmp_path / "data.json").write_text(json.dumps({"stocks": [
        {"id": "2317", "name": "鴻海", "market": "上市", "close": 250, "signal": {}},
        {"id": "00878", "name": "國泰永續高股息", "market": "上市", "close": 33.6,
         "signal": {"etf": {"next_dps": 1.25, "count": 4, "ttm_dps": 2.49}}, "dividends": _EV878}]}),
        encoding="utf-8")
    monkeypatch.setattr(config, "DOCS", tmp_path)
    monkeypatch.setattr(config, "load", lambda: config.Settings([config.Stock("2317"), config.Stock("00878")]))
    monkeypatch.setattr(analysts, "google_news", lambda q: analysts.parse_rss(_RSS))
    monkeypatch.setattr(analysts, "consensus", lambda syms: None)
    monkeypatch.setattr(analysts, "mops_today", lambda: analysts.parse_mops(_MOPS))
    monkeypatch.setattr(analysts, "sec_filings", lambda sym, today: None)
    from datetime import datetime as _dt
    monkeypatch.setattr(analysts, "datetime", type("DT", (), {"now": staticmethod(lambda tz=None: _dt(2026, 11, 15, 18, tzinfo=tz))}))
    assert analysts.main([]) == 0
    out = json.loads((tmp_path / "analysts.json").read_text(encoding="utf-8"))
    hon, etf = out["stocks"]
    assert len(hon["views"]) == 2 and hon["summary"]["median_target"] == 265 and hon["summary"]["targets"] == 2
    assert etf["etf"] and etf["yields"]["annualized_pct"] == 14.88 and etf["yields"]["recent_pct"] == 9.94
    assert any(n["stock"] == "00878" for n in out["notes"])
    assert hon["mops"][0]["subject"] == "公告本公司董事會決議配發 現金股利" and "co_id=2317" in hon["mops_links"]["news"]
    assert etf["mops"] == []


_MOPS = [{"出表日期": "1151115", "發言日期": "1151114", "發言時間": "70003", "公司代號": "2317", "公司名稱": "鴻海",
          "主旨 ": "公告本公司董事會決議配發\r\n現金股利", "符合條款": "第14款", "事實發生日": "1151114", "說明": "1.事實\r\n2.內容"}]


def test_mops_parse_and_merge():
    m = analysts.parse_mops(_MOPS + [{"Date": "1151115", "發言日期": "1151113", "發言時間": "163000",
                                      "SecuritiesCompanyCode": "6488", "主旨": "法說會", "說明": ""}])
    a = m["2317"][0]
    assert a["date"] == "2026-11-14" and a["time"] == "07:00" and a["subject"] == "公告本公司董事會決議配發 現金股利"
    assert m["6488"][0]["date"] == "2026-11-13" and m["6488"][0]["time"] == "16:30"
    old = [dict(a), {"date": "2026-01-01", "time": "09:00", "subject": "太舊"}]
    merged = analysts.merge_mops(old, m["2317"], _date(2026, 11, 15))
    assert len(merged) == 1


def test_sec_parse_and_title(monkeypatch):
    j = {"cik": "0001046179", "name": "TAIWAN SEMICONDUCTOR", "filings": {"recent": {
        "filingDate": ["2026-11-13", "2026-11-10", "2026-11-10", "2026-01-01"],
        "form": ["6-K", "4", "20-F", "6-K"],
        "accessionNumber": ["0001046179-26-000801", "x", "0001046179-26-000700", "y"],
        "primaryDocument": ["tsm-revenue.htm", "f4.xml", "tsm-20f.htm", "old.htm"],
        "primaryDocDescription": ["6-K", "FORM 4", "ANNUAL REPORT", "6-K"]}}}
    out = analysts.parse_sec(j, _date(2026, 11, 15))
    assert out["insider"] == 1 and [f["form"] for f in out["filings"]] == ["6-K", "20-F"]
    assert out["filings"][0]["link"] == "https://www.sec.gov/Archives/edgar/data/1046179/000104617926000801/tsm-revenue.htm"
    assert out["filings"][0]["title"] == "" and out["filings"][1]["title"] == "ANNUAL REPORT"
    html = ("<html><p>FORM 6-K</p><p>SECURITIES AND EXCHANGE COMMISSION</p><p>Taiwan Semiconductor Manufacturing Company Ltd.</p>"
            "<p><b>TSMC Reports October 2026 Revenue</b></p><p>Hsinchu, Taiwan ...</p></html>")
    monkeypatch.setattr(analysts, "_sec_get", lambda url: type("R", (), {"text": html})())
    assert analysts.sec_title("https://x") == "TSMC Reports October 2026 Revenue"
    assert out["filings"][0]["hint"] == "營收公告"
    assert analysts.sec_filings("2317", _date(2026, 11, 15)) is None


# ---------------------------------------------------------------- 借名登記（國巨）
def test_nominee_shown_but_not_counted(monkeypatch):
    from stockapp import broker
    monkeypatch.delenv("HOLDINGS", raising=False)
    hs = [holdings.Holding("2317", 1000, 200000, None, None),
          holdings.Holding("2327", 20, 18000, None, None, nominee=True)]
    pf = holdings.portfolio(hs, {"2317": 250, "2327": 374}, {"2317": "鴻海", "2327": "國巨"})
    by = {r["id"]: r for r in pf["rows"]}
    assert by["2327"]["nominee"] and by["2327"]["weight"] is None
    assert by["2317"]["weight"] == 100
    assert pf["total_value"] == 250000 and pf["total_pl_pct"] == 25
    assert pf["rows"][-1]["id"] == "2327"                   # 借名排最後
    pv = holdings.public_view(pf)
    assert [r["nominee"] for r in pv["rows"]] == [False, True]
    assert "借名登記" in holdings.summary_text(pf)
    # 永豐庫存同步：國巨預設就是借名，照樣列出但標記
    out, notes = broker.merge(hs[:1], {"2317": (1000.0, 200000.0), "2327": (20.0, 18000.0)},
                              set(), holdings.nominee_ids())
    by = {h.id: h for h in out}
    assert by["2327"].nominee and not by["2317"].nominee and not notes
    monkeypatch.setenv("HOLDINGS", "holdings:\n  - {id: '2327', shares: 20, cost: 1}\nnominee: ['1234']")
    assert holdings.nominee_ids() == {"2327", "1234"}
    assert holdings.load()[0].nominee
