"""每週策略檢討與模型優化提案 CLI 進入點。

預設於台灣時間週六 05:35（UTC 週五 21:35，台指期週五夜盤與美股收盤後）執行，
彙整當週 Mon–Fri 之盤後稽核、候選股與收盤事實 JSON，回填可用的多日前瞻報酬，
並以提案／影子模式產出：
  - <output-dir>/<week_id>/weekly_review_<week_id>.json
  - <output-dir>/<week_id>/weekly_review_<week_id>.md
  - <output-dir>/<week_id>/winning_strategy_proposed.json
  - <output-dir>/latest.json
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.quant.auditor import load_winning_strategy_config
from src.quant.weekly_optimizer import (
    DEFAULT_TZ_NAME,
    aggregate_weekly_audits,
    compute_forward_returns,
    load_week_artifacts,
    propose_strategy_update,
    render_weekly_markdown,
    resolve_week_window,
)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _build_sample_reports(base_dir: Path, dates: list[str]) -> None:
    """建立決定性的離線測試用 5 日完整週資料（非陳舊），供 `--sample` 煙霧測試使用。"""
    sample_codes = [
        ("2352", "佳世達", "swing", 27.0, 27.5),
        ("2385", "群光", "swing", 94.0, 95.8),
        ("6670", "復盛應用", "swing", 288.0, 291.0),
        ("2404", "漢唐", "swing", 240.0, 238.5),
        ("3034", "聯詠", "swing", 265.0, 267.0),
        ("9939", "宏全", "daytrade", 125.0, 127.0),
        ("2603", "長榮", "daytrade", 180.0, 179.0),
        ("2317", "鴻海", "daytrade", 150.0, 152.0),
    ]
    taiex_rets = [0.004, -0.002, 0.006, 0.001, 0.003]

    for day_idx, d in enumerate(dates):
        day_dir = base_dir / d
        day_dir.mkdir(parents=True, exist_ok=True)

        items: list[dict[str, Any]] = []
        ohlc_map: dict[str, dict[str, Any]] = {}
        swing_cands: list[dict[str, Any]] = []
        dt_cands: list[dict[str, Any]] = []

        for stock_idx, (code, name, mode, prev_c, base_c) in enumerate(sample_codes):
            drift = 1.0 + 0.006 * (day_idx + 1) * (1 if stock_idx % 2 == 0 else -0.4)
            open_p = round(prev_c * (1.0 + 0.001 * ((stock_idx + day_idx) % 3)), 2)
            close_p = round(base_c * drift, 2)
            high_p = round(max(open_p, close_p) * 1.01, 2)
            low_p = round(min(open_p, close_p) * 0.99, 2)
            o2c = round((close_p / open_p) - 1.0, 6)
            c2c = round((close_p / prev_c) - 1.0, 6)
            cost = 0.0058 if mode == "swing" else 0.0043
            verdict = "收盤站穩" if o2c > 0 else "觸發未守"

            items.append(
                {
                    "code": code,
                    "name": name,
                    "mode": mode,
                    "verifiable": True,
                    "is_missing": False,
                    "is_halted": False,
                    "open": open_p,
                    "high": high_p,
                    "low": low_p,
                    "close": close_p,
                    "prev_close": prev_c,
                    "realized_return": o2c,
                    "open_to_close_ret": o2c,
                    "close_to_close_ret": c2c,
                    "net_ret_est": round(o2c - cost, 6),
                    "verdict": verdict,
                    "price_cap_violation": False,
                    "is_punish": False,
                    "fwd_3d_ret": None,
                    "fwd_5d_ret": None,
                    "fwd_20d_ret": None,
                }
            )
            ohlc_map[code] = {
                "code": code,
                "name": name,
                "date": d,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "prev_close": prev_c,
            }

            signal_sign = 1.0 if stock_idx % 2 == 0 else -1.0
            if mode == "swing":
                swing_cands.append(
                    {
                        "rank": len(swing_cands) + 1,
                        "code": code,
                        "name": name,
                        "close": close_p,
                        "score": round(1.5 * signal_sign, 4),
                        "factors": {
                            "industry_rs_20d": round(1.8 * signal_sign, 4),
                            "inst_flow_5d_adv20": round(1.2 * signal_sign, 4),
                            "risk_adj_rs_20d": round(0.6 * signal_sign, 4),
                            "low_vol_20d": round(-0.5 * signal_sign, 4),
                        },
                    }
                )
            else:
                dt_cands.append(
                    {
                        "rank": len(dt_cands) + 1,
                        "code": code,
                        "name": name,
                        "close": close_p,
                        "score": round(1.1 * signal_sign, 4),
                        "factors": {
                            "anti_chase_5d": round(1.4 * signal_sign, 4),
                            "inst_net_val_adv20": round(0.9 * signal_sign, 4),
                            "ft_consensus_strength": round(0.3 * signal_sign, 4),
                            "vol_surge_20d": round(-0.6 * signal_sign, 4),
                        },
                    }
                )

        _write_json(
            day_dir / f"audit_metrics_{d}.json",
            {
                "schema_version": "1.0",
                "date": d,
                "premarket_found": True,
                "is_stale_date": False,
                "taiex_ret": taiex_rets[day_idx],
                "max_price_guardrail": 300.0,
                "audited_count": len(items),
                "swing_daytrade_overlap_codes": [],
                "items": items,
            },
        )
        _write_json(
            day_dir / f"postmarket_candidates_{d}.json",
            {
                "schema_version": "1.0",
                "date": d,
                "signal_date": d,
                "is_stale_date": False,
                "strategy_version": "winning_strategy_v1",
                "factor_mode": "sample_synthetic",
                "swing": {"candidates": swing_cands},
                "daytrade": {
                    "deploy_recommendation": "watchlist_only_no_auto_trade",
                    "candidates": dt_cands,
                },
            },
        )
        _write_json(
            day_dir / f"twse_close_facts_{d}.json",
            {
                "target_date": d,
                "is_stale_date": False,
                "stale_sources": [],
                "twse_mi_index": {
                    "status": "已收盤",
                    "data_date": d,
                    "is_stale_date": False,
                    "watchlist_official_ohlc": ohlc_map,
                },
            },
        )


def _send_telegram_summary(summary_text: str) -> dict[str, Any]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return {"sent": False, "reason": "未設定 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID，略過推播"}

    try:
        from src.notifiers.telegram import _post_json

        res = _post_json(
            f"https://api.telegram.org/bot{token}/sendMessage",
            {
                "chat_id": chat_id,
                "text": summary_text[:4000],
                "disable_web_page_preview": True,
            },
        )
        return {
            "sent": bool(res.get("ok")),
            "message_id": res.get("result", {}).get("message_id"),
        }
    except Exception as exc:
        return {"sent": False, "reason": str(exc)}


def _build_telegram_text(weekly_summary: dict[str, Any], proposed_cfg: dict[str, Any]) -> str:
    cov = weekly_summary.get("coverage", {})
    overall = weekly_summary.get("overall", {})
    taiex = weekly_summary.get("taiex_weekly", {})
    meta = proposed_cfg.get("calibration_meta", {})

    def _pct(val: Any) -> str:
        return "N/A" if val is None else f"{float(val) * 100:+.2f}%"

    hit = overall.get("hit_rate")
    hit_str = "N/A" if hit is None else f"{float(hit) * 100:.1f}%"

    return "\n".join(
        [
            f"【每週策略檢討 {weekly_summary.get('week_id')}】",
            f"區間：{weekly_summary.get('week_start')} ~ {weekly_summary.get('week_end')}",
            f"覆蓋：{cov.get('trading_days_found', 0)}/{cov.get('expected_days', 5)} 日（非陳舊 {cov.get('non_stale_days', 0)} 日）",
            f"大盤週報酬：{_pct(taiex.get('compounded_return'))}",
            f"整體勝率：{hit_str}（可驗證 {overall.get('verifiable_count', 0)} 檔｜平均實現 {_pct(overall.get('avg_realized_return'))}）",
            f"校準狀態：{meta.get('status')}（approved={str(bool(meta.get('approved', False))).lower()}）",
            f"說明：{meta.get('reason', '')}",
        ]
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TWSE Weekly Strategy Review & Guarded Optimizer")
    parser.add_argument("--week-end", default=None, help="週結束日 YYYY-MM-DD（預設台北最近週五）")
    parser.add_argument("--reports-dir", default="reports", help="每日盤後歸檔目錄（預設 reports）")
    parser.add_argument(
        "--output-dir",
        default=None,
        help="週報輸出目錄（預設 <reports-dir>/weekly）",
    )
    parser.add_argument(
        "--strategy-config",
        default=None,
        help="自訂策略 JSON 路徑（預設載入 FROZEN_WINNING_STRATEGY）",
    )
    parser.add_argument(
        "--mode",
        choices=("propose", "shadow"),
        default="propose",
        help="校準輸出模式（預設 propose）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="略過 Telegram 推播（仍會寫出週報檔案）",
    )
    parser.add_argument(
        "--sample",
        action="store_true",
        help="使用離線合成之 5 日樣本資料進行煙霧測試",
    )
    parser.add_argument("--max-delta", type=float, default=0.05, help="單因子週調整幅度上限")
    parser.add_argument("--min-verifiable", type=int, default=15, help="最低可驗證樣本數門檻")
    parser.add_argument("--min-days", type=int, default=3, help="最低非陳舊交易日門檻")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        week_id, dates = resolve_week_window(args.week_end, tz_name=DEFAULT_TZ_NAME)
    except ValueError as exc:
        parser.error(f"invalid --week-end value {args.week_end!r}: {exc}")
    reports_dir = Path(args.reports_dir)
    output_dir = Path(args.output_dir) if args.output_dir else (reports_dir / "weekly")
    week_out_dir = output_dir / week_id
    week_out_dir.mkdir(parents=True, exist_ok=True)

    current_cfg = load_winning_strategy_config(args.strategy_config)

    if args.sample:
        with tempfile.TemporaryDirectory(prefix="twse_weekly_sample_") as tmp:
            sample_dir = Path(tmp)
            _build_sample_reports(sample_dir, dates)
            artifacts = load_week_artifacts(sample_dir, dates)
            forward_returns = compute_forward_returns(sample_dir, dates)
    else:
        artifacts = load_week_artifacts(reports_dir, dates)
        forward_returns = compute_forward_returns(reports_dir, dates)

    weekly_summary = aggregate_weekly_audits(
        week_id,
        dates,
        artifacts,
        forward_returns=forward_returns,
    )
    proposed_cfg = propose_strategy_update(
        current_cfg,
        weekly_summary,
        max_delta=args.max_delta,
        min_verifiable=args.min_verifiable,
        min_days=args.min_days,
        mode=args.mode,
    )
    markdown = render_weekly_markdown(weekly_summary, proposed_cfg)

    review_json_path = week_out_dir / f"weekly_review_{week_id}.json"
    review_md_path = week_out_dir / f"weekly_review_{week_id}.md"
    proposed_path = week_out_dir / "winning_strategy_proposed.json"
    latest_path = output_dir / "latest.json"

    _write_json(review_json_path, weekly_summary)
    review_md_path.write_text(markdown, encoding="utf-8")
    _write_json(proposed_path, proposed_cfg)

    latest_payload = {
        "schema_version": "1.0",
        "week_id": week_id,
        "week_start": dates[0],
        "week_end": dates[-1],
        "generated_at_taipei": datetime.now(ZoneInfo(DEFAULT_TZ_NAME)).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "mode": args.mode,
        "sample_mode": bool(args.sample),
        "review_json": f"{week_id}/weekly_review_{week_id}.json",
        "review_markdown": f"{week_id}/weekly_review_{week_id}.md",
        "proposed_strategy": f"{week_id}/winning_strategy_proposed.json",
        "calibration_status": proposed_cfg.get("calibration_meta", {}).get("status"),
        "approved": bool(proposed_cfg.get("calibration_meta", {}).get("approved", False)),
        "trading_days_found": weekly_summary.get("coverage", {}).get("trading_days_found", 0),
        "non_stale_days": weekly_summary.get("coverage", {}).get("non_stale_days", 0),
        "verifiable_picks": weekly_summary.get("overall", {}).get("verifiable_count", 0),
    }
    _write_json(latest_path, latest_payload)

    if args.dry_run:
        telegram_res = {"sent": False, "reason": "dry-run mode"}
    else:
        telegram_res = _send_telegram_summary(_build_telegram_text(weekly_summary, proposed_cfg))

    print(
        json.dumps(
            {
                "week_id": week_id,
                "output_dir": str(week_out_dir),
                "calibration_status": latest_payload["calibration_status"],
                "trading_days_found": latest_payload["trading_days_found"],
                "non_stale_days": latest_payload["non_stale_days"],
                "verifiable_picks": latest_payload["verifiable_picks"],
                "telegram": telegram_res,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
