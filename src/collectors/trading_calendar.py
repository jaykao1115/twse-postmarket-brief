"""TWSE 台股開休市日與週交易窗口檢核模組（Python 3.12 stdlib-only，零第三方相依）。

可在 GitHub Actions 尚未安裝 apt/pip/playwright 前直接以系統 python3 執行，
支援單日檢核（daily-postmarket.yml / src/main.py）與週一至週五窗口檢核（weekly-review.yml）。

資料來源優先序：
1. 週末規則（週六、週日一律休市，含補班日）
2. 環境變數 / 參數覆寫（TWSE_EXTRA_CLOSED_DATES，用於颱風假等臨時休市）
3. 明確傳入之 known_holidays（保留單元測試覆寫能力）
4. TWSE RWD 中文開休市行事曆（必帶 &date={YYYY}0101 避免年底提早翻年）
5. TWSE RWD 英文開休市行事曆（備援）
6. TaiwanCalendar CDN（次級備援）
7. 內建 2026–2027 TWSE 官方靜態休市表（離線／全網失敗備援）
8. 未知年份且全數來源失敗時，平日採 fail-open 並於 stderr 輸出警告
9. 行政院人事行政總處（DGPA）天然災害停止上班及上課公告（僅於步驟 1–8 判定開盤時檢核臺北市停班）
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

TAIPEI_TZ = ZoneInfo("Asia/Taipei")

TWSE_RWD_ZH_URL = (
    "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"
    "?response=json&date={year}0101"
)
TWSE_RWD_EN_URL = (
    "https://www.twse.com.tw/rwd/en/holidaySchedule/holidaySchedule"
    "?response=json&date={year}0101"
)
TAIWAN_CALENDAR_CDN_URL = (
    "https://cdn.jsdelivr.net/gh/ruyut/TaiwanCalendar/data/{year}.json"
)
DGPA_NDS_URL = "https://www.dgpa.gov.tw/typh/daily/nds.html"

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; twse-trading-calendar/1.0)",
    "Accept": "application/json, text/plain, */*",
}
DEFAULT_HTML_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; twse-trading-calendar/1.0)",
    "Accept": "text/html, application/xhtml+xml, */*",
}

# Verified against official TWSE RWD ZH holidaySchedule API on 2026-12-25.
STATIC_TWSE_HOLIDAYS: dict[int, dict[str, str]] = {
    2026: {
        "2026-01-01": "中華民國開國紀念日",
        "2026-02-12": "市場無交易，僅辦理結算交割作業",
        "2026-02-13": "市場無交易，僅辦理結算交割作業",
        "2026-02-15": "農曆除夕及春節",
        "2026-02-16": "農曆除夕及春節",
        "2026-02-17": "農曆除夕及春節",
        "2026-02-18": "農曆除夕及春節",
        "2026-02-19": "農曆除夕及春節",
        "2026-02-20": "農曆除夕及春節",
        "2026-02-27": "和平紀念日",
        "2026-02-28": "和平紀念日",
        "2026-04-03": "兒童節及民族掃墓節",
        "2026-04-04": "兒童節及民族掃墓節",
        "2026-04-05": "兒童節及民族掃墓節",
        "2026-04-06": "兒童節及民族掃墓節",
        "2026-05-01": "勞動節",
        "2026-06-19": "端午節",
        "2026-09-25": "中秋節",
        "2026-09-28": "孔子誕辰紀念日/ 教師節",
        "2026-10-09": "國慶日",
        "2026-10-10": "國慶日",
        "2026-10-25": "臺灣光復暨金門古寧頭大捷紀念日",
        "2026-10-26": "臺灣光復暨金門古寧頭大捷紀念日",
        "2026-12-25": "行憲紀念日",
    },
    2027: {
        "2027-01-01": "中華民國開國紀念日",
        "2027-02-02": "市場無交易，僅辦理結算交割作業",
        "2027-02-03": "市場無交易，僅辦理結算交割作業",
        "2027-02-04": "農曆除夕及春節",
        "2027-02-05": "農曆除夕及春節",
        "2027-02-06": "農曆除夕及春節",
        "2027-02-07": "農曆除夕及春節",
        "2027-02-08": "農曆除夕及春節",
        "2027-02-09": "農曆除夕及春節",
        "2027-02-10": "農曆除夕及春節",
        "2027-02-28": "和平紀念日",
        "2027-03-01": "和平紀念日",
        "2027-04-04": "兒童節及民族掃墓節",
        "2027-04-05": "兒童節及民族掃墓節",
        "2027-04-06": "兒童節及民族掃墓節",
        "2027-04-30": "勞動節",
        "2027-05-01": "勞動節",
        "2027-06-09": "端午節",
        "2027-09-15": "中秋節",
        "2027-09-28": "孔子誕辰紀念日/ 教師節",
        "2027-10-10": "國慶日",
        "2027-10-11": "國慶日",
        "2027-10-25": "臺灣光復暨金門古寧頭大捷紀念日",
        "2027-12-24": "行憲紀念日",
        "2027-12-25": "行憲紀念日",
        "2027-12-31": "117年中華民國開國紀念日",
    },
}

JsonFetcher = Callable[[str, float], Any]
TextFetcher = Callable[[str, float], str]


def is_twse_closure_row(name: str, desc: str) -> bool:
    """判定 TWSE RWD ZH holidaySchedule 單列是否為休市（無交易）日。"""
    name_s = (name or "").strip()
    desc_s = (desc or "").strip()
    if "開始交易" in name_s:
        return False
    if "最後交易" in name_s:
        if "最後交易" in desc_s:
            return False
        return any(k in desc_s for k in ("無交易", "休市", "不交易"))
    return True


def _is_twse_en_closure_row(desc: str) -> bool:
    low = (desc or "").strip().lower()
    if "trading begins" in low or "last trading day" in low:
        return False
    return True


def parse_extra_closed_dates(
    extra_closed_dates: set[str] | list[str] | tuple[str, ...] | str | None = None,
) -> set[str]:
    if extra_closed_dates is None:
        raw = os.getenv("TWSE_EXTRA_CLOSED_DATES", "")
        tokens = re.split(r"[,;\s]+", raw.strip()) if raw.strip() else []
    elif isinstance(extra_closed_dates, str):
        tokens = re.split(r"[,;\s]+", extra_closed_dates.strip()) if extra_closed_dates.strip() else []
    else:
        tokens = [str(item).strip() for item in extra_closed_dates]

    parsed: set[str] = set()
    for token in tokens:
        if not token:
            continue
        try:
            parsed.add(date.fromisoformat(token).isoformat())
        except ValueError:
            continue
    return parsed


def _default_fetch_json(url: str, timeout: float = 10.0, retries: int = 2) -> Any:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1.0)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Failed to fetch JSON from {url}")


def _default_fetch_text(url: str, timeout: float = 10.0, retries: int = 1) -> str:
    """使用 Python stdlib urllib.request 抓取純文字／HTML（強制 UTF-8 解碼），支援重試。"""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=DEFAULT_HTML_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1.0)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Failed to fetch text from {url}")


_FULLWIDTH_TRANS = str.maketrans("０１２３４５６７８９／－", "0123456789/-")

_SUBAREA_NON_LOCATION_KEYWORDS = (
    "今天",
    "今日",
    "本日",
    "明天",
    "明日",
    "後天",
    "後日",
    "停止上班",
    "停班",
    "停止辦公",
    "照常",
    "正常",
    "停止上課",
    "未達",
    "無停班",
    "尚未",
    "備註",
    "說明",
    "公告",
    "全區",
    "全市",
)

_DGPA_NEGATION_KEYWORDS = (
    "照常上班",
    "正常上班",
    "照常辦公",
    "正常辦公",
    "恢復上班",
    "未達停止上班",
    "未達停班",
    "尚未達停班",
    "無停班",
    "不停班",
    "不停止上班",
    "未停班",
    "尚未列入警戒區",
)


def _normalize_fullwidth(text: str) -> str:
    return text.translate(_FULLWIDTH_TRANS)


def _strip_html_text(fragment: str) -> str:
    cleaned = re.sub(r"<[^<>]+>", "", fragment)
    cleaned = _normalize_fullwidth(html_lib.unescape(cleaned)).replace("\xa0", " ")
    cleaned = re.sub(r"[\u200b-\u200d\ufeff]", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize_city_name(name: str) -> str:
    return re.sub(r"\s+", "", name).replace("台", "臺").replace("巿", "市")


def _extract_tag_blocks(html_text: str, tag_name: str) -> list[str]:
    """以線性時間萃取指定 tag 區塊內容，避免未閉合標籤造成 O(N^2) 回溯。"""
    open_pattern = re.compile(rf"<{tag_name}\b[^<>]*>", flags=re.IGNORECASE)
    close_pattern = re.compile(rf"</{tag_name}\s*>", flags=re.IGNORECASE)
    blocks: list[str] = []
    pos = 0
    while True:
        m_open = open_pattern.search(html_text, pos)
        if not m_open:
            break
        m_close = close_pattern.search(html_text, m_open.end())
        if not m_close:
            break
        blocks.append(html_text[m_open.end() : m_close.start()])
        pos = m_close.end()
    return blocks


def _extract_tag_inner_html_by_class(
    html_text: str, tag_name: str, class_token: str
) -> str | None:
    """以線性時間兩步驟萃取指定 tag 與 class 的內部 HTML，避免巢狀量詞 ReDoS。"""
    token_lower = class_token.lower()
    open_pattern = re.compile(rf"<{tag_name}\b([^<>]*)>", flags=re.IGNORECASE)
    class_attr_pattern = re.compile(
        r"""(?<![\w-])class\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
        flags=re.IGNORECASE,
    )
    close_pattern = re.compile(rf"</{tag_name}\s*>", flags=re.IGNORECASE)

    for m_open in open_pattern.finditer(html_text):
        attrs = m_open.group(1)
        m_cls = class_attr_pattern.search(attrs)
        if not m_cls:
            continue
        class_val = m_cls.group(1) or m_cls.group(2) or m_cls.group(3) or ""
        if token_lower not in class_val.lower().split():
            continue
        m_close = close_pattern.search(html_text, m_open.end())
        if m_close:
            return html_text[m_open.end() : m_close.start()]
        return None
    return None


