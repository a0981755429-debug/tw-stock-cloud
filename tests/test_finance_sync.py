from datetime import date

import pandas as pd

from stockapp import data, finance_sync


def test_index_summary_drawdown_from_one_year_high():
    idx = pd.to_datetime(["2025-11-01", "2026-03-02", "2026-07-01", "2026-12-11"])
    s = pd.Series([30000.0, 25000.0, 28000.0, 23800.0], index=idx)
    out = data.index_summary(s, date(2026, 12, 11), "test")
    # 2025-11-01 超過一年，不算；一年內最高是 2026-07-01 的 28000
    assert out["high_1y"] == 28000.0
    assert out["high_date"] == "2026-07-01"
    assert out["close"] == 23800.0
    assert out["dd_pct"] == -15.0


def test_index_summary_empty():
    assert data.index_summary(None, date(2026, 12, 11)) is None
    assert data.index_summary(pd.Series(dtype=float), date(2026, 12, 11)) is None


def test_build_update_marks_nominee_and_rounds():
    rows = [{"id": "0056", "name": "元大高股息", "shares": 1700.0, "cost": 76543.6, "nominee": False},
            {"id": "9999", "name": "測試", "shares": 100.0, "cost": 1000.0, "nominee": True}]
    u = finance_sync.build_update(rows, "2026-12-11", "永豐")
    op = u["ops"][0]
    assert op["op"] == "sync" and op["path"] == "holdings" and op["key"] == "id"
    assert op["values"][0] == {"id": "0056", "name": "元大高股息", "shares": 1700, "cost": 76544, "syncAt": "2026-12-11"}
    assert op["values"][1]["kind"] == "借名"
    assert "2 檔" in u["summary"]


def test_push_skips_without_rows():
    assert finance_sync.push([], "2026-12-11", "永豐") is False


def test_source_and_time_metadata():
    op = finance_sync.build_update([{"id": "FAKE", "shares": 10, "cost": 100}], "2026-12-31", "永豐")["ops"][0]
    assert op["source"] == "永豐"
    assert op["asof"] == "2026-12-31"
    assert op["observedAt"]


def test_fallback_does_not_touch_inbox(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("should not inspect vault or run node")
    monkeypatch.setattr(finance_sync, "build_update", fail)
    assert finance_sync.push([{"id": "FAKE", "shares": 10, "cost": 100}], "2026-12-31", "HOLDINGS") is False


def test_invalid_broker_rows_do_not_touch_inbox(monkeypatch):
    for rows in ([{"id": "FAKE", "shares": -1, "cost": 100}], [{"id":"FAKE","cost":100}], [{"id":"FAKE","shares":float("nan"),"cost":100}]):
        assert finance_sync.push(rows, "2026-12-31", "永豐") is False


def test_valid_sync_keeps_previous_items(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace
    vault = tmp_path / "vault.json"
    vault.write_text(json.dumps({"pub": {"mock": True}}))
    monkeypatch.setattr(finance_sync, "VAULT", vault)
    monkeypatch.setattr(finance_sync, "INBOX", tmp_path / "inbox.json")
    monkeypatch.setattr(finance_sync.shutil, "which", lambda _: "node")
    def run(args, **kwargs):
        assert "--replace" not in args
        update = json.loads(__import__("pathlib").Path(args[3]).read_text())
        assert update["ops"][0]["source"] == "永豐"
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(finance_sync.subprocess, "run", run)
    assert finance_sync.push([{"id":"FAKE","shares":10,"cost":100}], "2026-12-31", "永豐") is True
