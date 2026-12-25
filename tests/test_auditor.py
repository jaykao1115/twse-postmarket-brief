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


def test_common_stock_tdr_and_financial_guardrail_parity() -> None:
    """Confirm 9103/9105 (TDR) and 6005 (securities) are excluded, while 5871 (non-financial exception) is allowed."""
    from src.quant.auditor import _is_financial, is_common_stock

    assert is_common_stock("2317") is True
    assert is_common_stock("5871") is True
    assert is_common_stock("0050") is False
    assert is_common_stock("9103") is False
    assert is_common_stock("9105") is False
    assert is_common_stock("2317", "存託憑證") is False
    assert is_common_stock("2317", "ETF") is False

    assert _is_financial("2881") is True
    assert _is_financial("6005") is True
    assert _is_financial("6024") is True
    assert _is_financial("5871") is False
    assert _is_financial("2841") is False
    assert _is_financial("5871", "其他業") is False
    assert _is_financial("1234", "金融保險業") is True

    close_facts, snapshot = _build_synthetic_snapshot(n_valid=15)
    # Inject 9103 (TDR), 9105 (TDR), 6005 (securities/financial), and 5871 (non-financial exception)
    # Give all four ultra-strong single-day metrics so they would easily make Top-5 if not filtered
    for code, name in [
        ("9103", "美德醫療-DR"),
        ("9105", "泰金寶-DR"),
        ("6005", "群益證"),
        ("5871", "中租-KY"),
    ]:
        snapshot["stocks"][code] = {
            "code": code,
            "name": name,
            "open": 100.0,
            "high": 105.0,
            "low": 99.8,
            "close": 104.5,
            "prev_close": 100.0,
            "turnover_twd": 500_000_000.0,
            "is_limit_up_lock": False,
        }
        snapshot["t86"][code] = {
            "foreign_net_shares": 3_000_000.0,
            "trust_net_shares": 2_000_000.0,
            "inst_total_net_shares": 5_000_000.0,
        }
        snapshot["twtb4u"][code] = {"daytrade_suspended": False}

    res = generate_next_day_candidates("2026-11-27", close_facts, snapshot)
    sw_codes = {c["code"] for c in res["swing"]["candidates"]}
    dt_codes = {c["code"] for c in res["daytrade"]["candidates"]}
    all_selected = sw_codes | dt_codes

    assert "9103" not in all_selected
    assert "9105" not in all_selected
    assert "6005" not in all_selected
    assert "5871" in sw_codes


