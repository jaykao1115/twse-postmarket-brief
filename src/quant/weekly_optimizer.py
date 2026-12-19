"""每週策略檢討與受護欄保護之預測模型權重優化器（純 Python 3.12 標準函式庫）。

設計原則：
1. 僅在有足夠「非陳舊交易日」與「可驗證樣本數」時，依據真實因子歸因（因子分數與後續報酬之
   相關性／分組報酬差）提出有界權重調整（proposal / shadow mode）。
2. 嚴格不變量（Hard Invariants）：
   - 永不變動輸入之 `current_cfg`（一律 deep copy）。
   - 永不修改 `universe_guardrails`（價格上限、排除金融/處置股、流動性門檻等）。
   - `daytrade_strategy.deploy_recommendation` 恆維持 `"watchlist_only_no_auto_trade"`。
   - 各因子權重維持嚴格大於 0、單因子調整幅度 `|new - old| <= max_delta`、且總和恆等於 1.0。
3. 誠實揭露資料缺漏、陳舊旗標（含 `twse_mi_margn` / `twse_twtb4u` 盤後回退導致之整日旗標），
   以及休市週（0 交易日）與前瞻報酬樣本不足狀況，不虛構或過度擬合。
"""

from __future__ import annotations

import copy
import json
import math
import re
import statistics
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

DEFAULT_TZ_NAME = "Asia/Taipei"
FORWARD_HORIZONS = (3, 5, 20)
MIN_FACTOR_WEIGHT = 0.05
DEFAULT_LEARNING_RATE = 0.04
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return None


def _round_opt(val: float | None, digits: int = 6) -> float | None:
    return None if val is None else round(float(val), digits)


def _mean_opt(values: list[float]) -> float | None:
    return round(statistics.fmean(values), 6) if values else None


def resolve_week_window(
    week_end_date: str | None = None,
    tz_name: str = DEFAULT_TZ_NAME,
) -> tuple[str, list[str]]:
    """計算目標週別 ID（`YYYY-Www`）與週一至週五日期清單。

    若未指定 `week_end_date`，則以 `tz_name`（預設 `Asia/Taipei`）之「最近一個已結束週五」為基準：
    - 週六 05:35 TST 執行時（台指期週五夜盤收盤後），會指向剛結束的週五。
    - 週日執行時，指向前一個週五。
    - 週一至週四執行時，指向上週五。
    """
    if week_end_date:
        anchor = date.fromisoformat(week_end_date.strip())
    else:
        today = datetime.now(ZoneInfo(tz_name)).date()
        # Mon=0 .. Fri=4, Sat=5, Sun=6 -> offset 0 on Fri, 1 on Sat, 2 on Sun, 3 on Mon...
        offset = (today.weekday() - 4) % 7
        anchor = today - timedelta(days=offset)

    monday = anchor - timedelta(days=anchor.weekday())
    dates = [(monday + timedelta(days=i)).isoformat() for i in range(5)]
    iso_year, iso_week, _ = monday.isocalendar()
    week_id = f"{iso_year}-W{iso_week:02d}"
    return week_id, dates


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"{path.name}: {exc}"
    if not isinstance(raw, dict):
        return None, f"{path.name}: expected JSON object"
    return raw, None


def load_week_artifacts(reports_dir: Path, dates: list[str]) -> dict[str, Any]:
    """讀取指定週一至週五之歸檔 JSON，優雅處理缺檔與損毀 JSON。"""
    base = Path(reports_dir)
    by_date: dict[str, dict[str, Any]] = {}
    missing_dates: list[str] = []
    corrupted_files: list[str] = []
    available_audit_dates: list[str] = []
    available_candidate_dates: list[str] = []
    available_close_facts_dates: list[str] = []

    for d in dates:
        day_dir = base / d
        audit, audit_err = _read_json_dict(day_dir / f"audit_metrics_{d}.json")
        candidates, cand_err = _read_json_dict(day_dir / f"postmarket_candidates_{d}.json")
        close_facts, facts_err = _read_json_dict(day_dir / f"twse_close_facts_{d}.json")

        for err in (audit_err, cand_err, facts_err):
            if err:
                corrupted_files.append(f"{d}/{err}")

        if audit is not None:
            available_audit_dates.append(d)
        else:
            missing_dates.append(d)
        if candidates is not None:
            available_candidate_dates.append(d)
        if close_facts is not None:
            available_close_facts_dates.append(d)

        by_date[d] = {
            "audit_metrics": audit,
            "postmarket_candidates": candidates,
            "twse_close_facts": close_facts,
        }

    return {
        "reports_dir": str(base),
        "dates": list(dates),
        "by_date": by_date,
        "missing_dates": missing_dates,
        "corrupted_files": corrupted_files,
        "available_audit_dates": available_audit_dates,
        "available_candidate_dates": available_candidate_dates,
        "available_close_facts_dates": available_close_facts_dates,
    }


