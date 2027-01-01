"""收盤提醒：回放 vs 手算、假日不誤發、斷線發異常、防洗版、資料解析。"""
from datetime import date, datetime

import pandas as pd
import pytest

from stockapp import config, eod_alerts as ea, guard, holdings, twse_openapi as tw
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
    st["dd"] = -5.0         # 加權指數距一年高點（預設沒到③門檻）
    st["guard"] = guard.Guard()
    monkeypatch.setattr(ea, "fetch_index", lambda d: _idx(d, st["dd"]))
    monkeypatch.setattr(guard, "load", lambda *a: st["guard"])
    kw = {"state_path": tmp_path / "s.json", "holiday_path": tmp_path / "h.json"}
    st["run"] = lambda now, **k: ea.run(now, **kw, **k)
    st["state"] = lambda: ea.load_json(tmp_path / "s.json")
    return st


def _idx(d, dd):
    hi = 50000.0
    return {"close": round(hi * (1 + dd / 100), 2), "date": d.isoformat(), "high_1y": hi,
            "high_date": "2026-10-06", "dd_pct": dd, "src": "test"}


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


def test_send_retries_telegram_once(monkeypatch):
    from stockapp import notify
    calls = []
    monkeypatch.setattr(notify, "telegram", lambda t: calls.append(t) or len(calls) == 2)
    monkeypatch.setattr(ea._time, "sleep", lambda s: None)
    assert ea.send("hi") and len(calls) == 2


# ------------------------------------------------------------ ③加碼（加權指數）
G = guard.Guard(configured=True, asof="2027-01", reserve=30000, loan3_limit=1000000, loan3_used=800000)


def test_loan3_first_hit_then_only_deeper_bands():
    d, st, sent = date(2026, 12, 28), {}, []
    for dd in [-12, -16, -18, -19.9, -21, -17, -24, -26]:
        c, st, err = ea.loan3_check(_idx(d, dd), d, G, st)
        assert err is None
        sent.append(c is not None)
    # 16% 第一次到門檻；21% 進下一級；24% 還在同一級；26% 再下一級
    assert sent == [False, True, False, False, True, False, False, True]
    assert st["band"] == 2 and "30000" not in str(st) and "reserve" not in st   # 狀態不存金額


def test_loan3_rearms_only_below_reset_line():
    d = date(2026, 12, 28)
    _, st, _ = ea.loan3_check(_idx(d, -16), d, G, {})
    c, st, _ = ea.loan3_check(_idx(d, -11), d, G, st)          # 10%~15%：不重置、不通知
    assert c is None and st.get("band") == 0
    c, st, _ = ea.loan3_check(_idx(d, -16), d, G, st)
    assert c is None
    _, st, _ = ea.loan3_check(_idx(d, -9), d, G, st)           # 回到 10% 以內：重置
    assert st == {}
    c, st, _ = ea.loan3_check(_idx(d, -16), d, G, st)
    assert c is not None


def test_loan3_new_secret_numbers_notify_again():
    d = date(2026, 12, 28)
    c, st, _ = ea.loan3_check(_idx(d, -24), d, G, {})
    assert "預備金還沒到門檻，照規則先不動用③" in c.text
    g2 = guard.Guard(configured=True, asof="2027-03", reserve=120000, loan3_limit=1000000, loan3_used=800000)
    c, st, _ = ea.loan3_check(_idx(d, -24), d, g2, st)
    assert c is not None and "三項都過：這次最多動用③ 50,000，只買 ETF" in c.text
    assert "③剩 200,000，保留 50,000 後可用 150,000" in c.text and "2027-03 的數字" in c.text


