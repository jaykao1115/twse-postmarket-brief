"""Offline unit tests for F18 deterministic auditor & next-day candidate generator."""

from __future__ import annotations

from typing import Any

from src.config import STANDARD_HIT_LABELS
from src.quant.auditor import (
    audit_premarket_watchlist,
    generate_next_day_candidates,
    load_winning_strategy_config,
)


def test_load_winning_strategy_config_matches_frozen_parameters() -> None:
    cfg = load_winning_strategy_config()
    assert cfg["swing_strategy"]["strategy_id"] == "sw_sector_flow_20d_k5"
    assert cfg["swing_strategy"]["top_k"] == 5
    assert cfg["swing_strategy"]["holding_days"] == 20
    assert cfg["daytrade_strategy"]["strategy_id"] == "dt_selective_regime_k3"
    assert cfg["daytrade_strategy"]["top_k"] == 3
    assert cfg["daytrade_strategy"]["deploy_recommendation"] == "watchlist_only_no_auto_trade"
    assert cfg["universe_guardrails"]["max_price"] == 300.0


def test_audit_empty_premarket_no_hallucination() -> None:
    close_facts = {
        "is_stale_date": False,
        "twse_mi_index": {
            "tsmc_2330": {"code": "2330", "name": "台積電", "open": 1000, "high": 1010, "low": 995, "close": 1005},
            "watchlist_official_ohlc": {},
        },
    }
    res = audit_premarket_watchlist(
        target_date="2026-11-27",
        premarket={"found": False, "watchlist": {}},
        close_facts=close_facts,
        market_snapshot={"stocks": {"2330": close_facts["twse_mi_index"]["tsmc_2330"]}},
    )
    assert res["premarket_found"] is False
    assert res["summary"]["overall"]["verifiable_count"] == 0
    assert res["summary"]["overall"]["hit_rate_open_to_close"] is None
    assert res["swing_audit"] == []
    assert res["daytrade_audit"] == []


def test_audit_deterministic_ohlc_hit_rate_levels_and_forward_returns() -> None:
    premarket = {
        "found": True,
        "watchlist": {
            "swing": [
                {"code": "2317", "entry_trigger": 202.0, "stop_loss": 195.0},
                {"code": "2408", "entry_trigger": 310.0, "stop_loss": 300.0},
            ],
            "daytrade": ["2382", "2317"],  # intentional overlap with 2317 to test overlap detection
        },
    }
    stocks = {
        "2317": {"code": "2317", "name": "鴻海", "open": 200.0, "high": 206.0, "low": 199.0, "close": 205.0, "prev_close": 198.0, "is_ex_div": False},
        "2408": {"code": "2408", "name": "南亞科", "open": 305.0, "high": 312.0, "low": 304.0, "close": 308.0, "prev_close": 306.0, "is_ex_div": False},
        "2382": {"code": "2382", "name": "廣達", "open": 290.0, "high": 291.0, "low": 280.0, "close": 282.0, "prev_close": 289.0, "is_ex_div": False},
    }
    close_facts = {
        "is_stale_date": False,
        "twse_fmtqik": {"latest": {"taiex_close": 23500.0, "taiex_change": 100.0}},
        "twse_mi_index": {"watchlist_official_ohlc": stocks},
    }
    forward_history = {
        "2026-11-30": {"2317": {"close": 207.0}},
        "2026-12-01": {"2317": {"close": 208.0}},
        "2026-12-02": {"2317": {"close": 215.25}},  # 3d forward: +5% vs 205.0
    }
    res = audit_premarket_watchlist(
        target_date="2026-11-27",
        premarket=premarket,
        close_facts=close_facts,
        market_snapshot={"stocks": stocks, "punish_codes": {"2382"}},
        forward_history=forward_history,
    )
    assert res["premarket_found"] is True
    assert res["swing_daytrade_overlap_codes"] == ["2317"]

    sw_by_code = {r["code"]: r for r in res["swing_audit"]}
    assert sw_by_code["2317"]["open_to_close_ret"] == round((205.0 - 200.0) / 200.0, 6)
    assert sw_by_code["2317"]["verdict"] == "收盤站穩"
    assert sw_by_code["2317"]["fwd_3d_ret"] == round((215.25 - 205.0) / 205.0, 6)
    assert sw_by_code["2408"]["verdict"] == "觸發未守"
    assert sw_by_code["2408"]["price_cap_violation"] is True
    assert res["summary"]["swing"]["price_cap_violations"] == ["2408"]
    assert res["summary"]["swing"]["hit_rate_open_to_close"] == 1.0

    dt_by_code = {r["code"]: r for r in res["daytrade_audit"]}
    assert dt_by_code["2382"]["verdict"] == "失效"
    assert dt_by_code["2382"]["is_punish"] is True
    assert dt_by_code["2382"]["verdict"] in STANDARD_HIT_LABELS


