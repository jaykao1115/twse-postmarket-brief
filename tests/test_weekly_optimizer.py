"""Unit and schema-compatibility tests for weekly strategy review & guarded optimizer."""

from __future__ import annotations

import copy
import json
import random
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src.quant.auditor import FROZEN_WINNING_STRATEGY, load_winning_strategy_config
from src.quant.weekly_optimizer import (
    _compute_factor_attribution,
    _rebalance_weights_bounded,
    aggregate_weekly_audits,
    compute_forward_returns,
    load_week_artifacts,
    propose_strategy_update,
    render_weekly_markdown,
    resolve_week_window,
)
from src.weekly_main import main as weekly_main


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_day_files(
    base: Path,
    d: str,
    *,
    is_stale: bool = False,
    mi_stale: bool = False,
    taiex_ret: float = 0.005,
    items: list[dict] | None = None,
    swing_cands: list[dict] | None = None,
    dt_cands: list[dict] | None = None,
    ohlc_map: dict[str, dict] | None = None,
) -> None:
    day_dir = base / d
    items = items if items is not None else []
    _write_json(
        day_dir / f"audit_metrics_{d}.json",
        {
            "schema_version": "1.0",
            "date": d,
            "is_stale_date": is_stale,
            "taiex_ret": taiex_ret,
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
            "is_stale_date": is_stale,
            "swing": {"candidates": swing_cands or []},
            "daytrade": {
                "deploy_recommendation": "watchlist_only_no_auto_trade",
                "candidates": dt_cands or [],
            },
        },
    )
    _write_json(
        day_dir / f"twse_close_facts_{d}.json",
        {
            "target_date": d,
            "is_stale_date": is_stale,
            "stale_sources": ["twse_mi_margn"] if is_stale and not mi_stale else [],
            "twse_mi_index": {
                "is_stale_date": mi_stale,
                "watchlist_official_ohlc": ohlc_map or {},
            },
        },
    )


def _sample_item(
    code: str,
    mode: str,
    ret: float,
    *,
    close: float = 100.0,
    verifiable: bool = True,
    verdict: str = "收盤站穩",
    price_cap_violation: bool = False,
    is_punish: bool = False,
) -> dict:
    return {
        "code": code,
        "name": f"Stock{code}",
        "mode": mode,
        "verifiable": verifiable,
        "is_missing": not verifiable,
        "close": close,
        "realized_return": ret,
        "open_to_close_ret": ret,
        "close_to_close_ret": ret + 0.002,
        "net_ret_est": ret - 0.004,
        "verdict": verdict,
        "price_cap_violation": price_cap_violation,
        "is_punish": is_punish,
    }


def test_resolve_week_window_explicit_friday_and_saturday():
    week_id_fri, dates_fri = resolve_week_window("2026-12-18")
    assert week_id_fri == "2026-W51"
    assert dates_fri == [
        "2026-12-14",
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
    ]
    # Saturday after Friday night session resolves to same ISO week Mon-Fri
    week_id_sat, dates_sat = resolve_week_window("2026-12-19")
    assert week_id_sat == week_id_fri
    assert dates_sat == dates_fri


def test_resolve_week_window_default_on_saturday_0535_tst(monkeypatch):
    class _FakeDateTime:
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 19, 5, 35, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    import src.quant.weekly_optimizer as wo

    monkeypatch.setattr(wo, "datetime", _FakeDateTime)
    week_id, dates = resolve_week_window(None, tz_name="Asia/Taipei")
    assert week_id == "2026-W51"
    assert dates[-1] == "2026-12-18"
    assert dates[0] == "2026-12-14"


def test_load_week_artifacts_handles_missing_and_corrupted(tmp_path: Path):
    dates = ["2026-12-14", "2026-12-15", "2026-12-16"]
    _make_day_files(tmp_path, "2026-12-14", items=[_sample_item("2330", "swing", 0.01)])
    corrupt_dir = tmp_path / "2026-12-15"
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "audit_metrics_2026-12-15.json").write_text("{bad json", encoding="utf-8")

    artifacts = load_week_artifacts(tmp_path, dates)
    assert artifacts["available_audit_dates"] == ["2026-12-14"]
    assert artifacts["missing_dates"] == ["2026-12-15", "2026-12-16"]
    assert len(artifacts["corrupted_files"]) == 1
    assert "audit_metrics_2026-12-15.json" in artifacts["corrupted_files"][0]