def test_ft_consensus_strength_matches_min_and_zero_on_disagreement() -> None:
    """Confirm ft_consensus_strength uses min(f,t)/adv (both>0), max(f,t)/adv (both<0), and 0.0 on disagreement."""
    close_facts, _ = _build_synthetic_snapshot(n_valid=1)
    stocks: dict[str, Any] = {}
    t86: dict[str, Any] = {}
    twtb4u: dict[str, Any] = {}

    # 12 identical-price/return/turnover stocks so only ft_consensus_strength differs among key test cases
    # Put 5 high-ret stocks to absorb swing top-5, leaving our 7 test stocks in daytrade pool
    for i in range(5):
        code = f"{1601 + i}"
        stocks[code] = {
            "code": code,
            "name": f"波段{i}",
            "open": 100.0,
            "high": 104.5,
            "low": 100.0,
            "close": 104.5,
            "prev_close": 100.0,
            "turnover_twd": 200_000_000.0,
            "is_limit_up_lock": False,
        }
        t86[code] = {"foreign_net_shares": 500_000.0, "trust_net_shares": 500_000.0, "inst_total_net_shares": 1_000_000.0}
        twtb4u[code] = {"daytrade_suspended": False}

    # Daytrade pool: identical close=100, prev_close=100, turnover=200M, inst_total=200k shares (so inst_net_val_adv20 is identical!)
    # Only foreign/trust split differs:
    # - 1701: balanced consensus: f=+100k, t=+100k -> min(f,t)/adv = +0.05 (HIGHEST under min formula; sum=200k)
    # - 1702: lopsided consensus: f=+190k, t=+10k  -> min(f,t)/adv = +0.005 (LOWER under min formula, even though sum=200k!)
    # - 1703: disagreement:       f=+300k, t=-100k -> 0.0 (MUST beat both-negative, NOT be negative!)
    # - 1704..1708: both negative: f=-100k, t=-100k -> max(f,t)/adv = -0.05 (but inst_total kept small negative)
    dt_cases = [
        ("1701", 100_000.0, 100_000.0, 200_000.0),   # min = +0.05
        ("1702", 190_000.0, 10_000.0, 200_000.0),    # min = +0.005
        ("1703", 300_000.0, -100_000.0, 200_000.0),  # disagreement -> 0.0
        ("1704", -50_000.0, -50_000.0, -100_000.0),  # both neg -> -0.025
        ("1705", -80_000.0, -80_000.0, -160_000.0),  # both neg -> -0.04
        ("1706", -100_000.0, -100_000.0, -200_000.0),
        ("1707", -120_000.0, -120_000.0, -240_000.0),
        ("1708", -150_000.0, -150_000.0, -300_000.0),
    ]
    for code, f_sh, t_sh, tot_sh in dt_cases:
        stocks[code] = {
            "code": code,
            "name": f"當沖{code}",
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "prev_close": 100.0,
            "turnover_twd": 200_000_000.0,
            "is_limit_up_lock": False,
        }
        t86[code] = {"foreign_net_shares": f_sh, "trust_net_shares": t_sh, "inst_total_net_shares": tot_sh}
        twtb4u[code] = {"daytrade_suspended": False}

    # Lower min_score_threshold in a custom config so we can inspect exact factor z-scores for top-3
    cfg = load_winning_strategy_config()
    cfg["daytrade_strategy"]["anti_chase_filters"]["min_score_threshold"] = -5.0
    res = generate_next_day_candidates(
        "2026-11-27",
        close_facts,
        {"stocks": stocks, "t86": t86, "twtb4u": twtb4u, "punish_codes": set(), "notice_codes": set()},
        strategy_config=cfg,
    )
    dt_cands = res["daytrade"]["candidates"]
    assert [c["code"] for c in dt_cands] == ["1701", "1702", "1703"]
    # 1701 (min=+0.05) MUST strictly beat 1702 (min=+0.005) on ft_consensus_strength (under old sum formula they tied!)
    assert dt_cands[0]["factors"]["ft_consensus_strength"] > dt_cands[1]["factors"]["ft_consensus_strength"]
    # 1702 (min=+0.005) MUST strictly beat 1703 (disagreement=0.0), and 1703 (0.0) MUST be > 0 in rank-Gaussian (above the 5 negatives)
    assert dt_cands[1]["factors"]["ft_consensus_strength"] > dt_cands[2]["factors"]["ft_consensus_strength"]
    assert dt_cands[2]["factors"]["ft_consensus_strength"] > 0.0