def test_loan3_message_without_secret_and_no_room():
    d = date(2026, 12, 28)
    c, _, _ = ea.loan3_check(_idx(d, -24), d, guard.Guard(), {})
    assert "跌 24.0%，到達③加碼門檻 15%" in c.text and "沒設定（FINANCE_GUARD）" in c.text
    tight = guard.Guard(configured=True, reserve=150000, loan3_limit=1000000, loan3_used=980000)
    c, _, _ = ea.loan3_check(_idx(d, -24), d, tight, {})
    assert "可用 0" in c.text and "③沒有可用額度，照規則先不動用③" in c.text
    near = guard.Guard(configured=True, reserve=150000, loan3_limit=1000000, loan3_used=920000)
    c, _, _ = ea.loan3_check(_idx(d, -24), d, near, {})
    assert "這次最多動用③ 30,000" in c.text          # 可用 30,000 < 每次上限 50,000


def test_loan3_stale_or_missing_index_is_an_anomaly():
    d = date(2026, 12, 28)
    c, st, err = ea.loan3_check(_idx(date(2026, 12, 24), -24), d, G, {"band": 1})
    assert c is None and st == {"band": 1} and "③加碼沒檢查" in err
    assert ea.loan3_check(None, d, G, {})[2]


def test_loan3_pushed_with_eod_message_once(env):
    d = date(2026, 12, 28)
    env["closes"] = _close(250, 0, d)
    env["dd"] = -24.0
    env["guard"] = G
    code, msg = env["run"](datetime(2026, 12, 28, 18, 0, tzinfo=TPE))
    assert code == 0 and msg.index("【③加碼】") < msg.index("只是提醒")
    assert env["state"]()["loan3"]["band"] == 1
    env["closes"] = _close(251, 1, date(2026, 12, 29))
    env["dd"] = -23.5
    env["run"](datetime(2026, 12, 29, 18, 0, tzinfo=TPE))   # 隔天還在同一級：不再推③
    assert len(env["sent"]) == 2 and "③加碼" not in env["sent"][1]


# ------------------------------------------------------------ 個股跌破價（FINANCE_GUARD stop_below）
def test_stop_below_fires_once_strictly_below():
    cfg = {"above": None, "below": 228, "change_pct": None, "drawdown_pct": None, "drawdown_days": 60, "add_on": None}
    off, fired = {}, []
    for day, px in enumerate([207, 200, 199.5, 198, 201, 199]):
        hits = ea.step("2317", ea.conditions(_day(px), cfg, None, 200), off, str(day))
        fired.append([h.key for h in hits if h.key == "P:below"])
    assert fired == [[], [], ["P:below"], [], [], ["P:below"]]
    c = [x for x in ea.conditions(_day(199.5), cfg, None, 200) if x.key == "P:below"][0]
    assert "跌破你在個股規則設的 200" in c.text and c.section == "到價"


def test_stop_below_in_eod_run_and_extra_ids_checked(env):
    d = date(2026, 12, 28)
    env["closes"] = {**_close(199, -2, d), "1234": tw.Close("1234", "測試", 90, 0, d, "證交所")}
    env["guard"] = guard.Guard(configured=True, stop_below={"2317": 200, "1234": 100})
    code, msg = env["run"](datetime(2026, 12, 28, 18, 0, tzinfo=TPE))
    assert "2317 鴻海 收 199，跌破你在個股規則設的 200" in msg and "1234 測試 收 90，跌破" in msg


def test_guard_secret_parsing(monkeypatch, tmp_path):
    monkeypatch.setenv("FINANCE_GUARD", "asof: 2027-01\nreserve: '30,000'\nloan3_limit: 1000000\n"
                                        "loan3_used: 800000\neach: 40000\nstop_below:\n  '1234': 100\n"
                                        "max_weight:\n  '1234': 30\n")
    g = guard.load(tmp_path / "none.yml")
    assert g.configured and g.reserve == 30000 and g.each == 40000 and g.keep == 50000 and g.index_dd == 15
    assert g.room == 150000 and g.stop_below == {"1234": 100.0} and g.max_weight == {"1234": 30.0}
    monkeypatch.setenv("FINANCE_GUARD", "- not a dict")
    assert guard.load(tmp_path / "none.yml").configured is False
    monkeypatch.delenv("FINANCE_GUARD")
    assert guard.load(tmp_path / "none.yml") == guard.Guard()