def test_compute_forward_returns_backfills_from_sorted_close_facts(tmp_path: Path):
    all_dates = [
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
        "2026-12-04",
        "2026-12-07",
        "2026-12-08",
    ]
    prices = [100.0, 102.0, 105.0, 110.0, 108.0, 120.0]
    for d, p in zip(all_dates, prices):
        _make_day_files(
            tmp_path,
            d,
            ohlc_map={"2352": {"code": "2352", "close": p}},
        )

    fwd = compute_forward_returns(tmp_path, ["2026-12-01"])
    rec = fwd["by_date"]["2026-12-01"]["2352"]
    assert rec["fwd_3d_ret"] == pytest.approx(0.10, abs=1e-6)  # 2026-12-04: 110/100 - 1
    assert rec["fwd_5d_ret"] == pytest.approx(0.20, abs=1e-6)  # 2026-12-08: 120/100 - 1
    assert rec["fwd_20d_ret"] is None
    assert fwd["summary"]["fwd_3d_ret"]["count"] == 1
    assert fwd["summary"]["fwd_5d_ret"]["count"] == 1
    assert fwd["summary"]["fwd_20d_ret"]["count"] == 0


def test_aggregate_weekly_audits_holiday_week_zero_days(tmp_path: Path):
    dates = ["2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20"]
    artifacts = load_week_artifacts(tmp_path, dates)
    summary = aggregate_weekly_audits("2026-W08", dates, artifacts)

    assert summary["coverage"]["trading_days_found"] == 0
    assert summary["coverage"]["is_holiday_week"] is True
    assert summary["coverage"]["missing_dates"] == dates
    assert summary["overall"]["hit_rate"] is None
    assert summary["overall"]["verifiable_count"] == 0


def test_aggregate_weekly_audits_normal_and_stale_counts(tmp_path: Path):
    dates = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17"]
    _make_day_files(
        tmp_path,
        "2026-12-14",
        is_stale=False,
        mi_stale=False,
        taiex_ret=0.01,
        items=[
            _sample_item("2352", "swing", 0.02, verdict="收盤站穩"),
            _sample_item("9939", "daytrade", -0.01, verdict="觸發未守", price_cap_violation=True),
        ],
    )
    # 盤後 17:41 常見情境：核心收盤價 twse_mi_index 新鮮，僅晚間融資券等非核心來源陳舊
    _make_day_files(
        tmp_path,
        "2026-12-15",
        is_stale=True,
        mi_stale=False,
        taiex_ret=-0.01,
        items=[_sample_item("2385", "swing", 0.03, verdict="收盤站穩", is_punish=True)],
    )
    # 核心收盤價本身陳舊（真正回退日），應排除於 non_stale_days 之外
    _make_day_files(
        tmp_path,
        "2026-12-16",
        is_stale=True,
        mi_stale=True,
        taiex_ret=0.0,
        items=[_sample_item("2330", "swing", 0.01, verdict="收盤站穩")],
    )

    artifacts = load_week_artifacts(tmp_path, dates)
    summary = aggregate_weekly_audits("2026-W51", dates, artifacts)

    assert summary["coverage"]["trading_days_found"] == 3
    assert summary["coverage"]["non_stale_days"] == 2
    assert summary["coverage"]["stale_dates"] == ["2026-12-16"]
    assert summary["coverage"]["partial_stale_dates"] == ["2026-12-15"]
    assert summary["coverage"]["missing_dates"] == ["2026-12-17"]
    assert summary["coverage"]["mi_index_fresh_dates"] == ["2026-12-14", "2026-12-15"]
    assert summary["overall"]["total_picks"] == 4
    assert summary["overall"]["hit_rate"] == pytest.approx(3 / 4, abs=1e-4)
    assert summary["compliance"]["price_cap_violations"] == 1
    assert summary["compliance"]["punish_violations"] == 1
    assert summary["compliance"]["all_compliant"] is False


def test_propose_strategy_update_insufficient_data_unchanged():
    original = copy.deepcopy(FROZEN_WINNING_STRATEGY)
    summary = {
        "week_id": "2026-W51",
        "coverage": {"trading_days_found": 4, "non_stale_days": 1, "stale_dates": ["2026-12-15"]},
        "overall": {"verifiable_count": 25},
        "factor_attribution": {},
    }
    proposed = propose_strategy_update(original, summary, min_days=3, min_verifiable=15)

    assert proposed["calibration_meta"]["status"] == "unchanged_insufficient_data"
    assert proposed["calibration_meta"]["approved"] is False
    assert proposed["swing_strategy"]["factors"] == original["swing_strategy"]["factors"]
    assert proposed["daytrade_strategy"]["factors"] == original["daytrade_strategy"]["factors"]
    assert proposed["universe_guardrails"] == original["universe_guardrails"]
    assert proposed["daytrade_strategy"]["deploy_recommendation"] == "watchlist_only_no_auto_trade"