def _extract_dgpa_anchor_date(html_text: str) -> tuple[date | None, str | None]:
    """萃取 DGPA nds.html 基準日期（優先更新時間，次選 Header_YMD 民國年）。"""
    unescaped_html = _normalize_fullwidth(html_lib.unescape(html_text))
    m_update = re.search(
        r"更新時間[:：]\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:\s+(\d{1,2}:\d{2}(?::\d{2})?))?",
        unescaped_html,
    )
    if m_update:
        try:
            y, m, d = int(m_update.group(1)), int(m_update.group(2)), int(m_update.group(3))
            anchor = date(y, m, d)
            time_part = m_update.group(4)
            update_str = f"{y:04d}/{m:02d}/{d:02d}" + (f" {time_part}" if time_part else "")
            return anchor, update_str
        except ValueError:
            pass

    header_inner = _extract_tag_inner_html_by_class(html_text, "div", "header_ymd")
    if header_inner is not None:
        header_text = _strip_html_text(header_inner)
        m_roc = re.search(r"(?:民國\s*)?(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", header_text)
        if m_roc:
            try:
                y = int(m_roc.group(1)) + 1911
                m, d = int(m_roc.group(2)), int(m_roc.group(3))
                return date(y, m, d), None
            except ValueError:
                pass

    return None, None


