"""收盤提醒：回放 vs 手算、假日不誤發、斷線發異常、防洗版、資料解析、LINE 推播。"""
from datetime import date, datetime

import pandas as pd
import pytest

from stockapp import config, eod_alerts as ea, holdings, line, twse_openapi as tw
from stockapp.replay import replay, series_from_data

TPE = ea.TPE


# ------------------------------------------------------------ 60 個交易日回放 = 手算
def _hand(series, s, defaults, days=60):
    """不用 eod_alerts 的任何函式，直接照規則一天一天算（獨立的對照組）。"""
    sr = series[s.id]
    c = pd.Series(sr["closes"], index=sr["dates"])
    chg = c.pct_change() * 100
    above, below = s.above, s.below
    chg_thr = s.change_pct if s.change_pct is not None else defaults.get("change_pct", 5)
    dd_thr = s.drawdown_pct if s.drawdown_pct is not None else defaults.get("drawdown_pct", 10)
    n = s.drawdown_days or int(defaults.get("drawdown_days") or 60)
    hi = c.rolling(n).max()
    yld = (sr["ttm_dps"] / c * 100) if (s.yield_above and sr.get("ttm_dps")) else None
    rules = {
        "above": (c >= above) if above is not None else None,
        "below": (c <= below) if below is not None else None,
        "chg_up": (chg >= chg_thr) if chg_thr else None,
        "chg_dn": (chg <= -chg_thr) if chg_thr else None,
        "dd": ((1 - c / hi) * 100 >= dd_thr).where(hi.notna()) if dd_thr else None,
        "add": (yld >= s.yield_above) if yld is not None else None,
    }
    out = set()
    start = max(1, len(c) - days)
    for key, cond in rules.items():
        if cond is None:
            continue
        armed = True
        for i in range(start, len(c)):
            v = cond.iloc[i]
            if pd.isna(v):
                continue
            if v and armed:
                out.add((c.index[i], s.id, key))
                armed = False
            elif not v:
                armed = True
    return out


def test_replay_60_days_matches_hand_calculation():
    series = series_from_data()
    settings = config.load()
    got = {(r["date"], r["id"], r["rule"]) for r in replay(series, settings, 60)}
    want = set()
    for s in settings.stocks:
        if s.id in series and s.add_on is None:
            want |= _hand(series, s, settings.alert_defaults)
    assert got == want
    assert len({d for d, _, _ in got}) > 0


# ------------------------------------------------------------ 防洗版
def _day(close, prev=None, hist=None, sid="2317"):
    hist = hist or [close]
    return ea.DayData(sid, "鴻海", close, None if prev is None else (close / prev - 1) * 100,
                      hist, [f"2026-12-{i + 1:02d}" for i in range(len(hist))])


def test_no_repeat_until_back_outside_range():
    cfg = {"above": 258, "below": None, "change_pct": None, "drawdown_pct": None, "drawdown_days": 60, "add_on": None}
    off, fired = {}, []
    for day, px in enumerate([250, 259, 262, 257, 260]):
        fired.append(bool(ea.step("2317", ea.conditions(_day(px), cfg), off, str(day))))
    assert fired == [False, True, False, False, True]


def test_change_up_and_down_are_separate():
    cfg = ea.effective(config.Stock(id="2330"), {"change_pct": 5, "drawdown_pct": 0})
    off = {}
    assert [h.key for h in ea.step("2330", ea.conditions(_day(106, 100), cfg), off, "1")] == ["chg_up"]
    assert [h.key for h in ea.step("2330", ea.conditions(_day(100, 106), cfg), off, "2")] == ["chg_dn"]


def test_zero_disables_default():
    cfg = ea.effective(config.Stock(id="2330", change_pct=0, drawdown_pct=0), {"change_pct": 5, "drawdown_pct": 10})
    assert cfg["change_pct"] is None and cfg["drawdown_pct"] is None


def test_add_on_all_conditions_required():
    hist = [100.0] * 59 + [85.0]
    d = _day(85, 90, hist)
    c = ea.add_on_cond(d, {"drawdown_pct": 10, "below": 90}, 60, None)
    assert c.active is True and "回落 15.0%" in c.text
    assert ea.add_on_cond(d, {"drawdown_pct": 10, "below": 80}, 60, None).active is False
    h = holdings.Holding("2317", 1000, 100000, None, None)
    assert ea.add_on_cond(d, {"below_cost_pct": 10}, 60, h).active is True
    assert ea.add_on_cond(d, {"what": 1}, 60, None).active is None