def test_propose_strategy_update_bounded_renormalized_and_immutable():
    original = copy.deepcopy(FROZEN_WINNING_STRATEGY)
    snapshot = copy.deepcopy(original)
    summary = {
        "week_id": "2026-W51",
        "coverage": {"trading_days_found": 5, "non_stale_days": 5, "stale_dates": []},
        "overall": {"verifiable_count": 40},
        "factor_attribution": {
            "swing": {
                "industry_rs_20d": {"ic_pearson": 0.95, "sample_count": 20},
                "inst_flow_5d_adv20": {"ic_pearson": 0.80, "sample_count": 20},
                "risk_adj_rs_20d": {"ic_pearson": -0.70, "sample_count": 20},
                "low_vol_20d": {"ic_pearson": -0.90, "sample_count": 20},
            },
            "daytrade": {
                "anti_chase_5d": {"ic_pearson": 0.60, "sample_count": 15},
                "inst_net_val_adv20": {"ic_pearson": 0.20, "sample_count": 15},
                "ft_consensus_strength": {"ic_pearson": -0.30, "sample_count": 15},
                "vol_surge_20d": {"ic_pearson": -0.50, "sample_count": 15},
            },
        },
    }
    max_delta = 0.05
    proposed = propose_strategy_update(
        original,
        summary,
        max_delta=max_delta,
        min_days=3,
        min_verifiable=15,
    )

    # Input is never mutated
    assert original == snapshot
    assert proposed["calibration_meta"]["status"] == "updated"
    assert proposed["calibration_meta"]["approved"] is False
    assert proposed["universe_guardrails"] == original["universe_guardrails"]
    assert proposed["daytrade_strategy"]["deploy_recommendation"] == "watchlist_only_no_auto_trade"

    for key in ("swing_strategy", "daytrade_strategy"):
        new_w = proposed[key]["factors"]
        old_w = original[key]["factors"]
        assert sum(new_w.values()) == pytest.approx(1.0, abs=1e-9)
        for fname, val in new_w.items():
            assert val > 0.0
            assert abs(val - old_w[fname]) <= max_delta + 1e-6


def test_render_weekly_markdown_contains_key_sections(tmp_path: Path):
    dates = ["2026-12-14", "2026-12-15"]
    _make_day_files(tmp_path, "2026-12-14", items=[_sample_item("2352", "swing", 0.01)])
    artifacts = load_week_artifacts(tmp_path, dates)
    summary = aggregate_weekly_audits("2026-W51", dates, artifacts)
    proposed = propose_strategy_update(FROZEN_WINNING_STRATEGY, summary)
    md = render_weekly_markdown(summary, proposed)

    assert "2026-W51" in md
    assert "資料覆蓋率與陳舊度揭露" in md
    assert "前瞻報酬回填狀態" in md
    assert "模型權重校準決策" in md
    assert "watchlist_only_no_auto_trade" in md


def test_cli_sample_dry_run_and_cross_repo_schema_compat(tmp_path: Path):
    out_dir = tmp_path / "weekly_out"
    rc = weekly_main(
        [
            "--week-end",
            "2026-12-18",
            "--output-dir",
            str(out_dir),
            "--sample",
            "--dry-run",
        ]
    )
    assert rc == 0

    week_dir = out_dir / "2026-W51"
    review_json = week_dir / "weekly_review_2026-W51.json"
    review_md = week_dir / "weekly_review_2026-W51.md"
    proposed_json = week_dir / "winning_strategy_proposed.json"
    latest_json = out_dir / "latest.json"

    for p in (review_json, review_md, proposed_json, latest_json):
        assert p.is_file(), f"missing expected output: {p}"

    # Verify compatibility with twse-postmarket-brief loader
    loaded_pm = load_winning_strategy_config(proposed_json)
    assert loaded_pm["swing_strategy"]["factors"]
    assert loaded_pm["daytrade_strategy"]["deploy_recommendation"] == "watchlist_only_no_auto_trade"

    # Verify compatibility with twse-premarket-brief load_strategy_spec() in isolated process
    premarket_dir = Path(__file__).resolve().parents[2] / "twse-premarket-brief"
    if (premarket_dir / "src" / "quant" / "screener.py").is_file():
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import json, sys; "
                    "from src.quant.screener import load_strategy_spec; "
                    "print(json.dumps(load_strategy_spec(sys.argv[1])))"
                ),
                str(proposed_json),
            ],
            cwd=str(premarket_dir),
            capture_output=True,
            text=True,
            check=True,
        )
        loaded_pre = json.loads(proc.stdout)
        assert loaded_pre["schema_version"] == "1.0"
        assert loaded_pre["swing_strategy"]["factors"] == loaded_pm["swing_strategy"]["factors"]
        assert loaded_pre["daytrade_strategy"]["deploy_recommendation"] == "watchlist_only_no_auto_trade"


