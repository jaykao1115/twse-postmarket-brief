"""集中管理台股盤後簡報檢討設定、檔名規則與統一評分口徑。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TAIPEI_TZ = ZoneInfo("Asia/Taipei")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROMPT_PATH = PROJECT_ROOT / "prompts" / "postmarket_prompt.txt"
REPORTS_DIR = PROJECT_ROOT / "reports"
SCRATCH_DIR = PROJECT_ROOT / ".tmp"

DISCLAIMER_TEXT = "內容僅供研究參考，投資人應自行評估風險"

# 統一技術關卡與命中評分口徑（嚴禁事後美化或假設成交）
STANDARD_HIT_LABELS = ("觸及", "盤中突破", "收盤站穩", "觸發未守", "失效")

# 嚴格唯讀查閱的工作表清單（絕不覆寫任何帳本與交易紀錄）
READONLY_LEDGER_SHEETS = (
    "PL_成交紀錄",
    "PL_交易決策",
    "PL_每日日結",
    "PL_目前持股",
    "PL_策略設定",
    "AI討論",
)


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str
    gemini_model: str
    gemini_models: tuple[str, ...]
    gemini_use_search_grounding: bool
    telegram_bot_token: str
    telegram_chat_id: str
    google_sheet_id: str
    google_service_account_json: str
    gdrive_folder_id: str
    premarket_archive_base_url: str


def _parse_model_list(primary_raw: str, fallback_raw: str) -> tuple[str, ...]:
    combined = f"{primary_raw},{fallback_raw}"
    seen: list[str] = []
    for item in combined.split(","):
        m = item.strip()
        if m and m not in seen:
            seen.append(m)
    if not seen:
        seen = ["gemini-2.5-flash", "gemini-2.5-flash-lite"]
    return tuple(seen)


def load_settings() -> Settings:
    primary_raw = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    fallback_raw = os.getenv("GEMINI_FALLBACK_MODELS", "gemini-2.5-flash-lite").strip()
    models = _parse_model_list(primary_raw, fallback_raw)
    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=models[0],
        gemini_models=models,
        gemini_use_search_grounding=os.getenv("GEMINI_USE_SEARCH_GROUNDING", "true").lower() == "true",
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        google_sheet_id=os.getenv(
            "GOOGLE_SHEET_ID",
            "11Pi44HdIPnsGUYsditSR6vJKDHpK2adDD95bH-zvpQY",
        ).strip(),
        google_service_account_json=os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip(),
        gdrive_folder_id=os.getenv("GDRIVE_FOLDER_ID", "").strip(),
        premarket_archive_base_url=os.getenv("PREMARKET_ARCHIVE_BASE_URL", "").strip().rstrip("/"),
    )


def taipei_now() -> datetime:
    return datetime.now(TAIPEI_TZ)


def output_filenames(target_date: str) -> dict[str, str]:
    """依指定日期 YYYY-MM-DD 回傳唯一標準交付檔名。"""
    return {
        "markdown": f"台股盤後檢討_{target_date}.md",
        "pdf": f"台股盤後檢討_{target_date}_手機版.pdf",
        "close_facts_json": f"twse_close_facts_{target_date}.json",
        "audit_metrics_json": f"audit_metrics_{target_date}.json",
        "candidates_json": f"postmarket_candidates_{target_date}.json",
    }
