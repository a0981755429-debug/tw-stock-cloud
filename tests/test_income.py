from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from stockapp import data as _data, income
from stockapp.holdings import Holding


def H(sid, shares, nominee=False):
    return Holding(id=sid, shares=shares, cost=1.0, stop_loss=None, take_profit=None, nominee=nominee)


TODAY = date(2026, 12, 9)
EV_00878 = [  # 季配：去年 2、5、8、11 月除息
    {"ex": "2026-02-24", "dps": 0.47, "pay": "2026-03-20"},
    {"ex": "2026-05-19", "dps": 0.50, "pay": "2026-06-13"},
    {"ex": "2026-08-18", "dps": 0.40, "pay": "2026-09-12"},
    {"ex": "2026-11-18", "dps": 0.40, "pay": "2026-12-15"},   # 已除息、還沒入帳
    {"ex": "2027-02-23", "dps": 0.42, "pay": "2027-03-19"},   # 已公告
]


def test_project_uses_announced_and_estimates_rest():
    p = income.project(EV_00878, TODAY)
    exs = [(r["ex"], r["est"]) for r in p]
    assert ("2026-11-18", False) in exs          # 12/15 入帳仍算
    assert ("2027-02-23", False) in exs          # 已公告的不重複推估 2027-02-24
    assert not any(r["ex"] == "2027-02-24" for r in p)
    assert ("2027-05-19", True) in exs and ("2027-08-18", True) in exs
    assert all(r["ex"] > "2026-11-17" for r in p)


def test_build_skips_nominee_and_sums_by_pay_month():
    hs = [H("00878", 9000), H("2327", 1000, nominee=True)]
    ev = {"00878": EV_00878, "2327": [{"ex": "2027-01-10", "dps": 5.0, "pay": None}]}
    rep = income.build(hs, ev, {"00878": "國泰永續高股息"}, TODAY,
                       entitlements={"00878": {"2026-11-18": 9000}})
    assert all(r["id"] != "2327" for r in rep["rows"])
    assert rep["pending_month_known"] == 3600     # 0.40 × 9000
    assert "2026-12" not in rep["by_month"]
    assert rep["total"] == sum(rep["by_month"].values())


def test_missing_pay_date_assumes_lag():
    p = income.project([{"ex": "2026-12-20", "dps": 1.0, "pay": None}], TODAY)
    assert p[0]["pay"] == "2027-01-14" and p[0]["pay_est"]
    assert not p[0]["est"]


def test_message_shows_target_gap():
    hs = [H("00878", 9000)]
    rep = income.build(hs, {"00878": EV_00878}, {"00878": "國泰永續高股息"}, TODAY,
                       entitlements={"00878": {"2026-11-18": 9000}})
    msg = income.message(rep, TODAY, target=10_000)
    assert "12/15 預定發放" in msg and "月領目標 10,000" in msg and "還差每月" in msg
    assert "國巨" in msg   # 註明借名不列入


_REAL_FINMIND = _data.finmind   # conftest 會把 finmind 換成空表；這個測試要測真正的重試邏輯

EX = "2026-12-08"
PAY = "2026-12-23"
SID = "9999"
EVENTS = {SID: [{"ex": EX, "pay": PAY, "dps": 1.0}]}


def test_buy_after_ex_date_does_not_create_entitlement():
    rep = income.build([H(SID, 100)], EVENTS, {}, TODAY, entitlements={SID: {EX: 0}})
    assert not any(r["pending"] for r in rep["rows"])
    assert not rep["pending_month_partial"]


def test_uses_historical_count_instead_of_larger_current_position():
    rep = income.build([H(SID, 200)], EVENTS, {}, TODAY, entitlements={SID: {EX: 100}})
    assert rep["rows"][0]["amount"] == rep["pending_month_known"] == 100
    assert rep["total"] == 0    # 待發款項不混入目前持股預估


def test_sold_out_position_keeps_pending_payment_only():
    events = {SID: [*EVENTS[SID], {"ex": "2027-02-01", "pay": "2027-02-28", "dps": 2.0}]}
    rep = income.build([], events, {}, TODAY, entitlements={SID: {EX: 100}})
    assert [(r["pending"], r["amount"]) for r in rep["rows"]] == [(True, 100)]
    assert rep["by_month"] == {}


