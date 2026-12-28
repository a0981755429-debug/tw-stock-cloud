"""LINE Messaging API 推播（LINE Notify 已在 2025-03 停用）。

GitHub → Settings → Secrets and variables → Actions 設兩個 secret：
- LINE_CHANNEL_ACCESS_TOKEN：LINE Developers › 你的 Messaging API channel › Messaging API › Channel access token（long-lived）
- LINE_USER_ID：你自己的 User ID（同一個 channel 的 Basic settings 最下面「Your user ID」，U 開頭 33 碼）

輕用量方案每月 200 則免費；這裡一天最多推一則。
金鑰只從環境變數讀，log 不印 token 也不印訊息內容（內容可能有持股資訊）。
"""
from __future__ import annotations

import logging
import os
import time
import uuid

import requests

log = logging.getLogger(__name__)

PUSH_URL = "https://api.line.me/v2/bot/message/push"
MAX_LEN = 5000   # 單則文字上限


def configured() -> bool:
    return bool(os.environ.get("LINE_CHANNEL_ACCESS_TOKEN") and os.environ.get("LINE_USER_ID"))


def push(text: str, tries: int = 3) -> bool:
    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    to = os.environ.get("LINE_USER_ID")
    if not token or not to:
        log.info("未設定 LINE（LINE_CHANNEL_ACCESS_TOKEN / LINE_USER_ID），略過")
        return False
    if len(text) > MAX_LEN:
        text = text[:MAX_LEN - 20] + "\n…（太長，已截斷）"
    # 同一則訊息重試時帶同一個 retry key，LINE 會擋掉重複，不會收到兩則、也不多算額度
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
               "X-Line-Retry-Key": str(uuid.uuid4())}
    body = {"to": to, "messages": [{"type": "text", "text": text}]}
    for i in range(tries):
        try:
            r = requests.post(PUSH_URL, json=body, headers=headers, timeout=20)
            if r.status_code == 200:
                return True
            if r.status_code == 409:     # 這個 retry key 之前已經送成功
                return True
            log.warning("LINE 回 %s：%s", r.status_code, r.text[:200])
            if r.status_code < 500 and r.status_code != 429:
                return False             # 401 token 錯、400 格式錯、額度用完… 重試也沒用
        except Exception as e:  # noqa: BLE001
            log.warning("LINE 推播失敗：%s", type(e).__name__)
        time.sleep(3 * (i + 1))
    return False