def test_audit_watchlist_direct_dict_and_generate_candidates_default_snapshot() -> None:
    from src.quant.auditor import audit_watchlist

    wl = {
        "date": "2026-11-27",
        "swing": [
            {"code": "2317", "name": "鴻海", "close": 200.0},
            {"code": "2603", "name": "長榮", "close": 180.0},
        ],
        "daytrade": [{"code": "2303", "name": "聯電", "close": 50.0}],
    }
    close_facts = {
        "date": "2026-11-27",
        "is_stale_date": False,
        "taiex": {"ret": 0.005, "breadth_up": 620, "breadth_down": 310, "bfi82u_foreign_net_twd": 15e9},
        "stocks": {
            "2317": {"code": "2317", "name": "鴻海", "open": 200.0, "high": 213.0, "low": 199.0, "close": 210.0, "prev_close": 200.0, "adv20_twd": 8.5e9, "turnover_twd": 9e9, "inst_total_net_shares": 16_000_000, "foreign_net_shares": 12_000_000, "trust_net_shares": 4_000_000, "ret_1d": 0.01, "ret_5d": 0.03, "is_common_stock": True, "is_financial": False, "is_punish": False},
            "2603": {"code": "2603", "name": "長榮", "open": 180.0, "high": 181.0, "low": 173.0, "close": 174.0, "prev_close": 180.0, "adv20_twd": 4.2e9, "turnover_twd": 4.5e9, "inst_total_net_shares": 11_000_000, "foreign_net_shares": 8_000_000, "trust_net_shares": 3_000_000, "ret_1d": 0.015, "ret_5d": 0.04, "is_common_stock": True, "is_financial": False, "is_punish": False},
            "2303": {"code": "2303", "name": "聯電", "open": 50.0, "high": 52.0, "low": 49.5, "close": 51.5, "prev_close": 50.0, "adv20_twd": 1.7e9, "turnover_twd": 1.8e9, "inst_total_net_shares": 12_000_000, "foreign_net_shares": 10_000_000, "trust_net_shares": 2_000_000, "ret_1d": 0.008, "ret_5d": 0.025, "is_common_stock": True, "is_financial": False, "is_punish": False},
        },
        "punish_codes": [],
    }
    audit_res = audit_watchlist(wl, close_facts, target_date="2026-11-27")
    assert audit_res["premarket_found"] is True
    assert abs(audit_res["summary"]["overall"]["hit_rate"] - (2 / 3)) < 1e-3

    cands = generate_next_day_candidates("2026-11-27", close_facts)
    assert cands["date"] == "2026-11-27"
    assert len(cands["swing"]["candidates"]) >= 1


def test_audit_same_bar_sl_tp_tiebreak_tp_only_and_halted_stock() -> None:
    """Same-bar SL+TP collision resolves conservatively to SL; TP-only resolves to TP; halted/missing flagged cleanly."""
    from src.quant.auditor import audit_watchlist

    wl = {
        "date": "2026-11-27",
        "swing": [
            {"code": "2317", "name": "鴻海", "stop_loss": 97.0, "take_profit": 106.0},
            {"code": "2603", "name": "長榮", "stop_loss": 174.6, "take_profit": 190.8},
            {"code": "2303", "name": "聯電", "stop_loss": 48.0, "take_profit": 53.0},
        ],
        "daytrade": [
            {"code": "2382", "name": "廣達", "stop_loss": 290.0, "take_profit": 310.0},
            {"code": "3231", "name": "緯創", "stop_loss": 95.0, "take_profit": 108.0},
        ],
    }
    close_facts = {
        "date": "2026-11-27",
        "is_stale_date": False,
        "taiex": {"ret": 0.0, "close": 23_000.0},
        "watchlist_official_ohlc": {
            # 2317: hits BOTH SL (95 <= 97) and TP (108 >= 106) and closes green (105 >= 100) -> MUST resolve to SL
            "2317": {"code": "2317", "name": "鴻海", "open": 100.0, "high": 108.0, "low": 95.0, "close": 105.0, "prev_close": 100.0},
            # 2603: absent (missing OHLC / halted)
            # 2303: zero volume (halted)
            "2303": {"code": "2303", "name": "聯電", "open": 50.0, "high": 50.0, "low": 50.0, "close": 50.0, "prev_close": 50.0, "volume_lots": 0},
            # 2382: hits TP only (high=312 >= 310, low=298 > 290)
            "2382": {"code": "2382", "name": "廣達", "open": 300.0, "high": 312.0, "low": 298.0, "close": 304.0, "prev_close": 300.0},
            # 3231: hits neither SL nor TP -> close exit
            "3231": {"code": "3231", "name": "緯創", "open": 100.0, "high": 104.0, "low": 98.0, "close": 102.0, "prev_close": 100.0},
        },
    }

    res = audit_watchlist(wl, close_facts, target_date="2026-11-27")
    sw_by_code = {r["code"]: r for r in res["swing_audit"]}
    dt_by_code = {r["code"]: r for r in res["daytrade_audit"]}

    # 2317: conservative SL tiebreak
    r_2317 = sw_by_code["2317"]
    assert r_2317["verifiable"] is True
    assert r_2317["sl_hit"] is True
    assert r_2317["tp_hit"] is False
    assert r_2317["exit_reason"] == "sl_hit"
    assert r_2317["verdict"] == "失效"
    assert r_2317["realized_return"] == round((97.0 - 100.0) / 100.0, 6)
    assert r_2317["realized_return"] < 0
    assert res["summary"]["swing"]["hit_rate"] == 0.0

    # 2603 (missing) & 2303 (zero volume halted)
    for code in ("2603", "2303"):
        r_halt = sw_by_code[code]
        assert r_halt["verifiable"] is False
        assert r_halt["is_missing"] is True
        assert r_halt["is_halted"] is True
        assert r_halt["sl_hit"] is False
        assert r_halt["tp_hit"] is False
        assert r_halt["exit_reason"] == "halted_or_no_data"
        assert r_halt["realized_return"] is None
        assert r_halt["open_to_close_ret"] is None
        assert r_halt["verdict"] == "無法確認"
    assert set(res["summary"]["swing"]["missing_codes"]) == {"2603", "2303"}

    # 2382: TP-only hit
    r_2382 = dt_by_code["2382"]
    assert r_2382["sl_hit"] is False
    assert r_2382["tp_hit"] is True
    assert r_2382["exit_reason"] == "tp_hit"
    assert r_2382["verdict"] == "收盤站穩"
    assert r_2382["realized_return"] == round((310.0 - 300.0) / 300.0, 6)

    # 3231: neither SL nor TP -> close exit
    r_3231 = dt_by_code["3231"]
    assert r_3231["sl_hit"] is False
    assert r_3231["tp_hit"] is False
    assert r_3231["exit_reason"] == "close"
    assert r_3231["realized_return"] == r_3231["open_to_close_ret"] == 0.02
    assert res["summary"]["daytrade"]["hit_rate"] == 1.0