def _build_synthetic_snapshot(n_valid: int = 20) -> tuple[dict[str, Any], dict[str, Any]]:
    stocks: dict[str, Any] = {}
    t86: dict[str, Any] = {}
    twtb4u: dict[str, Any] = {}

    # Invalid stocks that MUST be filtered out by guardrails
    stocks["0050"] = {"code": "0050", "name": "元大台灣50", "open": 180, "high": 182, "low": 179, "close": 181, "prev_close": 180, "turnover_twd": 5e9, "is_limit_up_lock": False}
    stocks["2881"] = {"code": "2881", "name": "富邦金", "open": 90, "high": 92, "low": 89, "close": 91, "prev_close": 90, "turnover_twd": 3e9, "is_limit_up_lock": False}
    stocks["2408"] = {"code": "2408", "name": "南亞科", "open": 305, "high": 310, "low": 304, "close": 308, "prev_close": 304, "turnover_twd": 4e9, "is_limit_up_lock": False}
    stocks["3231"] = {"code": "3231", "name": "緯創", "open": 110, "high": 112, "low": 109, "close": 111, "prev_close": 110, "turnover_twd": 3e9, "is_limit_up_lock": False}  # punish
    stocks["3035"] = {"code": "3035", "name": "智原", "open": 200, "high": 220, "low": 200, "close": 220, "prev_close": 200, "turnover_twd": 2e9, "is_limit_up_lock": True}  # limit-up lock
    stocks["1101"] = {"code": "1101", "name": "台泥", "open": 32, "high": 32.5, "low": 31.8, "close": 32.1, "prev_close": 32.0, "turnover_twd": 10_000_000.0, "is_limit_up_lock": False}  # illiquid < 30M
    stocks["2303"] = {"code": "2303", "name": "聯電", "open": 50, "high": 51, "low": 49.5, "close": 50.5, "prev_close": 50.0, "turnover_twd": 2e9, "is_limit_up_lock": False}  # daytrade suspended

    t86["2303"] = {"foreign_net_shares": 5_000_000, "trust_net_shares": 2_000_000, "inst_total_net_shares": 7_000_000}
    twtb4u["2303"] = {"daytrade_suspended": True}

    # Valid common stocks (codes 1501..1520)
    for i in range(n_valid):
        code = f"{1501 + i}"
        close_px = 50.0 + i * 5.0
        # Vary returns & institutional flows so rank-Gaussian scores spread cleanly
        ret_1d = 0.005 + (i % 5) * 0.008
        prev_c = round(close_px / (1.0 + ret_1d), 2)
        stocks[code] = {
            "code": code,
            "name": f"測試股{i}",
            "open": prev_c,
            "high": round(close_px * 1.01, 2),
            "low": round(prev_c * 0.995, 2),
            "close": close_px,
            "prev_close": prev_c,
            "turnover_twd": 200_000_000.0 + i * 50_000_000.0,
            "is_limit_up_lock": False,
        }
        t86[code] = {
            "foreign_net_shares": (i - 5) * 100_000.0,
            "trust_net_shares": (i - 3) * 50_000.0,
            "inst_total_net_shares": (i - 4) * 150_000.0,
        }
        twtb4u[code] = {"daytrade_suspended": False}

    close_facts = {
        "is_stale_date": False,
        "twse_fmtqik": {"latest": {"taiex_close": 23500.0, "taiex_change": 120.0}},
        "twse_mi_index": {"market_breadth_common_stocks": {"up": 650, "down": 300, "flat": 80, "limit_up": 15, "limit_down": 2}},
        "twse_institutional_bfi82u": {
            "summary": [{"institution": "外資及陸資(不含外資自營商)", "net_billion_twd": 15.2}]
        },
    }
    snapshot = {
        "stocks": stocks,
        "t86": t86,
        "twtb4u": twtb4u,
        "punish_codes": {"3231"},
        "notice_codes": {"1502"},
    }
    return close_facts, snapshot