# ------------------------------------------------------------ 除權息還原
def test_ex_dividend_day_is_not_a_drawdown():
    idx = pd.bdate_range("2026-09-01", periods=60)
    hist = pd.Series([30.0] * 60, index=idx)            # 前一天收 30，還沒還原
    day = (idx[-1] + pd.offsets.BDay(1)).date()
    c = tw.Close("00878", "國泰永續高股息", 28.8, -0.2, day, "證交所")   # 配 1 元：參考價 29、收 28.8
    closes, dates = ea.with_history(c, hist, day)
    assert closes[-2] == pytest.approx(29.0) and closes[-1] == 28.8
    dd = ea.drawdown(ea.DayData("00878", "", 28.8, c.change_pct, closes, dates), 60)
    assert dd[0] == pytest.approx((1 - 28.8 / 29) * 100)   # 只算真正跌的 0.69%，不是 4%
    assert round(c.change_pct, 2) == -0.69


# ------------------------------------------------------------ OpenAPI 解析
def test_parse_twse_and_tpex_rows():
    twse = [{"Date": "1151228", "Code": "2330", "Name": "台積電", "ClosingPrice": "1,050.00", "Change": "-10.0000"},
            {"Date": "1151228", "Code": "9999", "Name": "沒成交", "ClosingPrice": "", "Change": ""}]
    tpex = [{"Date": "115/12/28", "SecuritiesCompanyCode": "1815", "CompanyName": "富喬", "Close": "88.60", "Change": "+1.20"}]
    a = tw.parse_rows(twse, "證交所")
    b = tw.parse_rows(tpex, "櫃買中心")
    assert a["2330"].close == 1050 and a["2330"].date == date(2026, 12, 28) and "9999" not in a
    assert round(a["2330"].change_pct, 3) == round(-10 / 1060 * 100, 3)
    assert b["1815"].change == 1.2 and b["1815"].date == date(2026, 12, 28)


def test_holiday_list_keeps_trading_days_out(monkeypatch):
    monkeypatch.setattr(tw, "_get_json", lambda url: [
        {"Name": "中華民國開國紀念日", "Date": "1160101"},
        {"Name": "農曆春節前最後交易日", "Date": "1160204"},
        {"Name": "市場無交易，僅辦理結算交割作業", "Date": "1160205"}])
    h = tw.holidays()
    assert date(2027, 1, 1) in h and date(2027, 2, 5) in h and date(2027, 2, 4) not in h


# ------------------------------------------------------------ 主流程：假日、斷線、正常
@pytest.fixture
def env(monkeypatch, tmp_path):
    st = {"sent": [], "fetch": 0}
    settings = config.Settings(stocks=[config.Stock(id="2317", above=258)],
                               alert_defaults={"change_pct": 5, "drawdown_pct": 0})
    monkeypatch.setattr(config, "load", lambda *a: settings)
    monkeypatch.setattr(holdings, "load", lambda *a: [])
    monkeypatch.setattr(tw, "holidays", lambda: {date(2026, 12, 25): "行憲紀念日"})
    monkeypatch.setattr(ea, "send", lambda m: st["sent"].append(m) or True)
    st["closes"] = {}
    st["mis"] = {}

    def fc():
        st["fetch"] += 1
        if isinstance(st["closes"], Exception):
            raise st["closes"]
        return st["closes"], []
    monkeypatch.setattr(ea, "fetch_closes", fc)
    monkeypatch.setattr(ea, "fetch_mis", lambda pairs: st["mis"])
    kw = {"state_path": tmp_path / "s.json", "holiday_path": tmp_path / "h.json"}
    st["run"] = lambda now, **k: ea.run(now, **kw, **k)
    st["state"] = lambda: ea.load_json(tmp_path / "s.json")
    return st


def _close(px, chg, d):
    return {"2317": tw.Close("2317", "鴻海", px, chg, d, "證交所")}


def _mis_idx(d):
    from stockapp import data
    return {"t00": data.Quote("t00", "發行量加權股價指數", 23000, 22900, None, None, None, None, "13:30:00",
                              d.strftime("%Y%m%d"), True)}


def test_normal_day_sends_one_merged_message_once(env):
    d = date(2026, 12, 28)
    env["closes"] = _close(260, 14, d)        # 到價 + 漲 5.69%
    code, msg = env["run"](datetime(2026, 12, 28, 18, 0, tzinfo=TPE))
    assert code == 0 and len(env["sent"]) == 1
    assert "【到價】" in msg and "【單日漲跌】" in msg and "12/28（一）" in msg
    env["run"](datetime(2026, 12, 28, 19, 30, tzinfo=TPE))   # 備援排程
    assert len(env["sent"]) == 1


