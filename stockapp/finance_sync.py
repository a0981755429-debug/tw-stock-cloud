"""把永豐庫存（或 HOLDINGS）同步到財務規劃台。

財務規劃台的資料整份加密，這裡看不到也改不了；做法跟 Claude 的每月更新一樣：
用 vault.json 公開的公鑰把一筆「sync」更新加密進 docs/finance/inbox.json，
使用者下次解鎖平台時自動套用（只改股數、成本，其他欄位保留）。

inbox 裡標 kind=holdings 的舊同步只留最新一筆，不會每天越積越多。
"""
from __future__ import annotations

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
    values = []
    for r in rows:
        v = {"id": str(r["id"]), "name": r.get("name") or str(r["id"]),
             "shares": round(float(r.get("shares") or 0)), "cost": round(float(r.get("cost") or 0)),
             "syncAt": asof}
        if r.get("nominee"):
            v["kind"] = "借名"
        values.append(v)
    return {"summary": f"{asof} 持股同步（{source}，{len(values)} 檔）",
            "ops": [{"op": "sync", "path": "holdings", "key": "id", "values": values}]}


def push(rows: list[dict], asof: str, source: str) -> bool:
    """加密進 inbox；vault 還沒有公鑰、沒有 node 或失敗都只記 log，不影響其他更新。"""
    if not rows:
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
    upd = build_update(rows, asof, source)
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "sync.json"
        src.write_text(json.dumps(upd, ensure_ascii=False), encoding="utf-8")
        r = subprocess.run([node, str(TOOL), "add", str(src), str(VAULT), str(INBOX), "--kind", "holdings",
                            "--replace"], capture_output=True, text=True, timeout=60)
    if r.returncode:
        log.warning("持股同步加密失敗：%s", (r.stderr or r.stdout).strip()[:200])
        return False
    log.info("持股已加密同步到財務平台（%d 檔）", len(rows))
    return True