def _is_subarea_or_school_clause(clause: str) -> bool:
    """判斷是否為單一區域或學校前綴（如「陽明山國小:今天停止上班」），排除時鐘冒號、備註、網址與全市公告。"""
    m = re.match(r"^([^:：]+)[:：](.*)$", clause)
    if not m:
        return False
    prefix = m.group(1).strip()
    rest = m.group(2).strip()
    if re.search(r"\d{1,2}$", prefix) and re.match(r"^\d{2}(?!\d)", rest):
        return False
    if _normalize_city_name(prefix) == "臺北市":
        return False
    if re.search(r"[。，,；;（(）)「」【】]", prefix):
        return False
    if re.search(r"https?", prefix, flags=re.IGNORECASE):
        return False
    if any(k in prefix for k in _SUBAREA_NON_LOCATION_KEYWORDS):
        return False
    return True


def _resolve_dgpa_clause_date(clause: str, page_date: date) -> date | None:
    """將單筆 DGPA 條文解析為對應西元日期。"""
    m_ymd = re.search(r"(?<!\d)(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?!\d)", clause)
    if m_ymd:
        try:
            return date(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)))
        except ValueError:
            return None

    m_ymd_zh = re.search(r"(?<!\d)(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", clause)
    if m_ymd_zh:
        try:
            return date(int(m_ymd_zh.group(1)), int(m_ymd_zh.group(2)), int(m_ymd_zh.group(3)))
        except ValueError:
            return None

    m_roc = re.search(r"(?:民國\s*)?(?<!\d)(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", clause)
    if m_roc:
        try:
            return date(int(m_roc.group(1)) + 1911, int(m_roc.group(2)), int(m_roc.group(3)))
        except ValueError:
            return None

    m_roc_slash = re.search(r"(?<![\d/])(\d{2,3})/(\d{1,2})/(\d{1,2})(?![\d/])", clause)
    if m_roc_slash:
        roc_year = int(m_roc_slash.group(1))
        if 100 <= roc_year <= 299:
            try:
                return date(roc_year + 1911, int(m_roc_slash.group(2)), int(m_roc_slash.group(3)))
            except ValueError:
                return None

    m_md = re.search(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日", clause)
    if not m_md:
        m_md = re.search(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])", clause)
    if m_md:
        month, day = int(m_md.group(1)), int(m_md.group(2))
        year = page_date.year
        if page_date.month == 12 and month == 1:
            year += 1
        elif page_date.month == 1 and month == 12:
            year -= 1
        try:
            return date(year, month, day)
        except ValueError:
            return None

    if (
        "後天" in clause
        or "後日" in clause
        or re.search(r"後\s*[（(]\s*\d{1,2}\s*[）)]\s*日", clause)
    ):
        return page_date + timedelta(days=2)
    if (
        "明天" in clause
        or "明日" in clause
        or re.search(r"明\s*[（(]\s*\d{1,2}\s*[）)]\s*日", clause)
    ):
        return page_date + timedelta(days=1)
    if (
        "今天" in clause
        or "今日" in clause
        or "本日" in clause
        or re.search(r"今\s*[（(]\s*\d{1,2}\s*[）)]\s*日", clause)
    ):
        return page_date
    return page_date


