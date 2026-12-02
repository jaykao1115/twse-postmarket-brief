"""將盤後檢討重點渲染為單頁直式 9:16（450×800px）手機版 PDF 與目視檢查 PNG。"""

from __future__ import annotations

import html
import shutil
from pathlib import Path
from typing import Any

PDF_WIDTH_PX = 450
PDF_HEIGHT_PX = 800


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val))


def _tone_color(tone: str) -> str:
    t = str(tone or "").lower()
    if t in {"up", "red"}:
        return "#f87171"
    if t in {"down", "green"}:
        return "#4ade80"
    return "#93c5fd"


def _verdict_style(verdict: str) -> str:
    v = str(verdict or "")
    if any(k in v for k in ("收盤站穩", "符合", "盤中突破")):
        return "background:rgba(239,68,68,0.16);color:#fca5a5;border:1px solid rgba(239,68,68,0.4);"
    if any(k in v for k in ("部分", "觸及", "觸發未守")):
        return "background:rgba(245,158,11,0.16);color:#fcd34d;border:1px solid rgba(245,158,11,0.4);"
    if any(k in v for k in ("失效", "不符合")):
        return "background:rgba(34,197,94,0.16);color:#86efac;border:1px solid rgba(34,197,94,0.4);"
    return "background:rgba(148,163,184,0.15);color:#cbd5e1;border:1px solid rgba(148,163,184,0.35);"