def test_factor_attribution_preserves_exact_zero_fwd_5d_ret():
    dates = ["2026-12-14", "2026-12-15"]
    artifacts = {
        "by_date": {
            "2026-12-14": {
                "postmarket_candidates": {
                    "swing": {
                        "candidates": [
                            {"code": "2352", "factors": {"f1": 1.5}},
                        ]
                    },
                    "daytrade": {"candidates": []},
                },
                "audit_metrics": None,
            },
            "2026-12-15": {
                "postmarket_candidates": None,
                "audit_metrics": {
                    "items": [
                        {"code": "2352", "mode": "swing", "verifiable": True, "realized_return": 0.08}
                    ]
                },
            },
        }
    }
    forward_returns = {
        "by_date": {
            "2026-12-14": {
                "2352": {"fwd_5d_ret": 0.0, "fwd_3d_ret": 0.25}
            }
        }
    }
    attr = _compute_factor_attribution(dates, artifacts, forward_returns)
    assert attr["swing"]["f1"]["sample_count"] == 1
    assert attr["swing"]["f1"]["mean_return"] == 0.0


def test_factor_attribution_keys_by_code_and_mode_and_skips_missing_day():
    dates = ["2026-12-14", "2026-12-15", "2026-12-16"]
    artifacts = {
        "by_date": {
            "2026-12-14": {
                "postmarket_candidates": {
                    "swing": {"candidates": [{"code": "2352", "factors": {"f1": 1.0}}]},
                    "daytrade": {"candidates": [{"code": "2352", "factors": {"f1": 1.0}}]},
                },
                "audit_metrics": None,
            },
            # 2026-12-15 missing audit_metrics (e.g. holiday gap)
            "2026-12-15": {"postmarket_candidates": None, "audit_metrics": None},
            "2026-12-16": {
                "postmarket_candidates": None,
                "audit_metrics": {
                    "items": [
                        {"code": "2352", "mode": "swing", "verifiable": True, "realized_return": 0.05},
                        {"code": "2352", "mode": "daytrade", "verifiable": True, "realized_return": -0.02},
                    ]
                },
            },
        }
    }
    attr = _compute_factor_attribution(dates, artifacts, forward_returns=None)
    assert attr["swing"]["f1"]["mean_return"] == pytest.approx(0.05, abs=1e-6)
    assert attr["daytrade"]["f1"]["mean_return"] == pytest.approx(-0.02, abs=1e-6)


def test_rebalance_weights_small_old_weight_and_tiny_max_delta():
    old_small = {"a": 0.01, "b": 0.33, "c": 0.33, "d": 0.33}
    sigs = {"a": 1.0, "b": -0.5, "c": -0.2, "d": -0.3}
    max_delta = 0.005
    nw, deltas, _ = _rebalance_weights_bounded(old_small, sigs, max_delta=max_delta)
    assert sum(nw.values()) == pytest.approx(1.0, abs=1e-6)
    for k, old_v in old_small.items():
        assert nw[k] > 0.0
        assert abs(nw[k] - old_v) <= max_delta + 1e-9
        assert abs(deltas[k]) <= max_delta + 1e-9

    # Tiny max_delta below 1e-6 rounding precision
    for n in (3, 7, 11):
        eq_old = {f"f{i}": 1.0 / n for i in range(n)}
        eq_sig = {f"f{i}": float(i - n / 2.0) for i in range(n)}
        tiny_md = 5e-7
        nw_t, _, _ = _rebalance_weights_bounded(eq_old, eq_sig, max_delta=tiny_md)
        assert sum(nw_t.values()) == pytest.approx(1.0, abs=1e-8)
        for k, old_v in eq_old.items():
            assert abs(nw_t[k] - old_v) <= tiny_md + 1e-9

    # Unnormalized input gets normalized before computing bounds
    unnorm = {"a": 0.2, "b": 0.2, "c": 0.4}  # sum = 0.8
    nw_u, _, _ = _rebalance_weights_bounded(
        unnorm, {"a": 1.0, "b": -1.0, "c": 0.0}, max_delta=0.01
    )
    assert sum(nw_u.values()) == pytest.approx(1.0, abs=1e-6)
    for k, v in unnorm.items():
        assert abs(nw_u[k] - (v / 0.8)) <= 0.01 + 1e-9


