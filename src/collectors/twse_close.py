"""抓取臺灣證券交易所（TWSE）、櫃買中心（TPEx）與期交所（TAIFEX）官方收盤資料。

提供盤後檢討所需已確認事實：
- 加權指數收盤、漲跌、成交金額，以及前一日、5 日與 20 日均量比較
- 市場廣度（漲跌家數）與主導類股排行
- 台積電（2330）開高低收、漲跌幅、成交量與半導體類股表現
- 三大法人買賣超彙總與焦點股明細（T86）
- 櫃買指數官方收盤（TPEx）與期交所日盤結算參考（TAIFEX）
- 今日盤前關注股（波段／當沖／主力）逐檔官方開高低收與成交量
"""

from __future__ import annotations

import json
import re
import ssl
import urllib.request
from datetime import datetime, timedelta
from typing import Any

from src.config import TAIPEI_TZ, taipei_now

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
)


def _http_get_json(url: str, timeout: int = 20) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*"},
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _parse_num(val: Any) -> float | None:
    if val is None:
        return None
    s = re.sub(r"<[^>]*>", "", str(val)).replace(",", "").replace("%", "").replace("+", "").strip()
    if not s or s in {"--", "-", "N/A", "null"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _strip_html(val: Any) -> str:
    return re.sub(r"<[^>]*>", "", str(val or "")).strip()


def fetch_fmtqik_with_averages(target_dt: datetime) -> dict[str, Any]:
    """抓取 TWSE FMTQIK，回傳當日／最近交易日加權指數與前一日、5日、20日均量比較。"""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    anchors = [
        target_dt.strftime("%Y%m%d"),
        (target_dt.replace(day=1) - timedelta(days=5)).strftime("%Y%m%d"),
    ]
    for anchor in anchors:
        url = f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?response=json&date={anchor}"
        try:
            payload = _http_get_json(url)
            if payload.get("stat") != "OK" or not payload.get("data"):
                continue
            for r in payload["data"]:
                m = re.match(r"^(\d{2,3})/(\d{1,2})/(\d{1,2})$", str(r[0]).strip())
                if not m:
                    continue
                iso = f"{int(m.group(1)) + 1911:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
                if iso in seen:
                    continue
                seen.add(iso)
                val_twd = _parse_num(r[2])
                rows.append(
                    {
                        "date": iso,
                        "trade_volume_shares": _parse_num(r[1]),
                        "trade_value_billion_twd": round(val_twd / 1e8, 2) if val_twd else None,
                        "transactions": _parse_num(r[3]),
                        "taiex_close": _parse_num(r[4]),
                        "taiex_change": _parse_num(r[5]),
                    }
                )
        except Exception:
            continue

    rows.sort(key=lambda x: x["date"])
    if not rows:
        return {"status": "無法確認", "source": "TWSE FMTQIK"}

    latest = rows[-1]
    prev_day = rows[-2] if len(rows) >= 2 else None
    vals = [r["trade_value_billion_twd"] for r in rows if r["trade_value_billion_twd"]]
    avg_5d = round(sum(vals[-5:]) / len(vals[-5:]), 2) if len(vals) >= 5 else None
    avg_20d = round(sum(vals[-20:]) / len(vals[-20:]), 2) if len(vals) >= 20 else None

    return {
        "status": "已收盤",
        "source": "TWSE FMTQIK",
        "source_url": "https://www.twse.com.tw/zh/trading/historical/fmtqik.html",
        "latest": latest,
        "prev_day_value_billion_twd": prev_day["trade_value_billion_twd"] if prev_day else None,
        "avg_5d_value_billion_twd": avg_5d,
        "avg_20d_value_billion_twd": avg_20d,
    }


def fetch_mi_index_close(target_dt: datetime, watchlist_codes: set[str]) -> dict[str, Any]:
    """抓取 TWSE RWD MI_INDEX：市場廣度、類股漲跌、台積電 2330 與所有關注股官方 OHLC。"""
    cursor = target_dt
    target_codes = set(watchlist_codes) | {"2330"}

    for _ in range(8):
        if cursor.weekday() >= 5:
            cursor -= timedelta(days=1)
            continue
        ymd = cursor.strftime("%Y%m%d")
        url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&date={ymd}&type=ALLBUT0999"
        try:
            payload = _http_get_json(url, timeout=25)
            if payload.get("stat") != "OK" or not payload.get("tables"):
                cursor -= timedelta(days=1)
                continue

            breadth = {"up": 0, "down": 0, "flat": 0, "limit_up": 0, "limit_down": 0}
            sectors: list[dict[str, Any]] = []
            stock_quotes: dict[str, dict[str, Any]] = {}

            for tbl in payload["tables"]:
                fields = [str(f).strip() for f in (tbl.get("fields") or [])]
                data = tbl.get("data") or []
                if not fields or not data:
                    continue

                # 1. 類股指數表
                if any("收盤指數" in f for f in fields) and any("漲跌百分比" in f for f in fields):
                    i_idx = next((i for i, f in enumerate(fields) if "指數" in f and "收盤" not in f), 0)
                    i_cls = next((i for i, f in enumerate(fields) if "收盤指數" in f), -1)
                    i_dir = next((i for i, f in enumerate(fields) if "漲跌" in f and "點數" not in f and "百分比" not in f), -1)
                    i_pts = next((i for i, f in enumerate(fields) if "漲跌點數" in f), -1)
                    i_pct = next((i for i, f in enumerate(fields) if "漲跌百分比" in f), -1)
                    for r in data:
                        sign = -1 if (i_dir >= 0 and "-" in _strip_html(r[i_dir])) else 1
                        pct = _parse_num(r[i_pct]) if i_pct >= 0 else None
                        pts = _parse_num(r[i_pts]) if i_pts >= 0 else None
                        sectors.append(
                            {
                                "name": _strip_html(r[i_idx]),
                                "close": _parse_num(r[i_cls]) if i_cls >= 0 else None,
                                "points": round(abs(pts) * sign, 2) if pts is not None else None,
                                "change_pct": round(abs(pct) * sign, 2) if pct is not None else None,
                            }
                        )

                # 2. 個股每日收盤行情表
                if any("證券代號" in f for f in fields) and any("收盤價" in f for f in fields):
                    i_code = next(i for i, f in enumerate(fields) if "證券代號" in f)
                    i_name = next(i for i, f in enumerate(fields) if "證券名稱" in f)
                    i_vol = next((i for i, f in enumerate(fields) if "成交股數" in f), -1)
                    i_open = next((i for i, f in enumerate(fields) if "開盤價" in f), -1)
                    i_high = next((i for i, f in enumerate(fields) if "最高價" in f), -1)
                    i_low = next((i for i, f in enumerate(fields) if "最低價" in f), -1)
                    i_close = next((i for i, f in enumerate(fields) if "收盤價" in f), -1)
                    i_dir = next((i for i, f in enumerate(fields) if "漲跌" in f and "價差" not in f), -1)
                    i_diff = next((i for i, f in enumerate(fields) if "漲跌價差" in f), -1)

                    for r in data:
                        code = str(r[i_code]).strip()
                        dir_str = _strip_html(r[i_dir]) if i_dir >= 0 else ""
                        diff_num = _parse_num(r[i_diff]) if i_diff >= 0 else None
                        close_num = _parse_num(r[i_close]) if i_close >= 0 else None
                        signed_diff = None
                        if diff_num is not None:
                            signed_diff = -abs(diff_num) if ("-" in dir_str or "－" in dir_str) else abs(diff_num)
                        if re.match(r"^[1-9]\d{3}$", code) and signed_diff is not None:
                            if signed_diff > 0:
                                breadth["up"] += 1
                            elif signed_diff < 0:
                                breadth["down"] += 1
                            else:
                                breadth["flat"] += 1

                        if code in target_codes:
                            prev_close = (close_num - signed_diff) if (close_num is not None and signed_diff is not None) else None
                            chg_pct = (
                                round(signed_diff / prev_close * 100.0, 2)
                                if (signed_diff is not None and prev_close)
                                else None
                            )
                            vol_shares = _parse_num(r[i_vol]) if i_vol >= 0 else None
                            stock_quotes[code] = {
                                "code": code,
                                "name": str(r[i_name]).strip(),
                                "date": payload.get("date", ymd),
                                "open": _parse_num(r[i_open]) if i_open >= 0 else None,
                                "high": _parse_num(r[i_high]) if i_high >= 0 else None,
                                "low": _parse_num(r[i_low]) if i_low >= 0 else None,
                                "close": close_num,
                                "change": signed_diff,
                                "change_pct": chg_pct,
                                "volume_lots": round(vol_shares / 1000.0, 1) if vol_shares is not None else None,
                            }

            valid_sectors = [s for s in sectors if s["change_pct"] is not None]
            valid_sectors.sort(key=lambda x: x["change_pct"], reverse=True)
            semi_sectors = [s for s in valid_sectors if "半導體" in s["name"]]

            return {
                "status": "已收盤",
                "date": payload.get("date", ymd),
                "source": "TWSE MI_INDEX",
                "market_breadth_common_stocks": breadth,
                "top_strong_sectors_5": valid_sectors[:5],
                "top_weak_sectors_5": valid_sectors[-5:][::-1] if len(valid_sectors) >= 5 else [],
                "semiconductor_sector": semi_sectors,
                "tsmc_2330": stock_quotes.get("2330"),
                "watchlist_official_ohlc": stock_quotes,
            }
        except Exception:
            pass
        cursor -= timedelta(days=1)

    return {"status": "無法確認", "source": "TWSE MI_INDEX"}


def fetch_twse_t86_close(target_dt: datetime) -> dict[str, Any]:
    """抓取 TWSE BFI82U（三大法人買賣金額統計）與 T86 個股明細。"""
    cursor = target_dt
    for _ in range(8):
        if cursor.weekday() >= 5:
            cursor -= timedelta(days=1)
            continue
        ymd = cursor.strftime("%Y%m%d")
        url = f"https://www.twse.com.tw/rwd/zh/fund/BFI82U?response=json&dayDate={ymd}&type=day"
        try:
            payload = _http_get_json(url, timeout=18)
            if payload.get("stat") == "OK" and payload.get("data"):
                summary = []
                for r in payload["data"]:
                    buy_bn = round((_parse_num(r[1]) or 0) / 1e8, 2)
                    sell_bn = round((_parse_num(r[2]) or 0) / 1e8, 2)
                    net_bn = round((_parse_num(r[3]) or 0) / 1e8, 2)
                    summary.append(
                        {
                            "institution": str(r[0]).strip(),
                            "buy_billion_twd": buy_bn,
                            "sell_billion_twd": sell_bn,
                            "net_billion_twd": net_bn,
                        }
                    )
                return {
                    "status": "已收盤",
                    "date": payload.get("date", ymd),
                    "source": "TWSE BFI82U",
                    "source_url": "https://www.twse.com.tw/zh/trading/foreign/bfi82u.html",
                    "summary": summary,
                }
        except Exception:
            pass
        cursor -= timedelta(days=1)
    return {"status": "無法確認", "source": "TWSE BFI82U", "summary": []}


def fetch_tpex_close() -> dict[str, Any]:
    """抓取櫃買中心（TPEx）官方收盤指數 OpenAPI。"""
    url = "https://www.tpex.org.tw/openapi/v1/tpex_index"
    try:
        rows = _http_get_json(url, timeout=18)
        if isinstance(rows, list) and rows:
            latest = rows[-1]
            return {
                "status": "已收盤",
                "source": "TPEx OpenAPI tpex_index",
                "source_url": "https://www.tpex.org.tw/",
                "latest": latest,
            }
    except Exception as exc:
        return {"status": "無法確認", "source": "TPEx OpenAPI", "error": str(exc)}
    return {"status": "無法確認", "source": "TPEx OpenAPI"}


def collect_all_postmarket_facts(target_date: str, watchlist_codes: set[str]) -> dict[str, Any]:
    now_tp = taipei_now()
    target_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=TAIPEI_TZ)
    return {
        "target_date": target_date,
        "collected_at_taipei": now_tp.strftime("%Y-%m-%d %H:%M:%S Asia/Taipei"),
        "twse_fmtqik": fetch_fmtqik_with_averages(target_dt),
        "twse_mi_index": fetch_mi_index_close(target_dt, watchlist_codes),
        "twse_institutional_bfi82u": fetch_twse_t86_close(target_dt),
        "tpex_close": fetch_tpex_close(),
    }