def _is_twse_closing_dgpa_subclause(sub_clause: str) -> bool:
    if any(k in sub_clause for k in _DGPA_NEGATION_KEYWORDS):
        return False
    if not any(k in sub_clause for k in ("停止上班", "停班", "停止辦公")):
        return False
    if any(k in sub_clause for k in ("下午", "晚上", "晚間", "夜間", "中午")):
        return False

    m_time = re.search(r"(?<!\d)(\d{1,2})[:：](\d{2})\s*(?:起|開始)", sub_clause)
    if not m_time:
        m_time = re.search(
            r"(?<!\d)(\d{1,2})\s*[時點]\s*(?:\d{1,2}\s*分\s*)?(?:起|開始)", sub_clause
        )
    if m_time and int(m_time.group(1)) >= 12:
        return False

    return True


def _is_twse_closing_dgpa_clause(clause: str) -> bool:
    """依 TWSE《天然災害侵襲處理措施》第1條第(1)–(3)項判定條文是否導致全日休市。"""
    sub_clauses = [part.strip() for part in re.split(r"[，,；;。]", clause) if part.strip()]
    return any(_is_twse_closing_dgpa_subclause(sub) for sub in sub_clauses)


def parse_dgpa_taipei_work_suspension(html_text: str, target_date: str) -> dict[str, Any]:
    """解析人事行政總處 nds.html，判斷目標日期臺北市是否達台股休市標準。"""
    target_dt = date.fromisoformat(str(target_date).strip())
    page_date, update_time = _extract_dgpa_anchor_date(html_text or "")
    if page_date is None:
        return {
            "ok": False,
            "is_closed": False,
            "page_date": None,
            "update_time": None,
            "matched_clause": "",
            "taipei_clauses": [],
            "reason": "無法解析人事行政總處頁面日期",
        }

    tbody_html = _extract_tag_inner_html_by_class(html_text or "", "tbody", "table_body")
    if tbody_html is None:
        return {
            "ok": False,
            "is_closed": False,
            "page_date": page_date.isoformat(),
            "update_time": update_time,
            "matched_clause": "",
            "taipei_clauses": [],
            "reason": "無法解析人事行政總處停班停課表格（缺少 Table_Body）",
        }

    taipei_status_html: str | None = None
    for row_html in _extract_tag_blocks(tbody_html, "tr"):
        cells = _extract_tag_blocks(row_html, "td")
        if len(cells) < 2:
            continue
        city_name = _normalize_city_name(_strip_html_text(cells[0]))
        if city_name == "臺北市":
            taipei_status_html = cells[1]
            break

    if taipei_status_html is None:
        if "無停班停課訊息" in _strip_html_text(tbody_html):
            return {
                "ok": True,
                "is_closed": False,
                "page_date": page_date.isoformat(),
                "update_time": update_time,
                "matched_clause": "",
                "taipei_clauses": [],
                "reason": "人事行政總處公告無停班停課訊息",
            }
        return {
            "ok": True,
            "is_closed": False,
            "page_date": page_date.isoformat(),
            "update_time": update_time,
            "matched_clause": "",
            "taipei_clauses": [],
            "reason": "人事行政總處公告未列臺北市停班停課訊息",
        }

    raw_segments = re.split(
        r"(?:<br\b[^<>]*>|</p>|</div>|</li>|\r?\n)",
        taipei_status_html,
        flags=re.IGNORECASE,
    )
    taipei_clauses = [text for seg in raw_segments if (text := _strip_html_text(seg))]

    for clause in taipei_clauses:
        if _is_subarea_or_school_clause(clause):
            continue
        clause_date = _resolve_dgpa_clause_date(clause, page_date)
        if clause_date != target_dt:
            continue
        if _is_twse_closing_dgpa_clause(clause):
            return {
                "ok": True,
                "is_closed": True,
                "page_date": page_date.isoformat(),
                "update_time": update_time,
                "matched_clause": clause,
                "taipei_clauses": taipei_clauses,
                "reason": f"天然災害停止上班（臺北市：{clause}）",
            }

    return {
        "ok": True,
        "is_closed": False,
        "page_date": page_date.isoformat(),
        "update_time": update_time,
        "matched_clause": "",
        "taipei_clauses": taipei_clauses,
        "reason": "臺北市未達天然災害全日或上午停班標準",
    }


def _is_dgpa_enabled(enable_dgpa: bool | None = None) -> bool:
    if enable_dgpa is not None:
        return bool(enable_dgpa)
    raw = os.getenv("TWSE_ENABLE_DGPA_CHECK", "true").strip().lower()
    return raw not in ("false", "0", "no", "off")


def _resolve_today(today: date | str | None = None) -> date:
    if today is None:
        return datetime.now(TAIPEI_TZ).date()
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, date):
        return today
    return date.fromisoformat(str(today).strip())


