"""選填：備份最終盤後檢討 Markdown 與手機版 PDF 至 Google 雲端硬碟。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.config import Settings


def upload_to_gdrive(settings: Settings, files: list[Path]) -> dict[str, Any]:
    if not settings.gdrive_folder_id or not settings.google_service_account_json:
        return {"uploaded": False, "reason": "未設定 GDRIVE_FOLDER_ID 或 GOOGLE_SERVICE_ACCOUNT_JSON，略過雲端備份"}

    try:
        from google.oauth2.service_account import Credentials
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload

        creds = Credentials.from_service_account_info(
            json.loads(settings.google_service_account_json),
            scopes=["https://www.googleapis.com/auth/drive.file"],
        )
        drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        uploaded_ids = []
        for path in files:
            if not path.exists():
                continue
            mime = "application/pdf" if path.suffix.lower() == ".pdf" else "text/markdown"
            media = MediaFileUpload(str(path), mimetype=mime, resumable=False)
            meta = {"name": path.name, "parents": [settings.gdrive_folder_id]}
            created = drive.files().create(body=meta, media_body=media, fields="id,name").execute()
            uploaded_ids.append(created)
        return {"uploaded": True, "files": uploaded_ids}
    except Exception as exc:
        return {"uploaded": False, "reason": f"Google Drive 備份失敗：{exc}"}
