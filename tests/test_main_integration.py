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