def test_audit_exposes_audited_count_items_and_unwraps_nested_candidate_dicts() -> None:
    """Audit result exposes top-level audited_count/items (excluding 2330) and unwraps nested {'candidates': [...]} buckets."""
    from src.quant.auditor import audit_watchlist

    nested_candidates_wl = {
        "signal_date": "2026-11-26",
        "swing": {
            "strategy_id": "sw_sector_flow_20d_k5",
            "holding_days": 20,
            "candidates": [
                {"code": "2317", "name": "鴻海", "close": 200.0},
                {"code": "2603", "name": "長榮", "close": 180.0},
            ],
        },
        "daytrade": {
            "strategy_id": "dt_selective_regime_k3",
            "candidates": [
                {"code": "2303", "name": "聯電", "close": 50.0},
            ],
        },
    }
    close_facts = {
        "date": "2026-11-27",
        "is_stale_date": False,
        "taiex": {"ret": 0.004, "close": 23500.0},
        "twse_mi_index": {
            "tsmc_2330": {"code": "2330", "name": "台積電", "open": 1000.0, "high": 1010.0, "low": 995.0, "close": 1005.0},
            "watchlist_official_ohlc": {
                "2317": {"code": "2317", "name": "鴻海", "open": 200.0, "high": 206.0, "low": 199.0, "close": 205.0, "prev_close": 200.0},
                "2603": {"code": "2603", "name": "長榮", "open": 180.0, "high": 182.0, "low": 176.0, "close": 178.0, "prev_close": 180.0},
                "2303": {"code": "2303", "name": "聯電", "open": 50.0, "high": 52.0, "low": 49.5, "close": 51.0, "prev_close": 50.0},
            },
        },
    }

    res = audit_watchlist(nested_candidates_wl, close_facts, target_date="2026-11-27")
    assert res["premarket_found"] is True
    assert res["audited_count"] == 3
    assert len(res["items"]) == 3
    item_codes = {item["code"] for item in res["items"]}
    assert item_codes == {"2317", "2603", "2303"}
    assert "2330" not in item_codes
    assert [r["code"] for r in res["swing_audit"]] == ["2317", "2603"]
    assert [r["code"] for r in res["daytrade_audit"]] == ["2303"]