def _apply_dgpa_check(
    base_result: dict[str, Any],
    *,
    resolved_date: str,
    dt: date,
    weekday: int,
    dgpa_fetcher: TextFetcher | None,
    enable_dgpa: bool | None,
    today: date | str | None,
) -> dict[str, Any]:
    if not base_result.get("is_trading_day", False):
        return base_result
    if enable_dgpa is False:
        return base_result

    if dgpa_fetcher is None:
        if not _is_dgpa_enabled(enable_dgpa):
            return base_result
        taipei_today = _resolve_today(today)
        if not (taipei_today <= dt <= taipei_today + timedelta(days=1)):
            return base_result
        text_fetch_fn: TextFetcher = _default_fetch_text
    else:
        text_fetch_fn = dgpa_fetcher

    try:
        html_text = text_fetch_fn(DGPA_NDS_URL, 10.0)
        parsed = parse_dgpa_taipei_work_suspension(html_text, resolved_date)
    except Exception as exc:
        print(
            f"⚠️ [trading_calendar] 無法取得人事行政總處停班停課資訊（{exc}），"
            f"維持既有開盤判定（fail-open）。",
            file=sys.stderr,
        )
        return base_result

    if not parsed["ok"]:
        print(
            f"⚠️ [trading_calendar] 人事行政總處停班停課頁面解析失敗（{parsed['reason']}），"
            f"維持既有開盤判定（fail-open）。",
            file=sys.stderr,
        )
        return base_result

    if parsed["is_closed"]:
        matched = parsed["matched_clause"].rstrip("。")
        return _build_result(
            target_date=resolved_date,
            weekday=weekday,
            is_weekend=False,
            is_holiday=True,
            is_trading_day=False,
            holiday_name="天然災害停止上班（臺北市）",
            reason=f"臨時休市（人事行政總處公告臺北市：{matched}）",
            source="dgpa_nds",
        )

    return base_result


def _fetch_twse_rwd_zh(year: int, fetcher: JsonFetcher) -> dict[str, str] | None:
    url = TWSE_RWD_ZH_URL.format(year=year)
    payload = fetcher(url, 10.0)
    if not isinstance(payload, dict):
        return None
    if str(payload.get("stat", "")).lower() != "ok":
        return None
    rows = payload.get("data")
    if not isinstance(rows, list) or len(rows) == 0:
        return None

    closures: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        d_str = str(row[0]).strip()
        name = str(row[1]).strip()
        desc = str(row[2]).strip() if len(row) > 2 and row[2] is not None else ""
        if not d_str:
            continue
        if is_twse_closure_row(name, desc):
            closures[d_str] = name.rstrip("。") or "台股休市"
    return closures


def _fetch_twse_rwd_en(year: int, fetcher: JsonFetcher) -> dict[str, str] | None:
    url = TWSE_RWD_EN_URL.format(year=year)
    payload = fetcher(url, 10.0)
    if not isinstance(payload, dict):
        return None
    if str(payload.get("stat", "")).lower() != "ok":
        return None
    rows = payload.get("data")
    if not isinstance(rows, list) or len(rows) == 0:
        return None

    closures: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        d_str = str(row[0]).strip()
        desc = str(row[1]).strip()
        if not d_str:
            continue
        if _is_twse_en_closure_row(desc):
            closures[d_str] = desc or "Market Holiday"
    return closures


def _fetch_taiwan_calendar_cdn(year: int, fetcher: JsonFetcher) -> dict[str, str] | None:
    url = TAIWAN_CALENDAR_CDN_URL.format(year=year)
    payload = fetcher(url, 10.0)
    if not isinstance(payload, list) or len(payload) == 0:
        return None

    closures: dict[str, str] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        raw_date = str(item.get("date", "")).strip()
        if len(raw_date) != 8 or not raw_date.isdigit():
            continue
        iso = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
        if item.get("isHoliday") is True:
            desc = str(item.get("description", "")).strip()
            closures[iso] = desc or "國定假日"
    return closures


def _build_result(
    *,
    target_date: str,
    weekday: int,
    is_weekend: bool,
    is_holiday: bool,
    is_trading_day: bool,
    holiday_name: str,
    reason: str,
    source: str,
) -> dict[str, Any]:
    return {
        "target_date": target_date,
        "weekday": weekday,
        "is_weekend": is_weekend,
        "is_holiday": is_holiday,
        "is_trading_day": is_trading_day,
        "holiday_name": holiday_name,
        "reason": reason,
        "source": source,
    }