def test_missing_history_keeps_date_but_not_a_zero_amount():
    rep = income.build([H(SID, 100)], EVENTS, {}, TODAY)
    msg = income.message(rep, TODAY)
    assert rep["rows"][0]["amount"] is None and rep["pending_month_partial"]
    assert "12/23 預定發放" in msg and "股數待核對" in msg and "合計未完整" in msg


def test_estimated_payment_date_not_used_as_reconciled_month_cash():
    events = {SID: [{"ex": "2026-12-01", "pay": None, "dps": 2.0}]}
    rep = income.build([H(SID, 100)], events, {}, TODAY, entitlements={SID: {"2026-12-01": 100}})
    assert rep["rows"][0]["amount"] == 200 and rep["pending_month_known"] == 0
    assert rep["pending_month_partial"] and "12/26 估計發放" in income.message(rep, TODAY)


def test_ex_date_today_is_pending_and_payment_date_today_is_visible():
    events = {SID: [{"ex": "2026-11-20", "pay": TODAY.isoformat(), "dps": 1.0},
                    {"ex": TODAY.isoformat(), "pay": "2027-01-05", "dps": 2.0}]}
    rep = income.build([H(SID, 100)], events, {}, TODAY)
    pending = [r for r in rep["rows"] if r["pending"]]
    assert len(pending) == 2 and all(r["amount"] is None for r in pending)
    assert "12/09 預定發放" in income.message(rep, TODAY)


def test_fetch_failure_is_not_true_empty_and_hides_target_rate():
    hs = [H(SID, 100)]
    failed = income.message(income.build(hs, {}, {}, TODAY, fetch_failed={SID}), TODAY)
    empty = income.message(income.build(hs, {SID: []}, {}, TODAY), TODAY)
    assert "不視為零配息" in failed and "暫不計達成率" in failed
    assert "預估領息 0 元" not in failed
    assert "資料不完整" not in empty


def test_entitlement_parser_does_not_coerce_missing_or_invalid_values():
    assert income._entitlements('{"9999":{"2026-12-08":0}}') == {SID: {EX: 0}}
    for raw in ['[]', '{"9999":{"2026-12-08":true}}', '{"9999":{"2026-12-08":-1}}',
                '{"9999":{"2026-02-30":100}}', '{"9999":{"2026-12-08":null}}']:
        try:
            income._entitlements(raw)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid entitlement was accepted")


def test_strict_finmind_distinguishes_source_failure_from_empty_success(monkeypatch):
    data = income.data
    monkeypatch.setattr(data, "finmind", _REAL_FINMIND)
    response = SimpleNamespace(status_code=429, json=lambda: {"msg": "rate limit"})
    with patch.object(data.requests, "get", return_value=response) as get, patch.object(data.time, "sleep"):
        try:
            data.finmind("TaiwanStockDividend", SID, strict=True)
        except RuntimeError:
            pass
        else:
            raise AssertionError("source failure silently became empty")
        assert get.call_count == 3
    response = SimpleNamespace(status_code=200, json=lambda: {"status": 200, "data": []})
    with patch.object(data.requests, "get", return_value=response):
        assert data.dividend_events(SID, strict=True) == []


def test_cli_reads_history_only_ticker_without_sending_telegram():
    with patch.dict(income.os.environ, {"DIVIDEND_ENTITLEMENTS": '{"9999":{"2026-12-08":100},"2327":{"2026-12-08":100}}'}, clear=True), \
         patch.object(income.holdings, "load", return_value=[]), \
         patch.object(income.broker, "sync", return_value=([], [])), \
         patch.object(income.data, "stock_info", return_value={}), \
         patch.object(income.data, "dividend_events", return_value=EVENTS[SID]) as fetch, \
         patch.object(income.notify, "telegram") as telegram:
        assert income.main(["--no-push"]) == 0
        fetch.assert_called_once_with(SID, strict=True)
        telegram.assert_not_called()
