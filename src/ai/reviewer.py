"""呼叫 Gemini API 依據原始盤後檢討規範，產出完整 Markdown 與單頁直式 9:16 檢討卡 JSON。"""

from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.request
from typing import Any

from src.config import DISCLAIMER_TEXT, PROMPT_PATH, STANDARD_HIT_LABELS, Settings


def _extract_json_block(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("模型回傳空白文字")

    candidates: list[str] = []

    fence_match = re.match(
        r"^```(?:json)?\s*\n?(.*)\n?\s*```$",
        cleaned,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if fence_match:
        candidates.append(fence_match.group(1).strip())

    # 直接嘗試原文，避免 responseMimeType=application/json 時誤抓 markdown_report 內嵌的 ```json 區塊
    candidates.append(cleaned)

    m = re.search(r"```json\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if m:
        candidates.append(m.group(1).strip())

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        candidates.append(cleaned[start : end + 1].strip())

    last_err: Exception | None = None
    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        # 修正模型於 Markdown 字串內未雙重跳脫的單斜線（例如 \$、\_、\(）
        sanitized = re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", cand)
        attempts = (cand,) if sanitized == cand else (cand, sanitized)
        for attempt_str in attempts:
            try:
                parsed = json.loads(attempt_str, strict=False)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError as exc:
                last_err = exc
                if "Extra data" in str(exc):
                    try:
                        decoder = json.JSONDecoder(strict=False)
                        obj, _ = decoder.raw_decode(attempt_str.lstrip())
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass

    if last_err is not None:
        raise last_err
    raise ValueError("無法從模型回應解析出合法 JSON 物件")


def build_review_prompt(
    target_date: str,
    premarket: dict[str, Any],
    close_facts: dict[str, Any],
    ledger: dict[str, Any],
    audit_metrics: dict[str, Any] | None = None,
    next_day_candidates: dict[str, Any] | None = None,
) -> str:
    base_prompt = PROMPT_PATH.read_text(encoding="utf-8")
    compact_facts = {k: v for k, v in close_facts.items() if not str(k).startswith("_")}
    context = {
        "target_date_taipei": target_date,
        "standard_hit_labels": list(STANDARD_HIT_LABELS),
        "today_premarket_brief": {
            "found": premarket.get("found"),
            "source": premarket.get("source"),
            "notice": premarket.get("notice"),
            "watchlist": premarket.get("watchlist"),
            "markdown_excerpt": (premarket.get("markdown") or "")[:9000],
        },
        "official_closing_facts": compact_facts,
        "deterministic_audit_metrics": audit_metrics,
        "next_day_quant_candidates": next_day_candidates,
        "simulation_ledger_readonly": ledger,
    }

    output_contract = f"""
【自動化系統輸出格式要求】
請嚴格遵守上方完整「台股盤後簡報檢討」規範（含三層大盤描述、五則新聞核對表、統一評分口徑、不得事後美化或假設成交、紅隊檢核摘要與 3–5 項次日修正建議），並遵守以下量化稽核硬性原則：
1. 若 `deterministic_audit_metrics` 已提供，波段與當沖個股之開盤至收盤報酬、命中率與判定標籤須逐字引用該確定性結果，嚴禁自行改寫或主觀給分。
2. 若 `today_premarket_brief.found` 為 `false`，或 `official_closing_facts.is_stale_date` 為 `true`，須明確標示「無法驗證／非當日資料(已回退)」，絕不可將 `tsmc_2330` 充當盤前觀察股或捏造命中率。
3. 若引用 `next_day_quant_candidates.daytrade`，須如實標註為「觀察清單（watchlist_only_no_auto_trade），不建議自動當沖」。
請回傳**單一合法 JSON 物件**（以 ```json ... ``` 包裹）：
{{
  "markdown_report": "完整繁體中文 Markdown 報告（對應 台股盤後檢討_{target_date}.md，文末須含紅隊檢核摘要、3–5 項次日盤前修正建議與「{DISCLAIMER_TEXT}」）",
  "mobile_card": {{
    "date": "{target_date}",
    "title": "台股盤後簡報檢討",
    "three_layer_summary": "大盤三層結論：指數方向＋市場廣度＋主導類股（42字以內）",
    "market_tone": "up | down | flat",
    "market_kpis": [
      {{"label": "加權收盤", "value": "點數/漲跌或無法確認", "tone": "up|down|flat"}},
      {{"label": "成交金額", "value": "億元(比5/20日均量)", "tone": "flat"}},
      {{"label": "三大法人", "value": "買賣超億元或無法確認", "tone": "up|down|flat"}},
      {{"label": "台積電2330", "value": "收盤/漲跌幅或無法確認", "tone": "up|down|flat"}}
    ],
    "prediction_scores": [
      {{"item": "開盤方向預測", "result": "符合 | 部分符合 | 不符合 | 無法驗證", "tone": "ok|warn|miss|flat"}},
      {{"item": "收盤方向預測", "result": "符合 | 部分符合 | 不符合 | 無法驗證", "tone": "ok|warn|miss|flat"}}
    ],
    "three_catalysts_audit": [
      {{"tag": "催化1", "verdict": "符合|部分符合|不符合|待核實", "text": "24字以內檢核摘要"}},
      {{"tag": "催化2", "verdict": "符合|部分符合|不符合|待核實", "text": "24字以內檢核摘要"}},
      {{"tag": "催化3", "verdict": "符合|部分符合|不符合|待核實", "text": "24字以內檢核摘要"}}
    ],
    "swing_5_audit": [
      {{"code": "4碼", "name": "名稱", "chg": "+0.0%", "verdict": "觸及|盤中突破|收盤站穩|觸發未守|失效|無法確認"}}
    ],
    "daytrade_5_audit": [
      {{"code": "4碼", "name": "名稱", "chg": "+0.0%", "verdict": "觸及|盤中突破|收盤站穩|觸發未守|失效|無法確認"}}
    ],
    "main_deviation": "38字以內今日主要偏差／判讀遺漏原因",
    "next_day_adjustments": [
      "30字以內：次日盤前修正建議 1",
      "30字以內：次日盤前修正建議 2",
      "30字以內：次日盤前修正建議 3"
    ],
    "sources_note": "TWSE / TPEx / TAIFEX 官方收盤資料；{DISCLAIMER_TEXT}"
  }},
  "telegram_summary": "給 Telegram 推播的盤後檢討摘要（600字以內，含三層大盤結論、預測評分、波段/當沖命中概況、次日修正重點與免責聲明）"
}}
"""
    return (
        f"{base_prompt}\n\n"
        f"=== 今日 ({target_date}) 官方收盤數據、今日盤前簡報與共用帳本唯讀資料 (JSON) ===\n"
        f"{json.dumps(context, ensure_ascii=False, indent=2)}\n\n"
        f"{output_contract}"
    )


GEMINI_HTTP_TIMEOUT_SECONDS = 120


def _call_gemini_once(
    api_key: str,
    model_name: str,
    prompt_text: str,
    use_grounding: bool,
) -> dict[str, Any]:
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model_name}:generateContent?key={api_key}"
    )
    gen_cfg: dict[str, Any] = {
        "temperature": 0.2,
        "maxOutputTokens": 65536,
    }
    if not use_grounding:
        gen_cfg["responseMimeType"] = "application/json"

    body: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt_text}]}],
        "generationConfig": gen_cfg,
    }
    if use_grounding:
        body["tools"] = [{"google_search": {}}]

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=GEMINI_HTTP_TIMEOUT_SECONDS, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_gemini_response(payload: dict[str, Any], label: str) -> dict[str, Any]:
    candidates = payload.get("candidates") or []
    if not candidates:
        raise ValueError(
            f"Gemini API 無回傳候選內容：{json.dumps(payload, ensure_ascii=False)[:400]}"
        )

    candidate = candidates[0] if isinstance(candidates[0], dict) else {}
    finish_reason = candidate.get("finishReason", "UNKNOWN")
    usage = payload.get("usageMetadata") or {}
    usage_note = ""
    if isinstance(usage, dict) and usage:
        cand_tokens = usage.get("candidatesTokenCount")
        thought_tokens = usage.get("thoughtsTokenCount")
        usage_note = f" (candidatesTokens={cand_tokens}, thoughtsTokens={thought_tokens})"
    print(f"  ℹ️ [{label}] finishReason={finish_reason}{usage_note}")

    parts = (candidate.get("content") or {}).get("parts") or []
    text_parts = [
        part.get("text", "")
        for part in parts
        if isinstance(part, dict)
        and part.get("thought") is not True
        and isinstance(part.get("text"), str)
    ]
    full_text = "\n".join(text_parts).strip()
    if not full_text:
        raise ValueError(
            f"模型回傳空白內容（排除思考段落後為空，finishReason={finish_reason}, parts={len(parts)}）"
        )

    result = _extract_json_block(full_text)
    if not result.get("markdown_report") or not isinstance(result.get("mobile_card"), dict):
        raise ValueError(
            f"JSON 缺少必要欄位 markdown_report 或 mobile_card（keys={list(result.keys())}, finishReason={finish_reason}）"
        )
    return result