def check_twse_trading_day(
    target_date: str | None = None,
    *,
    extra_closed_dates: set[str] | None = None,
    known_holidays: set[str] | None = None,
    fetcher: JsonFetcher | None = None,
    dgpa_fetcher: TextFetcher | None = None,
    enable_dgpa: bool | None = None,
    today: date | str | None = None,
) -> dict[str, Any]:
    """檢查目標日期是否為台灣證券交易所（TWSE）開盤交易日。"""
    if target_date is None or not str(target_date).strip():
        resolved_date = datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d")
    else:
        resolved_date = date.fromisoformat(str(target_date).strip()).isoformat()

    dt = date.fromisoformat(resolved_date)
    weekday = dt.weekday()
    year = dt.year

    if weekday >= 5:
        return _build_result(
            target_date=resolved_date,
            weekday=weekday,
            is_weekend=True,
            is_holiday=False,
            is_trading_day=False,
            holiday_name="",
            reason="週末休市",
            source="weekday_rule",
        )

    extra_set = parse_extra_closed_dates(extra_closed_dates)
    if resolved_date in extra_set:
        return _build_result(
            target_date=resolved_date,
            weekday=weekday,
            is_weekend=False,
            is_holiday=True,
            is_trading_day=False,
            holiday_name="臨時休市",
            reason="臨時休市（自訂休市日）",
            source="env_override",
        )

    if known_holidays is not None:
        if resolved_date in known_holidays:
            return _build_result(
                target_date=resolved_date,
                weekday=weekday,
                is_weekend=False,
                is_holiday=True,
                is_trading_day=False,
                holiday_name="國定假日休市",
                reason="國定假日休市",
                source="known_holidays",
            )
        return _build_result(
            target_date=resolved_date,
            weekday=weekday,
            is_weekend=False,
            is_holiday=False,
            is_trading_day=True,
            holiday_name="",
            reason="正常交易日",
            source="known_holidays",
        )

    base_result: dict[str, Any] | None = None
    fetch_fn: JsonFetcher = fetcher if fetcher is not None else _default_fetch_json
    live_sources: list[tuple[str, Callable[[int, JsonFetcher], dict[str, str] | None]]] = [
        ("twse_rwd_zh", _fetch_twse_rwd_zh),
        ("twse_rwd_en", _fetch_twse_rwd_en),
        ("taiwan_calendar_cdn", _fetch_taiwan_calendar_cdn),
    ]
    for source_name, loader in live_sources:
        try:
            closures = loader(year, fetch_fn)
        except Exception:
            closures = None
        if closures is None:
            continue
        if resolved_date in closures:
            holiday_name = closures[resolved_date]
            return _build_result(
                target_date=resolved_date,
                weekday=weekday,
                is_weekend=False,
                is_holiday=True,
                is_trading_day=False,
                holiday_name=holiday_name,
                reason=f"台股休市（{holiday_name}）",
                source=source_name,
            )
        base_result = _build_result(
            target_date=resolved_date,
            weekday=weekday,
            is_weekend=False,
            is_holiday=False,
            is_trading_day=True,
            holiday_name="",
            reason="正常交易日",
            source=source_name,
        )
        break

    if base_result is None and year in STATIC_TWSE_HOLIDAYS:
        static_map = STATIC_TWSE_HOLIDAYS[year]
        if resolved_date in static_map:
            holiday_name = static_map[resolved_date]
            return _build_result(
                target_date=resolved_date,
                weekday=weekday,
                is_weekend=False,
                is_holiday=True,
                is_trading_day=False,
                holiday_name=holiday_name,
                reason=f"台股休市（{holiday_name}）",
                source="static_fallback",
            )
        base_result = _build_result(
            target_date=resolved_date,
            weekday=weekday,
            is_weekend=False,
            is_holiday=False,
            is_trading_day=True,
            holiday_name="",
            reason="正常交易日",
            source="static_fallback",
        )

    if base_result is None:
        print(
            f"⚠️ [trading_calendar] 無法取得 {year} 年台股休市行事曆（所有來源均失敗），"
            f"對平日 {resolved_date} 採 fail-open 放行。",
            file=sys.stderr,
        )
        base_result = _build_result(
            target_date=resolved_date,
            weekday=weekday,
            is_weekend=False,
            is_holiday=False,
            is_trading_day=True,
            holiday_name="",
            reason="無法取得休市行事曆，採預設放行（fail-open）",
            source="fallback_fail_open",
        )

    return _apply_dgpa_check(
        base_result,
        resolved_date=resolved_date,
        dt=dt,
        weekday=weekday,
        dgpa_fetcher=dgpa_fetcher,
        enable_dgpa=enable_dgpa,
        today=today,
    )


