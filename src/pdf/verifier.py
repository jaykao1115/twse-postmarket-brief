"""單頁直式 9:16 手機版 PDF 機械檢查、文字層檢查與轉圖目視驗證。"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image


def _inspect_pdf_mechanical(pdf_path: Path) -> dict[str, Any]:
    page_count = 0
    width_pt = 0.0
    height_pt = 0.0
    extracted_text = ""

    try:
        from pypdf import PdfReader

        reader = PdfReader(str(pdf_path))
        page_count = len(reader.pages)
        if page_count > 0:
            box = reader.pages[0].mediabox
            width_pt = float(box.width)
            height_pt = float(box.height)
            extracted_text = "\n".join((p.extract_text() or "") for p in reader.pages)
    except ImportError:
        raw = pdf_path.read_bytes()
        pages = re.findall(rb"/Type\s*/Page\b(?!s)", raw)
        page_count = len(pages)
        mb = re.search(rb"/MediaBox\s*\[\s*([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*\]", raw)
        if mb:
            width_pt = float(mb.group(3)) - float(mb.group(1))
            height_pt = float(mb.group(4)) - float(mb.group(2))
        try:
            res = subprocess.run(
                ["pdftotext", str(pdf_path), "-"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            if res.returncode == 0:
                extracted_text = res.stdout
        except FileNotFoundError:
            extracted_text = ""

    return {
        "page_count": page_count,
        "width_pt": round(width_pt, 2),
        "height_pt": round(height_pt, 2),
        "text": extracted_text,
    }


def verify_mobile_pdf(
    pdf_path: Path,
    preview_png: Path,
    target_date: str,
    expected_title: str,
    dom_overflow_px: int = 0,
) -> dict[str, Any]:
    errors: list[str] = []

    if not pdf_path.exists() or pdf_path.stat().st_size <= 0:
        return {"passed": False, "errors": ["PDF 檔案不存在或大小為 0"]}

    mech = _inspect_pdf_mechanical(pdf_path)
    page_count = mech["page_count"]
    w = mech["width_pt"]
    h = mech["height_pt"]
    text = mech["text"]

    if page_count != 1:
        errors.append(f"頁數必須恰為 1 頁，實際為 {page_count} 頁")

    if w <= 0 or h <= 0:
        errors.append("無法讀取 PDF MediaBox 尺寸")
    else:
        ratio = w / h
        if not (h > w and abs(ratio - (9.0 / 16.0)) <= 0.02):
            errors.append(f"版面比例非直式 9:16（實際 {w}x{h} pt）")

    if dom_overflow_px > 0:
        errors.append(f"HTML 版面垂直溢出 {dom_overflow_px}px")

    text_checked = False
    if text.strip():
        text_checked = True
        if text.count(expected_title) != 1:
            errors.append(f"主標題「{expected_title}」於文字層應出現 1 次，實際 {text.count(expected_title)} 次")
        if text.count(target_date) < 1:
            errors.append(f"文字層缺少今日日期標頭 {target_date}")
        other_dates = [d for d in set(re.findall(r"\b20\d{2}-\d{2}-\d{2}\b", text)) if d != target_date]
        if other_dates:
            errors.append(f"文字層偵測到非今日殘留日期：{', '.join(sorted(other_dates))}")

    png_info: dict[str, Any] = {}
    if not preview_png.exists() or preview_png.stat().st_size <= 0:
        errors.append("缺少轉圖目視檢查 PNG")
    else:
        with Image.open(preview_png) as img:
            pw, ph = img.size
            png_info = {"width_px": pw, "height_px": ph}
            if not (ph > pw and abs((pw / ph) - (9.0 / 16.0)) <= 0.02):
                errors.append(f"預覽圖比例非直式 9:16（實際 {pw}x{ph}）")

    return {
        "passed": len(errors) == 0,
        "file_size_bytes": pdf_path.stat().st_size,
        "page_count": page_count,
        "dimensions_pt": f"{w}x{h}",
        "dom_overflow_px": dom_overflow_px,
        "text_layer_checked": text_checked,
        "preview_png": png_info,
        "errors": errors,
    }