def test_holiday_does_not_send(env):
    # 12/25 行憲紀念日：目標日是 12/24，已處理過 → 什麼都不抓、不發
    env["closes"] = _close(250, 0, date(2026, 12, 24))
    env["run"](datetime(2026, 12, 24, 18, 0, tzinfo=TPE))
    n = len(env["sent"])
    env["run"](datetime(2026, 12, 25, 18, 0, tzinfo=TPE))
    env["run"](datetime(2026, 12, 26, 10, 0, tzinfo=TPE))     # 週六
    env["run"](datetime(2026, 12, 27, 18, 0, tzinfo=TPE))     # 週日
    assert len(env["sent"]) == n == 1


def test_unlisted_closure_detected_by_index_date(env, monkeypatch):
    # 休市日表沒列（例如颱風假）：OpenAPI 跟 mis 指數都停在前一天 → 不發
    monkeypatch.setattr(tw, "holidays", lambda: {})
    env["closes"] = _close(250, 0, date(2027, 7, 8))
    env["mis"] = _mis_idx(date(2027, 7, 8))
    code, msg = env["run"](datetime(2027, 7, 9, 18, 0, tzinfo=TPE))
    assert code == 0 and msg is None and env["sent"] == []
    assert env["state"]()["last_done"] == "2027-07-09"


def test_disconnect_sends_anomaly_once(env):
    env["closes"] = ConnectionError("boom")
    env["mis"] = {}
    code, msg = env["run"](datetime(2026, 12, 28, 18, 0, tzinfo=TPE))
    assert len(env["sent"]) == 1 and "沒有抓到收盤資料" in env["sent"][0] and "mis 也連不上" in env["sent"][0]
    env["run"](datetime(2026, 12, 28, 19, 30, tzinfo=TPE))
    assert len(env["sent"]) == 1                      # 異常同一天只發一次
    env["closes"] = _close(250, 0, date(2026, 12, 28))   # 之後恢復 → 照常發提醒
    env["run"](datetime(2026, 12, 28, 21, 0, tzinfo=TPE))
    assert len(env["sent"]) == 2 and "今天沒有觸發" in env["sent"][1]


def test_waits_before_cutoff_when_not_updated(env):
    env["closes"] = _close(250, 0, date(2026, 12, 24))   # 還是上一個交易日的資料
    code, msg = env["run"](datetime(2026, 12, 28, 16, 0, tzinfo=TPE))
    assert msg is None and env["sent"] == []


def test_falls_back_to_mis_after_cutoff(env):
    from stockapp import data
    d = date(2026, 12, 28)
    env["closes"] = _close(250, 0, date(2026, 12, 24))
    env["mis"] = {**_mis_idx(d), "2317": data.Quote("2317", "鴻海", 259, 250, None, None, None, None,
                                                    "13:30:00", "20261228", True)}
    code, msg = env["run"](datetime(2026, 12, 28, 18, 0, tzinfo=TPE))
    assert "改用證交所即時報價系統" in msg and "【到價】" in msg


def test_before_market_close_checks_previous_day(env):
    hol = {date(2026, 12, 25)}
    assert ea.target_day(datetime(2026, 12, 28, 10, 0, tzinfo=TPE), hol) == date(2026, 12, 24)
    assert ea.target_day(datetime(2026, 12, 28, 15, 0, tzinfo=TPE), hol) == date(2026, 12, 28)


# ------------------------------------------------------------ LINE
def test_line_push(monkeypatch):
    calls = []

    class R:
        def __init__(self, code):
            self.status_code, self.text = code, ""
    codes = iter([500, 409])
    monkeypatch.setattr(line.requests, "post", lambda url, json, headers, timeout: calls.append((headers, json)) or R(next(codes)))
    monkeypatch.setattr(line.time, "sleep", lambda s: None)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "t")
    monkeypatch.setenv("LINE_USER_ID", "U1")
    assert line.push("x" * 6000)
    assert calls[0][0]["X-Line-Retry-Key"] == calls[1][0]["X-Line-Retry-Key"]   # 重試不會變兩則
    assert len(calls[0][1]["messages"][0]["text"]) <= 5000 and calls[0][1]["to"] == "U1"
    monkeypatch.delenv("LINE_USER_ID")
    assert not line.configured()