def check_twse_trading_week(
    week_end_date: str | None = None,
    *,
    extra_closed_dates: set[str] | None = None,
    known_holidays: set[str] | None = None,
    fetcher: JsonFetcher | None = None,
    dgpa_fetcher: TextFetcher | None = None,
    enable_dgpa: bool | None = None,
    today: date | str | None = None,
) -> dict[str, Any]:
    """檢查目標週（週一至週五共 5 個工作日）是否至少有 1 個 TWSE 交易日。

    用於 weekly-review.yml（週六 05:35 TST 執行）：
    - 部分休市週（如 2026-W52 週五 12/25 行憲紀念日休市，週一至週四開盤）→ has_trading_day=True，照常執行。
    - 全週休市週（如農曆春節 5 個工作日全數休市）→ has_trading_day=False，略過執行。
    """
    taipei_today = _resolve_today(today)
    if week_end_date is not None and str(week_end_date).strip():
        anchor = date.fromisoformat(str(week_end_date).strip())
    else:
        offset = (taipei_today.weekday() - 4) % 7
        anchor = taipei_today - timedelta(days=offset)

    monday = anchor - timedelta(days=anchor.weekday())
    week_dates = [(monday + timedelta(days=i)).isoformat() for i in range(5)]
    iso_year, iso_week, _ = monday.isocalendar()
    week_id = f"{iso_year}-W{iso_week:02d}"

    # Per-call URL cache so 5 days in the same year do not hit TWSE 5 times
    base_fetcher = fetcher if fetcher is not None else _default_fetch_json
    url_cache: dict[str, tuple[bool, Any]] = {}

    def cached_fetcher(url: str, timeout: float) -> Any:
        if url not in url_cache:
            try:
                url_cache[url] = (True, base_fetcher(url, timeout))
            except Exception as exc:
                url_cache[url] = (False, exc)
        ok, val = url_cache[url]
        if not ok:
            raise val
        return val

    # Per-call DGPA cache so DGPA nds.html is fetched at most once across Mon–Fri
    dgpa_enabled = _is_dgpa_enabled(enable_dgpa)
    base_dgpa_fetcher = dgpa_fetcher if dgpa_fetcher is not None else _default_fetch_text
    dgpa_cache: dict[str, tuple[bool, Any]] = {}

    def cached_dgpa_fetcher(url: str, timeout: float) -> str:
        if url not in dgpa_cache:
            try:
                dgpa_cache[url] = (True, base_dgpa_fetcher(url, timeout))
            except Exception as exc:
                dgpa_cache[url] = (False, exc)
        ok, val = dgpa_cache[url]
        if not ok:
            raise val
        return val

    trading_days: list[str] = []
    closed_days: list[dict[str, Any]] = []
    sources: list[str] = []

    for d_str in week_dates:
        d_dt = date.fromisoformat(d_str)
        if enable_dgpa is False or (dgpa_fetcher is None and not dgpa_enabled):
            day_dgpa_fetcher: TextFetcher | None = None
            day_enable_dgpa: bool | None = False
        elif dgpa_fetcher is not None:
            day_dgpa_fetcher = cached_dgpa_fetcher
            day_enable_dgpa = enable_dgpa
        elif taipei_today <= d_dt <= taipei_today + timedelta(days=1):
            day_dgpa_fetcher = cached_dgpa_fetcher
            day_enable_dgpa = True
        else:
            day_dgpa_fetcher = None
            day_enable_dgpa = False

        res = check_twse_trading_day(
            d_str,
            extra_closed_dates=extra_closed_dates,
            known_holidays=known_holidays,
            fetcher=cached_fetcher,
            dgpa_fetcher=day_dgpa_fetcher,
            enable_dgpa=day_enable_dgpa,
            today=taipei_today,
        )
        if res["source"] not in sources:
            sources.append(res["source"])
        if res["is_trading_day"]:
            trading_days.append(d_str)
        else:
            closed_days.append(
                {
                    "date": d_str,
                    "holiday_name": res["holiday_name"],
                    "reason": res["reason"],
                    "source": res["source"],
                }
            )

    has_trading_day = len(trading_days) > 0
    if has_trading_day:
        reason = f"本週（{week_id}）共有 {len(trading_days)} 個台股交易日，執行每週策略檢討"
    else:
        reason = f"本週（{week_id}）5 個工作日全數休市（0 個交易日），略過每週策略檢討"

    return {
        "week_id": week_id,
        "week_end_date": week_dates[-1],
        "week_dates": week_dates,
        "has_trading_day": has_trading_day,
        "is_trading_day": has_trading_day,
        "trading_days": trading_days,
        "closed_days": closed_days,
        "reason": reason,
        "source": ",".join(sources) if sources else "unknown",
    }


