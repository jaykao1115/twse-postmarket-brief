"""抓取臺灣證券交易所（TWSE）與櫃買中心（TPEx）官方收盤資料。

提供盤後檢討與量化稽核所需已確認事實（嚴格點時不前視、具過期回退標記）：
- FMTQIK：加權指數收盤、漲跌、成交金額，以及嚴格排除 T 日之前一日、5 日與 20 日均量（3 個月回溯）
- MI_INDEX：市場廣度（含真實漲停／跌停家數）、過濾槓桿／反向／報酬重複項後的類股排行、
  台積電（2330）獨立欄位、僅含盤前觀察股之 watchlist_official_ohlc，與「X」除權息防誤判
- BFI82U：三大法人市場買賣金額彙總
- T86：個股三大法人買賣超明細（外資、投信、自營商、合計）
- MI_MARGN：個股融資融券餘額與增減（位置索引避免重複欄名錯位）
- BWIBBU_d：個股本益比、股價淨值比、殖利率
- TWTB4U：個股當日沖銷成交量值與暫停當沖標記
- punish / notice：官方處置股與注意股清單（次日候選股風控護欄）
- TPEx：具日期過濾（<= target_date）之櫃買指數官方收盤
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

COMMON_STOCK_RE = re.compile(r"^[1-9]\d{3}$")
POLLUTED_SECTOR_KEYWORDS = ("報酬指數", "兩倍槓桿", "槓桿", "反向", "報酬")


def _is_common_stock_code(code: str) -> bool:
    """檢查是否為台股 4 碼普通股代號（排除 ETF 00xx 與 TDR 91xx）。"""
    c = str(code or "").strip()
    return bool(COMMON_STOCK_RE.match(c)) and not c.startswith("91")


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
    if not s or s in {"--", "-", "N/A", "null", "除息", "除權", "除權息", "X"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _strip_html(val: Any) -> str:
    return re.sub(r"<[^>]*>", "", str(val or "")).strip()


def _strip_html_sign(val: Any) -> str:
    """解析 TWSE 漲跌(+/-)欄位，回傳 '+', '-', 'X', 或 ''（絕不將 'X' 視為負號）。"""
    s = _strip_html(val).upper()
    if not s:
        return ""
    if "X" in s or "除權" in s or "除息" in s:
        return "X"
    if "-" in s or "－" in s or "−" in s:
        return "-"
    if "+" in s or "＋" in s:
        return "+"
    return ""


def _normalize_iso_date(val: Any) -> str | None:
    """將 YYYYMMDD / YYYY-MM-DD / YYYY/MM/DD / 民國 YYY/MM/DD / YYY.MM.DD / YYYMMDD 轉為 YYYY-MM-DD。"""
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None

    m = re.match(r"^(\d{4})[-/\.](\d{1,2})[-/\.](\d{1,2})$", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"

    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"

    m = re.match(r"^(\d{2,3})[/\.\-](\d{1,2})[/\.\-](\d{1,2})$", s)
    if m:
        return f"{int(m.group(1)) + 1911:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"

    m = re.match(r"^(\d{3})(\d{2})(\d{2})$", s)
    if m:
        return f"{int(m.group(1)) + 1911:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"

    return None


def _parse_breadth_cell(cell: Any) -> tuple[int, int]:
    """解析 TWSE 漲跌證券數合計欄位，例如 '440(20)' -> (440, 20)，'99' -> (99, 0)。"""
    s = _strip_html(cell).replace(",", "").strip()
    m = re.match(r"^(\d+)(?:\((\d+)\))?$", s)
    if not m:
        return 0, 0
    total = int(m.group(1))
    limit_cnt = int(m.group(2)) if m.group(2) is not None else 0
    return total, limit_cnt


def _is_polluted_sector_index(name: str) -> bool:
    """排除報酬指數、兩倍槓桿、槓桿與反向等非單純類股價格指數重複項。"""
    return any(kw in name for kw in POLLUTED_SECTOR_KEYWORDS)


def _month_anchors(target_dt: datetime, months: int = 3) -> list[str]:
    """回傳包含 target_dt 所在月份往前共 months 個月的 YYYYMMDD 錨點清單。"""
    anchors: list[str] = []
    cur = target_dt.replace(day=1)
    for i in range(months):
        if i == 0:
            anchors.append(target_dt.strftime("%Y%m%d"))
        else:
            cur = (cur - timedelta(days=1)).replace(day=1)
            anchors.append(cur.strftime("%Y%m%d"))
    return anchors


def fetch_fmtqik_with_averages(target_dt: datetime) -> dict[str, Any]:
    """抓取 TWSE FMTQIK（3 個月回溯、嚴格 <= target_date、均量嚴格排除 T 日）。"""
    target_iso = target_dt.strftime("%Y-%m-%d")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    for anchor in _month_anchors(target_dt, months=3):
        url = f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?response=json&date={anchor}"
        try:
            payload = _http_get_json(url)
            if payload.get("stat") != "OK" or not payload.get("data"):
                continue
            for r in payload["data"]:
                iso = _normalize_iso_date(r[0])
                if not iso or iso > target_iso or iso in seen:
                    continue
                seen.add(iso)
                val_twd = _parse_num(r[2])
                rows.append(
                    {
                        "date": iso,
                        "trade_volume_shares": _parse_num(r[1]),
                        "trade_value_billion_twd": round(val_twd / 1e8, 2) if val_twd is not None else None,
                        "transactions": _parse_num(r[3]),
                        "taiex_close": _parse_num(r[4]),
                        "taiex_change": _parse_num(r[5]),
                    }
                )
        except Exception:
            continue

    rows.sort(key=lambda x: x["date"])
    if not rows:
        return {
            "status": "無法確認",
            "requested_date": target_iso,
            "data_date": None,
            "is_stale_date": True,
            "source": "TWSE FMTQIK",
        }

    latest = rows[-1]
    data_date = latest["date"]
    is_stale_date = data_date != target_iso

    # 嚴格排除當日 T（rows[:-1] 皆嚴格 < data_date）
    prior_rows = rows[:-1]
    prev_day = prior_rows[-1] if prior_rows else None
    prior_vals = [
        r["trade_value_billion_twd"]
        for r in prior_rows
        if r["trade_value_billion_twd"] is not None
    ]
    avg_5d = round(sum(prior_vals[-5:]) / 5.0, 2) if len(prior_vals) >= 5 else None
    avg_20d = round(sum(prior_vals[-20:]) / 20.0, 2) if len(prior_vals) >= 20 else None

    return {
        "status": "非當日資料(已回退)" if is_stale_date else "已收盤",
        "requested_date": target_iso,
        "data_date": data_date,
        "is_stale_date": is_stale_date,
        "source": "TWSE FMTQIK",
        "source_url": "https://www.twse.com.tw/zh/trading/historical/fmtqik.html",
        "latest": latest,
        "prev_day_value_billion_twd": prev_day["trade_value_billion_twd"] if prev_day else None,
        "avg_5d_value_billion_twd": avg_5d,
        "avg_20d_value_billion_twd": avg_20d,
    }


def fetch_mi_index_close(
    target_dt: datetime,
    watchlist_codes: set[str],
    include_all_stocks: bool = False,
) -> dict[str, Any]:
    """抓取 TWSE RWD MI_INDEX：市場廣度（含漲跌停）、過濾後類股排行、2330 獨立欄位與觀察股 OHLC。"""
    requested_date = target_dt.strftime("%Y-%m-%d")
    cursor = target_dt
    wl_set = {str(c).strip() for c in (watchlist_codes or set()) if str(c).strip()}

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

            data_date = _normalize_iso_date(payload.get("date", ymd)) or cursor.strftime("%Y-%m-%d")
            if data_date > requested_date:
                # 防未來資料：payload 日期晚於請求日 → 拒收並回退前一日
                cursor -= timedelta(days=1)
                continue
            is_stale_date = data_date != requested_date

            official_breadth: dict[str, int] | None = None
            fallback_breadth = {"up": 0, "down": 0, "flat": 0, "limit_up": 0, "limit_down": 0}
            sectors: list[dict[str, Any]] = []
            seen_sectors: set[str] = set()
            watchlist_quotes: dict[str, dict[str, Any]] = {}
            all_stocks_ohlc: dict[str, dict[str, Any]] = {}
            tsmc_2330: dict[str, Any] | None = None

            for tbl in payload["tables"]:
                title = str(tbl.get("title") or "")
                fields = [str(f).strip() for f in (tbl.get("fields") or [])]
                data = tbl.get("data") or []
                if not fields or not data:
                    continue

                # 0. 官方漲跌證券數合計表（含真實漲停／跌停家數，例如 '440(20)'）
                if "漲跌證券數合計" in title:
                    b_dict = {"up": 0, "down": 0, "flat": 0, "limit_up": 0, "limit_down": 0}
                    stock_col = next((i for i, f in enumerate(fields) if "股票" in f), 2)
                    parsed_any = False
                    for r in data:
                        if len(r) <= stock_col:
                            continue
                        label = _strip_html(r[0])
                        cnt, lim = _parse_breadth_cell(r[stock_col])
                        if "上漲" in label:
                            b_dict["up"] = cnt
                            b_dict["limit_up"] = lim
                            parsed_any = True
                        elif "下跌" in label:
                            b_dict["down"] = cnt
                            b_dict["limit_down"] = lim
                            parsed_any = True
                        elif "持平" in label:
                            b_dict["flat"] = cnt
                            parsed_any = True
                    if parsed_any:
                        official_breadth = b_dict
                    continue

                # 1. 類股指數表（過濾報酬指數／兩倍槓桿／槓桿／反向重複項）
                if any("收盤指數" in f for f in fields) and any("漲跌百分比" in f for f in fields):
                    i_idx = next((i for i, f in enumerate(fields) if "指數" in f and "收盤" not in f), 0)
                    i_cls = next((i for i, f in enumerate(fields) if "收盤指數" in f), -1)
                    i_dir = next(
                        (i for i, f in enumerate(fields) if "漲跌" in f and "點數" not in f and "百分比" not in f),
                        -1,
                    )
                    i_pts = next((i for i, f in enumerate(fields) if "漲跌點數" in f), -1)
                    i_pct = next((i for i, f in enumerate(fields) if "漲跌百分比" in f), -1)
                    for r in data:
                        name = _strip_html(r[i_idx])
                        if not name or name in seen_sectors or _is_polluted_sector_index(name):
                            continue
                        seen_sectors.add(name)
                        sign_char = _strip_html_sign(r[i_dir]) if i_dir >= 0 else ""
                        pct = _parse_num(r[i_pct]) if i_pct >= 0 else None
                        pts = _parse_num(r[i_pts]) if i_pts >= 0 else None

                        def _apply_sign(val: float | None, _sc: str = sign_char) -> float | None:
                            if val is None:
                                return None
                            if _sc == "-":
                                return round(-abs(val), 2)
                            if _sc == "+":
                                return round(abs(val), 2)
                            return round(val, 2)

                        sectors.append(
                            {
                                "name": name,
                                "close": _parse_num(r[i_cls]) if i_cls >= 0 else None,
                                "points": _apply_sign(pts),
                                "change_pct": _apply_sign(pct),
                            }
                        )
                    continue

                # 2. 個股每日收盤行情表
                if any("證券代號" in f for f in fields) and any("收盤價" in f for f in fields):
                    i_code = next(i for i, f in enumerate(fields) if "證券代號" in f)
                    i_name = next(i for i, f in enumerate(fields) if "證券名稱" in f)
                    i_vol = next((i for i, f in enumerate(fields) if "成交股數" in f), -1)
                    i_val = next((i for i, f in enumerate(fields) if "成交金額" in f), -1)
                    i_open = next((i for i, f in enumerate(fields) if "開盤價" in f), -1)
                    i_high = next((i for i, f in enumerate(fields) if "最高價" in f), -1)
                    i_low = next((i for i, f in enumerate(fields) if "最低價" in f), -1)
                    i_close = next((i for i, f in enumerate(fields) if "收盤價" in f), -1)
                    i_dir = next((i for i, f in enumerate(fields) if "漲跌" in f and "價差" not in f), -1)
                    i_diff = next((i for i, f in enumerate(fields) if "漲跌價差" in f), -1)
                    i_bid = next((i for i, f in enumerate(fields) if "最後揭示買價" in f), -1)
                    i_ask = next((i for i, f in enumerate(fields) if "最後揭示賣價" in f), -1)

                    for r in data:
                        code = str(r[i_code]).strip()
                        sign_char = _strip_html_sign(r[i_dir]) if i_dir >= 0 else ""
                        diff_num = _parse_num(r[i_diff]) if i_diff >= 0 else None
                        close_num = _parse_num(r[i_close]) if i_close >= 0 else None
                        open_num = _parse_num(r[i_open]) if i_open >= 0 else None
                        high_num = _parse_num(r[i_high]) if i_high >= 0 else None
                        low_num = _parse_num(r[i_low]) if i_low >= 0 else None
                        vol_shares = _parse_num(r[i_vol]) if i_vol >= 0 else None
                        turnover_twd = _parse_num(r[i_val]) if i_val >= 0 else None
                        last_bid = _parse_num(r[i_bid]) if (i_bid >= 0 and len(r) > i_bid) else None
                        last_ask = _parse_num(r[i_ask]) if (i_ask >= 0 and len(r) > i_ask) else None

                        is_ex_div = sign_char == "X"
                        signed_diff: float | None = None
                        if is_ex_div:
                            # 除權息日無可比前收基準，絕不將 'X' 誤判為負值或漲跌方向
                            signed_diff = None
                        elif diff_num is not None:
                            if sign_char == "-":
                                signed_diff = -abs(diff_num)
                            elif sign_char == "+":
                                signed_diff = abs(diff_num)
                            else:
                                signed_diff = 0.0 if diff_num == 0 else diff_num

                        prev_close = (
                            round(close_num - signed_diff, 4)
                            if (not is_ex_div and close_num is not None and signed_diff is not None)
                            else None
                        )
                        chg_pct = (
                            round(signed_diff / prev_close * 100.0, 2)
                            if (signed_diff is not None and prev_close)
                            else None
                        )

                        is_limit_up_lock = bool(
                            not is_ex_div
                            and close_num is not None
                            and last_bid is not None
                            and last_ask is None
                            and signed_diff is not None
                            and signed_diff > 0
                        )
                        is_limit_down_lock = bool(
                            not is_ex_div
                            and close_num is not None
                            and last_ask is not None
                            and last_bid is None
                            and signed_diff is not None
                            and signed_diff < 0
                        )

                        is_common = _is_common_stock_code(code)
                        if is_common and not is_ex_div and signed_diff is not None:
                            if signed_diff > 0:
                                fallback_breadth["up"] += 1
                                if is_limit_up_lock or (chg_pct is not None and chg_pct >= 9.5):
                                    fallback_breadth["limit_up"] += 1
                            elif signed_diff < 0:
                                fallback_breadth["down"] += 1
                                if is_limit_down_lock or (chg_pct is not None and chg_pct <= -9.5):
                                    fallback_breadth["limit_down"] += 1
                            else:
                                fallback_breadth["flat"] += 1

                        need_record = (
                            code == "2330"
                            or code in wl_set
                            or (include_all_stocks and is_common)
                        )
                        if need_record:
                            rec = {
                                "code": code,
                                "name": str(r[i_name]).strip(),
                                "date": data_date,
                                "open": open_num,
                                "high": high_num,
                                "low": low_num,
                                "close": close_num,
                                "prev_close": prev_close,
                                "change": signed_diff,
                                "change_pct": chg_pct,
                                "is_ex_div": is_ex_div,
                                "volume_shares": vol_shares,
                                "volume_lots": round(vol_shares / 1000.0, 1) if vol_shares is not None else None,
                                "turnover_twd": turnover_twd,
                                "last_bid_price": last_bid,
                                "last_ask_price": last_ask,
                                "is_limit_up_lock": is_limit_up_lock,
                                "is_limit_down_lock": is_limit_down_lock,
                            }
                            if code == "2330":
                                tsmc_2330 = rec
                            if code in wl_set:
                                watchlist_quotes[code] = rec
                            if include_all_stocks and is_common:
                                all_stocks_ohlc[code] = rec

            breadth = official_breadth if official_breadth is not None else fallback_breadth
            valid_sectors = [
                s for s in sectors
                if s["change_pct"] is not None and not _is_polluted_sector_index(s["name"])
            ]
            valid_sectors.sort(key=lambda x: x["change_pct"], reverse=True)
            semi_sectors = [s for s in valid_sectors if "半導體" in s["name"]]

            result: dict[str, Any] = {
                "status": "非當日資料(已回退)" if is_stale_date else "已收盤",
                "requested_date": requested_date,
                "data_date": data_date,
                "date": payload.get("date", ymd),
                "is_stale_date": is_stale_date,
                "source": "TWSE MI_INDEX",
                "market_breadth_common_stocks": breadth,
                "top_strong_sectors_5": valid_sectors[:5],
                "top_weak_sectors_5": valid_sectors[-5:][::-1] if len(valid_sectors) >= 5 else list(reversed(valid_sectors)),
                "semiconductor_sector": semi_sectors,
                "tsmc_2330": tsmc_2330,
                "watchlist_official_ohlc": watchlist_quotes,
            }
            if include_all_stocks:
                result["all_stocks_ohlc"] = all_stocks_ohlc
            return result
        except Exception:
            pass
        cursor -= timedelta(days=1)

    return {
        "status": "無法確認",
        "requested_date": requested_date,
        "data_date": None,
        "is_stale_date": True,
        "source": "TWSE MI_INDEX",
        "tsmc_2330": None,
        "watchlist_official_ohlc": {},
    }


def fetch_twse_bfi82u_close(target_dt: datetime) -> dict[str, Any]:
    """抓取 TWSE BFI82U（三大法人市場買賣金額彙總）。"""
    requested_date = target_dt.strftime("%Y-%m-%d")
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
                data_date = _normalize_iso_date(payload.get("date", ymd)) or cursor.strftime("%Y-%m-%d")
                if data_date > requested_date:
                    # 防未來資料：payload 日期晚於請求日 → 拒收並回退前一日
                    cursor -= timedelta(days=1)
                    continue
                is_stale_date = data_date != requested_date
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
                    "status": "非當日資料(已回退)" if is_stale_date else "已收盤",
                    "requested_date": requested_date,
                    "data_date": data_date,
                    "date": payload.get("date", ymd),
                    "is_stale_date": is_stale_date,
                    "source": "TWSE BFI82U",
                    "source_url": "https://www.twse.com.tw/zh/trading/foreign/bfi82u.html",
                    "summary": summary,
                }
        except Exception:
            pass
        cursor -= timedelta(days=1)
    return {
        "status": "無法確認",
        "requested_date": requested_date,
        "data_date": None,
        "is_stale_date": True,
        "source": "TWSE BFI82U",
        "summary": [],
    }


# 向後相容別名
fetch_twse_t86_close = fetch_twse_bfi82u_close


def parse_t86_per_stock(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """解析 TWSE T86（三大法人買賣超日報，19 欄位置索引）。"""
    if not isinstance(payload, dict) or payload.get("stat") != "OK" or not payload.get("data"):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for r in payload["data"]:
        if not isinstance(r, list) or len(r) < 19:
            continue
        code = str(r[0]).strip()
        if not code:
            continue
        foreign_ex = _parse_num(r[4]) or 0.0
        foreign_dealer = _parse_num(r[7]) or 0.0
        trust_net = _parse_num(r[10]) or 0.0
        dealer_net = _parse_num(r[11]) or 0.0
        inst_total = _parse_num(r[18]) or 0.0
        out[code] = {
            "code": code,
            "name": str(r[1]).strip(),
            "foreign_net_shares": foreign_ex + foreign_dealer,
            "trust_net_shares": trust_net,
            "dealer_net_shares": dealer_net,
            "inst_total_net_shares": inst_total,
        }
    return out


def parse_mi_margn(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """解析 TWSE MI_MARGN（融資融券彙總，採位置索引避免重複欄名衝突）。"""
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return {}
    tables = payload.get("tables") or []
    target_data: list[list[Any]] = []
    for tbl in tables:
        title = str(tbl.get("title") or "")
        if "融資融券彙總" in title and tbl.get("data"):
            target_data = tbl["data"]
            break
    if not target_data and payload.get("data"):
        target_data = payload["data"]

    out: dict[str, dict[str, Any]] = {}
    for r in target_data:
        if not isinstance(r, list) or len(r) < 16:
            continue
        code = str(r[0]).strip()
        if not code:
            continue
        m_buy = _parse_num(r[2]) or 0.0
        m_sell = _parse_num(r[3]) or 0.0
        m_prev = _parse_num(r[5]) or 0.0
        m_bal = _parse_num(r[6]) or 0.0
        s_prev = _parse_num(r[11]) or 0.0
        s_bal = _parse_num(r[12]) or 0.0
        out[code] = {
            "code": code,
            "name": str(r[1]).strip(),
            "margin_buy": m_buy,
            "margin_sell": m_sell,
            "margin_balance": m_bal,
            "margin_change": m_bal - m_prev,
            "short_balance": s_bal,
            "short_change": s_bal - s_prev,
            "note": str(r[15]).strip(),
        }
    return out


def parse_bwibbu(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """解析 TWSE BWIBBU_d（個股日本益比、殖利率及股價淨值比；支援 7 欄與 8 欄 schema）。"""
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return {}
    raw_fields = payload.get("fields") or []
    rows = payload.get("data") or []
    if not rows and payload.get("tables"):
        tbl = payload["tables"][0]
        if isinstance(tbl, dict):
            raw_fields = tbl.get("fields") or raw_fields
            rows = tbl.get("data") or []
    if not rows:
        return {}

    fields = [str(f).replace(" ", "") for f in raw_fields]
    if fields:
        idx_code = next((i for i, f in enumerate(fields) if "證券代號" in f), 0)
        idx_name = next((i for i, f in enumerate(fields) if "證券名稱" in f), 1)
        idx_yield = next((i for i, f in enumerate(fields) if "殖利率" in f), 3)
        idx_pe = next((i for i, f in enumerate(fields) if "本益比" in f), 5)
        idx_pb = next((i for i, f in enumerate(fields) if "股價淨值比" in f), 6)
    else:
        idx_code, idx_name, idx_yield, idx_pe, idx_pb = 0, 1, 3, 5, 6

    min_len = max(idx_code, idx_name, idx_yield, idx_pe, idx_pb) + 1
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not isinstance(r, list) or len(r) < min_len:
            continue
        code = str(r[idx_code]).strip()
        if not code:
            continue
        out[code] = {
            "code": code,
            "name": str(r[idx_name]).strip(),
            "dividend_yield": _parse_num(r[idx_yield]),
            "pe_ratio": _parse_num(r[idx_pe]),
            "pb_ratio": _parse_num(r[idx_pb]),
        }
    return out


def parse_twtb4u(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """解析 TWSE TWTB4U（當日沖銷交易標的及成交量值；過濾欄位數 != 6 之休市表）。"""
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return {}
    tables = payload.get("tables") or []
    target_data: list[list[Any]] = []
    for tbl in tables:
        title = str(tbl.get("title") or "")
        fields = tbl.get("fields") or []
        if "當日沖銷交易標的及成交量值" in title and len(fields) == 6 and tbl.get("data"):
            target_data = tbl["data"]
            break
    if not target_data and len(payload.get("fields") or []) == 6 and payload.get("data"):
        target_data = payload["data"]

    out: dict[str, dict[str, Any]] = {}
    for r in target_data:
        if not isinstance(r, list) or len(r) < 6:
            continue
        code = str(r[0]).strip()
        if not code:
            continue
        susp_flag = _strip_html(r[2]).upper()
        out[code] = {
            "code": code,
            "name": str(r[1]).strip(),
            "daytrade_suspended": susp_flag == "Y",
            "daytrade_volume_shares": _parse_num(r[3]) or 0.0,
            "daytrade_buy_twd": _parse_num(r[4]) or 0.0,
            "daytrade_sell_twd": _parse_num(r[5]) or 0.0,
        }
    return out


def parse_punish_active(payload: dict[str, Any], target_iso: str) -> set[str]:
    """解析 TWSE 處置有價證券公告，回傳於 target_iso 生效中之處置股代號集合。"""
    if not isinstance(payload, dict) or payload.get("stat") != "OK" or not payload.get("data"):
        return set()
    active: set[str] = set()
    for r in payload["data"]:
        if not isinstance(r, list) or len(r) < 7:
            continue
        code = str(r[2]).strip()
        if not re.match(r"^\d{4}$", code):
            continue
        period_str = str(r[6]).strip()
        if not period_str:
            continue
        m = re.search(
            r"(\d{2,3}[./-]\d{1,2}[./-]\d{1,2})\s*[～~至-]\s*(\d{2,3}[./-]\d{1,2}[./-]\d{1,2})",
            period_str,
        )
        if not m:
            continue
        start_iso = _normalize_iso_date(m.group(1))
        end_iso = _normalize_iso_date(m.group(2))
        if start_iso and end_iso and start_iso <= target_iso <= end_iso:
            active.add(code)
    return active


def parse_notice_recent(payload: dict[str, Any], target_iso: str | None = None) -> set[str]:
    """解析 TWSE 注意交易資訊公告，回傳注意股代號集合（若有 target_iso 則過濾 <= target_iso）。"""
    if not isinstance(payload, dict) or payload.get("stat") != "OK" or not payload.get("data"):
        return set()
    codes: set[str] = set()
    for r in payload["data"]:
        if not isinstance(r, list) or len(r) < 6:
            continue
        code = str(r[1]).strip()
        if not code:
            continue
        if target_iso:
            rec_iso = _normalize_iso_date(r[5])
            if rec_iso and rec_iso > target_iso:
                continue
        codes.add(code)
    return codes


def fetch_twse_t86_per_stock(
    target_dt: datetime,
    watchlist_codes: set[str] | None = None,
) -> dict[str, Any]:
    """抓取 TWSE T86 個股三大法人買賣超（含回退標記與優雅降級）。"""
    requested_date = target_dt.strftime("%Y-%m-%d")
    cursor = target_dt
    wl_set = set(watchlist_codes or set())
    for _ in range(8):
        if cursor.weekday() >= 5:
            cursor -= timedelta(days=1)
            continue
        ymd = cursor.strftime("%Y%m%d")
        url = f"https://www.twse.com.tw/rwd/zh/fund/T86?response=json&date={ymd}&selectType=ALLBUT0999"
        try:
            payload = _http_get_json(url, timeout=22)
            parsed = parse_t86_per_stock(payload)
            if parsed:
                data_date = _normalize_iso_date(payload.get("date", ymd)) or cursor.strftime("%Y-%m-%d")
                if data_date > requested_date:
                    # 防未來資料：payload 日期晚於請求日 → 拒收並回退前一日
                    cursor -= timedelta(days=1)
                    continue
                is_stale_date = data_date != requested_date
                common_rows = [v for k, v in parsed.items() if _is_common_stock_code(k)]
                top_buy = sorted(common_rows, key=lambda x: x["inst_total_net_shares"], reverse=True)[:10]
                top_sell = sorted(common_rows, key=lambda x: x["inst_total_net_shares"])[:10]
                return {
                    "status": "非當日資料(已回退)" if is_stale_date else "已收盤",
                    "requested_date": requested_date,
                    "data_date": data_date,
                    "is_stale_date": is_stale_date,
                    "source": "TWSE T86",
                    "stock_count": len(parsed),
                    "watchlist": {c: parsed[c] for c in wl_set if c in parsed},
                    "top_inst_buy_10": top_buy,
                    "top_inst_sell_10": top_sell,
                    "_all_stocks": parsed,
                }
        except Exception:
            pass
        cursor -= timedelta(days=1)
    return {
        "status": "無法確認",
        "requested_date": requested_date,
        "data_date": None,
        "is_stale_date": True,
        "source": "TWSE T86",
        "stock_count": 0,
        "watchlist": {},
        "top_inst_buy_10": [],
        "top_inst_sell_10": [],
        "_all_stocks": {},
    }


def fetch_twse_mi_margn(
    target_dt: datetime,
    watchlist_codes: set[str] | None = None,
) -> dict[str, Any]:
    """抓取 TWSE MI_MARGN 個股融資融券明細。"""
    requested_date = target_dt.strftime("%Y-%m-%d")
    cursor = target_dt
    wl_set = set(watchlist_codes or set())
    for _ in range(8):
        if cursor.weekday() >= 5:
            cursor -= timedelta(days=1)
            continue
        ymd = cursor.strftime("%Y%m%d")
        url = f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?response=json&date={ymd}&selectType=ALL"
        try:
            payload = _http_get_json(url, timeout=22)
            parsed = parse_mi_margn(payload)
            if parsed:
                data_date = _normalize_iso_date(payload.get("date", ymd)) or cursor.strftime("%Y-%m-%d")
                if data_date > requested_date:
                    # 防未來資料：payload 日期晚於請求日 → 拒收並回退前一日
                    cursor -= timedelta(days=1)
                    continue
                is_stale_date = data_date != requested_date
                return {
                    "status": "非當日資料(已回退)" if is_stale_date else "已收盤",
                    "requested_date": requested_date,
                    "data_date": data_date,
                    "is_stale_date": is_stale_date,
                    "source": "TWSE MI_MARGN",
                    "stock_count": len(parsed),
                    "watchlist": {c: parsed[c] for c in wl_set if c in parsed},
                    "_all_stocks": parsed,
                }
        except Exception:
            pass
        cursor -= timedelta(days=1)
    return {
        "status": "無法確認",
        "requested_date": requested_date,
        "data_date": None,
        "is_stale_date": True,
        "source": "TWSE MI_MARGN",
        "stock_count": 0,
        "watchlist": {},
        "_all_stocks": {},
    }


def fetch_twse_bwibbu(
    target_dt: datetime,
    watchlist_codes: set[str] | None = None,
) -> dict[str, Any]:
    """抓取 TWSE BWIBBU_d 個股本益比、殖利率與股價淨值比。"""
    requested_date = target_dt.strftime("%Y-%m-%d")
    cursor = target_dt
    wl_set = set(watchlist_codes or set())
    for _ in range(8):
        if cursor.weekday() >= 5:
            cursor -= timedelta(days=1)
            continue
        ymd = cursor.strftime("%Y%m%d")
        url = f"https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?response=json&date={ymd}&selectType=ALL"
        try:
            payload = _http_get_json(url, timeout=22)
            parsed = parse_bwibbu(payload)
            if parsed:
                data_date = _normalize_iso_date(payload.get("date", ymd)) or cursor.strftime("%Y-%m-%d")
                if data_date > requested_date:
                    # 防未來資料：payload 日期晚於請求日 → 拒收並回退前一日
                    cursor -= timedelta(days=1)
                    continue
                is_stale_date = data_date != requested_date
                return {
                    "status": "非當日資料(已回退)" if is_stale_date else "已收盤",
                    "requested_date": requested_date,
                    "data_date": data_date,
                    "is_stale_date": is_stale_date,
                    "source": "TWSE BWIBBU_d",
                    "stock_count": len(parsed),
                    "watchlist": {c: parsed[c] for c in wl_set if c in parsed},
                    "_all_stocks": parsed,
                }
        except Exception:
            pass
        cursor -= timedelta(days=1)
    return {
        "status": "無法確認",
        "requested_date": requested_date,
        "data_date": None,
        "is_stale_date": True,
        "source": "TWSE BWIBBU_d",
        "stock_count": 0,
        "watchlist": {},
        "_all_stocks": {},
    }


def fetch_twse_twtb4u(
    target_dt: datetime,
    watchlist_codes: set[str] | None = None,
) -> dict[str, Any]:
    """抓取 TWSE TWTB4U 個股當沖成交量值與暫停當沖標記。"""
    requested_date = target_dt.strftime("%Y-%m-%d")
    cursor = target_dt
    wl_set = set(watchlist_codes or set())
    for _ in range(8):
        if cursor.weekday() >= 5:
            cursor -= timedelta(days=1)
            continue
        ymd = cursor.strftime("%Y%m%d")
        url = f"https://www.twse.com.tw/rwd/zh/dayTrading/TWTB4U?response=json&date={ymd}"
        try:
            payload = _http_get_json(url, timeout=22)
            parsed = parse_twtb4u(payload)
            if parsed:
                data_date = _normalize_iso_date(payload.get("date", ymd)) or cursor.strftime("%Y-%m-%d")
                if data_date > requested_date:
                    # 防未來資料：payload 日期晚於請求日 → 拒收並回退前一日
                    cursor -= timedelta(days=1)
                    continue
                is_stale_date = data_date != requested_date
                return {
                    "status": "非當日資料(已回退)" if is_stale_date else "已收盤",
                    "requested_date": requested_date,
                    "data_date": data_date,
                    "is_stale_date": is_stale_date,
                    "source": "TWSE TWTB4U",
                    "stock_count": len(parsed),
                    "watchlist": {c: parsed[c] for c in wl_set if c in parsed},
                    "_all_stocks": parsed,
                }
        except Exception:
            pass
        cursor -= timedelta(days=1)
    return {
        "status": "無法確認",
        "requested_date": requested_date,
        "data_date": None,
        "is_stale_date": True,
        "source": "TWSE TWTB4U",
        "stock_count": 0,
        "watchlist": {},
        "_all_stocks": {},
    }


def fetch_twse_punish_notice(target_dt: datetime) -> dict[str, Any]:
    """抓取 TWSE 官方處置股（35 日回溯）與注意股（7 日回溯）清單。"""
    target_iso = target_dt.strftime("%Y-%m-%d")
    end_ymd = target_dt.strftime("%Y%m%d")
    punish_start = (target_dt - timedelta(days=35)).strftime("%Y%m%d")
    notice_start = (target_dt - timedelta(days=7)).strftime("%Y%m%d")

    punish_codes: set[str] = set()
    notice_codes: set[str] = set()
    punish_ok = False
    notice_ok = False

    try:
        p_url = (
            f"https://www.twse.com.tw/rwd/zh/announcement/punish"
            f"?response=json&startDate={punish_start}&endDate={end_ymd}"
        )
        p_payload = _http_get_json(p_url, timeout=18)
        if p_payload.get("stat") == "OK":
            punish_codes = parse_punish_active(p_payload, target_iso)
            punish_ok = True
    except Exception:
        pass

    try:
        n_url = (
            f"https://www.twse.com.tw/rwd/zh/announcement/notice"
            f"?response=json&startDate={notice_start}&endDate={end_ymd}"
        )
        n_payload = _http_get_json(n_url, timeout=18)
        if n_payload.get("stat") == "OK":
            notice_codes = parse_notice_recent(n_payload, target_iso)
            notice_ok = True
    except Exception:
        pass

    return {
        "status": "已確認" if (punish_ok or notice_ok) else "無法確認",
        "requested_date": target_iso,
        "source": "TWSE punish/notice",
        "punish_codes": sorted(punish_codes),
        "notice_codes": sorted(notice_codes),
        "punish_count": len(punish_codes),
        "notice_count": len(notice_codes),
    }


def fetch_tpex_close(target_dt: datetime | None = None) -> dict[str, Any]:
    """抓取櫃買中心（TPEx）官方收盤指數 OpenAPI（具日期過濾 <= target_date，絕不洩漏未來日期）。"""
    ref_dt = target_dt or taipei_now()
    target_iso = ref_dt.strftime("%Y-%m-%d")
    url = "https://www.tpex.org.tw/openapi/v1/tpex_index"
    try:
        rows = _http_get_json(url, timeout=18)
        if isinstance(rows, dict):
            matched_dict: list[tuple[str, dict[str, Any]]] = []
            for tbl in rows.get("tables") or []:
                if not isinstance(tbl, dict):
                    continue
                for r in tbl.get("data") or []:
                    if not isinstance(r, list) or not r:
                        continue
                    iso = _normalize_iso_date(r[0])
                    if iso and iso <= target_iso:
                        matched_dict.append(
                            (
                                iso,
                                {
                                    "Date": str(r[0]).strip(),
                                    "Close": r[1] if len(r) > 1 else None,
                                    "Change": r[2] if len(r) > 2 else None,
                                    "Turnover": r[3] if len(r) > 3 else None,
                                },
                            )
                        )
            if not matched_dict and rows.get("date"):
                iso = _normalize_iso_date(rows.get("date"))
                if iso and iso <= target_iso:
                    matched_dict.append((iso, {"Date": str(rows.get("date")).strip()}))
            if matched_dict:
                matched_dict.sort(key=lambda x: x[0])
                data_date, latest = matched_dict[-1]
                is_stale_date = data_date != target_iso
                return {
                    "status": "非當日資料(已回退)" if is_stale_date else "已收盤",
                    "requested_date": target_iso,
                    "data_date": data_date,
                    "is_stale_date": is_stale_date,
                    "source": "TPEx OpenAPI tpex_index",
                    "source_url": "https://www.tpex.org.tw/",
                    "latest": latest,
                }
        if isinstance(rows, list) and rows:
            matched: list[tuple[str, dict[str, Any]]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_date = row.get("Date") or row.get("date")
                iso = _normalize_iso_date(raw_date)
                if iso and iso <= target_iso:
                    matched.append((iso, row))
            if not matched:
                return {
                    "status": "無法確認",
                    "requested_date": target_iso,
                    "data_date": None,
                    "is_stale_date": True,
                    "source": "TPEx OpenAPI tpex_index",
                    "source_url": "https://www.tpex.org.tw/",
                    "latest": None,
                }
            matched.sort(key=lambda x: x[0])
            data_date, latest = matched[-1]
            is_stale_date = data_date != target_iso
            return {
                "status": "非當日資料(已回退)" if is_stale_date else "已收盤",
                "requested_date": target_iso,
                "data_date": data_date,
                "is_stale_date": is_stale_date,
                "source": "TPEx OpenAPI tpex_index",
                "source_url": "https://www.tpex.org.tw/",
                "latest": latest,
            }
    except Exception as exc:
        return {
            "status": "無法確認",
            "requested_date": target_iso,
            "data_date": None,
            "is_stale_date": True,
            "source": "TPEx OpenAPI",
            "error": str(exc),
            "latest": None,
        }
    return {
        "status": "無法確認",
        "requested_date": target_iso,
        "data_date": None,
        "is_stale_date": True,
        "source": "TPEx OpenAPI",
        "latest": None,
    }


def collect_all_postmarket_facts(target_date: str, watchlist_codes: set[str]) -> dict[str, Any]:
    now_tp = taipei_now()
    target_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=TAIPEI_TZ)

    fmtqik = fetch_fmtqik_with_averages(target_dt)
    mi_index = fetch_mi_index_close(target_dt, watchlist_codes, include_all_stocks=True)
    bfi82u = fetch_twse_bfi82u_close(target_dt)
    t86 = fetch_twse_t86_per_stock(target_dt, watchlist_codes)
    mi_margn = fetch_twse_mi_margn(target_dt, watchlist_codes)
    bwibbu = fetch_twse_bwibbu(target_dt, watchlist_codes)
    twtb4u = fetch_twse_twtb4u(target_dt, watchlist_codes)
    punish_notice = fetch_twse_punish_notice(target_dt)
    tpex = fetch_tpex_close(target_dt)

    all_stocks_ohlc = mi_index.pop("all_stocks_ohlc", {})
    all_t86 = t86.pop("_all_stocks", {})
    all_margn = mi_margn.pop("_all_stocks", {})
    all_bwibbu = bwibbu.pop("_all_stocks", {})
    all_twtb4u = twtb4u.pop("_all_stocks", {})

    source_map = {
        "twse_fmtqik": fmtqik,
        "twse_mi_index": mi_index,
        "twse_institutional_bfi82u": bfi82u,
        "twse_t86": t86,
        "twse_mi_margn": mi_margn,
        "twse_bwibbu": bwibbu,
        "twse_twtb4u": twtb4u,
        "tpex_close": tpex,
    }
    stale_sources = [
        name for name, obj in source_map.items()
        if isinstance(obj, dict)
        and obj.get("is_stale_date") is True
        and (obj.get("data_date") is not None or name in PRIMARY_CLOSE_SOURCES)
    ]

    return {
        "target_date": target_date,
        "collected_at_taipei": now_tp.strftime("%Y-%m-%d %H:%M:%S Asia/Taipei"),
        "is_stale_date": bool(stale_sources),
        "stale_sources": stale_sources,
        "twse_fmtqik": fmtqik,
        "twse_mi_index": mi_index,
        "twse_institutional_bfi82u": bfi82u,
        "twse_t86": t86,
        "twse_mi_margn": mi_margn,
        "twse_bwibbu": bwibbu,
        "twse_twtb4u": twtb4u,
        "twse_punish_notice": punish_notice,
        "tpex_close": tpex,
        "_market_snapshot": {
            "date": target_date,
            "stocks": all_stocks_ohlc,
            "t86": all_t86,
            "mi_margn": all_margn,
            "bwibbu": all_bwibbu,
            "twtb4u": all_twtb4u,
            "punish_codes": sorted(set(punish_notice.get("punish_codes") or [])),
            "notice_codes": sorted(set(punish_notice.get("notice_codes") or [])),
        },
    }


PRIMARY_CLOSE_SOURCES: tuple[str, ...] = ("twse_fmtqik", "twse_mi_index")


def has_stale_primary_close_facts(close_facts: dict[str, Any] | None) -> bool:
    """判定核心收盤價來源（twse_mi_index / twse_fmtqik）是否陳舊。

    盤後 17:41～19:35 TST 執行時，twse_mi_margn（融資融券）與 twse_twtb4u（當沖）
    往往尚未公布（約 20:00～21:00 TST 後更新），會導致頂層 is_stale_date=True。
    唯有核心價位來源陳舊（或無明細且頂層明確標記過期）時才應中止歸檔與推播。
    """
    if not isinstance(close_facts, dict):
        return True

    primary_flags: list[bool] = []
    for name in PRIMARY_CLOSE_SOURCES:
        sub = close_facts.get(name)
        if isinstance(sub, dict) and isinstance(sub.get("is_stale_date"), bool):
            flag = sub["is_stale_date"]
            if flag is True:
                return True
            primary_flags.append(flag)

    stale_sources = close_facts.get("stale_sources") or []
    if isinstance(stale_sources, list) and any(
        src in PRIMARY_CLOSE_SOURCES for src in stale_sources
    ):
        return True

    if (
        close_facts.get("is_stale_date") is True
        and not stale_sources
        and not primary_flags
    ):
        return True

    return False


def is_valid_postmarket_close_facts(close_facts: dict[str, Any] | None) -> bool:
    """判定盤後收盤事實檔是否可視為有效歸檔（與 daily-postmarket.yml 去重守衛一致）。"""
    if not isinstance(close_facts, dict):
        return False

    stale_sources = close_facts.get("stale_sources") or []
    if isinstance(stale_sources, list) and any(
        src in PRIMARY_CLOSE_SOURCES for src in stale_sources
    ):
        return False

    primary_flags: list[bool] = []
    for name in PRIMARY_CLOSE_SOURCES:
        sub = close_facts.get(name)
        if isinstance(sub, dict) and isinstance(sub.get("is_stale_date"), bool):
            primary_flags.append(sub["is_stale_date"])

    if primary_flags:
        return all(flag is False for flag in primary_flags)

    return close_facts.get("is_stale_date") is False