def generate_postmarket_review(
    settings: Settings,
    target_date: str,
    premarket: dict[str, Any],
    close_facts: dict[str, Any],
    ledger: dict[str, Any],
    audit_metrics: dict[str, Any] | None = None,
    next_day_candidates: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """透過 Gemini REST API 執行盤後檢討，支援多模型自動備援與搜尋配額降級。"""
    if not settings.gemini_api_key:
        raise RuntimeError("缺少 GEMINI_API_KEY，無法呼叫 Gemini API（若僅做本地測試請加 --sample）")

    prompt_text = build_review_prompt(
        target_date,
        premarket,
        close_facts,
        ledger,
        audit_metrics=audit_metrics,
        next_day_candidates=next_day_candidates,
    )
    models = settings.gemini_models or (settings.gemini_model,)
    grounding_modes = [True, False] if settings.gemini_use_search_grounding else [False]

    errors_log: list[str] = []
    result: dict[str, Any] | None = None
    used_model = ""

    for model_name in models:
        skip_model = False
        for use_grounding in grounding_modes:
            mode_label = "with_search" if use_grounding else "no_search"
            for attempt in (1, 2):
                try:
                    print(f"  -> 呼叫 Gemini 模型：{model_name} ({mode_label}, 第 {attempt} 次嘗試)...")
                    payload = _call_gemini_once(
                        settings.gemini_api_key, model_name, prompt_text, use_grounding
                    )
                    result = _parse_gemini_response(payload, f"{model_name}/{mode_label}")
                    used_model = f"{model_name} ({mode_label})"
                    break
                except urllib.error.HTTPError as exc:
                    err_body = exc.read().decode("utf-8", errors="replace")
                    msg = f"[{model_name}/{mode_label} #{attempt}] HTTP {exc.code}: {err_body[:1200]}"
                    print(f"  ⚠️ {msg}")
                    errors_log.append(msg)
                    if exc.code == 404:
                        skip_model = True
                        break
                    if exc.code in (429, 503) and attempt == 1:
                        time.sleep(8)
                        continue
                    break
                except (ValueError, json.JSONDecodeError) as exc:
                    msg = f"[{model_name}/{mode_label} #{attempt}] 回應解析失敗，切換下一個備援模型重試：{exc}"
                    print(f"  ⚠️ {msg}")
                    errors_log.append(msg)
                    break
                except Exception as exc:
                    msg = f"[{model_name}/{mode_label} #{attempt}] {exc}"
                    print(f"  ⚠️ {msg}")
                    errors_log.append(msg)
                    break
            if result is not None or skip_model:
                break
        if result is not None:
            break

    if result is None:
        raise RuntimeError(
            "所有 Gemini 模型均呼叫或解析失敗：\n" + "\n---\n".join(errors_log)
        )

    print(f"  ✅ Gemini 回應並解析成功，使用模型：{used_model}")

    md = str(result.get("markdown_report", "")).strip()
    if DISCLAIMER_TEXT not in md:
        md = f"{md}\n\n---\n> {DISCLAIMER_TEXT}\n"
        result["markdown_report"] = md
    return result


def build_verification_sample(
    target_date: str,
    premarket: dict[str, Any],
    close_facts: dict[str, Any],
    ledger: dict[str, Any],
    audit_metrics: dict[str, Any] | None = None,
    next_day_candidates: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """本地系統驗證模式範本（不偽造行情或績效，供檢驗 PDF 版面與驗證管線）。"""
    pm_status = "已載入今日盤前簡報" if premarket.get("found") else premarket.get("notice", "尚未找到今日盤前簡報")
    overall_audit = (audit_metrics or {}).get("summary", {}).get("overall") or {}
    verifiable_cnt = overall_audit.get("verifiable_count", 0)
    sw_cand_cnt = len(((next_day_candidates or {}).get("swing") or {}).get("candidates") or [])
    dt_cand_cnt = len(((next_day_candidates or {}).get("daytrade") or {}).get("candidates") or [])
    md = f"""# 台股盤後檢討（{target_date}）

> **模式說明**：本檔案為 `--sample` 系統驗證模式產出，供確認 Markdown 結構、單頁直式 9:16 手機版 PDF 排版與機械檢查流程使用；正式每日 18:00 TST 排程將依 TWSE／TPEx／TAIFEX 官方收盤資料自動生成。

## 1. 盤前簡報與共用帳本狀態
- 盤前簡報調閱：{pm_status}
- 模擬交易共用表單（嚴格唯讀）：{ledger.get('status', '無法確認')}（ID: `{ledger.get('sheet_id')}`），不得臆測成交。
- 確定性量化稽核摘要：可核實檔數 `{verifiable_cnt}`；次日量化候選股（波段 `{sw_cand_cnt}` 檔／當沖觀察清單 `{dt_cand_cnt}` 檔）。

## 2. 大盤三層結論與量能比較
- 三層描述（指數方向＋市場廣度＋主導類股）：系統驗證模式，待正式排程接入 TWSE／TPEx 官方收盤資料。
- 成交金額比較基準：前一日／5 日均量／20 日均量（正式排程自動計算）。

## 3. 盤前預期與實際收盤對照表
| 檢核項目 | 盤前預期 | 實際結果 | 判定 | 偏差原因 |
| --- | --- | --- | --- | --- |
| 5 則重要新聞傳導 | 待正式排程填入 | 無法確認 | 無法驗證 | 驗證模式未連線 |
| 波段 5 檔與當沖 5 檔 | 依統一口徑（觸及／盤中突破／收盤站穩／觸發未守／失效） | 無法確認 | 無法驗證 | 嚴禁事後美化 |

## 4. 紅隊檢核摘要
- 已確認不以盤中最高／最低價事後美化績效、不假設成交、未覆寫共用表單。

## 5. 下一個開盤日盤前修正建議（3 至 5 項）
1. 統一期現貨價差比較時點，避免不同時點混比。
2. 成交量能敘述一律對照前一日、5 日及 20 日均量基準。
3. 玩股網主力與當沖開盤 10–15 分量價缺口明確標註「無法確認」，不計入命中率分母。

---
{DISCLAIMER_TEXT}
"""
    return {
        "markdown_report": md,
        "mobile_card": {
            "date": target_date,
            "title": "台股盤後簡報檢討",
            "three_layer_summary": "系統驗證模式：正式排程將輸出「指數方向＋市場廣度＋主導類股」三層收盤結論。",
            "market_tone": "flat",
            "market_kpis": [
                {"label": "加權收盤", "value": "無法確認", "tone": "flat"},
                {"label": "成交金額", "value": "比5/20日均量", "tone": "flat"},
                {"label": "三大法人", "value": "無法確認", "tone": "flat"},
                {"label": "台積電2330", "value": "無法確認", "tone": "flat"},
            ],
            "prediction_scores": [
                {"item": "開盤方向預測", "result": "無法驗證（驗證模式）", "tone": "flat"},
                {"item": "收盤方向預測", "result": "無法驗證（驗證模式）", "tone": "flat"},
            ],
            "three_catalysts_audit": [
                {"tag": "催化1", "verdict": "待核實", "text": "正式排程依收盤數據檢核美股與費半傳導"},
                {"tag": "催化2", "verdict": "待核實", "text": "對照台積電 OHLC 與半導體類股實際影響"},
                {"tag": "催化3", "verdict": "待核實", "text": "比對三大法人買賣超與 5/20 日均量變化"},
            ],
            "swing_5_audit": [
                {"code": "----", "name": "波段檢核1", "chg": "--", "verdict": "無法確認"},
                {"code": "----", "name": "波段檢核2", "chg": "--", "verdict": "無法確認"},
                {"code": "----", "name": "波段檢核3", "chg": "--", "verdict": "無法確認"},
                {"code": "----", "name": "波段檢核4", "chg": "--", "verdict": "無法確認"},
                {"code": "----", "name": "波段檢核5", "chg": "--", "verdict": "無法確認"},
            ],
            "daytrade_5_audit": [
                {"code": "----", "name": "當沖檢核1", "chg": "--", "verdict": "無法確認"},
                {"code": "----", "name": "當沖檢核2", "chg": "--", "verdict": "無法確認"},
                {"code": "----", "name": "當沖檢核3", "chg": "--", "verdict": "無法確認"},
                {"code": "----", "name": "當沖檢核4", "chg": "--", "verdict": "無法確認"},
                {"code": "----", "name": "當沖檢核5", "chg": "--", "verdict": "無法確認"},
            ],
            "main_deviation": "系統驗證樣本：嚴格遵守不以盤中高低點美化績效、不假設成交與帳本唯讀原則。",
            "next_day_adjustments": [
                "統一量能口徑：均對照前日、5 日與 20 日均量判定放量或縮量",
                "期現貨價差採同一時點與近期基準比較，避免跨時段偏差",
                "當沖股僅於資料可核實時檢核開盤 10–15 分量價與 VWAP",
            ],
            "sources_note": f"TWSE / TPEx / TAIFEX（驗證模式）；{DISCLAIMER_TEXT}",
        },
        "telegram_summary": (
            f"📝 台股盤後簡報檢討（{target_date}）\n"
            f"狀態：系統驗證模式（正式排程將於每日 18:00 TST 執行）\n"
            f"⚠️ {DISCLAIMER_TEXT}"
        ),
    }