def _extract_closes_from_facts(facts: dict[str, Any]) -> dict[str, float]:
    closes: dict[str, float] = {}
    mi = facts.get("twse_mi_index")
    if not isinstance(mi, dict):
        return closes

    ohlc_map = mi.get("watchlist_official_ohlc")
    if isinstance(ohlc_map, dict):
        for code, row in ohlc_map.items():
            if not isinstance(row, dict):
                continue
            c = _safe_float(row.get("close"))
            if c is not None and c > 0:
                closes[str(code).strip()] = c

    tsmc = mi.get("tsmc_2330")
    if isinstance(tsmc, dict) and tsmc.get("code"):
        c = _safe_float(tsmc.get("close"))
        if c is not None and c > 0:
            closes[str(tsmc["code"]).strip()] = c

    return closes


def compute_forward_returns(
    reports_dir: Path,
    target_dates: list[str],
    horizons: tuple[int, ...] = FORWARD_HORIZONS,
) -> dict[str, Any]:
    """掃描本地所有歸檔之 `twse_close_facts_*.json`，回填可用的多日前瞻報酬（3d/5d/20d）。"""
    base = Path(reports_dir)
    close_by_date: dict[str, dict[str, float]] = {}

    valid_horizons = tuple(int(h) for h in horizons if int(h) > 0)

    if base.is_dir():
        for entry in sorted(base.iterdir()):
            if not entry.is_dir():
                continue
            d = entry.name
            if not _ISO_DATE_RE.fullmatch(d):
                continue
            try:
                date.fromisoformat(d)
            except ValueError:
                continue

            closes: dict[str, float] = {}
            facts, _ = _read_json_dict(entry / f"twse_close_facts_{d}.json")
            if facts is not None:
                closes.update(_extract_closes_from_facts(facts))

            audit, _ = _read_json_dict(entry / f"audit_metrics_{d}.json")
            if audit is not None:
                items = audit.get("items")
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, dict) or not item.get("code"):
                            continue
                        code = str(item["code"]).strip()
                        c = _safe_float(item.get("close"))
                        if c is not None and c > 0 and code not in closes:
                            closes[code] = c

            if closes:
                close_by_date[d] = closes

    sorted_dates = sorted(close_by_date.keys())
    date_to_idx = {d: i for i, d in enumerate(sorted_dates)}

    by_date: dict[str, dict[str, dict[str, Any]]] = {}
    bucket_returns: dict[str, list[float]] = {f"fwd_{h}d_ret": [] for h in valid_horizons}

    for d in dict.fromkeys(target_dates):
        if d not in date_to_idx:
            continue
        idx = date_to_idx[d]
        base_closes = close_by_date[d]
        day_result: dict[str, dict[str, Any]] = {}

        for code, base_close in base_closes.items():
            if base_close <= 0:
                continue
            rec: dict[str, Any] = {"base_close": round(base_close, 4), "fwd_dates": {}}
            for h in valid_horizons:
                key = f"fwd_{h}d_ret"
                if idx + h < len(sorted_dates):
                    fut_date = sorted_dates[idx + h]
                    fut_close = close_by_date[fut_date].get(code)
                    if fut_close is not None and fut_close > 0:
                        ret = round((fut_close / base_close) - 1.0, 6)
                        rec[key] = ret
                        rec["fwd_dates"][key] = fut_date
                        bucket_returns[key].append(ret)
                    else:
                        rec[key] = None
                else:
                    rec[key] = None
            day_result[code] = rec

        if day_result:
            by_date[d] = day_result

    summary: dict[str, dict[str, Any]] = {}
    for h in valid_horizons:
        key = f"fwd_{h}d_ret"
        vals = bucket_returns[key]
        summary[key] = {
            "count": len(vals),
            "avg": _mean_opt(vals),
            "hit_rate": round(sum(1 for v in vals if v > 0) / len(vals), 4) if vals else None,
        }

    return {
        "horizons": list(valid_horizons),
        "available_trading_dates": sorted_dates,
        "by_date": by_date,
        "summary": summary,
    }


def _summarize_audit_items(
    items: list[dict[str, Any]],
    taiex_by_date: dict[str, float | None],
) -> dict[str, Any]:
    total = len(items)
    verifiable_items = [it for it in items if bool(it.get("verifiable"))]
    missing_count = sum(1 for it in items if bool(it.get("is_missing")))

    realized = [v for it in verifiable_items if (v := _safe_float(it.get("realized_return"))) is not None]
    o2c = [v for it in verifiable_items if (v := _safe_float(it.get("open_to_close_ret"))) is not None]
    c2c = [v for it in verifiable_items if (v := _safe_float(it.get("close_to_close_ret"))) is not None]
    net_est = [v for it in verifiable_items if (v := _safe_float(it.get("net_ret_est"))) is not None]

    excess_vals: list[float] = []
    for it in verifiable_items:
        ret_c2c = _safe_float(it.get("close_to_close_ret"))
        d = str(it.get("_audit_date", ""))
        taiex = taiex_by_date.get(d)
        if ret_c2c is not None and taiex is not None:
            excess_vals.append(ret_c2c - taiex)

    verdict_counts: dict[str, int] = {}
    for it in items:
        verdict = str(it.get("verdict") or "無法確認")
        verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1

    price_cap_violations = sum(1 for it in items if bool(it.get("price_cap_violation")))
    punish_violations = sum(1 for it in items if bool(it.get("is_punish")))

    return {
        "total_picks": total,
        "verifiable_count": len(verifiable_items),
        "missing_count": missing_count,
        "hit_rate": round(sum(1 for v in realized if v > 0) / len(realized), 4) if realized else None,
        "hit_rate_open_to_close": round(sum(1 for v in o2c if v > 0) / len(o2c), 4) if o2c else None,
        "hit_rate_close_to_close": round(sum(1 for v in c2c if v > 0) / len(c2c), 4) if c2c else None,
        "avg_realized_return": _mean_opt(realized),
        "avg_open_to_close_ret": _mean_opt(o2c),
        "avg_close_to_close_ret": _mean_opt(c2c),
        "avg_net_ret_est": _mean_opt(net_est),
        "excess_vs_taiex": _mean_opt(excess_vals),
        "verdict_counts": verdict_counts,
        "price_cap_violations": price_cap_violations,
        "punish_violations": punish_violations,
    }