def test_rebalance_weights_randomized_150_trials():
    rng = random.Random(20261219)
    max_deltas = [1e-6, 1e-5, 1e-4, 0.001, 0.005, 0.01, 0.02, 0.05, 0.1]
    for _ in range(150):
        n = rng.randint(2, 10)
        raw = [rng.uniform(0.002, 1.0) for _ in range(n)]
        total = sum(raw)
        old_w = {f"f{i}": raw[i] / total for i in range(n)}
        sigs = {f"f{i}": rng.uniform(-1.0, 1.0) for i in range(n)}
        md = rng.choice(max_deltas)
        nw, _, _ = _rebalance_weights_bounded(old_w, sigs, max_delta=md)
        assert sum(nw.values()) == pytest.approx(1.0, abs=1e-6)
        for k in old_w:
            assert nw[k] > 0.0
            assert abs(nw[k] - old_w[k]) <= md + 1e-9


def test_load_week_artifacts_handles_invalid_utf8(tmp_path: Path):
    dates = ["2026-12-14"]
    bad_dir = tmp_path / "2026-12-14"
    bad_dir.mkdir(parents=True)
    (bad_dir / "audit_metrics_2026-12-14.json").write_bytes(b"\xff\xfe\x00\x01")

    artifacts = load_week_artifacts(tmp_path, dates)
    assert artifacts["missing_dates"] == ["2026-12-14"]
    assert len(artifacts["corrupted_files"]) == 1
    assert "audit_metrics_2026-12-14.json" in artifacts["corrupted_files"][0]


def test_render_weekly_markdown_handles_none_nested_fields():
    summary = {
        "week_id": "2026-W51",
        "coverage": {
            "missing_dates": [None, 20261217, "2026-12-18"],
            "stale_dates": None,
            "mi_index_fresh_dates": None,
        },
        "taiex_weekly": None,
        "overall": None,
        "swing": None,
        "daytrade": None,
        "compliance": None,
        "forward_returns": {"fwd_3d_ret": None, "fwd_5d_ret": None, "fwd_20d_ret": None},
    }
    proposed = {
        "swing_strategy": {"factors": {"f1": None, "f2": 0.5}},
        "daytrade_strategy": None,
        "calibration_meta": {
            "mode": "propose",
            "deltas": {"swing_strategy": {"f1": None, "f2": 0.1}},
        },
        "universe_guardrails": None,
    }
    md = render_weekly_markdown(summary, proposed)
    assert "2026-W51" in md
    assert "20261217" in md
    assert "`f1`" in md


def test_compute_forward_returns_canonical_dirs_positive_horizons_and_dedup(tmp_path: Path):
    for d, p in (
        ("2026-12-01", 100.0),
        ("2026-12-02", 105.0),
        ("2026-12-03", 110.0),
        ("2026-12-04", 120.0),
    ):
        _make_day_files(tmp_path, d, ohlc_map={"2352": {"code": "2352", "close": p}})

    # Non-canonical YYYYMMDD directory should be ignored
    _make_day_files(tmp_path, "20261102", ohlc_map={"2352": {"code": "2352", "close": 50.0}})

    fwd = compute_forward_returns(
        tmp_path,
        ["2026-12-01", "2026-12-01"],
        horizons=(-1, 0, 1, 3),
    )
    assert "20261102" not in fwd["available_trading_dates"]
    assert fwd["horizons"] == [1, 3]
    assert fwd["summary"]["fwd_1d_ret"]["count"] == 1
    assert fwd["summary"]["fwd_3d_ret"]["count"] == 1
    assert fwd["by_date"]["2026-12-01"]["2352"]["fwd_3d_ret"] == pytest.approx(0.20, abs=1e-6)


def test_cli_invalid_week_end_exits_cleanly(capsys):
    with pytest.raises(SystemExit) as exc_info:
        weekly_main(["--week-end", "2026-13-45", "--dry-run"])
    assert exc_info.value.code != 0
    captured = capsys.readouterr()
    assert "invalid --week-end" in captured.err
    assert "Traceback" not in captured.err