def test_audit_gap_down_below_sl_and_gap_up_above_tp_clamp_to_open() -> None:
    """Fix Spec 1: gap-down below SL and gap-up above TP clamp to open (0.0 gross, <0 net) without sign inversion."""
    from src.quant.auditor import audit_watchlist

    wl = {
        "date": "2026-11-27",
        "swing": [
            {"code": "2317", "stop_loss": 97.0, "take_profit": 106.0},
            {"code": "2603", "stop_loss": 95.0, "take_profit": 106.0},
        ],
        "daytrade": [],
    }
    close_facts = {
        "date": "2026-11-27",
        "is_stale_date": False,
        "taiex": {"ret": 0.0},
        "watchlist_official_ohlc": {
            "2317": {"code": "2317", "open": 90.0, "high": 92.0, "low": 88.0, "close": 91.0, "prev_close": 100.0},
            "2603": {"code": "2603", "open": 110.0, "high": 112.0, "low": 108.0, "close": 111.0, "prev_close": 100.0},
        },
    }
    res = audit_watchlist(wl, close_facts, target_date="2026-11-27")
    by_code = {r["code"]: r for r in res["swing_audit"]}
    assert by_code["2317"]["sl_hit"] is True
    assert by_code["2317"]["realized_return"] == 0.0
    assert by_code["2317"]["net_ret_est"] < 0.0
    assert by_code["2317"]["verdict"] == "失效"
    assert by_code["2603"]["tp_hit"] is True
    assert by_code["2603"]["realized_return"] == 0.0
    assert by_code["2603"]["net_ret_est"] < 0.0
    assert by_code["2603"]["verdict"] == "收盤站穩"
    assert res["summary"]["swing"]["hit_rate"] == 0.0


def test_normalize_watchlist_entries_supports_stock_id_and_nested_picks() -> None:
    """Fix Spec 5: _normalize_watchlist_entries accepts stock_id and nested picks buckets."""
    from src.quant.auditor import _normalize_watchlist_entries

    assert _normalize_watchlist_entries([{"stock_id": "2317"}]) == [{"stock_id": "2317", "code": "2317"}]
    assert _normalize_watchlist_entries({"picks": [{"stock_id": "2603"}, {"code": "2303"}]}) == [
        {"stock_id": "2603", "code": "2603"},
        {"code": "2303"},
    ]


def test_next_day_candidates_strips_dict_keys_and_merges_close_facts_punish_notice() -> None:
    """Iter 2 Fix Spec 4: strip unstripped dict keys and merge punish/notice from close_facts['twse_punish_notice']."""
    close_facts, snapshot = _build_synthetic_snapshot(n_valid=10)
    # Remove 3231, inject unstripped " 2317 " and duplicate "2317" with ultra-strong stats
    top_stock = {
        "code": "2317",
        "name": "鴻海",
        "open": 100.0,
        "high": 105.0,
        "low": 99.5,
        "close": 104.5,
        "prev_close": 100.0,
        "turnover_twd": 5_000_000_000.0,
        "is_limit_up_lock": False,
    }
    snapshot["stocks"][" 2317 "] = top_stock
    snapshot["t86"][" 2317 "] = {
        "foreign_net_shares": 9_000_000.0,
        "trust_net_shares": 5_000_000.0,
        "inst_total_net_shares": 14_000_000.0,
    }
    snapshot["twtb4u"][" 2317 "] = {"daytrade_suspended": False}

    # Case (a): punish_codes in snapshot has "2317" while stock dict key is " 2317 " -> must exclude 2317
    snap_a = {
        **snapshot,
        "stocks": {**snapshot["stocks"], "2317": top_stock},
        "punish_codes": ["2317"],
    }
    res_a = generate_next_day_candidates("2026-11-27", close_facts, snap_a)
    sw_a = [c["code"] for c in res_a["swing"]["candidates"]]
    dt_a = [c["code"] for c in res_a["daytrade"]["candidates"]]
    assert "2317" not in sw_a and " 2317 " not in sw_a
    assert "2317" not in dt_a and " 2317 " not in dt_a

    # Case (b): snapshot omits punish_codes, but close_facts['twse_punish_notice']['punish_codes'] lists "2317"
    snap_b = {**snapshot, "punish_codes": set(), "notice_codes": set()}
    cf_b = {**close_facts, "twse_punish_notice": {"punish_codes": [" 2317 "], "notice_codes": ["1501"]}}
    res_b = generate_next_day_candidates("2026-11-27", cf_b, snap_b)
    sw_b = [c["code"] for c in res_b["swing"]["candidates"]]
    dt_b = [c["code"] for c in res_b["daytrade"]["candidates"]]
    assert "2317" not in sw_b and " 2317 " not in sw_b
    assert "2317" not in dt_b and " 2317 " not in dt_b

    # Case (c): without punish, unstripped " 2317 " + "2317" collapse to single normalized "2317"
    snap_c = {
        **snapshot,
        "stocks": {**snapshot["stocks"], "2317": top_stock},
        "punish_codes": set(),
    }
    res_c = generate_next_day_candidates("2026-11-27", close_facts, snap_c)
    sw_c = [c["code"] for c in res_c["swing"]["candidates"]]
    assert sw_c.count("2317") == 1
    assert " 2317 " not in sw_c

    # Case (d): audit_premarket_watchlist also normalizes unstripped stock dict keys & punish_codes
    audit_res = audit_premarket_watchlist(
        target_date="2026-11-27",
        premarket={"found": True, "watchlist": {"swing": ["2317"], "daytrade": []}},
        close_facts={"is_stale_date": False, "twse_punish_notice": {"punish_codes": [" 2317 "]}},
        market_snapshot={"stocks": {" 2317 ": top_stock}},
    )
    assert audit_res["swing_audit"][0]["verifiable"] is True
    assert audit_res["swing_audit"][0]["is_punish"] is True


