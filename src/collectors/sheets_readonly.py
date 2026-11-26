"""嚴格唯讀查閱 Google 試算表「台股模擬交易共用表單」。

注意：
- 僅申請 spreadsheets.readonly scope，技術層面上即無法覆寫既有帳本、交易紀錄或表頭。
- 若當日尚無新帳本紀錄，明確標註最後同步時間與帳本版本，絕不臆測成交。
"""

from __future__ import annotations

import json
from typing import Any

from src.config import READONLY_LEDGER_SHEETS, Settings, taipei_now


def read_simulation_ledger_readonly(settings: Settings) -> dict[str, Any]:
    result: dict[str, Any] = {
        "sheet_id": settings.google_sheet_id,
        "sheet_url": f"https://docs.google.com/spreadsheets/d/{settings.google_sheet_id}/edit",
        "checked_at_taipei": taipei_now().strftime("%Y-%m-%d %H:%M:%S Asia/Taipei"),
        "mode": "READ_ONLY",
        "status": "無法確認",
        "sheets": {},
    }
    if not settings.google_service_account_json:
        result["note"] = (
            "未設定 GOOGLE_SERVICE_ACCOUNT_JSON，無法唯讀存取共用模擬交易表單；"
            "檢討報告須明確標註帳本最後同步狀態無法確認，不得臆測成交。"
        )
        return result

    try:
        from google.oauth2.service_account import Credentials
        from googleapiclient.discovery import build

        creds = Credentials.from_service_account_info(
            json.loads(settings.google_service_account_json),
            scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"],
        )
        service = build("sheets", "v4", credentials=creds, cache_discovery=False)

        for name in READONLY_LEDGER_SHEETS:
            try:
                resp = (
                    service.spreadsheets()
                    .values()
                    .get(spreadsheetId=settings.google_sheet_id, range=f"'{name}'!A1:Z200")
                    .execute()
                )
                values = resp.get("values", [])
                result["sheets"][name] = {
                    "headers": values[0] if values else [],
                    "row_count": max(0, len(values) - 1),
                    "recent_rows": values[-25:] if len(values) > 1 else [],
                }
            except Exception as sheet_exc:
                result["sheets"][name] = {"error": str(sheet_exc)}
        result["status"] = "已唯讀查閱"
    except Exception as exc:
        result["note"] = f"唯讀存取 Google 試算表失敗：{exc}"
    return result
