"""Telegram Bot API 推播（純標準函式庫實作，支援文字摘要與 PDF 附件上傳）。"""

from __future__ import annotations

import json
import mimetypes
import ssl
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from src.config import Settings


def _post_json(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post_multipart_file(
    url: str,
    fields: dict[str, str],
    file_field: str,
    file_path: Path,
) -> dict[str, Any]:
    boundary = f"----AntigravityBoundary{uuid.uuid4().hex}"
    body = bytearray()

    for key, val in fields.items():
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        body.extend(str(val).encode("utf-8"))
        body.extend(b"\r\n")

    mime_type = mimetypes.guess_type(file_path.name)[0] or "application/pdf"
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'.encode(
            "utf-8"
        )
    )
    body.extend(f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"))
    body.extend(file_path.read_bytes())
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))

    req = urllib.request.Request(
        url,
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_telegram_review(
    settings: Settings,
    summary_text: str,
    pdf_path: Path,
    caption: str,
) -> dict[str, Any]:
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return {"sent": False, "reason": "未設定 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID，略過推播"}

    base = f"https://api.telegram.org/bot{settings.telegram_bot_token}"
    try:
        msg_res = _post_json(
            f"{base}/sendMessage",
            {
                "chat_id": settings.telegram_chat_id,
                "text": summary_text[:4000],
                "disable_web_page_preview": True,
            },
        )
        doc_res = _post_multipart_file(
            f"{base}/sendDocument",
            fields={"chat_id": settings.telegram_chat_id, "caption": caption[:1000]},
            file_field="document",
            file_path=pdf_path,
        )
        return {
            "sent": bool(msg_res.get("ok")) and bool(doc_res.get("ok")),
            "message_id": msg_res.get("result", {}).get("message_id"),
            "document_message_id": doc_res.get("result", {}).get("message_id"),
        }
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        return {"sent": False, "reason": f"Telegram HTTP {exc.code}: {err[:300]}"}
    except Exception as exc:
        return {"sent": False, "reason": str(exc)}


def send_telegram_error_alert(
    settings: Settings,
    target_date: str,
    stage: str,
    reason: str,
    run_url: str = "",
) -> dict[str, Any]:
    """當盤後排程失敗或資料過期中止時發送簡短錯誤通知至 Telegram，避免靜默漏發。"""
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return {"sent": False, "reason": "未設定 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID，略過失敗告警"}

    lines = [
        f"⚠️ 台股盤後簡報檢討排程失敗（{target_date}）",
        f"失敗階段：{stage}",
        f"錯誤摘要：{reason.strip()[:800]}",
    ]
    if run_url:
        lines.append(f"執行紀錄：{run_url}")
    lines.append("請檢查 GitHub Actions Log 或手動補跑 workflow_dispatch。")
    alert_text = "\n".join(lines)[:4000]

    base = f"https://api.telegram.org/bot{settings.telegram_bot_token}"
    try:
        msg_res = _post_json(
            f"{base}/sendMessage",
            {
                "chat_id": settings.telegram_chat_id,
                "text": alert_text,
                "disable_web_page_preview": True,
            },
        )
        return {
            "sent": bool(msg_res.get("ok")),
            "message_id": msg_res.get("result", {}).get("message_id"),
        }
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        return {"sent": False, "reason": f"Telegram HTTP {exc.code}: {err[:300]}"}
    except Exception as exc:
        return {"sent": False, "reason": str(exc)}