def test_frozen_strategy_m3_weights_and_used_weight_normalization_parity() -> None:
    import math
    from src.quant.auditor import FROZEN_WINNING_STRATEGY
    from src.quant.weekly_optimizer import propose_strategy_update

    sw_w = FROZEN_WINNING_STRATEGY["swing_strategy"]["factors"]
    dt_w = FROZEN_WINNING_STRATEGY["daytrade_strategy"]["factors"]
    assert math.isclose(sum(sw_w.values()), 1.0, abs_tol=1e-9)
    assert math.isclose(sum(dt_w.values()), 1.0, abs_tol=1e-9)
    assert sw_w == {
        "industry_rs_20d": 0.22,
        "main_force_accum_5d_adv20": 0.23,
        "whale_accum_tdcc": 0.18,
        "inst_flow_5d_adv20": 0.10,
        "risk_adj_rs_20d": 0.15,
        "low_vol_20d": 0.12,
    }
    assert dt_w == {
        "anti_chase_5d": 0.25,
        "main_force_accum_5d_adv20": 0.20,
        "inst_net_val_adv20": 0.20,
        "ft_consensus_strength": 0.15,
        "whale_accum_tdcc": 0.05,
        "vol_surge_20d": 0.15,
    }

    # Verify used_weight normalization: when optional whale_accum_tdcc is absent,
    # composite score = weighted_sum / used_weight (NOT shrunk toward 0!)
    close_facts, snapshot = _build_synthetic_snapshot(n_valid=15)
    res_no_whale = generate_next_day_candidates("2026-12-18", close_facts, snapshot)
    top_sw = res_no_whale["swing"]["candidates"][0]
    assert "whale_accum_tdcc" not in top_sw["factors"]
    expected_num = sum(sw_w[k] * v for k, v in top_sw["factors"].items())
    expected_den = sum(abs(sw_w[k]) for k in top_sw["factors"])
    assert math.isclose(top_sw["score"], expected_num / expected_den, abs_tol=1e-3)

    # Verify M1 weekly_optimizer compatibility with 6-factor FROZEN_WINNING_STRATEGY
    summary = {
        "week_id": "2026-W51",
        "coverage": {"trading_days_found": 5, "non_stale_days": 5, "stale_dates": []},
        "overall": {"verifiable_count": 30},
        "factor_attribution": {
            "swing": {
                "main_force_accum_5d_adv20": {"ic_pearson": 0.75, "sample_count": 20},
                "whale_accum_tdcc": {"ic_pearson": 0.65, "sample_count": 20},
                "low_vol_20d": {"ic_pearson": -0.50, "sample_count": 20},
            },
            "daytrade": {
                "main_force_accum_5d_adv20": {"ic_pearson": 0.60, "sample_count": 15},
                "vol_surge_20d": {"ic_pearson": -0.40, "sample_count": 15},
            },
        },
    }
    proposed = propose_strategy_update(FROZEN_WINNING_STRATEGY, summary)
    assert math.isclose(sum(proposed["swing_strategy"]["factors"].values()), 1.0, abs_tol=1e-9)
    assert math.isclose(sum(proposed["daytrade_strategy"]["factors"].values()), 1.0, abs_tol=1e-9)
    assert proposed["daytrade_strategy"]["deploy_recommendation"] == "watchlist_only_no_auto_trade"


