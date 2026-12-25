"""台股盤後分析簡報檢討主控流程（twse-postmarket-brief）。"""

from __future__ import annotations

import argparse
import json
import shutil
import sys

from src.ai.reviewer import build_verification_sample, generate_postmarket_review
from src.collectors.chip_panel import build_chip_history_panel
from src.collectors.premarket_loader import load_today_premarket_brief
from src.collectors.sheets_readonly import read_simulation_ledger_readonly
from src.collectors.trading_calendar import check_twse_trading_day
from src.collectors.twse_close import collect_all_postmarket_facts
from src.config import REPORTS_DIR, SCRATCH_DIR, load_settings, output_filenames, taipei_now
from src.notifiers.gdrive import upload_to_gdrive
from src.notifiers.telegram import send_telegram_review
from src.pdf.renderer import render_mobile_pdf
from src.pdf.verifier import verify_mobile_pdf
from src.quant.auditor import audit_premarket_watchlist, generate_next_day_candidates


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="台股盤後簡報檢討自動化產製與推播")
    parser.add_argument(
        "--date",
        default=taipei_now().strftime("%Y-%m-%d"),
        help="目標交易日（YYYY-MM-DD，預設為台北今日）",
    )
    parser.add_argument(
        "--sample",
        action="store_true",
        help="使用本地驗證範本測試渲染、PDF 機械與視覺檢查（不呼叫 Gemini API）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="僅產出與驗證檔案，不推播 Telegram 與備份 Google Drive",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="強制執行（略過台股開盤日檢核）",
    )
    return parser.parse_args()


def _extract_watchlist_codes(premarket: dict) -> set[str]:
    if not isinstance(premarket, dict):
        return set()
    wl = premarket.get("watchlist")
    if not isinstance(wl, dict):
        wl = premarket
    codes: set[str] = set()
    for key in ("swing", "daytrade", "broker", "dedup_codes"):
        bucket = wl.get(key)
        if isinstance(bucket, dict):
            bucket = (
                bucket.get("candidates")
                or bucket.get("items")
                or bucket.get("stocks")
                or bucket.get("picks")
                or bucket.get("codes")
                or []
            )
        if not isinstance(bucket, list):
            continue
        for c in bucket:
            raw = (c.get("code") or c.get("stock_id")) if isinstance(c, dict) else c
            s = str(raw or "").strip()
            if s.isdigit() and len(s) == 4:
                codes.add(s)
    return codes


