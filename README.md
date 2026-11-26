# 台股盤後分析簡報檢討（twse-postmarket-brief）

每日週一至週五 **18:00（台灣時間 UTC+8）** 透過 GitHub Actions 自動執行，對照當日盤前簡報、嚴格唯讀查閱模擬交易共用表單，並結合 TWSE／TPEx 官方收盤資料與 5／20 日均量基準，產出：
1. 完整檢討報告：`reports/YYYY-MM-DD/台股盤後檢討_YYYY-MM-DD.md`
2. 單頁直式 9:16 手機版 PDF：`reports/YYYY-MM-DD/台股盤後檢討_YYYY-MM-DD_手機版.pdf`（經機械檢查、文字層檢查與轉圖目視尺寸檢查）
3. **Telegram 自動推播**：發送盤後檢討摘要並夾帶 9:16 手機版 PDF。

## 排程時間
- GitHub Actions Cron：`0 10 * * 1-5`（UTC 10:00 = **台灣時間 18:00**，週一至週五）
- 亦支援於 GitHub Actions 頁面手動點擊 **Run workflow** 立即執行。

## GitHub Secrets & Variables 設定

### Secrets（必填）
| 名稱 | 說明 |
| --- | --- |
| `GEMINI_API_KEY` | Google Gemini API 金鑰 |
| `TELEGRAM_BOT_TOKEN` | Telegram Bot Token |
| `TELEGRAM_CHAT_ID` | 接收檢討簡報的 Telegram Chat ID |

### Secrets（選填）
| 名稱 | 說明 |
| --- | --- |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Google Service Account 金鑰 JSON（本專案僅申請 `spreadsheets.readonly` 權限，絕不覆寫帳本） |
| `GDRIVE_FOLDER_ID` | 自動備份 Markdown 與 PDF 的 Google Drive 資料夾 ID |

### Variables（選填）
| 名稱 | 預設值 | 說明 |
| --- | --- | --- |
| `GEMINI_MODEL` | `gemini-2.5-pro` | 使用之 Gemini 模型名稱 |
| `PREMARKET_ARCHIVE_BASE_URL` | *(空)* | 指向盤前簡報專案的 Raw URL（如 `https://raw.githubusercontent.com/<帳號>/twse-premarket-brief/main/reports`），自動調閱今日盤前預測與觀察股名單 |

## 本機快速測試
```bash
pip install -r requirements.txt
playwright install chromium

python3 -m src.main --sample --dry-run
```

> 內容僅供研究參考，投資人應自行評估風險
