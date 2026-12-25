"""Unit and CLI tests for TWSE trading-day & weekly window gate (twse-postmarket-brief).

Designed with zero PIL/Pillow dependency so it runs cleanly in all environments.
"""

from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.collectors import trading_calendar as tc

SAMPLE_RWD_ZH_2026 = {
    "stat": "ok",
    "title": "115 年市場開休市日期",
    "fields": ["日期", "名稱", "說明"],
    "data": [
        ["2026-01-01", "中華民國開國紀念日", "依規定放假1日。"],
        ["2026-01-02", "國曆新年開始交易日", "國曆新年開始交易。"],
        ["2026-02-11", "農曆春節前最後交易日", "農曆春節前最後交易。\r\n"],
        ["2026-02-12", "市場無交易，僅辦理結算交割作業", ""],
        ["2026-02-13", "市場無交易，僅辦理結算交割作業", ""],
        ["2026-02-16", "農曆除夕及春節", "依規定放假。"],
        ["2026-02-17", "農曆除夕及春節", "依規定放假。"],
        ["2026-02-18", "農曆除夕及春節", "依規定放假。"],
        ["2026-02-19", "農曆除夕及春節", "依規定放假。"],
        ["2026-02-20", "農曆除夕及春節", "依規定放假。"],
        ["2026-02-23", "農曆春節後開始交易日", "農曆春節後開始交易。"],
        ["2026-12-25", "行憲紀念日", "依規定放假1日。"],
    ],
}


# ---------------------------------------------------------------------------
# 1. Daily trading-day checks & row classification
# ---------------------------------------------------------------------------


def test_is_twse_closure_row_edge_cases():
    assert tc.is_twse_closure_row("國曆新年開始交易日", "國曆新年開始交易。") is False
    assert (
        tc.is_twse_closure_row(
            "農曆春節前最後交易日",
            "農曆春節前最後交易。\r\n2月2日及2月3日市場無交易，僅辦理結算交割作業。\r\n",
        )
        is False
    )
    assert (
        tc.is_twse_closure_row(
            "農曆春節前最後交易日",
            "2月8日市場無交易，僅辦理結算交割作業。",
        )
        is True
    )
    assert tc.is_twse_closure_row("市場無交易，僅辦理結算交割作業", "") is True
    assert tc.is_twse_closure_row("行憲紀念日", "依規定放假1日。") is True


def test_daily_check_holiday_open_weekend_and_override(monkeypatch):
    def fake_fetcher(url: str, timeout: float):
        if "rwd/zh" in url and "date=20260101" in url:
            return SAMPLE_RWD_ZH_2026
        raise RuntimeError("unexpected")

    assert tc.check_twse_trading_day("2026-12-25", fetcher=fake_fetcher)["is_trading_day"] is False
    assert tc.check_twse_trading_day("2026-12-24", fetcher=fake_fetcher)["is_trading_day"] is True
    assert tc.check_twse_trading_day("2026-01-02", fetcher=fake_fetcher)["is_trading_day"] is True
    assert tc.check_twse_trading_day("2026-02-12", fetcher=fake_fetcher)["is_trading_day"] is False
    assert tc.check_twse_trading_day("2026-12-26", fetcher=fake_fetcher)["is_trading_day"] is False

    monkeypatch.setenv("TWSE_EXTRA_CLOSED_DATES", "2026-07-24")
    res_typhoon = tc.check_twse_trading_day("2026-07-24", fetcher=fake_fetcher)
    assert res_typhoon["is_trading_day"] is False
    assert res_typhoon["source"] == "env_override"


def test_fallback_chain_static_and_fail_open(capsys):
    def always_fail(url: str, timeout: float):
        raise OSError("offline")

    assert tc.check_twse_trading_day("2026-12-25", fetcher=always_fail)["source"] == "static_fallback"
    assert tc.check_twse_trading_day("2026-12-25", fetcher=always_fail)["is_trading_day"] is False
    assert tc.check_twse_trading_day("2027-02-02", fetcher=always_fail)["is_trading_day"] is False

    res_unknown = tc.check_twse_trading_day("2030-05-15", fetcher=always_fail)
    assert res_unknown["is_trading_day"] is True
    assert res_unknown["source"] == "fallback_fail_open"
    assert "fail-open" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 2. Weekly window checks (Mon–Fri)
# ---------------------------------------------------------------------------


def test_check_twse_trading_week_partial_holiday_week_2026_w52_should_run():
    fetch_count = {"n": 0}

    def fake_fetcher(url: str, timeout: float):
        fetch_count["n"] += 1
        return SAMPLE_RWD_ZH_2026

    # 2026-W52: Mon 12/21 .. Thu 12/24 open, Fri 12/25 行憲紀念日 closed -> MUST RUN
    week = tc.check_twse_trading_week("2026-12-25", fetcher=fake_fetcher)
    assert week["week_id"] == "2026-W52"
    assert week["has_trading_day"] is True
    assert week["trading_days"] == ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"]
    assert len(week["closed_days"]) == 1
    assert week["closed_days"][0]["date"] == "2026-12-25"
    # URL caching ensures TWSE is fetched only once for all 5 days of the same year
    assert fetch_count["n"] == 1