def main() -> int:
    args = parse_args()
    target_date: str = args.date

    if not args.force and not args.sample:
        trading_day = check_twse_trading_day(target_date)
        if not trading_day.get("is_trading_day", True):
            print(
                f"[SKIP] {target_date} 台股未開盤（{trading_day.get('reason', '休市')}，"
                f"來源：{trading_day.get('source', 'unknown')}），略過本日盤後檢討排程。"
            )
            return 0

    settings = load_settings()
    names = output_filenames(target_date)

    scratch_dir = SCRATCH_DIR / target_date
    if scratch_dir.exists():
        shutil.rmtree(scratch_dir)
    scratch_dir.mkdir(parents=True, exist_ok=True)

    print(f"[1/6] 調閱今日盤前簡報 & 嚴格唯讀查閱共用模擬交易表單 ({target_date})...")
    premarket = load_today_premarket_brief(settings, target_date)
    ledger = read_simulation_ledger_readonly(settings)
    wl_codes = _extract_watchlist_codes(premarket)

    print(f"[2/6] 蒐集 TWSE／TPEx 官方收盤資料（對照觀察股 {len(wl_codes)} 檔）...")
    if args.sample:
        close_facts = {
            "target_date": target_date,
            "collected_at_taipei": taipei_now().strftime("%Y-%m-%d %H:%M:%S Asia/Taipei"),
            "is_stale_date": False,
            "stale_sources": [],
            "mode": "sample_offline",
        }
        market_snapshot: dict = {}
    else:
        close_facts = collect_all_postmarket_facts(target_date, wl_codes)
        market_snapshot = close_facts.pop("_market_snapshot", {})

    audit_metrics = audit_premarket_watchlist(
        target_date=target_date,
        premarket=premarket,
        close_facts=close_facts,
        market_snapshot=market_snapshot,
    )
    history_panel = None
    if not args.sample:
        built_panel = build_chip_history_panel(
            as_of_date=target_date,
            mode="postmarket",
            reports_dir=REPORTS_DIR,
            current_snapshot=market_snapshot,
        )
        if built_panel.get("stocks"):
            history_panel = built_panel

    next_day_candidates = generate_next_day_candidates(
        target_date=target_date,
        close_facts=close_facts,
        market_snapshot=market_snapshot,
        history_panel=history_panel,
    )

    print("[3/6] 執行盤後逐項檢討與紅隊反向自檢...")
    if args.sample:
        review = build_verification_sample(
            target_date,
            premarket,
            close_facts,
            ledger,
            audit_metrics=audit_metrics,
            next_day_candidates=next_day_candidates,
        )
    else:
        review = generate_postmarket_review(
            settings,
            target_date,
            premarket,
            close_facts,
            ledger,
            audit_metrics=audit_metrics,
            next_day_candidates=next_day_candidates,
        )

    print("[4/6] 於暫存區渲染單頁直式 9:16 手機版 PDF 並執行嚴格驗證...")
    scratch_pdf = scratch_dir / names["pdf"]
    scratch_png = scratch_dir / f"preview_{target_date}.png"
    mobile_card = review["mobile_card"]
    mobile_card["date"] = target_date
    render_info = render_mobile_pdf(mobile_card, scratch_pdf, scratch_png)
    verify_info = verify_mobile_pdf(
        pdf_path=scratch_pdf,
        preview_png=scratch_png,
        target_date=target_date,
        expected_title=mobile_card.get("title", "台股盤後簡報檢討"),
        dom_overflow_px=render_info["dom_overflow_px"],
    )
    print("PDF 驗證結果:", json.dumps(verify_info, ensure_ascii=False))
    if not verify_info["passed"]:
        print("❌ PDF 驗證未通過，中止交付：", verify_info["errors"], file=sys.stderr)
        return 1

    print("[5/6] 寫入最終唯一交付檔...")
    out_dir = REPORTS_DIR / target_date
    out_dir.mkdir(parents=True, exist_ok=True)
    final_md = out_dir / names["markdown"]
    final_pdf = out_dir / names["pdf"]
    final_facts = out_dir / names["close_facts_json"]
    final_audit = out_dir / names["audit_metrics_json"]
    final_candidates = out_dir / names["candidates_json"]

    final_md.write_text(review["markdown_report"], encoding="utf-8")
    shutil.copy2(scratch_pdf, final_pdf)
    final_facts.write_text(
        json.dumps(close_facts, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    final_audit.write_text(
        json.dumps(audit_metrics, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    final_candidates.write_text(
        json.dumps(next_day_candidates, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    (REPORTS_DIR / "latest.json").write_text(
        json.dumps(
            {
                "date": target_date,
                "markdown": f"{target_date}/{names['markdown']}",
                "pdf": f"{target_date}/{names['pdf']}",
                "audit_metrics": f"{target_date}/{names['audit_metrics_json']}",
                "candidates": f"{target_date}/{names['candidates_json']}",
                "verified": verify_info,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print("[6/6] 推播通知與雲端備份...")
    if args.dry_run:
        print("DRY-RUN 模式：已略過 Telegram 推播與 Google Drive 備份。")
    else:
        gdrive_res = upload_to_gdrive(settings, [final_md, final_pdf])
        print("Google Drive 備份狀態:", json.dumps(gdrive_res, ensure_ascii=False))

        tg_res = send_telegram_review(
            settings=settings,
            summary_text=review.get("telegram_summary", f"台股盤後簡報檢討 {target_date}"),
            pdf_path=final_pdf,
            caption=f"📱 台股盤後檢討（{target_date}）單頁直式 9:16 手機版 PDF",
        )
        print("Telegram 推播狀態:", json.dumps(tg_res, ensure_ascii=False))

    print(
        f"✅ 盤後檢討交付完成：\n"
        f"  - {final_md}\n"
        f"  - {final_pdf}\n"
        f"  - {final_audit}\n"
        f"  - {final_candidates}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
