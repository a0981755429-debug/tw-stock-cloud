"""把已成功取得的永豐庫存同步到財務規劃台。

財務規劃台的資料整份加密，這裡看不到也改不了；做法跟 Claude 的每月更新一樣：
用 vault.json 公開的公鑰把一筆「sync」更新加密進 docs/finance/inbox.json，
使用者下次解鎖平台時自動套用（只改股數、成本，其他欄位保留）。

保留尚未確認的舊同步，不能以可能不完整的新快照取代。
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import math
import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

from stockapp import config

log = logging.getLogger(__name__)

VAULT = config.DOCS / "finance" / "vault.json"
INBOX = config.DOCS / "finance" / "inbox.json"
TOOL = config.ROOT / "tools" / "finance_inbox.mjs"


def build_update(rows: list[dict], asof: str, source: str) -> dict:
    """rows：holdings.portfolio() 的 rows。"""
    if date.fromisoformat(asof).isoformat() != asof:
        raise ValueError("持股日期格式不符")
    values = []
    seen = set()
    for r in rows:
        sid = str(r["id"])
        shares, cost = float(r["shares"]), float(r["cost"])
        if not sid or sid != sid.strip() or sid in seen or not math.isfinite(shares) or not math.isfinite(cost) or shares <= 0 or cost < 0 or not shares.is_integer():
            raise ValueError("持股資料格式或完整性不符")
        seen.add(sid)
        v = {"id": str(r["id"]), "name": r.get("name") or str(r["id"]),
             "shares": round(shares), "cost": round(cost),
             "syncAt": asof}
        if r.get("nominee"):
            v["kind"] = "借名"
        values.append(v)
    return {"summary": f"{asof} 持股同步（{source}，{len(values)} 檔）",
            "ops": [{"op": "sync", "path": "holdings", "key": "id", "values": values, "source": source,
                     "asof": asof, "observedAt": datetime.now(timezone.utc).isoformat()}]}


def push(rows: list[dict], asof: str, source: str) -> bool:
    """加密進 inbox；vault 還沒有公鑰、沒有 node 或失敗都只記 log，不影響其他更新。"""
    if not rows or source != "永豐":
        log.info("無已確認券商庫存，保留原財務更新信箱")
        return False
    try:
        upd = build_update(rows, asof, source)
    except (TypeError, ValueError, KeyError, OverflowError):
        log.warning("持股資料未通過完整性檢查，略過財務同步")
        return False
    try:
        vault = json.loads(VAULT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.info("讀不到 finance/vault.json，略過持股同步")
        return False
    if not vault.get("pub"):
        log.info("財務平台還沒有更新信箱公鑰，略過持股同步")
        return False
    node = shutil.which("node")
    if not node:
        log.info("沒有 node，略過持股同步")
        return False
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "sync.json"
        src.write_text(json.dumps(upd, ensure_ascii=False), encoding="utf-8")
        r = subprocess.run([node, str(TOOL), "add", str(src), str(VAULT), str(INBOX), "--kind", "holdings"], capture_output=True, text=True, timeout=60)
    if r.returncode:
        log.warning("持股同步加密失敗：%s", (r.stderr or r.stdout).strip()[:200])
        return False
    log.info("持股已加密同步到財務平台（%d 檔）", len(rows))
    return True