def build_postmarket_mobile_html(card: dict[str, Any], compact_level: int = 0) -> str:
    date_str = _esc(card.get("date", ""))
    title = _esc(card.get("title", "台股盤後簡報檢討"))
    three_layer = _esc(card.get("three_layer_summary", ""))
    main_dev = _esc(card.get("main_deviation", ""))
    sources_note = _esc(card.get("sources_note", "內容僅供研究參考，投資人應自行評估風險"))

    kpis = (card.get("market_kpis") or [])[:4]
    scores = (card.get("prediction_scores") or [])[:2]
    cats = (card.get("three_catalysts_audit") or [])[:3]
    swing_5 = (card.get("swing_5_audit") or [])[:5]
    dt_5 = (card.get("daytrade_5_audit") or [])[:5]
    adjs = (card.get("next_day_adjustments") or [])[:3]

    pad_y = max(7, 11 - compact_level * 2)
    gap_y = max(5, 8 - compact_level)
    body_fs = "10.4px" if compact_level == 0 else "9.9px"

    kpi_html = "".join(
        f"""<div class="kpi-box">
          <div class="kpi-lbl">{_esc(k.get('label', ''))}</div>
          <div class="kpi-val" style="color:{_tone_color(k.get('tone', 'flat'))}">{_esc(k.get('value', '--'))}</div>
        </div>"""
        for k in kpis
    )

    score_html = "".join(
        f"""<div class="score-pill">
          <span class="score-k">{_esc(s.get('item', ''))}</span>
          <span class="verdict-chip" style="{_verdict_style(s.get('result', ''))}">{_esc(s.get('result', '--'))}</span>
        </div>"""
        for s in scores
    )

    cat_html = "".join(
        f"""<div class="cat-item">
          <span class="cat-tag">{_esc(c.get('tag', '催化'))}</span>
          <span class="verdict-chip" style="{_verdict_style(c.get('verdict', ''))}">{_esc(c.get('verdict', ''))}</span>
          <span class="cat-text">{_esc(c.get('text', ''))}</span>
        </div>"""
        for c in cats
    )

    def _render_stock_col(rows: list[dict[str, Any]], code_cls: str) -> str:
        return "".join(
            f"""<div class="stk-row">
              <span class="stk-code {code_cls}">{_esc(r.get('code', '----'))}</span>
              <span class="stk-name">{_esc(r.get('name', ''))}</span>
              <span class="stk-chg">{_esc(r.get('chg', '--'))}</span>
              <span class="verdict-chip" style="{_verdict_style(r.get('verdict', ''))}">{_esc(r.get('verdict', '--'))}</span>
            </div>"""
            for r in rows
        )

    adj_html = "".join(f"<li>{_esc(a)}</li>" for a in adjs)

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="UTF-8" />
<style>
  @page {{
    size: {PDF_WIDTH_PX}px {PDF_HEIGHT_PX}px;
    margin: 0;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: {PDF_WIDTH_PX}px;
    height: {PDF_HEIGHT_PX}px;
    overflow: hidden;
    background: #0b101b;
    color: #e5e7eb;
    font-family: "Noto Sans CJK TC", "Noto Sans TC", "PingFang TC", "Microsoft JhengHei", sans-serif;
    font-size: {body_fs};
    line-height: 1.35;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }}
  .page {{
    width: {PDF_WIDTH_PX}px;
    height: {PDF_HEIGHT_PX}px;
    padding: {pad_y}px 14px {pad_y}px 14px;
    display: flex;
    flex-direction: column;
    gap: {gap_y}px;
    background: radial-gradient(circle at top left, rgba(245,158,11,0.12), transparent 44%), #0b101b;
  }}
  .header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    border-bottom: 1px solid #1e293b;
    padding-bottom: 7px;
  }}
  .brand-kicker {{
    font-size: 9px;
    letter-spacing: 0.08em;
    color: #fbbf24;
    font-weight: 700;
    text-transform: uppercase;
  }}
  .main-title {{
    font-size: 17px;
    font-weight: 700;
    color: #ffffff;
    margin-top: 1px;
  }}
  .date-pill {{
    font-size: 10.5px;
    font-weight: 700;
    color: #f8fafc;
    background: #172033;
    border: 1px solid #334155;
    padding: 3px 8px;
    border-radius: 6px;
  }}
  .card {{
    background: #111827;
    border: 1px solid #1f2937;
    border-radius: 8px;
    padding: 7px 9px;
  }}
  .sec-title {{
    font-size: 10.2px;
    font-weight: 700;
    color: #fcd34d;
    margin-bottom: 4px;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }}
  .three-layer {{
    color: #f8fafc;
    font-size: 10.3px;
    font-weight: 500;
  }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 5px;
    margin-top: 5px;
  }}
  .kpi-box {{
    background: #0b101b;
    border: 1px solid #1e293b;
    border-radius: 6px;
    padding: 4px 5px;
    text-align: center;
  }}
  .kpi-lbl {{ font-size: 8.6px; color: #94a3b8; }}
  .kpi-val {{ font-size: 9.8px; font-weight: 700; margin-top: 1px; }}
  .score-grid {{
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 6px;
  }}
  .score-pill {{
    background: #0b101b;
    border: 1px solid #1e293b;
    border-radius: 6px;
    padding: 5px 7px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 4px;
  }}
  .score-k {{ font-size: 9.5px; color: #cbd5e1; font-weight: 600; }}
  .verdict-chip {{
    font-size: 8.4px;
    font-weight: 700;
    padding: 1px 5px;
    border-radius: 4px;
    white-space: nowrap;
    flex-shrink: 0;
  }}
  .cat-list {{ display: flex; flex-direction: column; gap: 3.5px; }}
  .cat-item {{ display: flex; align-items: baseline; gap: 5px; }}
  .cat-tag {{
    font-size: 8.8px;
    font-weight: 700;
    color: #7dd3fc;
    background: rgba(56,189,248,0.14);
    border: 1px solid rgba(56,189,248,0.35);
    border-radius: 4px;
    padding: 0 4px;
    flex-shrink: 0;
  }}
  .cat-text {{ color: #e2e8f0; flex: 1; }}
  .stk-list {{ display: flex; flex-direction: column; gap: 3px; }}
  .stk-row {{
    display: flex;
    align-items: center;
    gap: 5px;
    font-size: 9.6px;
    border-bottom: 1px dashed rgba(51,65,85,0.45);
    padding-bottom: 2px;
  }}
  .stk-row:last-child {{ border-bottom: none; padding-bottom: 0; }}
  .stk-code {{ font-weight: 700; width: 34px; flex-shrink: 0; }}
  .sw-code {{ color: #38bdf8; }}
  .dt-code {{ color: #fbbf24; }}
  .stk-name {{ color: #f8fafc; font-weight: 600; flex: 1; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .stk-chg {{ color: #cbd5e1; width: 46px; text-align: right; flex-shrink: 0; font-size: 9.2px; }}
  .dev-card {{
    background: rgba(127,29,29,0.2);
    border: 1px solid rgba(239,68,68,0.38);
    border-radius: 8px;
    padding: 6px 9px;
  }}
  .dev-title {{ font-size: 9.8px; font-weight: 700; color: #fca5a5; margin-bottom: 2px; }}
  .adj-list {{ padding-left: 14px; font-size: 9.6px; color: #e2e8f0; }}
  .adj-list li {{ margin-bottom: 2px; }}
  .footer {{
    margin-top: auto;
    border-top: 1px solid #1e293b;
    padding-top: 4px;
    font-size: 8.3px;
    color: #94a3b8;
    text-align: center;
  }}
</style>
</head>
<body>
  <div class="page" id="pdfPageRoot">
    <header class="header">
      <div>
        <div class="brand-kicker">TWSE POST-MARKET REVIEW • 9:16 MOBILE</div>
        <h1 class="main-title">{title}</h1>
      </div>
      <div class="date-pill">{date_str}</div>
    </header>

    <section class="card">
      <div class="sec-title"><span>大盤三層收盤結論</span><span style="font-size:8.4px;color:#94a3b8;">指數＋廣度＋類股</span></div>
      <div class="three-layer">{three_layer}</div>
      <div class="kpi-grid">{kpi_html}</div>
    </section>

    <section class="card">
      <div class="sec-title"><span>開盤／收盤預測評分</span></div>
      <div class="score-grid">{score_html}</div>
    </section>

    <section class="card">
      <div class="sec-title"><span>三大催化劑檢核</span></div>
      <div class="cat-list">{cat_html}</div>
    </section>

    <section class="card">
      <div class="sec-title"><span>波段 5 檔命中摘要</span><span style="font-size:8.3px;color:#94a3b8;">統一關卡評分口徑</span></div>
      <div class="stk-list">{_render_stock_col(swing_5, 'sw-code')}</div>
    </section>

    <section class="card">
      <div class="sec-title"><span>當沖 5 檔命中摘要</span><span style="font-size:8.3px;color:#94a3b8;">官方 OHLC 檢核</span></div>
      <div class="stk-list">{_render_stock_col(dt_5, 'dt-code')}</div>
    </section>

    <section class="dev-card">
      <div class="dev-title">主要偏差與檢討重點</div>
      <div style="font-size:9.6px;color:#fee2e2;">{main_dev}</div>
    </section>

    <section class="card">
      <div class="sec-title"><span>次日盤前修正建議（3 項）</span></div>
      <ol class="adj-list">{adj_html}</ol>
    </section>

    <footer class="footer">{sources_note}</footer>
  </div>
</body>
</html>"""


def _resolve_chrome_executable() -> str | None:
    for candidate in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def render_mobile_pdf(
    card: dict[str, Any],
    output_pdf: Path,
    preview_png: Path,
) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    preview_png.parent.mkdir(parents=True, exist_ok=True)
    chrome_path = _resolve_chrome_executable()

    with sync_playwright() as p:
        launch_kwargs: dict[str, Any] = {"args": ["--no-sandbox", "--disable-gpu"]}
        if chrome_path:
            launch_kwargs["executable_path"] = chrome_path
        browser = p.chromium.launch(**launch_kwargs)
        try:
            page = browser.new_page(
                viewport={"width": PDF_WIDTH_PX, "height": PDF_HEIGHT_PX},
                device_scale_factor=2,
            )
            overflow_px = 0
            used_compact = 0
            for compact in (0, 1, 2):
                used_compact = compact
                page.set_content(build_postmarket_mobile_html(card, compact_level=compact), wait_until="load")
                metrics = page.evaluate(
                    """() => {
                      const el = document.getElementById('pdfPageRoot');
                      return { scrollHeight: el.scrollHeight, clientHeight: el.clientHeight };
                    }"""
                )
                overflow_px = max(0, int(metrics["scrollHeight"]) - int(metrics["clientHeight"]))
                if overflow_px == 0:
                    break

            page.screenshot(path=str(preview_png), full_page=False)
            page.pdf(
                path=str(output_pdf),
                width=f"{PDF_WIDTH_PX}px",
                height=f"{PDF_HEIGHT_PX}px",
                print_background=True,
                margin={"top": "0px", "right": "0px", "bottom": "0px", "left": "0px"},
                page_ranges="1",
            )
        finally:
            browser.close()

    return {
        "pdf_path": str(output_pdf),
        "preview_png_path": str(preview_png),
        "compact_level": used_compact,
        "dom_overflow_px": overflow_px,
    }