def resolve_previous_twse_trading_day(
    ref_date: str | date | None = None,
    *,
    check_fn: Callable[[str], dict[str, Any]] | None = None,
    fetcher: JsonFetcher | None = None,
    max_lookback_days: int = 15,
) -> str:
    """回推指定日期（不含當日）之前最近一個台股開盤交易日（YYYY-MM-DD）。"""
    if ref_date is None:
        base = datetime.now(TAIPEI_TZ).date()
    elif isinstance(ref_date, datetime):
        base = ref_date.date()
    elif isinstance(ref_date, date):
        base = ref_date
    else:
        base = date.fromisoformat(str(ref_date).strip())

    if check_fn is not None:
        checker = check_fn
    else:
        # Per-call URL cache so multi-day holiday lookbacks do not repeat TWSE HTTP fetches
        base_fetcher = fetcher if fetcher is not None else _default_fetch_json
        url_cache: dict[str, tuple[bool, Any]] = {}

        def cached_fetcher(url: str, timeout: float) -> Any:
            if url not in url_cache:
                try:
                    url_cache[url] = (True, base_fetcher(url, timeout))
                except Exception as exc:
                    url_cache[url] = (False, exc)
            ok, val = url_cache[url]
            if not ok:
                raise val
            return val

        def checker(d_str: str) -> dict[str, Any]:
            return check_twse_trading_day(
                d_str,
                fetcher=cached_fetcher,
                enable_dgpa=False,
            )

    for offset in range(1, max(1, max_lookback_days) + 1):
        candidate = (base - timedelta(days=offset)).isoformat()
        res = checker(candidate)
        if res.get("is_trading_day", False):
            return candidate
    return (base - timedelta(days=1)).isoformat()


def resolve_postmarket_target_date(
    now_tp: datetime | None = None,
    explicit_date: str | None = None,
    *,
    check_fn: Callable[[str], dict[str, Any]] | None = None,
    cutoff_hour: int = 14,
) -> str:
    """解析盤後檢討目標交易日：若未指定日期且台北時間尚未過 14:00（跨午夜延遲），自動回退至前一交易日。"""
    if explicit_date is not None and str(explicit_date).strip():
        return date.fromisoformat(str(explicit_date).strip()).isoformat()
    dt = now_tp if now_tp is not None else datetime.now(TAIPEI_TZ)
    if dt.tzinfo is not None:
        dt = dt.astimezone(TAIPEI_TZ)
    if dt.hour < cutoff_hour:
        return resolve_previous_twse_trading_day(dt.date(), check_fn=check_fn)
    return dt.strftime("%Y-%m-%d")


def _write_github_output(outputs: dict[str, str]) -> None:
    gh_output = os.getenv("GITHUB_OUTPUT", "").strip()
    if not gh_output:
        return
    with open(gh_output, "a", encoding="utf-8") as fh:
        for key, value in outputs.items():
            clean_val = str(value).replace("\r", " ").replace("\n", " ")
            fh.write(f"{key}={clean_val}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TWSE 台股開盤交易日與週窗口檢核工具")
    parser.add_argument(
        "--date",
        default=None,
        help="目標日期（YYYY-MM-DD，預設為 Asia/Taipei 今日）",
    )
    parser.add_argument(
        "--resolve-postmarket-date",
        action="store_true",
        help="解析盤後目標交易日（若未傳 --date 且台北時間 < 14:00 則自動回退至前一交易日）並輸出 YYYY-MM-DD",
    )
    parser.add_argument(
        "--week-end",
        default=None,
        help="檢查目標週（週一至週五）是否至少有 1 個交易日（傳入 YYYY-MM-DD 或 'auto' 代表最近週五）",
    )
    parser.add_argument(
        "--github-output",
        action="store_true",
        help="將檢核結果寫入 $GITHUB_OUTPUT",
    )
    args = parser.parse_args(argv)

    if args.resolve_postmarket_date:
        resolved = resolve_postmarket_target_date(explicit_date=args.date)
        print(resolved)
        return 0

    if args.week_end is not None:
        week_arg = None if args.week_end.strip().lower() in ("", "auto") else args.week_end
        result = check_twse_trading_week(week_arg)
        should_run = bool(result["has_trading_day"])
        prefix = "[OPEN]" if should_run else "[SKIP]"
        print(
            f"{prefix} {result['week_id']} ({result['week_dates'][0]}..{result['week_dates'][-1]}) "
            f"{result['reason']}（來源：{result['source']}）。",
            file=sys.stderr,
        )
        print(json.dumps(result, ensure_ascii=False))
        if args.github_output:
            bool_str = "true" if should_run else "false"
            _write_github_output(
                {
                    "is_trading_day": bool_str,
                    "has_trading_day": bool_str,
                    "should_run": bool_str,
                    "target_date": result["week_end_date"],
                    "week_id": result["week_id"],
                    "reason": result["reason"],
                    "source": result["source"],
                }
            )
        return 0

    result = check_twse_trading_day(args.date)
    is_trading = bool(result["is_trading_day"])
    if is_trading:
        status_msg = (
            f"[OPEN] {result['target_date']} 為台股開盤交易日"
            f"（{result['reason']}，來源：{result['source']}）。"
        )
    else:
        status_msg = (
            f"[SKIP] {result['target_date']} 台股未開盤"
            f"（{result['reason']}，來源：{result['source']}），略過本日排程。"
        )
    print(status_msg, file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False))

    if args.github_output:
        bool_str = "true" if is_trading else "false"
        _write_github_output(
            {
                "is_trading_day": bool_str,
                "should_run": bool_str,
                "target_date": result["target_date"],
                "reason": result["reason"],
                "source": result["source"],
            }
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
