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
"""

from __future__ import annotations

import argparse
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

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; twse-trading-calendar/1.0)",
    "Accept": "application/json, text/plain, */*",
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
        return _build_result(
            target_date=resolved_date,
            weekday=weekday,
            is_weekend=False,
            is_holiday=False,
            is_trading_day=True,
            holiday_name="",
            reason="正常交易日",
            source=source_name,
        )

    if year in STATIC_TWSE_HOLIDAYS:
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
        return _build_result(
            target_date=resolved_date,
            weekday=weekday,
            is_weekend=False,
            is_holiday=False,
            is_trading_day=True,
            holiday_name="",
            reason="正常交易日",
            source="static_fallback",
        )

    print(
        f"⚠️ [trading_calendar] 無法取得 {year} 年台股休市行事曆（所有來源均失敗），"
        f"對平日 {resolved_date} 採 fail-open 放行。",
        file=sys.stderr,
    )
    return _build_result(
        target_date=resolved_date,
        weekday=weekday,
        is_weekend=False,
        is_holiday=False,
        is_trading_day=True,
        holiday_name="",
        reason="無法取得休市行事曆，採預設放行（fail-open）",
        source="fallback_fail_open",
    )


def check_twse_trading_week(
    week_end_date: str | None = None,
    *,
    extra_closed_dates: set[str] | None = None,
    known_holidays: set[str] | None = None,
    fetcher: JsonFetcher | None = None,
) -> dict[str, Any]:
    """檢查目標週（週一至週五共 5 個工作日）是否至少有 1 個 TWSE 交易日。

    用於 weekly-review.yml（週六 05:35 TST 執行）：
    - 部分休市週（如 2026-W52 週五 12/25 行憲紀念日休市，週一至週四開盤）→ has_trading_day=True，照常執行。
    - 全週休市週（如農曆春節 5 個工作日全數休市）→ has_trading_day=False，略過執行。
    """
    if week_end_date is not None and str(week_end_date).strip():
        anchor = date.fromisoformat(str(week_end_date).strip())
    else:
        today = datetime.now(TAIPEI_TZ).date()
        offset = (today.weekday() - 4) % 7
        anchor = today - timedelta(days=offset)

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

    trading_days: list[str] = []
    closed_days: list[dict[str, Any]] = []
    sources: list[str] = []

    for d_str in week_dates:
        res = check_twse_trading_day(
            d_str,
            extra_closed_dates=extra_closed_dates,
            known_holidays=known_holidays,
            fetcher=cached_fetcher,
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