def test_next_day_candidates_surfaces_chip_metadata_and_excludes_tdcc_anomaly() -> None:
    close_facts, snapshot = _build_synthetic_snapshot(n_valid=10)
    hist_stocks: dict[str, Any] = {}
    for i in range(10):
        code = f"{1501 + i}"
        is_top = code == "1510"
        is_anom = code == "1509"
        hist_stocks[code] = {
            "adv20_twd": 300_000_000.0,
            "ret_1d": 0.01,
            "ret_5d": 0.02,
            "industry_rs_20d": 0.05,
            "inst_flow_5d_adv20": 0.03,
            "risk_adj_rs_20d": 1.0,
            "low_vol_20d": -0.01,
            "mf_5d_lots": 4500.0 if is_top else 100.0 * i,
            "mf_5d_net_val": 450_000_000.0 if is_top else 10_000_000.0 * i,
            "mf_streak_days": 5 if is_top else 1,
            "mf_buy_days_5d": 5 if is_top else 2,
            "mg_5d_diff_lots": -200.0 if is_top else 50.0,
            "whale_400_cum_diff_pp": 60.0 if is_anom else (3.2 if is_top else 0.1 * i),
            "whale_400_cum_lots": 88888 if is_anom else (3100 if is_top else 50 * i),
            "whale_1000_cum_diff_pp": 55.0 if is_anom else (1.8 if is_top else 0.05 * i),
            "retail_lt50_cum_diff_pp": -55.0 if is_anom else (-1.0 if is_top else 0.0),
            "tdcc_is_anomaly": is_anom,
        }

    res = generate_next_day_candidates(
        "2026-12-18",
        close_facts,
        snapshot,
        history_panel={"regime_risk_on": True, "stocks": hist_stocks},
    )
    sw_cands = res["swing"]["candidates"]
    assert sw_cands[0]["code"] == "1510"
    assert sw_cands[0]["main_force_5d_lots"] == 4500.0
    assert sw_cands[0]["main_force_streak_days"] == 5
    assert sw_cands[0]["whale_400_cum_diff_pp"] == 3.2
    assert sw_cands[0]["whale_400_cum_lots"] == 3100
    assert "main_force_accum_5d_adv20" in sw_cands[0]["factors"]
    assert "whale_accum_tdcc" in sw_cands[0]["factors"]

    by_code = {c["code"]: c for c in sw_cands}
    if "1509" in by_code:
        assert "whale_accum_tdcc" not in by_code["1509"]["factors"]
        assert by_code["1509"]["whale_400_cum_diff_pp"] is None
        assert by_code["1509"]["whale_400_cum_lots"] is None


