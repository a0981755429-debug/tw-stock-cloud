"""③加碼推播、個股跌破價與占比上限用的私人設定（GitHub Secret「FINANCE_GUARD」）。

財務規劃台的資料整份加密，GitHub Actions 解不開，所以收盤提醒要用的個人數字另外放一個 Secret，
內容是 YAML（金額只在 Secret 和 Telegram 私訊裡，不進公開程式、公開網頁或 Actions log）。
下面的數字都是範例，請填你自己的：

    asof: 2027-01          # 這份數字是哪個月的（訊息會註明，提醒你更新）
    reserve: 30000         # 預備金目前金額
    loan3_limit: 1000000   # ③額度
    loan3_used: 800000     # ③已動用
    # 下面四項是③加碼規則，沒填就用財務平台「設定」的預設值
    index_dd: 15           # 加權指數距一年高點跌超過幾 %
    each: 50000            # 每次最多
    keep: 50000            # ③至少保留
    reserve_min: 100000    # 預備金先到
    stop_below:            # 個股跌破價（財務平台「個股規則」的跌破價），收盤低於就提醒
      "1234": 100
    max_weight:            # 個股占股票比重上限 %（財務平台「個股規則」的占比上限），超過就提醒
      "1234": 30

沒設這個 Secret 也會照常推播指數條件，只是預備金和③額度改寫「沒設定，請開財務平台看」。
本機測試可以放在 repo 根目錄的 finance_guard.yml（已加進 .gitignore）。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

log = logging.getLogger(__name__)
LOCAL = Path(__file__).resolve().parent.parent / "finance_guard.yml"

# 跟財務平台 docs/finance/index.html 設定的預設值一致
DEFAULTS = {"index_dd": 15.0, "each": 50000.0, "keep": 50000.0, "reserve_min": 100000.0}


@dataclass
class Guard:
    index_dd: float = DEFAULTS["index_dd"]
    each: float = DEFAULTS["each"]
    keep: float = DEFAULTS["keep"]
    reserve_min: float = DEFAULTS["reserve_min"]
    reserve: float | None = None
    loan3_limit: float | None = None
    loan3_used: float | None = None
    asof: str = ""
    stop_below: dict[str, float] = field(default_factory=dict)
    max_weight: dict[str, float] = field(default_factory=dict)
    configured: bool = False   # 有沒有讀到 Secret / 本機檔

    @property
    def room(self) -> float | None:
        """③扣掉保留額度後還能用多少（沒設定回 None）。"""
        if self.loan3_limit is None or self.loan3_used is None:
            return None
        return max(0.0, self.loan3_limit - self.loan3_used - self.keep)


def _f(v):
    if v in (None, ""):
        return None
    return float(str(v).replace(",", ""))


def load(path: Path = LOCAL) -> Guard:
    text = os.environ.get("FINANCE_GUARD")
    if not text:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return Guard()
    try:
        raw = yaml.safe_load(text) or {}
        if not isinstance(raw, dict):
            raise ValueError
        g = Guard(configured=True, asof=str(raw.get("asof") or ""))
        for k in DEFAULTS:
            v = _f(raw.get(k))
            if v is not None:
                setattr(g, k, v)
        g.reserve, g.loan3_limit, g.loan3_used = (_f(raw.get(k)) for k in ("reserve", "loan3_limit", "loan3_used"))
        for k in ("stop_below", "max_weight"):
            setattr(g, k, {str(i).strip(): _f(v) for i, v in (raw.get(k) or {}).items() if _f(v) is not None})
        return g
    except (yaml.YAMLError, ValueError, TypeError, AttributeError):
        log.warning("FINANCE_GUARD 格式不對，已略過")   # 不印內容，Actions log 是公開的
        return Guard()
