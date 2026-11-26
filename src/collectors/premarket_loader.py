"""調閱今日稍早產出的「台股盤前簡報」與觀察股 JSON 清單。"""

from __future__ import annotations

import json
import ssl
import urllib.parse
import urllib.request
from typing import Any

from src.config import PROJECT_ROOT, Settings


def _fetch_text(url: str, timeout: int = 12) -> str | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "twse-postmarket-brief/1.0"})
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            if resp.status == 200:
                return resp.read().decode("utf-8", errors="replace")
    except Exception:
        return None
    return None


def load_today_premarket_brief(settings: Settings, target_date: str) -> dict[str, Any]:
    """依序嘗試本地鄰近專案與 GitHub Raw Archive 載入今日盤前簡報與 watchlist。"""
    md_name = f"台股盤前簡報_{target_date}.md"
    wl_name = f"watchlist_{target_date}.json"

    sibling_dir = PROJECT_ROOT.parent / "twse-premarket-brief" / "reports" / target_date
    local_md = sibling_dir / md_name
    local_wl = sibling_dir / wl_name

    if local_md.exists() and local_md.stat().st_size > 0:
        watchlist = {}
        if local_wl.exists():
            try:
                watchlist = json.loads(local_wl.read_text(encoding="utf-8"))
            except Exception:
                watchlist = {}
        return {
            "found": True,
            "date": target_date,
            "source": f"local:{local_md}",
            "markdown": local_md.read_text(encoding="utf-8"),
            "watchlist": watchlist,
        }

    if settings.premarket_archive_base_url:
        md_url = f"{settings.premarket_archive_base_url}/{target_date}/{urllib.parse.quote(md_name)}"
        wl_url = f"{settings.premarket_archive_base_url}/{target_date}/{urllib.parse.quote(wl_name)}"
        md_text = _fetch_text(md_url)
        if md_text and md_text.strip():
            wl_text = _fetch_text(wl_url)
            watchlist = {}
            if wl_text:
                try:
                    watchlist = json.loads(wl_text)
                except Exception:
                    watchlist = {}
            return {
                "found": True,
                "date": target_date,
                "source": md_url,
                "markdown": md_text,
                "watchlist": watchlist,
            }

    return {
        "found": False,
        "date": target_date,
        "source": None,
        "markdown": "",
        "watchlist": {},
        "notice": "今日盤前簡報尚未找到，請確認 twse-premarket-brief 排程與 PREMARKET_ARCHIVE_BASE_URL 設定",
    }
