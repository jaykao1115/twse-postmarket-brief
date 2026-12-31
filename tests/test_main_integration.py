"""Offline integration tests for src/main.py and src/ai/reviewer.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from src import main as main_mod
from src.ai.reviewer import build_review_prompt


def test_main_sample_dry_run_emits_all_artifacts_and_updates_latest_json(
    monkeypatch,
    tmp_path: Path,
) -> None:
    reports_dir = tmp_path / "reports"
    scratch_dir = tmp_path / ".tmp"
    monkeypatch.setattr(main_mod, "REPORTS_DIR", reports_dir)
    monkeypatch.setattr(main_mod, "SCRATCH_DIR", scratch_dir)

    def fake_render(card: dict[str, Any], output_pdf: Path, preview_png: Path) -> dict[str, Any]:
        output_pdf.parent.mkdir(parents=True, exist_ok=True)
        output_pdf.write_bytes(b"%PDF-1.4\n%mock\n")
        preview_png.write_bytes(b"\x89PNG\r\n\x1a\nmock")
        return {
            "pdf_path": str(output_pdf),
            "preview_png_path": str(preview_png),
            "compact_level": 0,
            "dom_overflow_px": 0,
        }

    def fake_verify(**kwargs: Any) -> dict[str, Any]:
        return {"passed": True, "errors": [], "page_count": 1}

    monkeypatch.setattr(main_mod, "render_mobile_pdf", fake_render)
    monkeypatch.setattr(main_mod, "verify_mobile_pdf", fake_verify)
    monkeypatch.setattr(
        main_mod,
        "load_today_premarket_brief",
        lambda settings, target_date: {"found": False, "date": target_date, "watchlist": {}},
    )
    monkeypatch.setattr(
        main_mod,
        "read_simulation_ledger_readonly",
        lambda settings: {"status": "未設定", "sheet_id": "test"},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["src.main", "--date", "2026-11-27", "--sample", "--dry-run"],
    )

    rc = main_mod.main()
    assert rc == 0

    day_dir = reports_dir / "2026-11-27"
    assert (day_dir / "台股盤後檢討_2026-11-27.md").exists()
    assert (day_dir / "台股盤後檢討_2026-11-27_手機版.pdf").exists()
    assert (day_dir / "twse_close_facts_2026-11-27.json").exists()
    assert (day_dir / "audit_metrics_2026-11-27.json").exists()
    assert (day_dir / "postmarket_candidates_2026-11-27.json").exists()

    latest = json.loads((reports_dir / "latest.json").read_text(encoding="utf-8"))
    assert latest["date"] == "2026-11-27"
    assert latest["audit_metrics"] == "2026-11-27/audit_metrics_2026-11-27.json"
    assert latest["candidates"] == "2026-11-27/postmarket_candidates_2026-11-27.json"

    audit_data = json.loads((day_dir / "audit_metrics_2026-11-27.json").read_text(encoding="utf-8"))
    assert audit_data["premarket_found"] is False
    assert audit_data["summary"]["overall"]["verifiable_count"] == 0

    cand_data = json.loads((day_dir / "postmarket_candidates_2026-11-27.json").read_text(encoding="utf-8"))
    assert cand_data["swing"]["strategy_id"] == "sw_sector_flow_20d_k5"
    assert cand_data["daytrade"]["deploy_recommendation"] == "watchlist_only_no_auto_trade"


def test_build_review_prompt_strips_market_snapshot_and_embeds_audit_metrics() -> None:
    prompt = build_review_prompt(
        target_date="2026-11-27",
        premarket={"found": False, "watchlist": {}},
        close_facts={"target_date": "2026-11-27", "_market_snapshot": {"huge": "secret_internal"}},
        ledger={"status": "唯讀"},
        audit_metrics={"schema_version": "1.0", "premarket_found": False},
        next_day_candidates={"swing": {"strategy_id": "sw_sector_flow_20d_k5"}},
    )
    assert "secret_internal" not in prompt
    assert "deterministic_audit_metrics" in prompt
    assert "sw_sector_flow_20d_k5" in prompt
    assert "watchlist_only_no_auto_trade" in prompt


def test_extract_watchlist_codes_unwraps_nested_candidate_dicts_and_stock_id() -> None:
    """Fix Spec 5: _extract_watchlist_codes unwraps nested candidates/items/stocks/picks/codes dicts and stock_id."""
    nested = {
        "swing": {"candidates": [{"code": "2317"}, {"stock_id": "2603"}]},
        "daytrade": {"candidates": [{"code": "2303"}]},
    }
    assert main_mod._extract_watchlist_codes(nested) == {"2317", "2603", "2303"}
    assert main_mod._extract_watchlist_codes({"found": True, "watchlist": nested}) == {"2317", "2603", "2303"}


def test_resolve_postmarket_target_date_rolls_back_across_midnight_and_holidays() -> None:
    from datetime import datetime
    from src.collectors.trading_calendar import TAIPEI_TZ, resolve_postmarket_target_date

    def fake_check(d_str: str) -> dict[str, Any]:
        # Simulate 2026-12-25 holiday + 2026-12-26/27 weekend
        closed = {"2026-12-25", "2026-12-26", "2026-12-27"}
        return {"is_trading_day": d_str not in closed}

    # Delayed Dec 30 postmarket running at Dec 31 04:32 TST -> 2026-12-30
    assert (
        resolve_postmarket_target_date(
            now_tp=datetime(2026, 12, 31, 4, 32, tzinfo=TAIPEI_TZ),
            check_fn=fake_check,
        )
        == "2026-12-30"
    )
    # Delayed run on Mon Dec 28 01:15 TST rolls back past weekend & Dec 25 holiday -> 2026-12-24
    assert (
        resolve_postmarket_target_date(
            now_tp=datetime(2026, 12, 28, 1, 15, tzinfo=TAIPEI_TZ),
            check_fn=fake_check,
        )
        == "2026-12-24"
    )
    # Normal postmarket at 17:41 TST stays on today
    assert (
        resolve_postmarket_target_date(
            now_tp=datetime(2026, 12, 31, 17, 41, tzinfo=TAIPEI_TZ),
            check_fn=fake_check,
        )
        == "2026-12-31"
    )
    # Explicit date always takes precedence
    assert (
        resolve_postmarket_target_date(
            now_tp=datetime(2026, 12, 31, 4, 32, tzinfo=TAIPEI_TZ),
            explicit_date="2026-12-29",
            check_fn=fake_check,
        )
        == "2026-12-29"
    )


def test_main_aborts_on_stale_date_and_alerts_telegram_without_archiving(
    monkeypatch,
    tmp_path: Path,
) -> None:
    reports_dir = tmp_path / "reports"
    scratch_dir = tmp_path / ".tmp"
    monkeypatch.setattr(main_mod, "REPORTS_DIR", reports_dir)
    monkeypatch.setattr(main_mod, "SCRATCH_DIR", scratch_dir)
    monkeypatch.setattr(main_mod, "check_twse_trading_day", lambda d: {"is_trading_day": True})
    monkeypatch.setattr(
        main_mod,
        "load_today_premarket_brief",
        lambda settings, target_date: {"found": False, "date": target_date, "watchlist": {}},
    )
    monkeypatch.setattr(
        main_mod,
        "read_simulation_ledger_readonly",
        lambda settings: {"status": "未設定"},
    )
    monkeypatch.setattr(
        main_mod,
        "collect_all_postmarket_facts",
        lambda target_date, wl_codes: {
            "target_date": target_date,
            "is_stale_date": True,
            "stale_sources": ["twse_fmtqik", "twse_mi_index"],
            "_market_snapshot": {},
        },
    )

    alerts: list[dict[str, Any]] = []
    monkeypatch.setattr(
        main_mod,
        "send_telegram_error_alert",
        lambda **kwargs: alerts.append(kwargs) or {"sent": True, "message_id": 99},
    )
    monkeypatch.setattr(sys, "argv", ["src.main", "--date", "2026-12-31"])

    rc = main_mod.main()
    assert rc == 1
    assert not (reports_dir / "2026-12-31").exists()
    assert len(alerts) == 1
    assert alerts[0]["target_date"] == "2026-12-31"
    assert "is_stale_date=true" in alerts[0]["reason"]


def test_main_sends_telegram_alert_on_gemini_outage_and_respects_force_bypass(
    monkeypatch,
    tmp_path: Path,
) -> None:
    reports_dir = tmp_path / "reports"
    scratch_dir = tmp_path / ".tmp"
    monkeypatch.setattr(main_mod, "REPORTS_DIR", reports_dir)
    monkeypatch.setattr(main_mod, "SCRATCH_DIR", scratch_dir)
    monkeypatch.setattr(main_mod, "check_twse_trading_day", lambda d: {"is_trading_day": True})
    monkeypatch.setattr(
        main_mod,
        "load_today_premarket_brief",
        lambda settings, target_date: {"found": False, "date": target_date, "watchlist": {}},
    )
    monkeypatch.setattr(
        main_mod,
        "read_simulation_ledger_readonly",
        lambda settings: {"status": "未設定"},
    )
    monkeypatch.setattr(
        main_mod,
        "collect_all_postmarket_facts",
        lambda target_date, wl_codes: {
            "target_date": target_date,
            "is_stale_date": True,
            "stale_sources": ["twse_fmtqik"],
            "_market_snapshot": {},
        },
    )
    monkeypatch.setattr(
        main_mod,
        "generate_postmarket_review",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("HTTP 503 UNAVAILABLE")),
    )

    alerts: list[dict[str, Any]] = []
    monkeypatch.setattr(
        main_mod,
        "send_telegram_error_alert",
        lambda **kwargs: alerts.append(kwargs) or {"sent": True, "message_id": 100},
    )
    # --force bypasses stale-date gate and reaches Gemini stage, which raises 503 -> alerts Telegram
    monkeypatch.setattr(sys, "argv", ["src.main", "--date", "2026-12-30", "--force"])

    rc = main_mod.main()
    assert rc == 1
    assert len(alerts) == 1
    assert "503" in alerts[0]["reason"]
    assert "Gemini" in alerts[0]["stage"]


def test_send_telegram_error_alert_and_reviewer_timeout(monkeypatch) -> None:
    from dataclasses import replace
    from src.ai import reviewer as reviewer_mod
    from src.config import load_settings
    from src.notifiers import telegram as tg_mod

    assert reviewer_mod.GEMINI_HTTP_TIMEOUT_SECONDS == 120

    base_settings = load_settings()
    empty_settings = replace(base_settings, telegram_bot_token="", telegram_chat_id="")
    skipped = tg_mod.send_telegram_error_alert(empty_settings, "2026-12-31", "stage", "boom")
    assert skipped["sent"] is False

    posted: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        tg_mod,
        "_post_json",
        lambda url, payload: posted.append((url, payload)) or {"ok": True, "result": {"message_id": 77}},
    )
    ok_settings = replace(base_settings, telegram_bot_token="tok", telegram_chat_id="chat123")
    res = tg_mod.send_telegram_error_alert(
        ok_settings,
        target_date="2026-12-31",
        stage="[3/6] Gemini",
        reason="HTTP 503",
        run_url="https://github.com/jaykao1115/twse-postmarket-brief/actions/runs/1",
    )
    assert res == {"sent": True, "message_id": 77}
    assert len(posted) == 1
    assert "2026-12-31" in posted[0][1]["text"]
    assert "HTTP 503" in posted[0][1]["text"]


def test_postmarket_workflows_yaml_contracts_and_poisoned_report_cleaned() -> None:
    import subprocess

    repo_root = Path(__file__).resolve().parent.parent
    assert not (repo_root / "reports" / "2026-12-31").exists()

    def load_yaml(path: Path) -> dict[str, Any]:
        proc = subprocess.run(
            [
                "ruby",
                "-ryaml",
                "-rjson",
                "-e",
                "puts JSON.generate(YAML.safe_load(File.read(ARGV[0]), aliases: true))",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return json.loads(proc.stdout)

    daily_path = repo_root / ".github" / "workflows" / "daily-postmarket.yml"
    daily = load_yaml(daily_path)
    daily_on = daily.get("on") or daily.get(True) or daily.get("true")
    assert [s["cron"] for s in daily_on["schedule"]] == ["47 9 * * 1-5"]
    assert "skip_if_exists" in daily_on["workflow_dispatch"]["inputs"]
    assert daily["concurrency"] == {"group": "postmarket-review-main", "cancel-in-progress": False}
    daily_text = daily_path.read_text(encoding="utf-8")
    assert "is_stale_date" in daily_text
    assert "--resolve-postmarket-date" in daily_text
    assert "git pull --rebase --autostash origin main" in daily_text

    weekly_path = repo_root / ".github" / "workflows" / "weekly-review.yml"
    weekly = load_yaml(weekly_path)
    weekly_on = weekly.get("on") or weekly.get(True) or weekly.get("true")
    assert [s["cron"] for s in weekly_on["schedule"]] == ["41 21 * * 5"]
    assert "skip_if_exists" in weekly_on["workflow_dispatch"]["inputs"]
    assert "mode" in weekly_on["workflow_dispatch"]["inputs"]
    assert weekly["concurrency"] == {"group": "weekly-review-main", "cancel-in-progress": False}
    assert "git pull --rebase --autostash origin main" in weekly_path.read_text(encoding="utf-8")