# ------------------------------------------------------------ 個股占比上限（FINANCE_GUARD max_weight）
ROWS = [{"id": "2317", "name": "鴻海", "price": 200.0, "weight": 30.0, "nominee": False},
        {"id": "00878", "name": "國泰永續高股息", "price": 20.0, "weight": 70.0, "nominee": False},
        {"id": "2327", "name": "國巨", "price": 600.0, "weight": None, "nominee": True}]


def test_weights_repriced_to_today_and_skip_nominee():
    w = ea.weights_today(ROWS, {"2317": 180.0, "00878": 20.0, "2327": 700.0})
    assert set(w) == {"2317", "00878"}
    assert w["2317"] == pytest.approx(27 / 97 * 100)          # 30×0.9 ÷ (27+70)
    assert ea.weights_today(ROWS, {})["2317"] == pytest.approx(30)   # 沒有當天價：照原占比
    hs = [holdings.Holding("2317", 1000, 1, None, None), holdings.Holding("00878", 9000, 1, None, None),
          holdings.Holding("2327", 1000, 1, None, None, nominee=True)]
    w = ea.weights_from_holdings(hs, {"2317": 200.0, "00878": 20.0, "2327": 600.0})
    assert w == {"2317": pytest.approx(200000 / 380000 * 100), "00878": pytest.approx(180000 / 380000 * 100)}


def test_max_weight_fires_once_until_back_under_limit():
    off, fired = {}, []
    for day, w in enumerate([19, 21, 22, 20, 21, 24]):
        c = ea.weight_conds({"2317": w}, {"2317": 20}, {"2317": "鴻海"})["2317"]
        fired.append(bool(ea.step("2317", [c], off, str(day))))
    assert fired == [False, True, False, False, True, False]    # 剛好 20% 不算超過，回到 20% 以下才重新啟用
    c = ea.weight_conds({"2317": 29.34}, {"2317": 20}, {"2317": "鴻海"})["2317"]
    assert c.text.startswith("⚖️ 2317 鴻海 占股票 29.3%，超過你在個股規則設的上限 20%")


def test_max_weight_in_eod_run(env, monkeypatch):
    d = date(2026, 12, 28)
    env["closes"] = {**_close(200, 0, d), "00878": tw.Close("00878", "國泰永續高股息", 20, 0, d, "證交所")}
    env["guard"] = guard.Guard(configured=True, max_weight={"2317": 20})
    monkeypatch.setattr(ea, "load_json", lambda p: {"portfolio": {"rows": ROWS}} if p.name == "data.json"
                        else ea.json.loads(p.read_text()) if p.exists() else {})
    code, msg = env["run"](datetime(2026, 12, 28, 18, 0, tzinfo=TPE))
    assert "【占比】\n⚖️ 2317 鴻海 占股票 30.0%" in msg
    assert "2317:P:maxw" in env["state"]()["off"]
    env["closes"] = {**_close(201, 1, date(2026, 12, 29)),
                     "00878": tw.Close("00878", "國泰永續高股息", 20, 0, date(2026, 12, 29), "證交所")}
    code, msg = env["run"](datetime(2026, 12, 29, 18, 0, tzinfo=TPE))
    assert "【占比】" not in msg                                   # 還是超過：不重複推


def test_max_weight_without_portfolio_is_an_anomaly(env, monkeypatch):
    d = date(2026, 12, 28)
    env["closes"] = _close(200, 0, d)
    env["guard"] = guard.Guard(configured=True, max_weight={"2317": 20})
    monkeypatch.setattr(ea, "load_json", lambda p: {} if p.name == "data.json"
                        else ea.json.loads(p.read_text()) if p.exists() else {})
    code, msg = env["run"](datetime(2026, 12, 28, 18, 0, tzinfo=TPE))
    assert "持股占比抓不到，個股占比上限沒檢查" in msg
