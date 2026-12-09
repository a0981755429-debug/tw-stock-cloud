from datetime import date

from stockapp import income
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
    rep = income.build(hs, ev, {"00878": "國泰永續高股息"}, TODAY)
    assert all(r["id"] != "2327" for r in rep["rows"])
    assert rep["by_month"]["2026-12"] == 3600     # 0.40 × 9000
    assert rep["total"] == sum(rep["by_month"].values())


def test_missing_pay_date_assumes_lag():
    p = income.project([{"ex": "2026-12-20", "dps": 1.0, "pay": None}], TODAY)
    assert p[0]["pay"] == "2027-01-14"


def test_message_shows_target_gap():
    hs = [H("00878", 9000)]
    rep = income.build(hs, {"00878": EV_00878}, {"00878": "國泰永續高股息"}, TODAY)
    msg = income.message(rep, TODAY, target=10_000)
    assert "12/15 入帳" in msg and "月領目標 10,000" in msg and "還差每月" in msg
    assert "國巨" in msg   # 註明借名不列入
