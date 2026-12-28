"""讀 watchlist.yml（自選股 + 價格提醒），可直接在 GitHub 網頁 / 手機上編輯。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WATCHLIST = ROOT / "watchlist.yml"
STATE = ROOT / "state" / "alerts_sent.json"
DOCS = ROOT / "docs"


@dataclass
class Stock:
    id: str
    note: str = ""
    above: float | None = None      # 漲到（含）這個價格就通知
    below: float | None = None      # 跌到（含）這個價格就通知
    change_pct: float | None = None  # 當日漲跌幅絕對值超過 N% 就通知
    yield_above: float | None = None  # ETF：殖利率（近一年配息 ÷ 現價）高於 N% 就通知（可考慮加碼）
    next_ex: str = ""                 # ETF：下次除息日（手動填，例如 2026-11-17）
    next_dps: float | None = None     # ETF：下次每股配息（手動填）
    # ---- 以下只給「收盤提醒」（stockapp.eod_alerts，Telegram）用；沒填 = 套用 alert_defaults，填 0 = 這檔關閉
    drawdown_pct: float | None = None   # 收盤價（還原除權息）比近 N 日高點回落超過 N% 就通知
    drawdown_days: int | None = None    # 高點回落看幾個交易日，預設 60
    add_on: dict | None = None          # 逢低加碼條件（全部符合才通知），格式見 watchlist.yml 說明


@dataclass
class Settings:
    stocks: list[Stock] = field(default_factory=list)
    signal_notify: bool = True      # 盤後是否推播「今天出現的買賣訊號」
    analyst_extra: list[str] = field(default_factory=list)  # 不設提醒、只想在「分析師觀點」看的股票
    alert_defaults: dict = field(default_factory=dict)      # 收盤提醒預設值（每檔都套用，個股可覆寫）
    alert_daily_summary: bool = True   # 收盤提醒：沒有觸發也發一則「今日無提醒」，沒收到 = 系統有問題


def _num(v):
    if v in (None, ""):
        return None
    return float(v)


def load(path: Path = WATCHLIST) -> Settings:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    stocks = []
    seen = set()
    for item in raw.get("stocks") or []:
        if isinstance(item, (str, int)):
            item = {"id": item}
        sid = str(item.get("id", "")).strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        alert = item.get("alert") or {}
        stocks.append(Stock(
            id=sid,
            note=str(item.get("note") or ""),
            above=_num(alert.get("above")),
            below=_num(alert.get("below")),
            change_pct=_num(alert.get("change_pct")),
            yield_above=_num(alert.get("yield_above")),
            next_ex=str(item.get("next_ex") or ""),
            next_dps=_num(item.get("next_dps")),
            drawdown_pct=_num(alert.get("drawdown_pct")),
            drawdown_days=int(_num(alert.get("drawdown_days"))) if _num(alert.get("drawdown_days")) else None,
            add_on={k: _num(v) for k, v in (alert.get("add_on") or {}).items()} or None,
        ))
    extra = [str(x).strip() for x in raw.get("analyst_extra") or [] if str(x).strip()]
    defaults = {k: _num(v) for k, v in (raw.get("alert_defaults") or {}).items()}
    return Settings(stocks=stocks, signal_notify=bool(raw.get("signal_notify", True)), analyst_extra=extra,
                    alert_defaults=defaults, alert_daily_summary=bool(raw.get("alert_daily_summary", True)))


def load_state(path: Path = STATE) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state: dict, path: Path = STATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