def test_next_day_candidates_guardrails_and_swing_daytrade_disjointness() -> None:
    close_facts, snapshot = _build_synthetic_snapshot(n_valid=20)
    res = generate_next_day_candidates("2026-11-27", close_facts, snapshot)

    assert res["signal_date"] == "2026-11-27"
    assert res["regime"]["is_risk_on"] is True
    assert res["daytrade"]["regime_suppressed"] is False
    assert res["daytrade"]["deploy_recommendation"] == "watchlist_only_no_auto_trade"
    assert res["daytrade"]["empirical_viability"] == "negative_net_ev"

    sw_codes = {c["code"] for c in res["swing"]["candidates"]}
    dt_codes = {c["code"] for c in res["daytrade"]["candidates"]}
    assert 1 <= len(sw_codes) <= 5
    assert len(dt_codes) <= 3
    assert sw_codes.isdisjoint(dt_codes)

    forbidden = {"0050", "2881", "2408", "3231", "3035", "1101"}
    assert sw_codes.isdisjoint(forbidden)
    assert dt_codes.isdisjoint(forbidden | {"2303"})

    for c in res["swing"]["candidates"]:
        assert c["close"] <= 300.0
        assert c["adv20_twd"] >= 30_000_000.0
    for c in res["daytrade"]["candidates"]:
        assert c["close"] <= 300.0
        assert c["adv20_twd"] >= 100_000_000.0
        assert c["daytrade_suspended"] is False


def test_next_day_candidates_regime_suppression_risk_off() -> None:
    close_facts, snapshot = _build_synthetic_snapshot(n_valid=20)
    close_facts["twse_fmtqik"]["latest"]["taiex_change"] = -250.0
    close_facts["twse_mi_index"]["market_breadth_common_stocks"] = {"up": 200, "down": 800, "flat": 50}

    res = generate_next_day_candidates("2026-11-27", close_facts, snapshot)
    assert res["regime"]["is_risk_on"] is False
    assert res["daytrade"]["regime_suppressed"] is True
    assert res["daytrade"]["candidates"] == []
    assert len(res["swing"]["candidates"]) == 5


def test_next_day_candidates_with_history_panel_20d() -> None:
    close_facts, snapshot = _build_synthetic_snapshot(n_valid=25)
    hist_stocks = {}
    for i in range(25):
        code = f"{1501 + i}"
        hist_stocks[code] = {
            "adv20_twd": 300_000_000.0,
            "ret_1d": 0.01,
            "ret_5d": 0.03,
            "industry_rs_20d": i * 0.01,
            "inst_flow_5d_adv20": i * 0.02,
            "risk_adj_rs_20d": i * 0.1,
            "low_vol_20d": -0.02 + i * 0.001,
            "anti_chase_5d": (25 - i) * 0.01,
            "inst_net_val_adv20": (25 - i) * 0.02,
            "ft_consensus_strength": (25 - i) * 0.02,
            "vol_surge_20d": 1.0 + (25 - i) * 0.1,
        }
    history_panel = {"regime_risk_on": True, "stocks": hist_stocks}
    res = generate_next_day_candidates("2026-11-27", close_facts, snapshot, history_panel=history_panel)
    assert res["factor_mode"] == "history_panel_20d"
    assert res["regime"]["mode"] == "history_panel_regime_gate"
    assert len(res["swing"]["candidates"]) == 5
    # Top swing picks should be highest-index stocks (1525 down to 1521)
    assert res["swing"]["candidates"][0]["code"] == "1525"
    # Daytrade picks should be highest daytrade-factor stocks (1501..1503) and disjoint from swing
    assert len(res["daytrade"]["candidates"]) == 3
    assert res["daytrade"]["candidates"][0]["code"] == "1501"
    assert all(c["score"] >= 0.85 for c in res["daytrade"]["candidates"])