def test_check_twse_trading_week_full_lny_week_2026_w08_should_skip():
    def fake_fetcher(url: str, timeout: float):
        return SAMPLE_RWD_ZH_2026

    # 2026-W08: Mon 02/16 .. Fri 02/20 all closed for Lunar New Year -> MUST SKIP
    week = tc.check_twse_trading_week("2026-02-20", fetcher=fake_fetcher)
    assert week["week_id"] == "2026-W08"
    assert week["has_trading_day"] is False
    assert week["trading_days"] == []
    assert len(week["closed_days"]) == 5


# ---------------------------------------------------------------------------
# 3. CLI --github-output (daily & --week-end)
# ---------------------------------------------------------------------------


def test_cli_github_output_daily_and_weekly(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr(
        tc,
        "_default_fetch_json",
        lambda url, timeout=10.0, retries=2: SAMPLE_RWD_ZH_2026,
    )

    gh_daily = tmp_path / "daily_out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_daily))
    assert tc.main(["--date", "2026-12-25", "--github-output"]) == 0
    out_daily = json.loads(capsys.readouterr().out)
    assert out_daily["is_trading_day"] is False
    daily_kv = dict(line.split("=", 1) for line in gh_daily.read_text(encoding="utf-8").splitlines())
    assert daily_kv["should_run"] == "false"
    assert daily_kv["is_trading_day"] == "false"

    # Weekly partial holiday week (2026-W52) -> should_run=true
    gh_w52 = tmp_path / "w52_out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_w52))
    assert tc.main(["--week-end", "2026-12-25", "--github-output"]) == 0
    out_w52 = json.loads(capsys.readouterr().out)
    assert out_w52["has_trading_day"] is True
    w52_kv = dict(line.split("=", 1) for line in gh_w52.read_text(encoding="utf-8").splitlines())
    assert w52_kv["should_run"] == "true"
    assert w52_kv["has_trading_day"] == "true"
    assert w52_kv["week_id"] == "2026-W52"

    # Weekly full holiday week (2026-W08) -> should_run=false
    gh_w08 = tmp_path / "w08_out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_w08))
    assert tc.main(["--week-end", "2026-02-20", "--github-output"]) == 0
    out_w08 = json.loads(capsys.readouterr().out)
    assert out_w08["has_trading_day"] is False
    w08_kv = dict(line.split("=", 1) for line in gh_w08.read_text(encoding="utf-8").splitlines())
    assert w08_kv["should_run"] == "false"
    assert w08_kv["has_trading_day"] == "false"


# ---------------------------------------------------------------------------
# 4. src/main.py early gate vs --force (PIL-free)
# ---------------------------------------------------------------------------


def _import_main_without_pil(monkeypatch):
    if "src.pdf.verifier" not in sys.modules:
        try:
            import PIL  # noqa: F401
        except ModuleNotFoundError:
            stub = types.ModuleType("src.pdf.verifier")
            stub.verify_mobile_pdf = MagicMock()
            monkeypatch.setitem(sys.modules, "src.pdf.verifier", stub)
    if "src.main" in sys.modules:
        return importlib.reload(sys.modules["src.main"])
    return importlib.import_module("src.main")


def test_main_skips_on_non_trading_day_without_side_effects(monkeypatch, tmp_path: Path, capsys):
    main_mod = _import_main_without_pil(monkeypatch)
    monkeypatch.setattr(main_mod, "SCRATCH_DIR", tmp_path / "scratch")
    monkeypatch.setattr(main_mod, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(
        main_mod,
        "check_twse_trading_day",
        lambda d: {
            "target_date": d,
            "is_trading_day": False,
            "reason": "台股休市（行憲紀念日）",
            "source": "twse_rwd_zh",
        },
    )
    load_mock = MagicMock(side_effect=AssertionError("Should not load premarket on non-trading day"))
    monkeypatch.setattr(main_mod, "load_today_premarket_brief", load_mock)
    monkeypatch.setattr(sys, "argv", ["src.main", "--date", "2026-12-25"])

    rc = main_mod.main()
    assert rc == 0
    assert not (tmp_path / "reports").exists()
    assert not (tmp_path / "scratch").exists()
    assert load_mock.call_count == 0
    assert "[SKIP]" in capsys.readouterr().out


def test_main_force_bypasses_trading_day_gate(monkeypatch, tmp_path: Path):
    main_mod = _import_main_without_pil(monkeypatch)
    monkeypatch.setattr(main_mod, "SCRATCH_DIR", tmp_path / "scratch")
    monkeypatch.setattr(main_mod, "REPORTS_DIR", tmp_path / "reports")

    check_mock = MagicMock(side_effect=AssertionError("--force must bypass check_twse_trading_day"))
    monkeypatch.setattr(main_mod, "check_twse_trading_day", check_mock)

    sentinel = RuntimeError("REACHED_PIPELINE")
    monkeypatch.setattr(main_mod, "load_today_premarket_brief", MagicMock(side_effect=sentinel))
    monkeypatch.setattr(sys, "argv", ["src.main", "--date", "2026-12-25", "--force", "--dry-run"])

    with pytest.raises(RuntimeError, match="REACHED_PIPELINE"):
        main_mod.main()
    assert check_mock.call_count == 0
