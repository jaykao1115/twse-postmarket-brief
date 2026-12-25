"""確定性盤後量化稽核器與次日候選股生成器（純 Python 標準函式庫，零重型相依）。

1. `audit_premarket_watchlist`:
   以官方 TWSE MI_INDEX 開高低收（OHLC）決定性地計算盤前觀察股之開盤至收盤報酬、
   收盤至收盤報酬、預估淨報酬、統一口徑判定（觸及／盤中突破／收盤站穩／觸發未守／失效／無法確認）、
   價格上限（<=300）與處置股違規檢查、以及選用之多日前瞻報酬（3d/5d/20d），
   產出 `audit_metrics_YYYY-MM-DD.json` 以取代主觀 LLM 給分。

2. `generate_next_day_candidates`:
   嚴格實作凍結版 `winning_strategy.json`（`sw_sector_flow_20d_k5` 與 `dt_selective_regime_k3`），
   透過跨截面秩高斯化（Rank-Gaussian）評分與硬性護欄（普通股、收盤<=300、ADV20 流動性門檻、
   排除金融股、排除 ETF/TDR、排除處置股、排除漲停鎖死、當沖排除暫停當沖標的、波段與當沖嚴格互斥、
   誠實標註當沖為 `watchlist_only_no_auto_trade`），產出 `postmarket_candidates_YYYY-MM-DD.json`。
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
from pathlib import Path
from typing import Any

from src.collectors.chip_panel import (
    compute_main_force_accum_5d_adv20,
    compute_whale_accum_tdcc,
)
from src.config import STANDARD_HIT_LABELS

COMMON_STOCK_RE = re.compile(r"^[1-9]\d{3}$")
_NORMAL_DIST = statistics.NormalDist()

# 臺灣股市寫實往返交易成本估算（0.1425%*2*0.28 手續費 + 證交稅 + 單邊 10bps 滑價）
SWING_ROUND_TRIP_COST = 0.001425 * 2.0 * 0.28 + 0.0030 + 0.0020
DAYTRADE_ROUND_TRIP_COST = 0.001425 * 2.0 * 0.28 + 0.0015 + 0.0020

# 凍結自 results/strategy_discovery/winning_strategy.json（M3 Locked OOS 驗證結果）
FROZEN_WINNING_STRATEGY: dict[str, Any] = {
    "schema_version": "1.0",
    "strategy_version": "winning_strategy_v1",
    "frozen_at": "2026-11-29T11:26:27Z",
    "universe_guardrails": {
        "max_price": 300.0,
        "adv20_min_twd": 30000000.0,
        "daytrade_adv20_min_twd": 100000000.0,
        "common_stock_only": True,
        "exclude_financials": True,
        "exclude_punish": True,
        "exclude_notice": False,
        "exclude_etf_and_tdr": True,
        "daytrade_require_not_suspended": True,
        "skip_limit_up_open": True,
    },
    "swing_strategy": {
        "strategy_id": "sw_sector_flow_20d_k5",
        "name": "Swing Sector-RS + Flow Rotation 20d (Top-5)",
        "mode": "swing",
        "deploy_recommendation": "deploy_with_caution",
        "normalization": "cross_sectional_rank_gaussian",
        "factors": {
            "industry_rs_20d": 0.22,
            "main_force_accum_5d_adv20": 0.23,
            "whale_accum_tdcc": 0.18,
            "inst_flow_5d_adv20": 0.10,
            "risk_adj_rs_20d": 0.15,
            "low_vol_20d": 0.12,
        },
        "anti_chase_filters": {
            "max_ret_1d": 0.06,
            "max_ret_5d": 0.15,
            "exclude_prior_limit_up_lock": True,
            "min_score_threshold": None,
        },
        "guardrails": {
            "max_price": 300.0,
            "min_adv20_twd": 30000000.0,
            "common_stock_only": True,
            "exclude_financials": True,
            "exclude_punish": True,
            "exclude_daytrade_suspended": False,
        },
        "top_k": 5,
        "holding_days": 20,
        "regime_gate": {"enabled": False, "gate_column": None, "mode": "none"},
    },
    "daytrade_strategy": {
        "strategy_id": "dt_selective_regime_k3",
        "name": "Daytrade Selective High-Conviction Regime-Gated (Top-3)",
        "mode": "daytrade",
        "deploy_recommendation": "watchlist_only_no_auto_trade",
        "empirical_viability": "negative_net_ev",
        "honest_assessment": (
            "Locked OOS net CAGR is -81.17% (Sharpe -6.74) after TWSE 0.15% daytrade STT, "
            "0.28x commission, tick spread, and 10bps/side slippage. Daily-bar T-1 signals "
            "do not overcome intraday round-trip friction; use only as a liquidity-screened "
            "watchlist, NOT automated daytrading."
        ),
        "normalization": "cross_sectional_rank_gaussian",
        "factors": {
            "anti_chase_5d": 0.25,
            "main_force_accum_5d_adv20": 0.20,
            "inst_net_val_adv20": 0.20,
            "ft_consensus_strength": 0.15,
            "whale_accum_tdcc": 0.05,
            "vol_surge_20d": 0.15,
        },
        "anti_chase_filters": {
            "max_ret_1d": 0.05,
            "max_ret_5d": None,
            "exclude_prior_limit_up_lock": True,
            "min_score_threshold": 0.85,
        },
        "guardrails": {
            "max_price": 300.0,
            "min_adv20_twd": 100000000.0,
            "common_stock_only": True,
            "exclude_financials": True,
            "exclude_punish": True,
            "exclude_daytrade_suspended": True,
        },
        "top_k": 3,
        "holding_days": 1,
        "regime_gate": {
            "enabled": True,
            "gate_column": "regime_risk_on",
            "mode": "binary_signal_suppression",
        },
    },
}


def load_winning_strategy_config(path: str | Path | None = None) -> dict[str, Any]:
    """載入凍結版 winning_strategy.json；若未指定或檔案不存在則回傳內嵌凍結參數。"""
    candidates: list[Path] = []
    if path is not None:
        candidates.append(Path(path))
    env_path = os.getenv("WINNING_STRATEGY_JSON", "").strip()
    if env_path:
        candidates.append(Path(env_path))

    for cand in candidates:
        if cand.exists() and cand.is_file():
            try:
                loaded = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and "swing_strategy" in loaded and "daytrade_strategy" in loaded:
                    return loaded
            except Exception:
                pass
    return json.loads(json.dumps(FROZEN_WINNING_STRATEGY))


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return None


NON_COMMON_CATEGORIES: frozenset[str] = frozenset(
    {
        "ETF",
        "ETN",
        "上櫃ETF",
        "上櫃指數股票型基金(ETF)",
        "存託憑證",
        "受益證券",
        "特別股",
        "Index",
        "大盤",
    }
)

FINANCIAL_CATEGORIES: frozenset[str] = frozenset(
    {
        "金融保險",
        "金融保險業",
        "金融業",
    }
)

KNOWN_FINANCIAL_CODES: frozenset[str] = frozenset(
    {
        "2801", "2807", "2809", "2812", "2816", "2820", "2823", "2827",
        "2831", "2832", "2833", "2834", "2836", "2837", "2838", "2845",
        "2847", "2849", "2850", "2851", "2852", "2854", "2855", "2856",
        "2867", "2880", "2881", "2882", "2883", "2884", "2885", "2886",
        "2887", "2888", "2889", "2890", "2891", "2892", "2897",
        "5854", "5876", "5880",
        "6004", "6005", "6012", "6024",
    }
)

NON_FINANCIAL_28_58_EXCEPTIONS: frozenset[str] = frozenset({"2841", "5871"})


def is_common_stock(code: str, industry: str | None = None) -> bool:
    """檢查是否為台股 4 碼普通股（排除 ETF 00xx、TDR 91xx 與非普通股類別）。"""
    c = str(code or "").strip()
    if not COMMON_STOCK_RE.match(c):
        return False
    if c.startswith("91"):
        return False
    cat = str(industry or "").strip()
    if cat and cat in NON_COMMON_CATEGORIES:
        return False
    return True


def _is_financial(code: str, industry: str | None = None) -> bool:
    """檢查是否為金融股（對齊 twse_quant.config，保留 2841/5871 非金融例外）。"""
    c = str(code or "").strip()
    cat = str(industry or "").strip()
    if cat and (cat in FINANCIAL_CATEGORIES or "金融" in cat):
        return True
    if c in NON_FINANCIAL_28_58_EXCEPTIONS:
        return False
    if c in KNOWN_FINANCIAL_CODES:
        return True
    return c.startswith(("28", "58"))


def _rank_gaussian(values: dict[str, float]) -> dict[str, float]:
    """純標準庫跨截面秩高斯化（Rank-Gaussian），採平均秩次處理平手。"""
    valid = [(k, v) for k, v in values.items() if v is not None and not math.isnan(v) and not math.isinf(v)]
    n = len(valid)
    if n == 0:
        return {}
    if n == 1:
        return {valid[0][0]: 0.0}

    valid.sort(key=lambda x: x[1])
    ranks: dict[str, float] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and valid[j + 1][1] == valid[i][1]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0  # 1-indexed average rank
        for idx in range(i, j + 1):
            ranks[valid[idx][0]] = avg_rank
        i = j + 1

    out: dict[str, float] = {}
    for code, r in ranks.items():
        u = min(max((r - 0.5) / n, 1e-6), 1.0 - 1e-6)
        out[code] = _NORMAL_DIST.inv_cdf(u)
    return out


def _normalize_watchlist_entries(raw_list: Any) -> list[dict[str, Any]]:
    """支援純代號清單 ['2317']、含價位字典清單 [{'code': '2317', 'entry_trigger': ...}]，以及巢狀候選字典 {'candidates': [...]}。"""
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(raw_list, dict):
        raw_list = (
            raw_list.get("candidates")
            or raw_list.get("items")
            or raw_list.get("stocks")
            or raw_list.get("picks")
            or raw_list.get("codes")
            or []
        )
    if not isinstance(raw_list, list):
        return entries
    for item in raw_list:
        if isinstance(item, str):
            code = item.strip()
            if COMMON_STOCK_RE.match(code) and code not in seen:
                seen.add(code)
                entries.append({"code": code})
        elif isinstance(item, dict):
            code = str(item.get("code") or item.get("stock_id") or "").strip()
            if COMMON_STOCK_RE.match(code) and code not in seen:
                seen.add(code)
                entries.append(dict(item, code=code))
    return entries


def _evaluate_verdict(
    ohlc: dict[str, Any],
    entry: dict[str, Any],
    open_to_close_ret: float | None,
) -> str:
    """以官方 OHLC 決定性判定統一口徑標籤（嚴禁事後美化或假設成交；同棒 SL/TP 衝突保守優先判 SL）。"""
    o = _safe_float(ohlc.get("open"))
    h = _safe_float(ohlc.get("high"))
    l = _safe_float(ohlc.get("low"))
    c = _safe_float(ohlc.get("close"))
    prev_c = _safe_float(ohlc.get("prev_close"))

    if o is None or h is None or l is None or c is None or o <= 0:
        return "無法確認"

    trigger = _safe_float(entry.get("entry_trigger") or entry.get("resistance") or entry.get("breakout"))
    stop_loss = _safe_float(entry.get("stop_loss") or entry.get("support"))
    take_profit = _safe_float(entry.get("take_profit") or entry.get("target"))

    # 保守原則：只要盤中最低價觸及或跌破停損價（含同棒同時觸及停利或收紅），一律優先判定停損失效
    if stop_loss is not None and l <= stop_loss:
        return "失效"

    if trigger is not None:
        if c >= trigger:
            return "收盤站穩"
        if h >= trigger and c < trigger:
            return "觸發未守"
        if h >= trigger * 0.99:
            return "觸及"
        return "失效"

    if take_profit is not None and h >= take_profit:
        return "收盤站穩"

    # 純代號清單（無明確關卡價）：嚴格依 OHLC 判定
    if open_to_close_ret is None:
        return "無法確認"
    if open_to_close_ret > 0 and (prev_c is None or c >= prev_c):
        return "收盤站穩"
    if open_to_close_ret < -0.015:
        return "失效"
    if prev_c is not None and h > prev_c and c < o:
        return "觸發未守"
    if open_to_close_ret >= 0:
        return "觸及"
    return "失效"


def _compute_forward_returns(
    code: str,
    base_close: float | None,
    forward_history: dict[str, dict[str, dict[str, Any]]] | None,
) -> dict[str, float | None]:
    result: dict[str, float | None] = {"fwd_3d_ret": None, "fwd_5d_ret": None, "fwd_20d_ret": None}
    if not forward_history or base_close is None or base_close <= 0:
        return result
    dates = sorted(forward_history.keys())
    for horizon, key in ((3, "fwd_3d_ret"), (5, "fwd_5d_ret"), (20, "fwd_20d_ret")):
        if len(dates) >= horizon:
            day_map = forward_history.get(dates[horizon - 1]) or {}
            rec = day_map.get(code)
            fwd_close = _safe_float(rec.get("close")) if isinstance(rec, dict) else None
            if fwd_close is not None and fwd_close > 0:
                result[key] = round((fwd_close - base_close) / base_close, 6)
    return result


def _summarize_audit_rows(
    rows: list[dict[str, Any]],
    taiex_ret: float | None,
) -> dict[str, Any]:
    verifiable = [r for r in rows if r["verifiable"]]
    realized_rets = [r["realized_return"] for r in verifiable if r.get("realized_return") is not None]
    o2c_rets = [r["open_to_close_ret"] for r in verifiable if r["open_to_close_ret"] is not None]
    c2c_rets = [r["close_to_close_ret"] for r in verifiable if r["close_to_close_ret"] is not None]
    net_rets = [r["net_ret_est"] for r in verifiable if r["net_ret_est"] is not None]

    verdict_counts: dict[str, int] = {lbl: 0 for lbl in STANDARD_HIT_LABELS}
    verdict_counts["無法確認"] = 0
    for r in rows:
        v = r["verdict"]
        verdict_counts[v] = verdict_counts.get(v, 0) + 1

    avg_realized = round(sum(realized_rets) / len(realized_rets), 6) if realized_rets else None
    avg_o2c = round(sum(o2c_rets) / len(o2c_rets), 6) if o2c_rets else None
    avg_c2c = round(sum(c2c_rets) / len(c2c_rets), 6) if c2c_rets else None
    avg_net = round(sum(net_rets) / len(net_rets), 6) if net_rets else None

    hit_rate_realized = round(sum(1 for x in realized_rets if x > 0) / len(realized_rets), 4) if realized_rets else None
    hit_rate_o2c = round(sum(1 for x in o2c_rets if x > 0) / len(o2c_rets), 4) if o2c_rets else None
    hit_rate_c2c = round(sum(1 for x in c2c_rets if x > 0) / len(c2c_rets), 4) if c2c_rets else None
    effective_hit_rate = (
        hit_rate_realized
        if hit_rate_realized is not None
        else (hit_rate_o2c if hit_rate_o2c is not None else hit_rate_c2c)
    )
    return {
        "total_picks": len(rows),
        "verifiable_count": len(verifiable),
        "missing_count": len(rows) - len(verifiable),
        "missing_codes": [r["code"] for r in rows if not r["verifiable"]],
        "hit_rate": effective_hit_rate,
        "hit_rate_open_to_close": hit_rate_o2c,
        "hit_rate_close_to_close": hit_rate_c2c,
        "avg_realized_return": avg_realized,
        "avg_open_to_close_ret": avg_o2c,
        "avg_close_to_close_ret": avg_c2c,
        "avg_net_ret_est": avg_net,
        "excess_vs_taiex": round(avg_c2c - taiex_ret, 6) if (avg_c2c is not None and taiex_ret is not None) else None,
        "verdict_counts": verdict_counts,
        "price_cap_violations": [r["code"] for r in rows if r.get("price_cap_violation")],
    }


def _extract_taiex_ret(close_facts: dict[str, Any]) -> float | None:
    fmtqik = close_facts.get("twse_fmtqik") or {}
    latest = fmtqik.get("latest") or {}
    cls = _safe_float(latest.get("taiex_close"))
    chg = _safe_float(latest.get("taiex_change"))
    if cls is not None and chg is not None and (cls - chg) > 0:
        return round(chg / (cls - chg), 6)
    taiex_block = close_facts.get("taiex")
    if isinstance(taiex_block, dict):
        for key in ("ret", "ret_1d"):
            val = _safe_float(taiex_block.get(key))
            if val is not None:
                return round(val, 6)
        pct = _safe_float(taiex_block.get("pct_change"))
        if pct is not None:
            return round(pct / 100.0, 6)
    return None


def _collect_code_set(*sources: Any) -> set[str]:
    """彙整多個來源（list/set/tuple）中之個股代號並去空白。"""
    out: set[str] = set()
    for src in sources:
        if isinstance(src, (list, set, tuple)):
            out.update(str(c).strip() for c in src if str(c).strip())
    return out


def _normalize_code_dict(raw: Any) -> dict[str, dict[str, Any]]:
    """將以代號為鍵之 dict（或含 code/stock_id 之 list）正規化去空白並去重（先到先留）。"""
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            cs = str(k).strip()
            if cs and cs not in out and isinstance(v, dict):
                out[cs] = v
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                cs = str(item.get("code") or item.get("stock_id") or "").strip()
                if cs and cs not in out:
                    out[cs] = item
    return out


def audit_premarket_watchlist(
    target_date: str,
    premarket: dict[str, Any],
    close_facts: dict[str, Any],
    market_snapshot: dict[str, Any] | None = None,
    forward_history: dict[str, dict[str, dict[str, Any]]] | None = None,
    max_price: float = 300.0,
) -> dict[str, Any]:
    """對當日盤前簡報觀察股執行確定性官方 OHLC 稽核，產出 `audit_metrics_YYYY-MM-DD.json`。"""
    if isinstance(premarket, dict) and "found" in premarket:
        premarket_found = bool(premarket.get("found"))
        watchlist = (premarket.get("watchlist") or {}) if premarket_found else {}
    elif isinstance(premarket, dict) and any(
        k in premarket for k in ("swing", "daytrade", "broker", "watchlist", "picks")
    ):
        premarket_found = True
        watchlist = premarket.get("watchlist") if isinstance(premarket.get("watchlist"), dict) else premarket
    else:
        premarket_found = False
        watchlist = {}
    taiex_ret = _extract_taiex_ret(close_facts)

    cf = close_facts if isinstance(close_facts, dict) else {}
    stocks_map: dict[str, dict[str, Any]] = {}
    snap = market_snapshot if isinstance(market_snapshot, dict) else (
        cf.get("_market_snapshot") if isinstance(cf.get("_market_snapshot"), dict) else {}
    )
    if isinstance(snap.get("stocks"), dict):
        for code, rec in snap["stocks"].items():
            cs = str(code).strip()
            if cs and cs not in stocks_map and isinstance(rec, dict):
                stocks_map[cs] = rec
    for candidate_map in (
        (cf.get("twse_mi_index") or {}).get("watchlist_official_ohlc"),
        cf.get("watchlist_official_ohlc"),
        cf.get("stocks"),
        cf.get("official_ohlc"),
        cf.get("mi_index_stocks"),
    ):
        if isinstance(candidate_map, dict):
            for code, rec in candidate_map.items():
                cs = str(code).strip()
                if cs and cs not in stocks_map and isinstance(rec, dict):
                    stocks_map[cs] = rec

    pn_block = cf.get("twse_punish_notice") if isinstance(cf.get("twse_punish_notice"), dict) else {}
    snap_punish = snap.get("punish")
    cf_punish = cf.get("punish")
    punish_codes = _collect_code_set(
        snap.get("punish_codes"),
        snap_punish.get("active_codes") if isinstance(snap_punish, dict) else snap_punish,
        snap_punish.get("punish_codes") if isinstance(snap_punish, dict) else None,
        pn_block.get("punish_codes"),
        pn_block.get("active_codes"),
        cf.get("punish_codes"),
        cf_punish.get("active_codes") if isinstance(cf_punish, dict) else cf_punish,
        cf_punish.get("punish_codes") if isinstance(cf_punish, dict) else None,
    )

    swing_entries = _normalize_watchlist_entries(watchlist.get("swing"))
    daytrade_entries = _normalize_watchlist_entries(watchlist.get("daytrade"))
    broker_entries = _normalize_watchlist_entries(watchlist.get("broker"))

    def _audit_group(entries: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
        rt_cost = DAYTRADE_ROUND_TRIP_COST if mode == "daytrade" else SWING_ROUND_TRIP_COST
        audited: list[dict[str, Any]] = []
        for entry in entries:
            code = entry["code"]
            ohlc = stocks_map.get(code)
            o_val = _safe_float(ohlc.get("open")) if isinstance(ohlc, dict) else None
            c_val = _safe_float(ohlc.get("close")) if isinstance(ohlc, dict) else None
            vol_lots = _safe_float(ohlc.get("volume_lots")) if isinstance(ohlc, dict) else None
            vol_shares = _safe_float(ohlc.get("volume_shares")) if isinstance(ohlc, dict) else None
            is_zero_vol = (vol_lots is not None and vol_lots <= 0) or (vol_shares is not None and vol_shares <= 0)
            if not ohlc or o_val is None or c_val is None or o_val <= 0 or c_val <= 0 or is_zero_vol:
                audited.append(
                    {
                        "code": code,
                        "name": str((ohlc.get("name") if isinstance(ohlc, dict) else None) or entry.get("name") or ""),
                        "mode": mode,
                        "verifiable": False,
                        "is_missing": True,
                        "is_halted": bool(is_zero_vol or not ohlc),
                        "open": None,
                        "high": None,
                        "low": None,
                        "close": None,
                        "prev_close": None,
                        "volume_lots": vol_lots if is_zero_vol else None,
                        "turnover_twd": None,
                        "is_ex_div": False,
                        "sl_hit": False,
                        "tp_hit": False,
                        "exit_reason": "halted_or_no_data",
                        "realized_return": None,
                        "open_to_close_ret": None,
                        "close_to_close_ret": None,
                        "net_ret_est": None,
                        "verdict": "無法確認",
                        "price_cap_violation": False,
                        "is_punish": code in punish_codes,
                        "fwd_3d_ret": None,
                        "fwd_5d_ret": None,
                        "fwd_20d_ret": None,
                    }
                )
                continue

            o = o_val
            h = _safe_float(ohlc.get("high"))
            l = _safe_float(ohlc.get("low"))
            c = c_val
            prev_c = _safe_float(ohlc.get("prev_close"))
            is_ex_div = bool(ohlc.get("is_ex_div"))

            o2c_ret = round((c - o) / o, 6) if (o > 0 and c is not None) else None
            c2c_ret = (
                round((c - prev_c) / prev_c, 6)
                if (not is_ex_div and prev_c and prev_c > 0 and c is not None)
                else None
            )

            stop_loss = _safe_float(entry.get("stop_loss") or entry.get("support"))
            take_profit = _safe_float(entry.get("take_profit") or entry.get("target"))
            sl_hit = bool(stop_loss is not None and l is not None and l <= stop_loss)
            tp_hit = bool((not sl_hit) and take_profit is not None and h is not None and h >= take_profit)

            if sl_hit:
                exit_reason = "sl_hit"
                sl_exit_px = min(o, stop_loss) if (stop_loss is not None) else None
                realized_return = round((sl_exit_px - o) / o, 6) if (sl_exit_px is not None and o > 0) else None
            elif tp_hit:
                exit_reason = "tp_hit"
                tp_exit_px = max(o, take_profit) if (take_profit is not None) else None
                realized_return = round((tp_exit_px - o) / o, 6) if (tp_exit_px is not None and o > 0) else None
            else:
                exit_reason = "close"
                realized_return = o2c_ret

            net_ret = round(realized_return - rt_cost, 6) if realized_return is not None else None
            verdict = _evaluate_verdict(ohlc, entry, o2c_ret)
            fwd = _compute_forward_returns(code, c, forward_history)

            audited.append(
                {
                    "code": code,
                    "name": str(ohlc.get("name") or entry.get("name") or ""),
                    "mode": mode,
                    "verifiable": True,
                    "is_missing": False,
                    "is_halted": False,
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "prev_close": prev_c,
                    "volume_lots": vol_lots,
                    "turnover_twd": _safe_float(ohlc.get("turnover_twd")),
                    "is_ex_div": is_ex_div,
                    "sl_hit": sl_hit,
                    "tp_hit": tp_hit,
                    "exit_reason": exit_reason,
                    "realized_return": realized_return,
                    "open_to_close_ret": o2c_ret,
                    "close_to_close_ret": c2c_ret,
                    "net_ret_est": net_ret,
                    "verdict": verdict,
                    "price_cap_violation": bool(c is not None and c > max_price),
                    "is_punish": code in punish_codes,
                    **fwd,
                }
            )
        return audited

    swing_audit = _audit_group(swing_entries, "swing")
    daytrade_audit = _audit_group(daytrade_entries, "daytrade")
    broker_audit = _audit_group(broker_entries, "broker")

    all_rows = swing_audit + daytrade_audit + broker_audit
    swing_codes = {r["code"] for r in swing_audit}
    daytrade_codes = {r["code"] for r in daytrade_audit}
    overlap_codes = sorted(swing_codes & daytrade_codes)

    return {
        "schema_version": "1.0",
        "date": target_date,
        "premarket_found": premarket_found,
        "is_stale_date": bool(close_facts.get("is_stale_date", False)),
        "taiex_ret": taiex_ret,
        "max_price_guardrail": max_price,
        "audited_count": len(all_rows),
        "items": all_rows,
        "swing_daytrade_overlap_codes": overlap_codes,
        "summary": {
            "overall": _summarize_audit_rows(all_rows, taiex_ret),
            "swing": _summarize_audit_rows(swing_audit, taiex_ret),
            "daytrade": _summarize_audit_rows(daytrade_audit, taiex_ret),
            "broker": _summarize_audit_rows(broker_audit, taiex_ret),
        },
        "swing_audit": swing_audit,
        "daytrade_audit": daytrade_audit,
        "broker_audit": broker_audit,
    }


def audit_watchlist(
    watchlist: dict[str, Any],
    close_facts: dict[str, Any],
    target_date: str = "",
    market_snapshot: dict[str, Any] | None = None,
    forward_history: dict[str, dict[str, dict[str, Any]]] | None = None,
    max_price: float = 300.0,
) -> dict[str, Any]:
    """公開觀察股確定性稽核入口（包裝 audit_premarket_watchlist，支援直接傳入 watchlist 或 premarket dict）。"""
    resolved_date = (
        str(target_date).strip()
        or str((close_facts or {}).get("target_date") or (close_facts or {}).get("date") or "")
        or str((watchlist or {}).get("date") or "")
    )
    return audit_premarket_watchlist(
        target_date=resolved_date,
        premarket=watchlist,
        close_facts=close_facts,
        market_snapshot=market_snapshot,
        forward_history=forward_history,
        max_price=max_price,
    )


def _evaluate_regime_risk_on(
    close_facts: dict[str, Any],
    history_panel: dict[str, Any] | None,
) -> tuple[bool, str, dict[str, Any]]:
    if isinstance(history_panel, dict) and "regime_risk_on" in history_panel:
        flag = bool(history_panel["regime_risk_on"])
        return flag, "history_panel_regime_gate", {"regime_risk_on": flag}

    taiex_ret = _extract_taiex_ret(close_facts)
    taiex_flat = close_facts.get("taiex") if isinstance(close_facts.get("taiex"), dict) else {}
    breadth = (close_facts.get("twse_mi_index") or {}).get("market_breadth_common_stocks") or {}
    up = int(breadth.get("up") or taiex_flat.get("breadth_up") or 0)
    down = int(breadth.get("down") or taiex_flat.get("breadth_down") or 0)

    foreign_net_bn: float | None = None
    for row in (close_facts.get("twse_institutional_bfi82u") or {}).get("summary") or []:
        inst = str(row.get("institution") or "")
        if "外資及陸資" in inst and "不含" in inst:
            foreign_net_bn = _safe_float(row.get("net_billion_twd"))
            break
    if foreign_net_bn is None:
        raw_f_twd = _safe_float(taiex_flat.get("bfi82u_foreign_net_twd"))
        if raw_f_twd is not None:
            foreign_net_bn = raw_f_twd / 1e9

    taiex_ok = taiex_ret is not None and taiex_ret > 0
    breadth_ok = up > down
    foreign_ok = foreign_net_bn is None or foreign_net_bn >= 0.0
    is_risk_on = bool(taiex_ok and breadth_ok and foreign_ok)
    return (
        is_risk_on,
        "single_day_proxy_regime_gate",
        {
            "taiex_ret": taiex_ret,
            "breadth_up": up,
            "breadth_down": down,
            "foreign_net_billion_twd": foreign_net_bn,
        },
    )


def generate_next_day_candidates(
    target_date: str,
    close_facts: dict[str, Any],
    market_snapshot: dict[str, Any] | None = None,
    strategy_config: dict[str, Any] | None = None,
    history_panel: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """依凍結版 `winning_strategy.json` 產出次日確定性量化候選股清單。"""
    cfg = strategy_config or load_winning_strategy_config()
    ug = cfg.get("universe_guardrails") or FROZEN_WINNING_STRATEGY["universe_guardrails"]
    sw_cfg = cfg.get("swing_strategy") or FROZEN_WINNING_STRATEGY["swing_strategy"]
    dt_cfg = cfg.get("daytrade_strategy") or FROZEN_WINNING_STRATEGY["daytrade_strategy"]

    max_price = float(ug.get("max_price", 300.0))
    swing_adv_min = float((sw_cfg.get("guardrails") or {}).get("min_adv20_twd", ug.get("adv20_min_twd", 30_000_000.0)))
    dt_adv_min = float((dt_cfg.get("guardrails") or {}).get("min_adv20_twd", ug.get("daytrade_adv20_min_twd", 100_000_000.0)))
    exclude_financials = bool(ug.get("exclude_financials", True))
    exclude_punish = bool(ug.get("exclude_punish", True))

    if market_snapshot is None:
        raw_snap = close_facts.get("_market_snapshot") if isinstance(close_facts, dict) else None
        snap = raw_snap if isinstance(raw_snap, dict) else (close_facts if isinstance(close_facts, dict) else {})
    else:
        snap = market_snapshot if isinstance(market_snapshot, dict) else {}

    cf = close_facts if isinstance(close_facts, dict) else {}
    raw_stocks = snap.get("stocks") or snap.get("mi_index_stocks") or snap.get("official_ohlc") or {}
    stocks_map = _normalize_code_dict(raw_stocks)
    t86_map = _normalize_code_dict(snap.get("t86"))
    raw_twtb4u = snap.get("twtb4u")
    twtb4u_source = (
        raw_twtb4u.get("by_code")
        if isinstance(raw_twtb4u, dict) and isinstance(raw_twtb4u.get("by_code"), dict)
        else raw_twtb4u
    )
    twtb4u_map = _normalize_code_dict(twtb4u_source)

    pn_block = cf.get("twse_punish_notice") if isinstance(cf.get("twse_punish_notice"), dict) else {}
    snap_punish = snap.get("punish")
    cf_punish = cf.get("punish")
    punish_codes = _collect_code_set(
        snap.get("punish_codes"),
        snap_punish.get("active_codes") if isinstance(snap_punish, dict) else snap_punish,
        snap_punish.get("punish_codes") if isinstance(snap_punish, dict) else None,
        pn_block.get("punish_codes"),
        pn_block.get("active_codes"),
        cf.get("punish_codes"),
        cf_punish.get("active_codes") if isinstance(cf_punish, dict) else cf_punish,
        cf_punish.get("punish_codes") if isinstance(cf_punish, dict) else None,
    )
    snap_notice = snap.get("notice")
    cf_notice = cf.get("notice")
    notice_codes = _collect_code_set(
        snap.get("notice_codes"),
        snap_notice.get("recent_codes") if isinstance(snap_notice, dict) else snap_notice,
        snap_notice.get("notice_codes") if isinstance(snap_notice, dict) else None,
        pn_block.get("notice_codes"),
        pn_block.get("recent_codes"),
        cf.get("notice_codes"),
        cf_notice.get("recent_codes") if isinstance(cf_notice, dict) else cf_notice,
        cf_notice.get("notice_codes") if isinstance(cf_notice, dict) else None,
    )

    hist_stocks = _normalize_code_dict(history_panel.get("stocks") if isinstance(history_panel, dict) else None)
    has_history = bool(hist_stocks)
    factor_mode = "history_panel_20d" if has_history else "single_day_proxy"
    taiex_ret = _extract_taiex_ret(close_facts) or 0.0

    # 建立符合基礎共通護欄之候選池
    base_pool: dict[str, dict[str, Any]] = {}
    for code, rec in stocks_map.items():
        if not isinstance(rec, dict):
            continue
        hist = hist_stocks.get(code) or {}
        industry = str(hist.get("industry_category") or rec.get("industry_category") or "")
        if rec.get("is_common_stock") is False or not is_common_stock(code, industry):
            continue
        close_px = _safe_float(rec.get("close"))
        if close_px is None or close_px <= 0 or close_px > max_price:
            continue
        if exclude_financials and (rec.get("is_financial") is True or _is_financial(code, industry)):
            continue
        is_punish_flag = (code in punish_codes) or bool(rec.get("is_punish"))
        if exclude_punish and is_punish_flag:
            continue
        if bool(rec.get("is_limit_up_lock")):
            continue

        adv20 = _safe_float(hist.get("adv20_twd"))
        adv_source = "history_panel_adv20"
        if adv20 is None:
            adv20 = _safe_float(rec.get("adv20_twd"))
            if adv20 is not None:
                adv_source = "market_snapshot_adv20"
        if adv20 is None:
            adv20 = _safe_float(rec.get("turnover_twd"))
            adv_source = "single_day_turnover_proxy"
            if adv20 is None:
                vol_sh = _safe_float(rec.get("volume_shares"))
                if vol_sh is not None:
                    adv20 = vol_sh * close_px
        if adv20 is None or adv20 <= 0:
            continue

        prev_c = _safe_float(rec.get("prev_close"))
        ret_1d = _safe_float(hist.get("ret_1d"))
        if ret_1d is None:
            ret_1d = _safe_float(rec.get("ret_1d"))
        if ret_1d is None and prev_c and prev_c > 0 and not rec.get("is_ex_div"):
            ret_1d = (close_px - prev_c) / prev_c
        ret_5d = _safe_float(hist.get("ret_5d"))
        if ret_5d is None:
            ret_5d = _safe_float(rec.get("ret_5d"))

        t86_rec = t86_map.get(code) or rec
        inst_shares = _safe_float(t86_rec.get("inst_total_net_shares")) or 0.0
        foreign_shares = _safe_float(t86_rec.get("foreign_net_shares")) or 0.0
        trust_shares = _safe_float(t86_rec.get("trust_net_shares")) or 0.0
        dealer_self_shares = _safe_float(t86_rec.get("dealer_self_net_shares"))
        dealer_hedge_shares = _safe_float(t86_rec.get("dealer_hedge_net_shares"))
        dealer_shares = _safe_float(t86_rec.get("dealer_net_shares"))
        if dealer_self_shares is not None:
            active_mf_shares = foreign_shares + trust_shares + dealer_self_shares
        elif dealer_shares is not None and dealer_hedge_shares is not None:
            active_mf_shares = foreign_shares + trust_shares + (dealer_shares - dealer_hedge_shares)
        else:
            active_mf_shares = inst_shares
        inst_net_val = inst_shares * close_px
        active_mf_net_val = active_mf_shares * close_px

        h = _safe_float(rec.get("high")) or close_px
        l = _safe_float(rec.get("low")) or close_px
        intraday_range = max((h - l) / close_px, 0.005) if close_px > 0 else 0.01

        twtb = twtb4u_map.get(code) or {}
        dt_suspended = bool(twtb.get("daytrade_suspended", False)) or bool(rec.get("daytrade_suspended", False))

        base_pool[code] = {
            "code": code,
            "name": str(rec.get("name") or ""),
            "close": close_px,
            "adv20_twd": round(adv20, 2),
            "adv20_source": adv_source,
            "ret_1d": ret_1d,
            "ret_5d": ret_5d,
            "industry_category": industry,
            "is_punish": is_punish_flag,
            "is_notice": (code in notice_codes) or bool(rec.get("is_notice")),
            "daytrade_suspended": dt_suspended,
            "inst_net_val": inst_net_val,
            "active_mf_net_val": active_mf_net_val,
            "foreign_net_val": foreign_shares * close_px,
            "trust_net_val": trust_shares * close_px,
            "turnover_twd": _safe_float(rec.get("turnover_twd")) or adv20,
            "intraday_range": intraday_range,
            "hist": hist,
            "raw_rec": rec,
        }

    def _resolve_chip_factors(item: dict[str, Any], adv: float) -> tuple[float | None, float | None]:
        h_map = item["hist"]
        raw_rec = item["raw_rec"]

        mf_fac = _safe_float(h_map.get("main_force_accum_5d_adv20"))
        if mf_fac is None:
            mf_fac = _safe_float(raw_rec.get("main_force_accum_5d_adv20"))
        if mf_fac is None:
            mf_5d_nv = _safe_float(h_map.get("mf_5d_net_val"))
            if mf_5d_nv is None:
                mf_5d_nv = _safe_float(raw_rec.get("mf_5d_net_val"))
            if mf_5d_nv is not None:
                mf_fac = compute_main_force_accum_5d_adv20(
                    mf_5d_nv,
                    adv,
                    mf_streak_days=int(_safe_float(h_map.get("mf_streak_days")) or _safe_float(raw_rec.get("mf_streak_days")) or 0),
                    mf_buy_days_5d=int(_safe_float(h_map.get("mf_buy_days_5d")) or _safe_float(raw_rec.get("mf_buy_days_5d")) or 0),
                    mg_5d_diff_lots=_safe_float(h_map.get("mg_5d_diff_lots")) if _safe_float(h_map.get("mg_5d_diff_lots")) is not None else _safe_float(raw_rec.get("mg_5d_diff_lots")),
                    mf_5d_lots=_safe_float(h_map.get("mf_5d_lots")) or _safe_float(raw_rec.get("mf_5d_lots")) or 0.0,
                )
            elif not has_history:
                mf_fac = item["active_mf_net_val"] / adv

        is_tdcc_anom = bool(h_map.get("tdcc_is_anomaly", False)) or bool(raw_rec.get("tdcc_is_anomaly", False))
        whale_fac: float | None = None
        if not is_tdcc_anom:
            whale_fac = _safe_float(h_map.get("whale_accum_tdcc"))
            if whale_fac is None:
                whale_fac = _safe_float(raw_rec.get("whale_accum_tdcc"))
            if whale_fac is None:
                w400 = _safe_float(h_map.get("whale_400_cum_diff_pp"))
                if w400 is None:
                    w400 = _safe_float(raw_rec.get("whale_400_cum_diff_pp"))
                if w400 is not None:
                    w1000 = _safe_float(h_map.get("whale_1000_cum_diff_pp"))
                    if w1000 is None:
                        w1000 = _safe_float(raw_rec.get("whale_1000_cum_diff_pp")) or 0.0
                    ret50 = _safe_float(h_map.get("retail_lt50_cum_diff_pp"))
                    if ret50 is None:
                        ret50 = _safe_float(raw_rec.get("retail_lt50_cum_diff_pp")) or 0.0
                    whale_fac = compute_whale_accum_tdcc(w400, w1000, ret50, is_anomaly=False)

        return mf_fac, whale_fac

    def _candidate_chip_meta(item: dict[str, Any]) -> dict[str, Any]:
        h_map = item["hist"]
        raw_rec = item["raw_rec"]
        is_tdcc_anom = bool(h_map.get("tdcc_is_anomaly", False)) or bool(raw_rec.get("tdcc_is_anomaly", False))

        mf_lots = _safe_float(h_map.get("mf_5d_lots"))
        if mf_lots is None:
            mf_lots = _safe_float(raw_rec.get("mf_5d_lots"))
        if mf_lots is None:
            mf_lots = _safe_float(raw_rec.get("main_force_5d_lots"))

        mf_streak = _safe_float(h_map.get("mf_streak_days"))
        if mf_streak is None:
            mf_streak = _safe_float(raw_rec.get("mf_streak_days"))
        if mf_streak is None:
            mf_streak = _safe_float(raw_rec.get("main_force_streak_days"))

        w400_pp = None if is_tdcc_anom else (
            _safe_float(h_map.get("whale_400_cum_diff_pp"))
            if _safe_float(h_map.get("whale_400_cum_diff_pp")) is not None
            else _safe_float(raw_rec.get("whale_400_cum_diff_pp"))
        )
        w400_lots = None if is_tdcc_anom else (
            _safe_float(h_map.get("whale_400_cum_lots"))
            if _safe_float(h_map.get("whale_400_cum_lots")) is not None
            else _safe_float(raw_rec.get("whale_400_cum_lots"))
        )
        return {
            "main_force_5d_lots": round(mf_lots, 2) if mf_lots is not None else None,
            "main_force_streak_days": int(mf_streak) if mf_streak is not None else None,
            "whale_400_cum_diff_pp": round(w400_pp, 4) if w400_pp is not None else None,
            "whale_400_cum_lots": int(round(w400_lots)) if w400_lots is not None else None,
        }

    # --- 1. 波段策略：sw_sector_flow_20d_k5 (Top-5, 20d) ---
    sw_anti = sw_cfg.get("anti_chase_filters") or {}
    sw_max_ret1 = _safe_float(sw_anti.get("max_ret_1d"))
    sw_max_ret5 = _safe_float(sw_anti.get("max_ret_5d"))
    sw_weights = sw_cfg.get("factors") or FROZEN_WINNING_STRATEGY["swing_strategy"]["factors"]
    sw_top_k = int(sw_cfg.get("top_k", 5))

    sw_eligible: dict[str, dict[str, Any]] = {}
    for code, item in base_pool.items():
        if item["adv20_twd"] < swing_adv_min:
            continue
        if sw_max_ret1 is not None and item["ret_1d"] is not None and item["ret_1d"] > sw_max_ret1:
            continue
        if sw_max_ret5 is not None and item["ret_5d"] is not None and item["ret_5d"] > sw_max_ret5:
            continue
        sw_eligible[code] = item

    sw_raw_factors: dict[str, dict[str, float]] = {k: {} for k in sw_weights}
    for code, item in sw_eligible.items():
        h = item["hist"]
        raw_rec = item["raw_rec"]
        r1 = item["ret_1d"] if item["ret_1d"] is not None else 0.0
        adv = max(item["adv20_twd"], 1.0)

        ind_rs = _safe_float(h.get("industry_rs_20d"))
        if ind_rs is None:
            ind_rs = _safe_float(raw_rec.get("industry_rs_20d"))
        if ind_rs is None:
            ind_rs = r1 - taiex_ret
        flow_5d = _safe_float(h.get("inst_flow_5d_adv20"))
        if flow_5d is None:
            flow_5d = _safe_float(raw_rec.get("inst_flow_5d_adv20"))
        if flow_5d is None:
            flow_5d = item["inst_net_val"] / adv
        risk_adj = _safe_float(h.get("risk_adj_rs_20d"))
        if risk_adj is None:
            risk_adj = _safe_float(raw_rec.get("risk_adj_rs_20d"))
        if risk_adj is None:
            risk_adj = (r1 - taiex_ret) / item["intraday_range"]
        low_vol = _safe_float(h.get("low_vol_20d"))
        if low_vol is None:
            low_vol = _safe_float(raw_rec.get("low_vol_20d"))
        if low_vol is None:
            low_vol = -item["intraday_range"]

        mf_fac, whale_fac = _resolve_chip_factors(item, adv)

        fac_vals: dict[str, float | None] = {
            "industry_rs_20d": ind_rs,
            "inst_flow_5d_adv20": flow_5d,
            "risk_adj_rs_20d": risk_adj,
            "low_vol_20d": low_vol,
            "main_force_accum_5d_adv20": mf_fac,
            "whale_accum_tdcc": whale_fac,
        }
        for fk in sw_weights:
            if fk in fac_vals:
                v = fac_vals[fk]
            else:
                v = _safe_float(h.get(fk))
                if v is None:
                    v = _safe_float(raw_rec.get(fk))
            if v is not None:
                sw_raw_factors[fk][code] = v

    sw_norm_factors = {fk: _rank_gaussian(vals) for fk, vals in sw_raw_factors.items()}
    sw_scored: list[tuple[float, str, dict[str, float]]] = []
    for code in sw_eligible:
        weighted_sum = 0.0
        used_weight = 0.0
        f_detail: dict[str, float] = {}
        for fk, w in sw_weights.items():
            wf = float(w)
            z_map = sw_norm_factors.get(fk) or {}
            if code in z_map:
                z = z_map[code]
                weighted_sum += wf * z
                used_weight += abs(wf)
                f_detail[fk] = round(z, 4)
        if used_weight <= 0.0:
            continue
        score = weighted_sum / used_weight
        sw_scored.append((score, code, f_detail))

    sw_scored.sort(key=lambda x: (-x[0], x[1]))
    swing_candidates: list[dict[str, Any]] = []
    for rank_idx, (score, code, f_detail) in enumerate(sw_scored[:sw_top_k], start=1):
        item = sw_eligible[code]
        swing_candidates.append(
            {
                "rank": rank_idx,
                "code": code,
                "name": item["name"],
                "close": item["close"],
                "adv20_twd": item["adv20_twd"],
                "adv20_source": item["adv20_source"],
                "score": round(score, 4),
                "factors": f_detail,
                "is_punish": item["is_punish"],
                "is_notice": item["is_notice"],
                **_candidate_chip_meta(item),
            }
        )
    selected_swing_codes = {c["code"] for c in swing_candidates}

    # --- 2. 當沖策略：dt_selective_regime_k3 (Top-3, 1d, Watchlist-Only) ---
    is_risk_on, regime_mode, regime_details = _evaluate_regime_risk_on(close_facts, history_panel)
    dt_gate_enabled = bool((dt_cfg.get("regime_gate") or {}).get("enabled", True))
    regime_suppressed = bool(dt_gate_enabled and not is_risk_on)

    dt_anti = dt_cfg.get("anti_chase_filters") or {}
    dt_max_ret1 = _safe_float(dt_anti.get("max_ret_1d"))
    dt_min_score = _safe_float(dt_anti.get("min_score_threshold"))
    dt_weights = dt_cfg.get("factors") or FROZEN_WINNING_STRATEGY["daytrade_strategy"]["factors"]
    dt_top_k = int(dt_cfg.get("top_k", 3))

    daytrade_candidates: list[dict[str, Any]] = []
    if not regime_suppressed:
        dt_eligible: dict[str, dict[str, Any]] = {}
        for code, item in base_pool.items():
            # 波段與當沖嚴格互斥（Disjointness）
            if code in selected_swing_codes:
                continue
            if item["adv20_twd"] < dt_adv_min:
                continue
            if item["daytrade_suspended"]:
                continue
            if dt_max_ret1 is not None and item["ret_1d"] is not None and item["ret_1d"] > dt_max_ret1:
                continue
            dt_eligible[code] = item

        dt_raw_factors: dict[str, dict[str, float]] = {k: {} for k in dt_weights}
        for code, item in dt_eligible.items():
            h = item["hist"]
            raw_rec = item["raw_rec"]
            r1 = item["ret_1d"] if item["ret_1d"] is not None else 0.0
            adv = max(item["adv20_twd"], 1.0)

            anti_5d = _safe_float(h.get("anti_chase_5d"))
            if anti_5d is None:
                anti_5d = _safe_float(raw_rec.get("anti_chase_5d"))
            if anti_5d is None:
                anti_5d = -(item["ret_5d"] if item["ret_5d"] is not None else r1)
            inst_adv = _safe_float(h.get("inst_net_val_adv20"))
            if inst_adv is None:
                inst_adv = _safe_float(raw_rec.get("inst_net_val_adv20"))
            if inst_adv is None:
                inst_adv = item["inst_net_val"] / adv
            ft_cons = _safe_float(h.get("ft_consensus_strength"))
            if ft_cons is None:
                ft_cons = _safe_float(raw_rec.get("ft_consensus_strength"))
            if ft_cons is None:
                f_val = item["foreign_net_val"]
                t_val = item["trust_net_val"]
                if f_val > 0 and t_val > 0:
                    ft_cons = min(f_val, t_val) / adv
                elif f_val < 0 and t_val < 0:
                    ft_cons = max(f_val, t_val) / adv
                else:
                    ft_cons = 0.0
            vol_surge = _safe_float(h.get("vol_surge_20d"))
            if vol_surge is None:
                vol_surge = _safe_float(raw_rec.get("vol_surge_20d"))
            if vol_surge is None:
                vol_surge = item["turnover_twd"] / adv

            mf_fac, whale_fac = _resolve_chip_factors(item, adv)

            fac_vals = {
                "anti_chase_5d": anti_5d,
                "inst_net_val_adv20": inst_adv,
                "ft_consensus_strength": ft_cons,
                "vol_surge_20d": vol_surge,
                "main_force_accum_5d_adv20": mf_fac,
                "whale_accum_tdcc": whale_fac,
            }
            for fk in dt_weights:
                if fk in fac_vals:
                    v = fac_vals[fk]
                else:
                    v = _safe_float(h.get(fk))
                    if v is None:
                        v = _safe_float(raw_rec.get(fk))
                if v is not None:
                    dt_raw_factors[fk][code] = v

        dt_norm_factors = {fk: _rank_gaussian(vals) for fk, vals in dt_raw_factors.items()}
        dt_scored: list[tuple[float, str, dict[str, float]]] = []
        for code in dt_eligible:
            weighted_sum = 0.0
            used_weight = 0.0
            f_detail: dict[str, float] = {}
            for fk, w in dt_weights.items():
                wf = float(w)
                z_map = dt_norm_factors.get(fk) or {}
                if code in z_map:
                    z = z_map[code]
                    weighted_sum += wf * z
                    used_weight += abs(wf)
                    f_detail[fk] = round(z, 4)
            if used_weight <= 0.0:
                continue
            score = weighted_sum / used_weight
            if dt_min_score is not None and score < dt_min_score:
                continue
            dt_scored.append((score, code, f_detail))

        dt_scored.sort(key=lambda x: (-x[0], x[1]))
        for rank_idx, (score, code, f_detail) in enumerate(dt_scored[:dt_top_k], start=1):
            item = dt_eligible[code]
            daytrade_candidates.append(
                {
                    "rank": rank_idx,
                    "code": code,
                    "name": item["name"],
                    "close": item["close"],
                    "adv20_twd": item["adv20_twd"],
                    "adv20_source": item["adv20_source"],
                    "score": round(score, 4),
                    "factors": f_detail,
                    "is_punish": item["is_punish"],
                    "is_notice": item["is_notice"],
                    "daytrade_suspended": item["daytrade_suspended"],
                    **_candidate_chip_meta(item),
                }
            )

    return {
        "schema_version": "1.0",
        "date": target_date,
        "signal_date": target_date,
        "is_stale_date": bool(close_facts.get("is_stale_date", False)),
        "strategy_version": str(cfg.get("strategy_version", "winning_strategy_v1")),
        "factor_mode": factor_mode,
        "guardrails": {
            "max_price": max_price,
            "swing_adv20_min_twd": swing_adv_min,
            "daytrade_adv20_min_twd": dt_adv_min,
            "exclude_financials": exclude_financials,
            "exclude_punish": exclude_punish,
            "exclude_etf": True,
            "swing_daytrade_disjoint": True,
        },
        "regime": {
            "is_risk_on": is_risk_on,
            "mode": regime_mode,
            "details": regime_details,
        },
        "swing": {
            "strategy_id": sw_cfg.get("strategy_id", "sw_sector_flow_20d_k5"),
            "holding_days": int(sw_cfg.get("holding_days", 20)),
            "deploy_recommendation": sw_cfg.get("deploy_recommendation", "deploy_with_caution"),
            "eligible_universe_count": len(sw_eligible),
            "candidates": swing_candidates,
        },
        "daytrade": {
            "strategy_id": dt_cfg.get("strategy_id", "dt_selective_regime_k3"),
            "holding_days": int(dt_cfg.get("holding_days", 1)),
            "deploy_recommendation": dt_cfg.get("deploy_recommendation", "watchlist_only_no_auto_trade"),
            "empirical_viability": dt_cfg.get("empirical_viability", "negative_net_ev"),
            "honest_assessment": dt_cfg.get(
                "honest_assessment",
                FROZEN_WINNING_STRATEGY["daytrade_strategy"]["honest_assessment"],
            ),
            "regime_suppressed": regime_suppressed,
            "candidates": daytrade_candidates,
        },
    }