def test_auditor_anomaly_guard_blocks_prepopulated_whale_accum_tdcc_for_swing_and_daytrade() -> None:
    """Regression test: tdcc_is_anomaly=True MUST block pre-populated whale_accum_tdcc=9.99 in both swing & daytrade."""
    close_facts, snapshot = _build_synthetic_snapshot(n_valid=15)
    hist_stocks: dict[str, Any] = {}
    for i in range(15):
        code = f"{1501 + i}"
        if code == "1515":
            # Guaranteed swing candidate, flagged anomalous with poisoned whale_accum_tdcc=9.99
            hist_stocks[code] = {
                "adv20_twd": 300_000_000.0,
                "ret_1d": 0.01,
                "ret_5d": 0.02,
                "industry_rs_20d": 0.50,
                "inst_flow_5d_adv20": 0.50,
                "risk_adj_rs_20d": 5.0,
                "low_vol_20d": -0.005,
                "main_force_accum_5d_adv20": 0.80,
                "tdcc_is_anomaly": True,
                "whale_accum_tdcc": 9.99,
            }
            snapshot["stocks"][code]["tdcc_is_anomaly"] = True
            snapshot["stocks"][code]["whale_accum_tdcc"] = 9.99
        elif code == "1501":
            # Weak swing (excluded from top-5 swing), strong daytrade, flagged anomalous with whale_accum_tdcc=9.99
            hist_stocks[code] = {
                "adv20_twd": 300_000_000.0,
                "ret_1d": -0.01,
                "ret_5d": -0.05,
                "industry_rs_20d": -0.50,
                "inst_flow_5d_adv20": -0.50,
                "risk_adj_rs_20d": -5.0,
                "low_vol_20d": -0.10,
                "anti_chase_5d": 0.50,
                "inst_net_val_adv20": 0.90,
                "ft_consensus_strength": 0.90,
                "vol_surge_20d": 5.0,
                "main_force_accum_5d_adv20": 0.90,
                "tdcc_is_anomaly": True,
                "whale_accum_tdcc": 9.99,
            }
            snapshot["stocks"][code]["tdcc_is_anomaly"] = True
            snapshot["stocks"][code]["whale_accum_tdcc"] = 9.99
        elif code == "1502":
            # Weak swing (excluded from top-5 swing), strong daytrade, non-anomalous
            hist_stocks[code] = {
                "adv20_twd": 300_000_000.0,
                "ret_1d": -0.005,
                "ret_5d": -0.04,
                "industry_rs_20d": -0.45,
                "inst_flow_5d_adv20": -0.45,
                "risk_adj_rs_20d": -4.5,
                "low_vol_20d": -0.09,
                "anti_chase_5d": 0.45,
                "inst_net_val_adv20": 0.85,
                "ft_consensus_strength": 0.85,
                "vol_surge_20d": 4.5,
                "main_force_accum_5d_adv20": 0.95,
                "tdcc_is_anomaly": False,
                "whale_accum_tdcc": 2.0,
            }
        else:
            hist_stocks[code] = {
                "adv20_twd": 300_000_000.0,
                "ret_1d": 0.01,
                "ret_5d": 0.02,
                "industry_rs_20d": 0.01 * i,
                "inst_flow_5d_adv20": 0.01 * i,
                "risk_adj_rs_20d": 0.2 * i,
                "low_vol_20d": -0.02,
                "anti_chase_5d": -0.01 * i,
                "inst_net_val_adv20": 0.01 * i,
                "ft_consensus_strength": 0.01 * i,
                "vol_surge_20d": 1.0 + 0.05 * i,
                "main_force_accum_5d_adv20": 0.02 * i,
                "tdcc_is_anomaly": False,
                "whale_accum_tdcc": 0.5 + 0.1 * i,
            }

    res = generate_next_day_candidates(
        "2026-12-18",
        close_facts,
        snapshot,
        history_panel={"regime_risk_on": True, "stocks": hist_stocks},
    )
    sw_by_code = {c["code"]: c for c in res["swing"]["candidates"]}
    dt_by_code = {c["code"]: c for c in res["daytrade"]["candidates"]}

    assert "1515" in sw_by_code
    assert "whale_accum_tdcc" not in sw_by_code["1515"]["factors"]
    assert any("whale_accum_tdcc" in c["factors"] for code, c in sw_by_code.items() if code != "1515")

    assert "1501" in dt_by_code
    assert "whale_accum_tdcc" not in dt_by_code["1501"]["factors"]
    assert "1502" in dt_by_code
    assert "whale_accum_tdcc" in dt_by_code["1502"]["factors"]




