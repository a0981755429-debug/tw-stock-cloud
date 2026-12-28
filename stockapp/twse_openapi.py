"""證交所 / 櫃買中心 OpenAPI：每日收盤行情、休市日。全部是公開資料，不用金鑰。

- 上市：https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL
- 上櫃：https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes
- 休市日：https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule（只有當年度）

欄位名稱兩邊不一樣、也曾改過，所以這裡用「多個候選欄位名」的寬鬆解析。
日期是民國年 1151228 這種格式。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date

import requests

log = logging.getLogger(__name__)

TWSE_DAY_ALL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_DAY_ALL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TWSE_HOLIDAYS = "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
_HEADERS = {"User-Agent": "tw-stock-cloud/1.0", "Accept": "application/json"}


class SourceError(RuntimeError):
    """資料來源連不上或格式不對（要發「資料異常」通知）。"""


@dataclass
class Close:
    stock_id: str
    name: str
    close: float
    change: float | None   # 漲跌價差（相對「參考價」，除權息日已扣掉股利）
    date: date | None
    source: str

    @property
    def ref_price(self) -> float | None:
        """前一日參考價 = 收盤 − 漲跌（除權息日就是除息後的參考價）。"""
        if self.change is None:
            return None
        ref = self.close - self.change
        return ref if ref > 0 else None

    @property
    def change_pct(self) -> float | None:
        ref = self.ref_price
        return None if not ref else (self.close / ref - 1) * 100


def roc_date(v) -> date | None:
    """'1151228'、'115/12/28'、'2026-12-28'、'20261228' → date。"""
    s = re.sub(r"\D", "", str(v or ""))
    try:
        if len(s) == 8:
            return date(int(s[:4]), int(s[4:6]), int(s[6:]))
        if len(s) == 7:
            return date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:]))
        if len(s) == 6:   # 民國 99 年以前（用不到，但別解析錯）
            return date(int(s[:2]) + 1911, int(s[2:4]), int(s[4:]))
    except ValueError:
        return None
    return None


def _num(v) -> float | None:
    s = str(v if v is not None else "").replace(",", "").replace("+", "").strip()
    if s in ("", "-", "--", "---", "X", "除息", "除權", "除權息"):
        return None
    try:
        return float(s)
    except ValueError:
        m = re.search(r"-?\d+(\.\d+)?", s)
        return float(m.group()) if m else None


def _pick(row: dict, *keys):
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return row[k]
    return None


def parse_rows(rows: list, source: str) -> dict[str, Close]:
    out: dict[str, Close] = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        sid = str(_pick(r, "Code", "SecuritiesCompanyCode", "證券代號", "代號") or "").strip()
        close = _num(_pick(r, "ClosingPrice", "Close", "收盤價", "收盤"))
        if not sid or close is None or close <= 0:
            continue          # 當天沒成交（收盤價 "--"）就跳過，交給上層當成缺資料
        out[sid] = Close(
            stock_id=sid,
            name=str(_pick(r, "Name", "CompanyName", "證券名稱", "名稱") or sid).strip(),
            close=close,
            change=_num(_pick(r, "Change", "漲跌價差", "漲跌")),
            date=roc_date(_pick(r, "Date", "日期", "資料日期")),
            source=source,
        )
    return out


def _get_json(url: str, tries: int = 3, timeout: int = 30):
    last = None
    for _ in range(tries):
        try:
            r = requests.get(url, headers=_HEADERS, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last = type(e).__name__
    raise SourceError(f"{url.split('/')[2]} {last}")


def day_all() -> tuple[dict[str, Close], list[str]]:
    """上市 + 上櫃全部收盤價。回傳 (closes, 錯誤訊息)；兩邊都失敗才是空的。"""
    closes: dict[str, Close] = {}
    errors = []
    for url, src in ((TWSE_DAY_ALL, "證交所"), (TPEX_DAY_ALL, "櫃買中心")):
        try:
            got = parse_rows(_get_json(url), src)
            if not got:
                raise SourceError(f"{src} 回傳空資料")
            closes.update({k: v for k, v in got.items() if k not in closes})
        except SourceError as e:
            log.warning("%s 收盤資料失敗：%s", src, e)
            errors.append(f"{src} OpenAPI 連不上或沒資料（{e}）")
    return closes, errors


def holidays() -> dict[date, str]:
    """休市日 {date: 名稱}。「開始交易日 / 最後交易日」那幾列是有開盤的，排除。"""
    rows = _get_json(TWSE_HOLIDAYS)
    out = {}
    for r in rows or []:
        name = str(_pick(r, "Name", "名稱") or "")
        d = roc_date(_pick(r, "Date", "日期"))
        if d and "開始交易" not in name and "最後交易" not in name:   # 「市場無交易，僅辦理結算」照算休市
            out[d] = name
    return out
