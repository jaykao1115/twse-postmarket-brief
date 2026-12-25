"""純 Python 標準函式庫實作之多日滾動籌碼與 PIT 集保大戶面板載入器（twse-postmarket-brief）。

設計原則：
1. 100% 純 Python 3.12 標準函式庫，無任何外部網路依賴，缺檔或毀損時優雅降級。
2. 嚴格 Point-in-Time (PIT) 防前視偏差：
   - 盤後模式（mode="postmarket"，預設）：僅納入 `<= as_of_date` 之歷史交易日。
   - 盤前模式（mode="premarket"）：僅納入嚴格 `< as_of_date` 之歷史交易日。
   - TDCC 集保大戶週檔：僅納入 `pit_effective_date <= as_of_date`（無此欄時採 `data_date_iso < as_of_date`）。
3. 主力定義（官方 TWSE T86）：主動主力 = `外資 + 投信 + 自營商(自行買賣)`，排除被動權證避險（`dealer_hedge`）。
4. 大戶定義（官方 TDCC OpenData 1-5）：套用公司行動／ETF 異常過濾器
   （`total_holders < 100`、`whale_400_pct >= 99.5`、或總股數變動 > 25%）。
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
from pathlib import Path
from typing import Any

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COMPACT_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def _is_iso_date(val: Any) -> bool:
    return isinstance(val, str) and bool(_ISO_DATE_RE.match(val.strip()))


def _normalize_date(val: Any) -> str:
    s = str(val or "").strip()
    if _ISO_DATE_RE.match(s):
        return s
    m = _COMPACT_DATE_RE.match(s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return ""


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _safe_load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _default_sibling_pulse_data_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "twse-pulse" / "public" / "data"


def is_tdcc_anomaly(cur: dict[str, Any], base: dict[str, Any]) -> bool:
    """判斷 TDCC 大戶變動是否為併購／減資／下市重組／極端集中之公司行動異常。"""
    cur_holders = _safe_float(cur.get("total_holders"))
    base_holders = _safe_float(base.get("total_holders"))
    cur_w400 = _safe_float(cur.get("whale_400_pct"))
    cur_shares = _safe_float(cur.get("total_shares"))
    base_shares = _safe_float(base.get("total_shares"))

    if cur_holders is None or cur_holders < 100:
        return True
    if base_holders is None or base_holders < 100:
        return True
    if cur_w400 is not None and cur_w400 >= 99.5:
        return True
    if cur_shares is not None and base_shares is not None:
        denom = max(base_shares, 1.0)
        if abs(cur_shares - base_shares) / denom > 0.25:
            return True
    return False


def compute_whale_accum_tdcc(
    w400_cum_pp: float | None,
    w1000_cum_pp: float | None = 0.0,
    ret_lt50_cum_pp: float | None = 0.0,
    is_anomaly: bool = False,
) -> float | None:
    """計算集保大戶累積買進複合因子分數（異常標的回傳 None）。"""
    if is_anomaly:
        return None
    w400 = _safe_float(w400_cum_pp)
    if w400 is None:
        return None
    w1000 = _safe_float(w1000_cum_pp) or 0.0
    ret50 = _safe_float(ret_lt50_cum_pp) or 0.0
    return round(0.60 * w400 + 0.25 * w1000 - 0.15 * ret50, 6)


def compute_main_force_accum_5d_adv20(
    mf_5d_net_val: float | None,
    adv20_twd: float | None,
    *,
    mf_streak_days: int = 0,
    mf_buy_days_5d: int = 0,
    mg_5d_diff_lots: float | None = None,
    mf_5d_lots: float = 0.0,
) -> float | None:
    """計算主動主力 5 日累積買進強度（對齊 ADV20 並納入連續性與散戶融資反向背離加權）。"""
    net_val = _safe_float(mf_5d_net_val)
    adv20 = _safe_float(adv20_twd)
    if net_val is None or adv20 is None or adv20 <= 0.0:
        return None

    base = net_val / adv20
    if base > 0.0:
        streak = max(int(mf_streak_days or 0), 0)
        buy_days = max(int(mf_buy_days_5d or 0), 0)
        continuity_mult = 1.0 + 0.08 * min(streak, 5) + 0.04 * max(buy_days - 2, 0)

        mg = _safe_float(mg_5d_diff_lots)
        if mg is not None:
            if mg <= 0.0:
                margin_mult = 1.15  # 主力買、散戶融資退
            elif mf_5d_lots > 0.0 and mg > mf_5d_lots:
                margin_mult = 0.90  # 散戶融資追價大於主力買超
            else:
                margin_mult = 1.0
        else:
            margin_mult = 1.0
        return round(base * continuity_mult * margin_mult, 6)

    return round(base, 6)


def _is_tdcc_snapshot_pit_valid(snap: dict[str, Any], as_of_date: str) -> bool:
    if not _is_iso_date(as_of_date):
        return False
    pit_eff = _normalize_date(snap.get("pit_effective_date"))
    if pit_eff:
        return pit_eff <= as_of_date
    data_iso = _normalize_date(snap.get("data_date_iso") or snap.get("data_date"))
    if data_iso:
        return data_iso < as_of_date
    return False


def load_pit_tdcc_panel(
    as_of_date: str,
    tdcc_dir: Path | str | None = None,
    max_weeks: int = 4,
) -> dict[str, Any]:
    """嚴格依 PIT 規則載入 TDCC 週度集保大戶資料並計算多週累積買進與異常旗標。"""
    norm_as_of = _normalize_date(as_of_date)
    if not norm_as_of:
        return {"status": "invalid_as_of_date", "as_of_date": as_of_date, "weeks_window": 0, "by_code": {}}

    if tdcc_dir is not None:
        resolved_dir = Path(tdcc_dir)
    else:
        env_dir = os.getenv("TWSE_TDCC_DIR", "").strip()
        resolved_dir = Path(env_dir) if env_dir else (_default_sibling_pulse_data_dir() / "tdcc")

    if not resolved_dir.is_dir():
        return {"status": "unavailable", "as_of_date": norm_as_of, "weeks_window": 0, "by_code": {}}

    snapshots: list[tuple[str, dict[str, Any]]] = []
    for fp in sorted(resolved_dir.glob("tdcc_*.json")):
        snap = _safe_load_json(fp)
        if not snap or not isinstance(snap.get("stocks"), dict):
            continue
        if not _is_tdcc_snapshot_pit_valid(snap, norm_as_of):
            continue
        sort_date = _normalize_date(snap.get("data_date_iso") or snap.get("data_date"))
        if sort_date:
            snapshots.append((sort_date, snap))

    if snapshots:
        dedup: dict[str, dict[str, Any]] = {d: s for d, s in snapshots}
        ordered_dates = sorted(dedup.keys())[-max(int(max_weeks), 1) :]
        window_snaps = [dedup[d] for d in ordered_dates]
        cur_snap = window_snaps[-1]
        cur_stocks: dict[str, Any] = cur_snap.get("stocks") or {}

        by_code: dict[str, dict[str, Any]] = {}
        for raw_code, cur_row in cur_stocks.items():
            if not isinstance(cur_row, dict):
                continue
            code = str(raw_code).strip()
            if not code:
                continue

            series: list[dict[str, Any]] = []
            for s in window_snaps:
                row = (s.get("stocks") or {}).get(code)
                if isinstance(row, dict):
                    series.append(row)
            if not series:
                continue

            cur = series[-1]
            base = series[0]
            prev = series[-2] if len(series) >= 2 else cur
            anomaly = is_tdcc_anomaly(cur, base)

            cur_w400 = _safe_float(cur.get("whale_400_pct")) or 0.0
            base_w400 = _safe_float(base.get("whale_400_pct")) or 0.0
            prev_w400 = _safe_float(prev.get("whale_400_pct")) or 0.0
            w400_1w_pp = round(cur_w400 - prev_w400, 4) if len(series) >= 2 else 0.0
            w400_cum_pp = round(cur_w400 - base_w400, 4) if len(series) >= 2 else 0.0

            cur_w400_sh = _safe_float(cur.get("whale_400_shares"))
            base_w400_sh = _safe_float(base.get("whale_400_shares"))
            w400_cum_lots = (
                int(round((cur_w400_sh - base_w400_sh) / 1000.0))
                if (len(series) >= 2 and cur_w400_sh is not None and base_w400_sh is not None)
                else 0
            )

            cur_w1000 = _safe_float(cur.get("whale_1000_pct")) or 0.0
            base_w1000 = _safe_float(base.get("whale_1000_pct")) or 0.0
            w1000_cum_pp = round(cur_w1000 - base_w1000, 4) if len(series) >= 2 else 0.0

            cur_w1000_sh = _safe_float(cur.get("whale_1000_shares"))
            base_w1000_sh = _safe_float(base.get("whale_1000_shares"))
            w1000_cum_lots = (
                int(round((cur_w1000_sh - base_w1000_sh) / 1000.0))
                if (len(series) >= 2 and cur_w1000_sh is not None and base_w1000_sh is not None)
                else 0
            )

            cur_ret50 = _safe_float(cur.get("retail_lt50_pct")) or 0.0
            base_ret50 = _safe_float(base.get("retail_lt50_pct")) or 0.0
            ret50_cum_pp = round(cur_ret50 - base_ret50, 4) if len(series) >= 2 else 0.0

            cur_holders = int(_safe_float(cur.get("total_holders")) or 0)
            base_holders = int(_safe_float(base.get("total_holders")) or 0)
            holders_cum_diff = cur_holders - base_holders if len(series) >= 2 else 0

            streak_w = 0
            for idx in range(len(window_snaps) - 1, 0, -1):
                w_cur = (window_snaps[idx].get("stocks") or {}).get(code)
                w_prv = (window_snaps[idx - 1].get("stocks") or {}).get(code)
                if not isinstance(w_cur, dict) or not isinstance(w_prv, dict):
                    break
                p_cur = _safe_float(w_cur.get("whale_400_pct"))
                p_prv = _safe_float(w_prv.get("whale_400_pct"))
                if p_cur is not None and p_prv is not None and p_cur > p_prv:
                    streak_w += 1
                else:
                    break

            whale_factor = (
                compute_whale_accum_tdcc(w400_cum_pp, w1000_cum_pp, ret50_cum_pp, is_anomaly=anomaly)
                if len(series) >= 2
                else None
            )

            by_code[code] = {
                "w400_pct": round(cur_w400, 4),
                "w400_1w_pp": w400_1w_pp,
                "whale_400_cum_diff_pp": w400_cum_pp,
                "whale_400_cum_lots": w400_cum_lots,
                "w1000_pct": round(cur_w1000, 4),
                "whale_1000_cum_diff_pp": w1000_cum_pp,
                "whale_1000_cum_lots": w1000_cum_lots,
                "retail_lt50_cum_diff_pp": ret50_cum_pp,
                "holders": cur_holders,
                "holders_cum_diff": holders_cum_diff,
                "whale_streak_weeks": streak_w,
                "weeks_window": len(series),
                "tdcc_is_anomaly": anomaly,
                "whale_accum_tdcc": whale_factor,
            }

        return {
            "status": "ok",
            "source": "tdcc_archive_snapshots",
            "as_of_date": norm_as_of,
            "data_date_iso": ordered_dates[-1],
            "base_data_date_iso": ordered_dates[0],
            "pit_effective_date": _normalize_date(cur_snap.get("pit_effective_date")),
            "weeks_window": len(ordered_dates),
            "stock_count": len(by_code),
            "by_code": by_code,
        }

    # 備援：若目錄僅有 latest.json（含 M2 by_code 結構），仍須嚴格檢查 PIT
    latest = _safe_load_json(resolved_dir / "latest.json")
    if latest and _is_tdcc_snapshot_pit_valid(latest, norm_as_of) and isinstance(latest.get("by_code"), dict):
        by_code = {}
        weeks_win = int(_safe_float(latest.get("weeks_window")) or 2)
        for raw_code, row in latest["by_code"].items():
            if not isinstance(row, dict):
                continue
            code = str(raw_code).strip()
            if not code:
                continue
            holders = _safe_float(row.get("holders"))
            w400_pct = _safe_float(row.get("w400_pct"))
            anomaly = bool(row.get("is_anomaly", False))
            if (holders is not None and holders < 100) or (w400_pct is not None and w400_pct >= 99.5):
                anomaly = True

            w400_cum_pp = _safe_float(row.get("w400_cum_pp"))
            w1000_cum_pp = _safe_float(row.get("w1000_cum_pp")) or 0.0
            ret50_cum_pp = _safe_float(row.get("ret_lt50_cum_pp")) or 0.0
            whale_factor = compute_whale_accum_tdcc(
                w400_cum_pp,
                w1000_cum_pp,
                ret50_cum_pp,
                is_anomaly=anomaly,
            )
            by_code[code] = {
                "w400_pct": w400_pct,
                "w400_1w_pp": _safe_float(row.get("w400_1w_pp")),
                "whale_400_cum_diff_pp": w400_cum_pp,
                "whale_400_cum_lots": int(round(_safe_float(row.get("w400_cum_lots")) or 0)),
                "w1000_pct": _safe_float(row.get("w1000_pct")),
                "whale_1000_cum_diff_pp": w1000_cum_pp,
                "whale_1000_cum_lots": int(round(_safe_float(row.get("w1000_cum_lots")) or 0)),
                "retail_lt50_cum_diff_pp": ret50_cum_pp,
                "holders": int(holders) if holders is not None else 0,
                "holders_cum_diff": int(round(_safe_float(row.get("holders_cum_diff")) or 0)),
                "whale_streak_weeks": int(round(_safe_float(row.get("streak_w")) or 0)),
                "weeks_window": int(round(_safe_float(row.get("weeks_window")) or weeks_win)),
                "tdcc_is_anomaly": anomaly,
                "whale_accum_tdcc": whale_factor,
            }
        return {
            "status": "ok",
            "source": "tdcc_latest_json",
            "as_of_date": norm_as_of,
            "data_date_iso": _normalize_date(latest.get("data_date_iso") or latest.get("data_date")),
            "pit_effective_date": _normalize_date(latest.get("pit_effective_date")),
            "weeks_window": weeks_win,
            "stock_count": len(by_code),
            "by_code": by_code,
        }

    return {"status": "no_pit_valid_snapshots", "as_of_date": norm_as_of, "weeks_window": 0, "by_code": {}}


def _date_allowed(trade_date: str, as_of_date: str, strict_before: bool) -> bool:
    if not _is_iso_date(trade_date) or not _is_iso_date(as_of_date):
        return False
    return (trade_date < as_of_date) if strict_before else (trade_date <= as_of_date)


def _extract_active_mf_lots_from_t86_row(t86_row: dict[str, Any]) -> tuple[float | None, float | None]:
    """從 T86 個股列計算 (active_mf_lots, inst_total_lots)，優先排除自營商避險。"""
    f_sh = _safe_float(t86_row.get("foreign_net_shares"))
    t_sh = _safe_float(t86_row.get("trust_net_shares"))
    ds_sh = _safe_float(t86_row.get("dealer_self_net_shares"))
    dh_sh = _safe_float(t86_row.get("dealer_hedge_net_shares"))
    d_sh = _safe_float(t86_row.get("dealer_net_shares"))
    inst_sh = _safe_float(t86_row.get("inst_total_net_shares"))

    inst_lots = (inst_sh / 1000.0) if inst_sh is not None else _safe_float(t86_row.get("inst_total_lots"))

    if ds_sh is not None:
        mf_sh = (f_sh or 0.0) + (t_sh or 0.0) + ds_sh
        return mf_sh / 1000.0, (inst_lots if inst_lots is not None else mf_sh / 1000.0)
    if d_sh is not None and dh_sh is not None:
        mf_sh = (f_sh or 0.0) + (t_sh or 0.0) + (d_sh - dh_sh)
        return mf_sh / 1000.0, (inst_lots if inst_lots is not None else ((f_sh or 0.0) + (t_sh or 0.0) + d_sh) / 1000.0)
    if f_sh is not None or t_sh is not None or d_sh is not None:
        mf_sh = (f_sh or 0.0) + (t_sh or 0.0) + (d_sh or 0.0)
        return mf_sh / 1000.0, (inst_lots if inst_lots is not None else mf_sh / 1000.0)
    if inst_lots is not None:
        return inst_lots, inst_lots
    return None, None


def _merge_day_entry(
    daily_map: dict[str, dict[str, dict[str, Any]]],
    trade_date: str,
    code: str,
    entry: dict[str, Any],
    *,
    prefer_mf_override: bool = False,
) -> None:
    c = str(code or "").strip()
    if not c or not _is_iso_date(trade_date):
        return
    day_bucket = daily_map.setdefault(trade_date, {})
    cur = day_bucket.setdefault(c, {})
    for k, v in entry.items():
        if v is None:
            continue
        if k in {"mf_lots", "inst_lots", "mg_diff"} and prefer_mf_override:
            cur[k] = v
        elif cur.get(k) is None:
            cur[k] = v


def _ingest_market_facts_dict(
    daily_map: dict[str, dict[str, dict[str, Any]]],
    facts: dict[str, Any],
    as_of_date: str,
    strict_before: bool,
) -> None:
    mi = facts.get("mi_index") if isinstance(facts.get("mi_index"), dict) else {}
    trade_date = _normalize_date(
        facts.get("anchor_trade_date") or mi.get("date") or facts.get("as_of_date")
    )
    if not _date_allowed(trade_date, as_of_date, strict_before):
        return

    raw_stocks = mi.get("stocks") or facts.get("stocks") or {}
    if isinstance(raw_stocks, list):
        stocks_dict = {
            str(item["code"]).strip(): item
            for item in raw_stocks
            if isinstance(item, dict) and item.get("code")
        }
    elif isinstance(raw_stocks, dict):
        stocks_dict = raw_stocks
    else:
        stocks_dict = {}

    t86_by_code = ((facts.get("twse_t86_latest") or {}).get("by_code") or {}) if isinstance(facts.get("twse_t86_latest"), dict) else {}
    mg_by_code = ((facts.get("mi_margn") or {}).get("by_code") or {}) if isinstance(facts.get("mi_margn"), dict) else {}

    all_codes = set(stocks_dict.keys()) | set(t86_by_code.keys())
    for raw_code in all_codes:
        c = str(raw_code).strip()
        if not c:
            continue
        px = stocks_dict.get(raw_code) or stocks_dict.get(c) or {}
        if not isinstance(px, dict):
            px = {}
        t86_row = t86_by_code.get(raw_code) or t86_by_code.get(c) or {}
        if not isinstance(t86_row, dict):
            t86_row = {}
        mg_row = mg_by_code.get(raw_code) or mg_by_code.get(c) or {}
        if not isinstance(mg_row, dict):
            mg_row = {}

        close = _safe_float(px.get("close"))
        turnover = _safe_float(px.get("turnover_twd"))
        vol_sh = _safe_float(px.get("volume_shares"))
        vol_lots = (vol_sh / 1000.0) if vol_sh is not None else _safe_float(px.get("volume_lots"))
        if turnover is None and vol_lots is not None and close is not None and close > 0:
            turnover = vol_lots * 1000.0 * close
        if vol_lots is None and turnover is not None and close is not None and close > 0:
            vol_lots = turnover / (close * 1000.0)

        mf_lots, inst_lots = _extract_active_mf_lots_from_t86_row(t86_row or px)
        mg_diff = _safe_float(mg_row.get("margin_change"))
        if mg_diff is None:
            mg_diff = _safe_float(mg_row.get("mg_diff"))

        _merge_day_entry(
            daily_map,
            trade_date,
            c,
            {
                "close": close,
                "turnover_twd": turnover,
                "vol_lots": vol_lots,
                "ret_1d": _safe_float(px.get("ret_1d")),
                "high": _safe_float(px.get("high")),
                "low": _safe_float(px.get("low")),
                "industry_category": str(px.get("industry_category") or "").strip() or None,
                "mf_lots": mf_lots,
                "inst_lots": inst_lots,
                "mg_diff": mg_diff,
            },
        )


def _ingest_close_facts_dict(
    daily_map: dict[str, dict[str, dict[str, Any]]],
    cf: dict[str, Any],
    as_of_date: str,
    strict_before: bool,
) -> None:
    mi = cf.get("twse_mi_index") if isinstance(cf.get("twse_mi_index"), dict) else {}
    trade_date = _normalize_date(mi.get("data_date") or mi.get("date") or cf.get("target_date"))
    if not _date_allowed(trade_date, as_of_date, strict_before):
        return

    ohlc = mi.get("watchlist_official_ohlc") if isinstance(mi.get("watchlist_official_ohlc"), dict) else {}
    t86_block = cf.get("twse_t86") if isinstance(cf.get("twse_t86"), dict) else {}
    mg_block = cf.get("twse_mi_margn") if isinstance(cf.get("twse_mi_margn"), dict) else {}

    t86_rows: dict[str, dict[str, Any]] = {}
    if isinstance(t86_block.get("watchlist"), dict):
        for k, v in t86_block["watchlist"].items():
            if isinstance(v, dict):
                t86_rows[str(k).strip()] = v
    for lst_key in ("top_inst_buy_10", "top_inst_sell_10"):
        for item in t86_block.get(lst_key) or []:
            if isinstance(item, dict) and item.get("code"):
                t86_rows.setdefault(str(item["code"]).strip(), item)

    mg_rows: dict[str, dict[str, Any]] = {}
    if isinstance(mg_block.get("watchlist"), dict):
        for k, v in mg_block["watchlist"].items():
            if isinstance(v, dict):
                mg_rows[str(k).strip()] = v

    for raw_code in set(ohlc.keys()) | set(t86_rows.keys()):
        c = str(raw_code).strip()
        if not c:
            continue
        px = ohlc.get(raw_code) or ohlc.get(c) or {}
        if not isinstance(px, dict):
            px = {}
        t86_row = t86_rows.get(c) or {}
        mg_row = mg_rows.get(c) or {}

        close = _safe_float(px.get("close"))
        turnover = _safe_float(px.get("turnover_twd"))
        vol_sh = _safe_float(px.get("volume_shares"))
        vol_lots = (vol_sh / 1000.0) if vol_sh is not None else _safe_float(px.get("volume_lots"))
        if turnover is None and vol_lots is not None and close is not None and close > 0:
            turnover = vol_lots * 1000.0 * close
        mf_lots, inst_lots = _extract_active_mf_lots_from_t86_row(t86_row)
        mg_diff = _safe_float(mg_row.get("margin_change"))

        _merge_day_entry(
            daily_map,
            trade_date,
            c,
            {
                "close": close,
                "turnover_twd": turnover,
                "vol_lots": vol_lots,
                "ret_1d": _safe_float(px.get("ret_1d")),
                "high": _safe_float(px.get("high")),
                "low": _safe_float(px.get("low")),
                "mf_lots": mf_lots,
                "inst_lots": inst_lots,
                "mg_diff": mg_diff,
            },
        )


def _ingest_chip_history_json(
    daily_map: dict[str, dict[str, dict[str, Any]]],
    chip_hist: dict[str, Any],
    as_of_date: str,
    strict_before: bool,
) -> None:
    days = chip_hist.get("days")
    if not isinstance(days, dict):
        return
    for raw_date, stocks in days.items():
        trade_date = _normalize_date(raw_date)
        if not _date_allowed(trade_date, as_of_date, strict_before):
            continue
        if not isinstance(stocks, dict):
            continue
        for raw_code, row in stocks.items():
            if not isinstance(row, dict):
                continue
            c = str(raw_code).strip()
            if not c:
                continue
            f_lots = _safe_float(row.get("f_lots"))
            t_lots = _safe_float(row.get("t_lots"))
            ds_lots = _safe_float(row.get("ds_lots"))
            dh_lots = _safe_float(row.get("dh_lots"))
            if f_lots is not None or t_lots is not None or ds_lots is not None:
                mf_lots = (f_lots or 0.0) + (t_lots or 0.0) + (ds_lots or 0.0)
            else:
                mf_lots = _safe_float(row.get("mf_lots"))

            inst_lots = _safe_float(row.get("inst_lots"))
            if inst_lots is None and mf_lots is not None:
                inst_lots = mf_lots + (dh_lots or 0.0)

            close = _safe_float(row.get("close"))
            vol_lots = _safe_float(row.get("vol_lots"))
            turnover = _safe_float(row.get("turnover_twd"))
            if turnover is None and vol_lots is not None and close is not None and close > 0:
                turnover = vol_lots * 1000.0 * close

            _merge_day_entry(
                daily_map,
                trade_date,
                c,
                {
                    "close": close,
                    "turnover_twd": turnover,
                    "vol_lots": vol_lots,
                    "mf_lots": mf_lots,
                    "inst_lots": inst_lots,
                    "mg_diff": _safe_float(row.get("mg_diff")),
                },
                prefer_mf_override=True,
            )


def _ingest_postmarket_snapshot(
    daily_map: dict[str, dict[str, dict[str, Any]]],
    snapshot: dict[str, Any],
    trade_date: str,
    as_of_date: str,
    strict_before: bool,
) -> None:
    if not _date_allowed(trade_date, as_of_date, strict_before):
        return
    stocks = snapshot.get("stocks") if isinstance(snapshot.get("stocks"), dict) else {}
    t86 = snapshot.get("t86") if isinstance(snapshot.get("t86"), dict) else {}
    mg = snapshot.get("mi_margn") if isinstance(snapshot.get("mi_margn"), dict) else {}

    for raw_code in set(stocks.keys()) | set(t86.keys()):
        c = str(raw_code).strip()
        if not c:
            continue
        px = stocks.get(raw_code) or stocks.get(c) or {}
        if not isinstance(px, dict):
            px = {}
        t86_row = t86.get(raw_code) or t86.get(c) or {}
        if not isinstance(t86_row, dict):
            t86_row = {}
        mg_row = mg.get(raw_code) or mg.get(c) or {}
        if not isinstance(mg_row, dict):
            mg_row = {}

        close = _safe_float(px.get("close"))
        turnover = _safe_float(px.get("turnover_twd"))
        vol_sh = _safe_float(px.get("volume_shares"))
        vol_lots = (vol_sh / 1000.0) if vol_sh is not None else _safe_float(px.get("volume_lots"))
        if turnover is None and vol_lots is not None and close is not None and close > 0:
            turnover = vol_lots * 1000.0 * close
        mf_lots, inst_lots = _extract_active_mf_lots_from_t86_row(t86_row or px)
        mg_diff = _safe_float(mg_row.get("margin_change"))

        _merge_day_entry(
            daily_map,
            trade_date,
            c,
            {
                "close": close,
                "turnover_twd": turnover,
                "vol_lots": vol_lots,
                "ret_1d": _safe_float(px.get("ret_1d")),
                "high": _safe_float(px.get("high")),
                "low": _safe_float(px.get("low")),
                "industry_category": str(px.get("industry_category") or "").strip() or None,
                "mf_lots": mf_lots,
                "inst_lots": inst_lots,
                "mg_diff": mg_diff,
            },
        )


def build_chip_history_panel(
    as_of_date: str,
    *,
    mode: str = "postmarket",
    reports_dir: Path | str | None = None,
    chip_history_path: Path | str | None = None,
    tdcc_dir: Path | str | None = None,
    current_snapshot: dict[str, Any] | None = None,
    max_days: int = 20,
) -> dict[str, Any]:
    """建構嚴格 PIT 之多日滾動價量／主動主力／融資與集保大戶個股因子面板。"""
    norm_as_of = _normalize_date(as_of_date)
    strict_before = str(mode or "postmarket").strip().lower() == "premarket"

    if not norm_as_of:
        return {
            "as_of_date": as_of_date,
            "mode": mode,
            "dates": [],
            "tdcc_meta": {"status": "invalid_as_of_date"},
            "stocks": {},
        }

    daily_map: dict[str, dict[str, dict[str, Any]]] = {}

    # 1. 掃描本地歸檔報告（reports/*/twse_close_facts_*.json 與 market_facts_*.json）
    if reports_dir is not None:
        rdir = Path(reports_dir)
        if rdir.is_dir():
            for child in sorted(rdir.iterdir()):
                if not child.is_dir() or not _is_iso_date(child.name):
                    continue
                mf_data = _safe_load_json(child / f"market_facts_{child.name}.json")
                if mf_data:
                    _ingest_market_facts_dict(daily_map, mf_data, norm_as_of, strict_before)
                cf_data = _safe_load_json(child / f"twse_close_facts_{child.name}.json")
                if cf_data:
                    _ingest_close_facts_dict(daily_map, cf_data, norm_as_of, strict_before)

    # 2. 納入記憶體中當日最新快照（盤後 <= as_of_date；盤前 < as_of_date）
    if isinstance(current_snapshot, dict) and current_snapshot:
        if "mi_index" in current_snapshot or "twse_t86_latest" in current_snapshot:
            _ingest_market_facts_dict(daily_map, current_snapshot, norm_as_of, strict_before)
        elif "stocks" in current_snapshot or "t86" in current_snapshot:
            snap_date = _normalize_date(current_snapshot.get("date") or norm_as_of)
            _ingest_postmarket_snapshot(daily_map, current_snapshot, snap_date, norm_as_of, strict_before)

    # 3. 載入 sibling twse-pulse/public/data/chip_history.json（含精準拆帳之主動主力 ds_lots、排除 dh_lots）
    if chip_history_path is not None:
        ch_path = Path(chip_history_path)
    else:
        env_ch = os.getenv("TWSE_CHIP_HISTORY_PATH", "").strip()
        ch_path = Path(env_ch) if env_ch else (_default_sibling_pulse_data_dir() / "chip_history.json")

    chip_hist = _safe_load_json(ch_path)
    if chip_hist:
        _ingest_chip_history_json(daily_map, chip_hist, norm_as_of, strict_before)

    ordered_dates = sorted(daily_map.keys())[-max(int(max_days), 1) :]
    tdcc_panel = load_pit_tdcc_panel(norm_as_of, tdcc_dir=tdcc_dir)
    tdcc_by_code: dict[str, dict[str, Any]] = tdcc_panel.get("by_code") or {}

    all_codes: set[str] = set(tdcc_by_code.keys())
    for d in ordered_dates:
        all_codes.update(daily_map[d].keys())

    stocks_out: dict[str, dict[str, Any]] = {}
    ind_ret20_buckets: dict[str, list[float]] = {}

    for code in sorted(all_codes):
        rows: list[tuple[str, dict[str, Any]]] = []
        for d in ordered_dates:
            row = daily_map[d].get(code)
            if row:
                rows.append((d, row))

        tdcc_row = tdcc_by_code.get(code) or {}
        if not rows and not tdcc_row:
            continue

        out: dict[str, Any] = {
            "history_days": len(rows),
        }

        if rows:
            closes = [(_d, r["close"]) for _d, r in rows if _safe_float(r.get("close")) is not None and float(r["close"]) > 0]
            turnovers = [float(r["turnover_twd"]) for _, r in rows if _safe_float(r.get("turnover_twd")) is not None and float(r["turnover_twd"]) > 0]

            latest_row = rows[-1][1]
            latest_close = closes[-1][1] if closes else None
            latest_turnover = _safe_float(latest_row.get("turnover_twd"))
            if latest_row.get("industry_category"):
                out["industry_category"] = latest_row["industry_category"]

            adv20_twd: float | None = None
            if len(turnovers) >= 2:
                adv20_twd = round(sum(turnovers) / len(turnovers), 2)
                out["adv20_twd"] = adv20_twd
                if latest_turnover is not None and adv20_twd > 0:
                    out["vol_surge_20d"] = round(latest_turnover / adv20_twd, 6)
            elif len(turnovers) == 1:
                adv20_twd = turnovers[0]

            daily_rets: list[float] = []
            prev_c: float | None = None
            for _, r in rows:
                c_val = _safe_float(r.get("close"))
                r1 = _safe_float(r.get("ret_1d"))
                if prev_c is not None and prev_c > 0 and c_val is not None and c_val > 0:
                    daily_rets.append((c_val - prev_c) / prev_c)
                elif r1 is not None:
                    daily_rets.append(r1)
                if c_val is not None and c_val > 0:
                    prev_c = c_val

            if daily_rets:
                out["ret_1d"] = round(daily_rets[-1], 6)

            if len(closes) >= 6:
                out["ret_5d"] = round((closes[-1][1] / closes[-6][1]) - 1.0, 6)
            elif len(daily_rets) >= 5:
                comp = 1.0
                for rv in daily_rets[-5:]:
                    comp *= (1.0 + rv)
                out["ret_5d"] = round(comp - 1.0, 6)

            if out.get("ret_5d") is not None:
                out["anti_chase_5d"] = round(-float(out["ret_5d"]), 6)

            if len(closes) >= 20:
                out["ret_20d"] = round((closes[-1][1] / closes[0][1]) - 1.0, 6)
            elif len(daily_rets) >= 5:
                comp20 = 1.0
                for rv in daily_rets:
                    comp20 *= (1.0 + rv)
                out["ret_20d"] = round(comp20 - 1.0, 6)

            if len(daily_rets) >= 3:
                vol_20d = statistics.stdev(daily_rets)
                out["vol_20d"] = round(vol_20d, 6)
                out["low_vol_20d"] = round(-vol_20d, 6)
                if out.get("ret_20d") is not None:
                    out["risk_adj_rs_20d"] = round(float(out["ret_20d"]) / max(vol_20d, 0.005), 6)

            ind = str(out.get("industry_category") or "").strip()
            if ind and out.get("ret_20d") is not None:
                ind_ret20_buckets.setdefault(ind, []).append(float(out["ret_20d"]))

            win5 = rows[-5:]
            mf_vals_lots: list[float] = []
            mf_net_val_sum = 0.0
            inst_net_val_sum = 0.0
            has_inst_5d = False
            vol_lots_sum = 0.0
            mg_vals: list[float] = []

            for _, r in win5:
                px_c = _safe_float(r.get("close")) or latest_close or 0.0
                mf_l = _safe_float(r.get("mf_lots"))
                inst_l = _safe_float(r.get("inst_lots"))
                vol_l = _safe_float(r.get("vol_lots"))
                mg_l = _safe_float(r.get("mg_diff"))

                if mf_l is not None:
                    mf_vals_lots.append(mf_l)
                    if px_c > 0:
                        mf_net_val_sum += mf_l * 1000.0 * px_c
                if inst_l is not None:
                    has_inst_5d = True
                    if px_c > 0:
                        inst_net_val_sum += inst_l * 1000.0 * px_c
                if vol_l is not None and vol_l > 0:
                    vol_lots_sum += vol_l
                if mg_l is not None:
                    mg_vals.append(mg_l)

            if mf_vals_lots:
                mf_5d_lots = round(sum(mf_vals_lots), 2)
                mf_buy_days_5d = sum(1 for v in mf_vals_lots if v > 0.0)
                mf_streak_days = 0
                for d in reversed(ordered_dates):
                    day_row = daily_map[d].get(code)
                    v = _safe_float(day_row.get("mf_lots")) if isinstance(day_row, dict) else None
                    if v is not None and v > 0.0:
                        mf_streak_days += 1
                    else:
                        break
                mf_5d_conc_pct = round((mf_5d_lots / vol_lots_sum) * 100.0, 2) if vol_lots_sum > 0 else 0.0
                mg_5d_diff_lots = round(sum(mg_vals), 2) if mg_vals else None

                out["mf_5d_lots"] = mf_5d_lots
                out["mf_5d_net_val"] = round(mf_net_val_sum, 2)
                out["mf_5d_conc_pct"] = mf_5d_conc_pct
                out["mf_buy_days_5d"] = mf_buy_days_5d
                out["mf_streak_days"] = mf_streak_days
                out["mg_5d_diff_lots"] = mg_5d_diff_lots

                if adv20_twd is not None and adv20_twd > 0:
                    out["main_force_accum_5d_adv20"] = compute_main_force_accum_5d_adv20(
                        mf_net_val_sum,
                        adv20_twd,
                        mf_streak_days=mf_streak_days,
                        mf_buy_days_5d=mf_buy_days_5d,
                        mg_5d_diff_lots=mg_5d_diff_lots,
                        mf_5d_lots=mf_5d_lots,
                    )

            if has_inst_5d and adv20_twd is not None and adv20_twd > 0 and len(win5) >= 2:
                out["inst_flow_5d_adv20"] = round(inst_net_val_sum / adv20_twd, 6)

        if tdcc_row:
            out["whale_400_cum_diff_pp"] = tdcc_row.get("whale_400_cum_diff_pp")
            out["whale_400_cum_lots"] = tdcc_row.get("whale_400_cum_lots")
            out["whale_1000_cum_diff_pp"] = tdcc_row.get("whale_1000_cum_diff_pp")
            out["retail_lt50_cum_diff_pp"] = tdcc_row.get("retail_lt50_cum_diff_pp")
            out["whale_streak_weeks"] = tdcc_row.get("whale_streak_weeks")
            out["tdcc_is_anomaly"] = bool(tdcc_row.get("tdcc_is_anomaly", False))
            out["whale_accum_tdcc"] = tdcc_row.get("whale_accum_tdcc")

        stocks_out[code] = out

    ind_means = {k: round(sum(v) / len(v), 6) for k, v in ind_ret20_buckets.items() if v}
    if ind_means:
        for rec in stocks_out.values():
            ind = str(rec.get("industry_category") or "").strip()
            if ind in ind_means:
                rec["industry_rs_20d"] = ind_means[ind]

    return {
        "as_of_date": norm_as_of,
        "mode": "premarket" if strict_before else "postmarket",
        "dates": ordered_dates,
        "tdcc_meta": {
            "status": tdcc_panel.get("status"),
            "data_date_iso": tdcc_panel.get("data_date_iso"),
            "pit_effective_date": tdcc_panel.get("pit_effective_date"),
            "weeks_window": tdcc_panel.get("weeks_window", 0),
        },
        "stocks": stocks_out,
    }