def _pearson_corr(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3 or len(xs) != len(ys):
        return None
    mx = statistics.fmean(xs)
    my = statistics.fmean(ys)
    dx = [x - mx for x in xs]
    dy = [y - my for y in ys]
    denom = math.sqrt(sum(a * a for a in dx) * sum(b * b for b in dy))
    if denom <= 1e-12:
        return None
    return sum(a * b for a, b in zip(dx, dy)) / denom


def _compute_factor_attribution(
    dates: list[str],
    artifacts: dict[str, Any],
    forward_returns: dict[str, Any] | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """對齊前一日候選股因子分數與後續交易日實現報酬／前瞻報酬，計算因子歸因統計。"""
    by_date = artifacts.get("by_date", {})
    ordered_dates = list(dates)
    fwd_by_date = (forward_returns or {}).get("by_date", {})

    observations: dict[str, dict[str, list[tuple[float, float]]]] = {
        "swing": {},
        "daytrade": {},
    }

    for i, sig_date in enumerate(ordered_dates):
        day_bundle = by_date.get(sig_date, {})
        cands_doc = day_bundle.get("postmarket_candidates")
        if not isinstance(cands_doc, dict):
            continue

        next_audit_map: dict[tuple[str, str], dict[str, Any]] = {}
        for next_date in ordered_dates[i + 1 :]:
            next_bundle = by_date.get(next_date, {})
            next_audit = next_bundle.get("audit_metrics")
            if isinstance(next_audit, dict) and isinstance(next_audit.get("items"), list):
                for it in next_audit["items"]:
                    if isinstance(it, dict) and it.get("code") and bool(it.get("verifiable")):
                        it_code = str(it["code"]).strip()
                        it_mode = str(it.get("mode") or "").lower()
                        next_audit_map[(it_code, it_mode)] = it
                break

        fwd_map = fwd_by_date.get(sig_date, {})

        for mode in ("swing", "daytrade"):
            section = cands_doc.get(mode)
            if not isinstance(section, dict):
                continue
            cand_list = section.get("candidates")
            if not isinstance(cand_list, list):
                continue

            for cand in cand_list:
                if not isinstance(cand, dict) or not cand.get("code"):
                    continue
                code = str(cand["code"]).strip()
                factors = cand.get("factors")
                if not isinstance(factors, dict):
                    continue

                # 優先使用多日前瞻報酬（波段 5d/3d），其次使用次日實現報酬
                target_ret: float | None = None
                if mode == "swing":
                    f_rec = fwd_map.get(code, {})
                    if isinstance(f_rec, dict):
                        target_ret = _safe_float(f_rec.get("fwd_5d_ret"))
                        if target_ret is None:
                            target_ret = _safe_float(f_rec.get("fwd_3d_ret"))
                audit_key = (code, mode)
                if target_ret is None and audit_key in next_audit_map:
                    target_ret = _safe_float(next_audit_map[audit_key].get("realized_return"))
                    if target_ret is None:
                        target_ret = _safe_float(next_audit_map[audit_key].get("close_to_close_ret"))

                if target_ret is None:
                    continue

                for fname, fval in factors.items():
                    fv = _safe_float(fval)
                    if fv is None:
                        continue
                    observations[mode].setdefault(str(fname), []).append((fv, target_ret))

    attribution: dict[str, dict[str, dict[str, Any]]] = {"swing": {}, "daytrade": {}}
    for mode in ("swing", "daytrade"):
        for fname, pairs in sorted(observations[mode].items()):
            xs = [p[0] for p in pairs]
            ys = [p[1] for p in pairs]
            corr = _pearson_corr(xs, ys)
            pos_rets = [y for x, y in pairs if x > 0]
            neg_rets = [y for x, y in pairs if x <= 0]
            spread = (
                statistics.fmean(pos_rets) - statistics.fmean(neg_rets)
                if pos_rets and neg_rets
                else None
            )
            attribution[mode][fname] = {
                "sample_count": len(pairs),
                "ic_pearson": _round_opt(corr, 6),
                "mean_return": _mean_opt(ys),
                "pos_minus_neg_spread": _round_opt(spread, 6),
            }
    return attribution


def aggregate_weekly_audits(
    week_id: str,
    dates: list[str],
    artifacts: dict[str, Any],
    forward_returns: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """彙整單週（Mon–Fri）盤後稽核、候選股與前瞻報酬指標。"""
    by_date = artifacts.get("by_date", {})
    missing_dates: list[str] = []
    stale_dates: list[str] = []
    partial_stale_dates: list[str] = []
    mi_index_fresh_dates: list[str] = []
    stale_source_breakdown: dict[str, list[str]] = {}
    daily_breakdown: list[dict[str, Any]] = []

    all_items: list[dict[str, Any]] = []
    swing_items: list[dict[str, Any]] = []
    daytrade_items: list[dict[str, Any]] = []
    taiex_by_date: dict[str, float | None] = {}
    taiex_daily_rets: list[float] = []
    overlap_total = 0

    for d in dates:
        bundle = by_date.get(d, {})
        audit = bundle.get("audit_metrics")
        facts = bundle.get("twse_close_facts")

        mi_is_stale: bool | None = None
        if isinstance(facts, dict):
            mi = facts.get("twse_mi_index")
            if isinstance(mi, dict) and "is_stale_date" in mi:
                mi_is_stale = bool(mi.get("is_stale_date"))
                if not mi_is_stale:
                    mi_index_fresh_dates.append(d)
            sources = facts.get("stale_sources")
            if isinstance(sources, list) and sources:
                stale_source_breakdown[d] = [str(s) for s in sources]

        if not isinstance(audit, dict):
            missing_dates.append(d)
            daily_breakdown.append(
                {
                    "date": d,
                    "status": "missing",
                    "is_stale_date": None,
                    "mi_index_stale": mi_is_stale,
                    "audited_count": 0,
                    "taiex_ret": None,
                }
            )
            continue

        audit_is_stale = bool(audit.get("is_stale_date"))
        # 盤後 17:41 執行時，twse_mi_margn（21:00 後公布）與 twse_twtb4u 等非核心來源常未更新，
        # 會導致頂層 audit_metrics.is_stale_date=True。若核心收盤價來源 twse_mi_index 為當日新鮮資料，
        # 則該日視為有效（僅記錄於 partial_stale_dates 揭露）；僅在核心價位本身陳舊或缺少 close_facts 時視為陳舊日。
        is_stale = mi_is_stale if mi_is_stale is not None else audit_is_stale
        if is_stale:
            stale_dates.append(d)
        elif audit_is_stale:
            partial_stale_dates.append(d)

        taiex_ret = _safe_float(audit.get("taiex_ret"))
        taiex_by_date[d] = taiex_ret
        if taiex_ret is not None:
            taiex_daily_rets.append(taiex_ret)

        overlaps = audit.get("swing_daytrade_overlap_codes")
        if isinstance(overlaps, list):
            overlap_total += len(overlaps)

        raw_items = audit.get("items") if isinstance(audit.get("items"), list) else []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            enriched = dict(it)
            enriched["_audit_date"] = d
            all_items.append(enriched)
            mode = str(it.get("mode") or "").lower()
            if mode == "swing":
                swing_items.append(enriched)
            elif mode == "daytrade":
                daytrade_items.append(enriched)

        daily_breakdown.append(
            {
                "date": d,
                "status": "stale" if is_stale else ("partial_stale" if audit_is_stale else "fresh"),
                "is_stale_date": is_stale,
                "audit_is_stale_date": audit_is_stale,
                "mi_index_stale": mi_is_stale,
                "audited_count": len(raw_items),
                "taiex_ret": taiex_ret,
                "stale_sources": stale_source_breakdown.get(d, []),
            }
        )

    trading_days_found = len(dates) - len(missing_dates)
    non_stale_days = trading_days_found - len(stale_dates)
    coverage_ratio = round(trading_days_found / len(dates), 4) if dates else 0.0

    taiex_compounded: float | None = None
    if taiex_daily_rets:
        prod = 1.0
        for r in taiex_daily_rets:
            prod *= 1.0 + r
        taiex_compounded = round(prod - 1.0, 6)

    overall_summary = _summarize_audit_items(all_items, taiex_by_date)
    swing_summary = _summarize_audit_items(swing_items, taiex_by_date)
    daytrade_summary = _summarize_audit_items(daytrade_items, taiex_by_date)

    total_price_violations = overall_summary["price_cap_violations"]
    total_punish_violations = overall_summary["punish_violations"]

    factor_attribution = _compute_factor_attribution(dates, artifacts, forward_returns)

    fwd_summary = (
        forward_returns.get("summary", {})
        if isinstance(forward_returns, dict)
        else {f"fwd_{h}d_ret": {"count": 0, "avg": None, "hit_rate": None} for h in FORWARD_HORIZONS}
    )

    return {
        "schema_version": "1.0",
        "week_id": week_id,
        "week_start": dates[0] if dates else None,
        "week_end": dates[-1] if dates else None,
        "dates": list(dates),
        "coverage": {
            "expected_days": len(dates),
            "trading_days_found": trading_days_found,
            "non_stale_days": non_stale_days,
            "missing_dates": missing_dates,
            "stale_dates": stale_dates,
            "partial_stale_dates": partial_stale_dates,
            "mi_index_fresh_dates": mi_index_fresh_dates,
            "stale_source_breakdown": stale_source_breakdown,
            "coverage_ratio": coverage_ratio,
            "is_holiday_week": trading_days_found == 0,
            "corrupted_files": list(artifacts.get("corrupted_files", [])),
        },
        "taiex_weekly": {
            "daily_returns": {d: taiex_by_date[d] for d in sorted(taiex_by_date)},
            "compounded_return": taiex_compounded,
            "days_with_taiex": len(taiex_daily_rets),
        },
        "overall": overall_summary,
        "swing": swing_summary,
        "daytrade": daytrade_summary,
        "compliance": {
            "price_cap_violations": total_price_violations,
            "punish_violations": total_punish_violations,
            "swing_daytrade_overlaps": overlap_total,
            "all_compliant": (
                total_price_violations == 0
                and total_punish_violations == 0
                and overlap_total == 0
            ),
        },
        "forward_returns": fwd_summary,
        "factor_attribution": factor_attribution,
        "daily_breakdown": daily_breakdown,
    }


def _rebalance_weights_bounded(
    old_weights: dict[str, float],
    raw_signals: dict[str, float],
    *,
    max_delta: float,
    learning_rate: float = DEFAULT_LEARNING_RATE,
    min_weight: float = MIN_FACTOR_WEIGHT,
) -> tuple[dict[str, float], dict[str, float], bool]:
    """在 `|w_new - w_old| <= max_delta`、`w_new >= min_weight` 與 `sum(w_new) == 1.0` 約束下更新權重。

    若 `old_weights` 總和不為 1.0 且為正值，會先正規化為基準權重。
    若 `old_weight < eff_min`，會夾緊 `low[k] <= old_weight <= high[k]`，絕不強迫突破 `max_delta`。
    若無有效信號或 `max_delta <= 0`（或低於浮點精度下限 `1e-9`），直接維持正規化後之原權重不變。
    """
    keys = list(old_weights.keys())
    if not keys:
        return {}, {}, False

    raw_old = {k: float(old_weights[k]) for k in keys}
    total_old = sum(raw_old.values())
    if total_old > 0 and abs(total_old - 1.0) > 1e-12:
        norm_old = {k: v / total_old for k, v in raw_old.items()}
    else:
        norm_old = raw_old

    # 過濾 nan / inf，並將缺值視為 0.0
    clean_signals = {k: (_safe_float(raw_signals.get(k, 0.0)) or 0.0) for k in keys}

    has_signal = any(abs(clean_signals[k]) > 1e-12 for k in keys)
    if not has_signal or max_delta <= 0 or max_delta < 1e-9 or total_old <= 0:
        return dict(norm_old), {k: 0.0 for k in keys}, False

    eff_min = min(min_weight, 1.0 / (len(keys) * 2.0))
    # 確保 low[k] <= norm_old[k] <= high[k]，避免舊權重小於 eff_min 時被強制推升而違反 max_delta
    low = {k: min(norm_old[k], max(eff_min, norm_old[k] - max_delta)) for k in keys}
    high = {k: max(norm_old[k], norm_old[k] + max_delta) for k in keys}

    # 以零均值化信號推動權重調整
    vals = [clean_signals[k] for k in keys]
    mean_sig = statistics.fmean(vals)
    target: dict[str, float] = {}
    for k in keys:
        centered = clean_signals[k] - mean_sig
        step = max(-max_delta, min(max_delta, learning_rate * centered))
        target[k] = max(low[k], min(high[k], norm_old[k] + step))

    # 投影到單純形 + 盒狀約束（確保總和 == 1.0 且不突破 max_delta）
    for _ in range(30):
        diff = 1.0 - sum(target.values())
        if abs(diff) <= 1e-12:
            break
        if diff > 0:
            free = [k for k in keys if target[k] < high[k] - 1e-12]
        else:
            free = [k for k in keys if target[k] > low[k] + 1e-12]
        if not free:
            break
        adj = diff / len(free)
        for k in free:
            target[k] = max(low[k], min(high[k], target[k] + adj))

    # 針對極小 max_delta（< 1e-5）提高捨入精度至 9 位小數，避免捨入誤差超過 max_delta
    digits = 6 if max_delta >= 1e-5 else 9
    step_unit = 10.0 ** (-digits)
    scale = 10 ** digits
    rounded: dict[str, float] = {}
    for k in keys:
        r = round(target[k], digits)
        if r < low[k] - 1e-12:
            r = round(math.ceil((low[k] - 1e-12) * scale) / scale, digits)
        elif r > high[k] + 1e-12:
            r = round(math.floor((high[k] + 1e-12) * scale) / scale, digits)
        rounded[k] = r
    residual = round(1.0 - sum(rounded.values()), digits)
    if abs(residual) > 0:
        sign = 1.0 if residual > 0 else -1.0
        remaining = round(abs(residual), digits)
        ordered_keys = sorted(keys, key=lambda key: abs(rounded[key] - norm_old[key]))
        # 優先嘗試由單一未頂界因子吸收全部尾差
        for k in ordered_keys:
            candidate = round(rounded[k] + residual, digits)
            if low[k] - 1e-12 <= candidate <= high[k] + 1e-12 and candidate >= 0:
                if norm_old[k] > 0 and candidate <= 0:
                    continue
                rounded[k] = candidate
                remaining = 0.0
                break
        # 若單一因子無法吸收，改為逐單位分散至尚有餘裕之因子
        if remaining > 0:
            max_iters = int(round(remaining / step_unit)) + len(keys)
            for _ in range(max_iters):
                if remaining <= step_unit / 2.0:
                    break
                progressed = False
                for k in ordered_keys:
                    candidate = round(rounded[k] + sign * step_unit, digits)
                    if low[k] - 1e-12 <= candidate <= high[k] + 1e-12 and candidate >= 0:
                        if norm_old[k] > 0 and candidate <= 0:
                            continue
                        rounded[k] = candidate
                        remaining = round(remaining - step_unit, digits)
                        progressed = True
                        if remaining <= step_unit / 2.0:
                            break
                if not progressed:
                    break

    deltas = {k: round(rounded[k] - norm_old[k], digits) for k in keys}
    changed = any(abs(d) > 1e-12 for d in deltas.values())
    return rounded, deltas, changed


def propose_strategy_update(
    current_cfg: dict[str, Any],
    weekly_summary: dict[str, Any],
    *,
    max_delta: float = 0.05,
    min_verifiable: int = 15,
    min_days: int = 3,
    mode: str = "propose",
) -> dict[str, Any]:
    """依據當週檢討結果產生受護欄約束之 `winning_strategy_proposed.json`。

    永遠不會變動輸入 `current_cfg`、`universe_guardrails` 或
    `daytrade_strategy.deploy_recommendation`（恆維持 `"watchlist_only_no_auto_trade"`）。
    """
    proposed = copy.deepcopy(current_cfg)

    # 強制鎖定安全護欄（即使輸入遺漏也確保不變）
    if isinstance(proposed.get("daytrade_strategy"), dict):
        proposed["daytrade_strategy"]["deploy_recommendation"] = "watchlist_only_no_auto_trade"

    coverage = weekly_summary.get("coverage", {})
    trading_days_found = int(coverage.get("trading_days_found", 0))
    non_stale_days = int(coverage.get("non_stale_days", 0))
    stale_dates = list(coverage.get("stale_dates", []))
    verifiable_picks = int(weekly_summary.get("overall", {}).get("verifiable_count", 0))
    week_id = str(weekly_summary.get("week_id", "unknown"))

    sample_stats = {
        "trading_days_found": trading_days_found,
        "non_stale_days": non_stale_days,
        "stale_days": len(stale_dates),
        "verifiable_picks": verifiable_picks,
        "min_days_required": min_days,
        "min_verifiable_required": min_verifiable,
        "max_delta": max_delta,
    }

    zero_deltas: dict[str, dict[str, float]] = {}
    for key in ("swing_strategy", "daytrade_strategy"):
        strat = proposed.get(key)
        if isinstance(strat, dict) and isinstance(strat.get("factors"), dict):
            zero_deltas[key] = {fk: 0.0 for fk in strat["factors"]}

    if trading_days_found == 0:
        reason = f"本週 ({week_id}) 無可用交易日資料（休市週或尚未歸檔），維持原有權重不變。"
        proposed["calibration_meta"] = {
            "source_week": week_id,
            "approved": False,
            "mode": mode,
            "status": "unchanged_insufficient_data",
            "reason": reason,
            "deltas": zero_deltas,
            "sample_stats": sample_stats,
        }
        return proposed

    if non_stale_days < min_days:
        reason = (
            f"本週非陳舊交易日僅 {non_stale_days} 日（低於門檻 {min_days} 日；"
            f"陳舊標記日期：{', '.join(stale_dates) if stale_dates else '無'}），"
            "為避免以單日代理或回退資料過度擬合，維持原有權重不變。"
        )
        proposed["calibration_meta"] = {
            "source_week": week_id,
            "approved": False,
            "mode": mode,
            "status": "unchanged_insufficient_data",
            "reason": reason,
            "deltas": zero_deltas,
            "sample_stats": sample_stats,
        }
        return proposed

    if verifiable_picks < min_verifiable:
        reason = (
            f"本週可驗證樣本僅 {verifiable_picks} 檔（低於門檻 {min_verifiable} 檔），"
            "統計檢定力不足，維持原有權重不變。"
        )
        proposed["calibration_meta"] = {
            "source_week": week_id,
            "approved": False,
            "mode": mode,
            "status": "unchanged_insufficient_data",
            "reason": reason,
            "deltas": zero_deltas,
            "sample_stats": sample_stats,
        }
        return proposed

    attribution = weekly_summary.get("factor_attribution", {})
    all_deltas: dict[str, dict[str, float]] = {}
    any_updated = False
    updated_sections: list[str] = []

    for section_key, attr_mode in (
        ("swing_strategy", "swing"),
        ("daytrade_strategy", "daytrade"),
    ):
        strat = proposed.get(section_key)
        if not isinstance(strat, dict) or not isinstance(strat.get("factors"), dict):
            continue
        old_factors = {k: float(v) for k, v in strat["factors"].items()}
        mode_attr = attribution.get(attr_mode, {}) if isinstance(attribution, dict) else {}

        raw_signals: dict[str, float] = {}
        for fname in old_factors:
            info = mode_attr.get(fname)
            if not isinstance(info, dict):
                raw_signals[fname] = 0.0
                continue
            ic = _safe_float(info.get("ic_pearson"))
            spread = _safe_float(info.get("pos_minus_neg_spread"))
            if ic is not None:
                raw_signals[fname] = ic
            elif spread is not None:
                # 若樣本數不足計算 Pearson IC，退回以縮放後之多空分組報酬差作為弱信號
                raw_signals[fname] = max(-1.0, min(1.0, spread * 10.0))
            else:
                raw_signals[fname] = 0.0

        new_weights, deltas, changed = _rebalance_weights_bounded(
            old_factors,
            raw_signals,
            max_delta=max_delta,
        )
        strat["factors"] = new_weights
        all_deltas[section_key] = deltas
        if changed:
            any_updated = True
            updated_sections.append(section_key)

    # 再次確保當沖安全旗標未被改動
    if isinstance(proposed.get("daytrade_strategy"), dict):
        proposed["daytrade_strategy"]["deploy_recommendation"] = "watchlist_only_no_auto_trade"

    if any_updated:
        status = "updated"
        reason = (
            f"已依據 {week_id} 因子歸因（非陳舊 {non_stale_days} 日、可驗證 {verifiable_picks} 檔）"
            f"提出有界權重調整（單因子上限 ±{max_delta:.2f}），更新區塊：{', '.join(updated_sections)}；"
            "本提案為未核准之候選版本（approved=false），須經人工審核後始得推廣。"
        )
    else:
        status = "unchanged_no_signal"
        reason = (
            f"本週 ({week_id}) 樣本達標（非陳舊 {non_stale_days} 日、可驗證 {verifiable_picks} 檔），"
            "但無有效之跨日因子歸因信號差異，維持原有權重不變。"
        )

    proposed["calibration_meta"] = {
        "source_week": week_id,
        "approved": False,
        "mode": mode,
        "status": status,
        "reason": reason,
        "deltas": all_deltas,
        "sample_stats": sample_stats,
    }
    return proposed


def _fmt_pct(val: float | None, signed: bool = False) -> str:
    if val is None:
        return "無法計算"
    return f"{val * 100:+.2f}%" if signed else f"{val * 100:.2f}%"


def render_weekly_markdown(
    weekly_summary: dict[str, Any],
    proposed_cfg: dict[str, Any],
) -> str:
    """產出繁體中文每週策略檢討與模型優化提案報告（Markdown）。"""

    def _as_dict(val: Any) -> dict[str, Any]:
        return val if isinstance(val, dict) else {}

    def _join_strs(val: Any) -> str:
        if not isinstance(val, list):
            return "無"
        items = [str(x) for x in val if x is not None]
        return ", ".join(items) if items else "無"

    summary_d = _as_dict(weekly_summary)
    proposed_d = _as_dict(proposed_cfg)

    week_id = summary_d.get("week_id") or "unknown"
    week_start = summary_d.get("week_start") or "-"
    week_end = summary_d.get("week_end") or "-"
    cov = _as_dict(summary_d.get("coverage"))
    taiex = _as_dict(summary_d.get("taiex_weekly"))
    overall = _as_dict(summary_d.get("overall"))
    swing = _as_dict(summary_d.get("swing"))
    daytrade = _as_dict(summary_d.get("daytrade"))
    compliance = _as_dict(summary_d.get("compliance"))
    fwd = _as_dict(summary_d.get("forward_returns"))
    meta = _as_dict(proposed_d.get("calibration_meta"))
    guardrails = _as_dict(proposed_d.get("universe_guardrails"))

    lines: list[str] = [
        f"# 台股每週策略檢討與模型優化提案（{week_id}）",
        "",
        f"- **檢討週期**：{week_start} ～ {week_end}",
        f"- **執行模式**：`{meta.get('mode', 'propose')}`（核准狀態：`approved={str(bool(meta.get('approved', False))).lower()}`）",
        f"- **大盤週報酬（加權指數複利估算）**：{_fmt_pct(_safe_float(taiex.get('compounded_return')), signed=True)}",
        "",
        "## 一、資料覆蓋率與陳舊度揭露",
        "",
        f"- 預期交易日數：{cov.get('expected_days', 0)} 日",
        f"- 實際取得稽核日數：{cov.get('trading_days_found', 0)} 日（覆蓋率 {_fmt_pct(_safe_float(cov.get('coverage_ratio')))}）",
        f"- 非陳舊交易日數（核心收盤價新鮮）：{cov.get('non_stale_days', 0)} 日",
        f"- 缺漏日期：{_join_strs(cov.get('missing_dates'))}",
        f"- 核心價位陳舊日期：{_join_strs(cov.get('stale_dates'))}",
        f"- 非核心來源未更新日期（如融資券／當沖統計，不影響校準）：{_join_strs(cov.get('partial_stale_dates'))}",
        f"- `twse_mi_index` 當日新鮮日期：{_join_strs(cov.get('mi_index_fresh_dates'))}",
        f"- 休市週判定：{'是（無交易日資料）' if cov.get('is_holiday_week') else '否'}",
        "",
        "## 二、週度績效摘要（整體／波段／當沖）",
        "",
        "| 策略群組 | 總檔數 | 可驗證 | 勝率（實現） | 平均實現報酬 | 平均 O2C | 平均 C2C | 平均預估淨報酬 | 相對大盤超額 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]

    for label, section in (("整體 (Overall)", overall), ("波段 (Swing)", swing), ("當沖 (Daytrade)", daytrade)):
        lines.append(
            f"| {label} | {section.get('total_picks', 0)} | {section.get('verifiable_count', 0)} | "
            f"{_fmt_pct(_safe_float(section.get('hit_rate')))} | "
            f"{_fmt_pct(_safe_float(section.get('avg_realized_return')), signed=True)} | "
            f"{_fmt_pct(_safe_float(section.get('avg_open_to_close_ret')), signed=True)} | "
            f"{_fmt_pct(_safe_float(section.get('avg_close_to_close_ret')), signed=True)} | "
            f"{_fmt_pct(_safe_float(section.get('avg_net_ret_est')), signed=True)} | "
            f"{_fmt_pct(_safe_float(section.get('excess_vs_taiex')), signed=True)} |"
        )

    verdicts = _as_dict(overall.get("verdict_counts"))
    if verdicts:
        verdict_str = "、".join(f"{k}: {v}" for k, v in verdicts.items())
        lines.extend(["", f"- **統一口徑判定分布**：{verdict_str}"])

    lines.extend(
        [
            "",
            "## 三、前瞻報酬回填狀態（3 / 5 / 20 交易日）",
            "",
            "| 觀察窗 | 可計算樣本數 | 平均前瞻報酬 | 正報酬比率 |",
            "|---|---:|---:|---:|",
        ]
    )
    for key, label in (("fwd_3d_ret", "3 日前瞻"), ("fwd_5d_ret", "5 日前瞻"), ("fwd_20d_ret", "20 日前瞻")):
        stat = _as_dict(fwd.get(key))
        lines.append(
            f"| {label} | {stat.get('count', 0)} | "
            f"{_fmt_pct(_safe_float(stat.get('avg')), signed=True)} | "
            f"{_fmt_pct(_safe_float(stat.get('hit_rate')))} |"
        )

    lines.extend(
        [
            "",
            "## 四、模型權重校準決策與提案明細",
            "",
            f"- **校準狀態**：`{meta.get('status', 'unknown')}`",
            f"- **決策說明**：{meta.get('reason', '無')}",
            "",
            "| 策略區塊 | 因子名稱 | 原權重 | 提案新權重 | 調整幅度 (Delta) |",
            "|---|---|---:|---:|---:|",
        ]
    )

    deltas = _as_dict(meta.get("deltas"))
    for section_key in ("swing_strategy", "daytrade_strategy"):
        strat = _as_dict(proposed_d.get(section_key))
        factors = _as_dict(strat.get("factors"))
        sec_deltas = _as_dict(deltas.get(section_key))
        for fname, new_w in factors.items():
            nw = _safe_float(new_w)
            if nw is None:
                nw = 0.0
            d = _safe_float(sec_deltas.get(fname))
            if d is None:
                d = 0.0
            old_w = nw - d
            lines.append(
                f"| `{section_key}` | `{fname}` | {old_w:.4f} | {nw:.4f} | {d:+.4f} |"
            )

    dt_rec = _as_dict(proposed_d.get("daytrade_strategy")).get("deploy_recommendation", "unknown")
    lines.extend(
        [
            "",
            "## 五、合規檢查與不可變風控護欄",
            "",
            f"- **股價上限違規（> {guardrails.get('max_price', 300.0)} 元）**：{compliance.get('price_cap_violations', 0)} 件",
            f"- **處置股違規**：{compliance.get('punish_violations', 0)} 件",
            f"- **波段／當沖重疊**：{compliance.get('swing_daytrade_overlaps', 0)} 件",
            f"- **排除金融股／處置股／ETF**：`exclude_financials={guardrails.get('exclude_financials')}`, "
            f"`exclude_punish={guardrails.get('exclude_punish')}`, `exclude_etf_and_tdr={guardrails.get('exclude_etf_and_tdr')}`",
            f"- **當沖部署安全限制（不可自動解除）**：`{dt_rec}`",
            "",
            "> 本報告與 `winning_strategy_proposed.json` 僅作為週末檢討與候選參數提案，"
            "不會自動覆寫每日生產環境之凍結策略或放寬任何風控門檻。",
            "",
        ]
    )

    return "\n".join(lines)
