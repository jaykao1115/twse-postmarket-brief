"""Offline unit tests for PIT multi-day chip & TDCC panel loader (twse-postmarket-brief)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.collectors.chip_panel import (
    build_chip_history_panel,
    compute_main_force_accum_5d_adv20,
    compute_whale_accum_tdcc,
    is_tdcc_anomaly,
    load_pit_tdcc_panel,
)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def test_postmarket_pit_includes_as_of_date_and_excludes_future(tmp_path: Path) -> None:
    chip_hist_path = tmp_path / "chip_history.json"
    _write_json(
        chip_hist_path,
        {
            "dates": ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16"],
            "days": {
                "2026-12-11": {"2317": {"f_lots": 100, "t_lots": 50, "ds_lots": 50, "dh_lots": -400, "mg_diff": -10, "vol_lots": 2000, "close": 100.0}},
                "2026-12-14": {"2317": {"f_lots": 150, "t_lots": 50, "ds_lots": 0, "dh_lots": -200, "mg_diff": -20, "vol_lots": 2500, "close": 101.0}},
                # Same date as as_of_date -> MUST be included in postmarket mode (<= target_date)
                "2026-12-15": {"2317": {"f_lots": 250, "t_lots": 50, "ds_lots": 0, "dh_lots": -100, "mg_diff": -30, "vol_lots": 3000, "close": 102.0}},
                # Future date -> MUST be excluded
                "2026-12-16": {"2317": {"f_lots": 9999, "t_lots": 0, "ds_lots": 0, "dh_lots": 0, "mg_diff": 0, "vol_lots": 50000, "close": 120.0}},
            },
        },
    )

    panel = build_chip_history_panel(
        "2026-12-15",
        mode="postmarket",
        reports_dir=tmp_path / "missing_reports",
        chip_history_path=chip_hist_path,
        tdcc_dir=tmp_path / "missing_tdcc",
    )
    assert panel["dates"] == ["2026-12-11", "2026-12-14", "2026-12-15"]
    st = panel["stocks"]["2317"]
    # Active MF lots = 200 + 200 + 300 = 700 (dh_lots=-700 excluded!)
    assert st["mf_5d_lots"] == pytest.approx(700.0, abs=1e-6)
    assert st["mf_streak_days"] == 3
    assert st["mg_5d_diff_lots"] == pytest.approx(-60.0, abs=1e-6)
    assert st["adv20_twd"] > 0
    assert st["main_force_accum_5d_adv20"] is not None and st["main_force_accum_5d_adv20"] > 0


def test_tdcc_pit_fallback_latest_json_and_anomaly_exclusion(tmp_path: Path) -> None:
    tdcc_dir = tmp_path / "tdcc"
    _write_json(
        tdcc_dir / "latest.json",
        {
            "data_date": "20261211",
            "data_date_iso": "2026-12-11",
            "pit_effective_date": "2026-12-14",
            "weeks_window": 3,
            "by_code": {
                "2317": {
                    "w400_pct": 62.5,
                    "w400_1w_pp": 0.8,
                    "w400_cum_pp": 2.5,
                    "w400_cum_lots": 12000,
                    "w1000_pct": 51.0,
                    "w1000_cum_pp": 1.5,
                    "w1000_cum_lots": 8000,
                    "ret_lt50_cum_pp": -1.2,
                    "holders": 95000,
                    "holders_cum_diff": -2000,
                    "streak_w": 2,
                    "weeks_window": 3,
                    "is_anomaly": False,
                },
                "3117": {
                    "w400_pct": 100.0,
                    "w400_1w_pp": 40.0,
                    "w400_cum_pp": 40.0,
                    "w400_cum_lots": 50000,
                    "w1000_pct": 100.0,
                    "w1000_cum_pp": 40.0,
                    "ret_lt50_cum_pp": -40.0,
                    "holders": 1,
                    "holders_cum_diff": -1600,
                    "streak_w": 1,
                    "weeks_window": 3,
                    "is_anomaly": False,  # Even if caller forgot flag, holders<100 & w400>=99.5 catches it!
                },
            },
        },
    )

    # Before pit_effective_date (2026-12-13 < 2026-12-14) -> must NOT load
    early = load_pit_tdcc_panel("2026-12-13", tdcc_dir=tdcc_dir)
    assert early["by_code"] == {}

    # On/after pit_effective_date (2026-12-14 <= 2026-12-14) -> loads cleanly
    valid = load_pit_tdcc_panel("2026-12-14", tdcc_dir=tdcc_dir)
    assert valid["status"] == "ok"
    assert valid["by_code"]["2317"]["whale_accum_tdcc"] == pytest.approx(
        0.60 * 2.5 + 0.25 * 1.5 - 0.15 * (-1.2), abs=1e-6
    )
    assert valid["by_code"]["3117"]["tdcc_is_anomaly"] is True
    assert valid["by_code"]["3117"]["whale_accum_tdcc"] is None


def test_anomaly_and_factor_edge_cases() -> None:
    assert is_tdcc_anomaly(
        {"total_holders": 500, "total_shares": 1000, "whale_400_pct": 50.0},
        {"total_holders": 500, "total_shares": 1000, "whale_400_pct": 48.0},
    ) is False
    assert is_tdcc_anomaly(
        {"total_holders": 500, "total_shares": 700, "whale_400_pct": 50.0},
        {"total_holders": 500, "total_shares": 1000, "whale_400_pct": 48.0},
    ) is True
    assert compute_whale_accum_tdcc(None) is None
    assert compute_main_force_accum_5d_adv20(100.0, 0.0) is None
    assert compute_main_force_accum_5d_adv20(None, 100.0) is None


def test_mf_streak_days_breaks_on_gap_and_trailing_missing_days(tmp_path: Path) -> None:
    """Regression test: gap trading days and trailing missing days MUST break mf_streak_days."""
    chip_hist_path = tmp_path / "chip_history.json"
    _write_json(
        chip_hist_path,
        {
            "dates": ["2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"],
            "days": {
                # Day 1: Stock A (2317) & Stock B (8888) both bought
                "2026-12-10": {
                    "2317": {"f_lots": 100, "t_lots": 0, "ds_lots": 0, "vol_lots": 1000, "close": 100.0},
                    "8888": {"f_lots": 100, "t_lots": 0, "ds_lots": 0, "vol_lots": 1000, "close": 50.0},
                    "2330": {"f_lots": 100, "t_lots": 0, "ds_lots": 0, "vol_lots": 1000, "close": 1000.0},
                },
                # Day 2: Stock A (2317) has a GAP; Stock B (8888) missing
                "2026-12-11": {
                    "2330": {"f_lots": 100, "t_lots": 0, "ds_lots": 0, "vol_lots": 1000, "close": 1005.0},
                },
                # Day 3: Stock A (2317) bought; Stock B (8888) missing
                "2026-12-14": {
                    "2317": {"f_lots": 120, "t_lots": 0, "ds_lots": 0, "vol_lots": 1200, "close": 102.0},
                    "2330": {"f_lots": 100, "t_lots": 0, "ds_lots": 0, "vol_lots": 1000, "close": 1010.0},
                },
                # Day 4: Stock A (2317) bought; Stock B (8888) missing
                "2026-12-15": {
                    "2317": {"f_lots": 150, "t_lots": 0, "ds_lots": 0, "vol_lots": 1500, "close": 103.0},
                    "2330": {"f_lots": 100, "t_lots": 0, "ds_lots": 0, "vol_lots": 1000, "close": 1015.0},
                },
            },
        },
    )

    panel = build_chip_history_panel(
        "2026-12-15",
        mode="postmarket",
        reports_dir=tmp_path / "missing_reports",
        chip_history_path=chip_hist_path,
        tdcc_dir=tmp_path / "missing_tdcc",
    )
    assert panel["dates"] == ["2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"]
    assert panel["stocks"]["2317"]["mf_streak_days"] == 2
    assert panel["stocks"]["8888"]["mf_streak_days"] == 0
    assert panel["stocks"]["2330"]["mf_streak_days"] == 4


def test_tdcc_whale_streak_weeks_breaks_on_missing_week(tmp_path: Path) -> None:
    """Regression test: missing TDCC week breaks whale_streak_weeks cleanly."""
    tdcc_dir = tmp_path / "tdcc"
    weeks = [
        ("20261120", "2026-11-20", "2026-11-23", {"2317": 50.0, "2330": 40.0}),
        ("20261127", "2026-11-27", "2026-11-30", {"2330": 42.0}),  # 2317 missing in week 2
        ("20261204", "2026-12-04", "2026-12-07", {"2317": 52.0}),  # 2330 missing in week 3
        ("20261211", "2026-12-11", "2026-12-14", {"2317": 54.0, "2330": 45.0}),
    ]
    for dd, iso, eff, stock_pcts in weeks:
        _write_json(
            tdcc_dir / f"tdcc_{dd}.json",
            {
                "data_date": dd,
                "data_date_iso": iso,
                "pit_effective_date": eff,
                "stocks": {
                    code: {
                        "total_holders": 10000,
                        "total_shares": 1_000_000_000,
                        "whale_400_pct": pct,
                        "whale_400_shares": int(pct * 10_000_000),
                        "whale_1000_pct": pct - 10.0,
                        "whale_1000_shares": int((pct - 10.0) * 10_000_000),
                        "retail_lt50_pct": 100.0 - pct,
                    }
                    for code, pct in stock_pcts.items()
                },
            },
        )

    panel = load_pit_tdcc_panel("2026-12-15", tdcc_dir=tdcc_dir)
    assert panel["status"] == "ok"
    assert panel["by_code"]["2317"]["whale_streak_weeks"] == 1
    assert panel["by_code"]["2330"]["whale_streak_weeks"] == 0

