"""Offline unit tests for F17 fixes in src/collectors/twse_close.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from src.collectors import twse_close
from src.config import TAIPEI_TZ


def _dt(iso: str) -> datetime:
    return datetime.strptime(iso, "%Y-%m-%d").replace(tzinfo=TAIPEI_TZ)


def test_fmtqik_no_lookahead_prior_averages_exclude_t_and_3month_lookback(monkeypatch) -> None:
    requested_urls: list[str] = []

    # 3 monthly payloads totaling 22 trading days + 1 future date (> target 2026-11-27)
    def fake_get(url: str, timeout: int = 20) -> dict[str, Any]:
        requested_urls.append(url)
        if "date=20261127" in url:
            return {
                "stat": "OK",
                "data": [
                    ["115/11/16", "100", "300,000,000,000", "10", "23000", "50"],
                    ["115/11/17", "100", "310,000,000,000", "10", "23050", "50"],
                    ["115/11/18", "100", "320,000,000,000", "10", "23100", "50"],
                    ["115/11/19", "100", "330,000,000,000", "10", "23150", "50"],
                    ["115/11/20", "100", "340,000,000,000", "10", "23200", "50"],
                    ["115/11/23", "100", "400,000,000,000", "10", "23250", "50"],
                    ["115/11/24", "100", "420,000,000,000", "10", "23300", "50"],
                    ["115/11/25", "100", "440,000,000,000", "10", "23350", "50"],
                    ["115/11/26", "100", "460,000,000,000", "10", "23400", "50"],
                    ["115/11/27", "100", "900,000,000,000", "10", "23500", "100"],  # Day T = 9000 bn
                    ["115/11/30", "100", "999,000,000,000", "10", "24000", "500"],  # Future look-ahead!
                ],
            }
        if "date=20261001" in url:
            return {
                "stat": "OK",
                "data": [
                    [f"115/10/{d:02d}", "100", "200,000,000,000", "10", "22500", "10"]
                    for d in range(1, 10)  # 9 rows @ 2000 bn
                ],
            }
        if "date=20260901" in url:
            return {
                "stat": "OK",
                "data": [
                    [f"115/09/{d:02d}", "100", "100,000,000,000", "10", "22000", "10"]
                    for d in range(20, 25)  # 5 rows @ 1000 bn
                ],
            }
        return {"stat": "NO"}

    monkeypatch.setattr(twse_close, "_http_get_json", fake_get)
    res = twse_close.fetch_fmtqik_with_averages(_dt("2026-11-27"))

    assert len(requested_urls) == 3
    assert any("date=20260901" in u for u in requested_urls)
    assert res["status"] == "已收盤"
    assert res["requested_date"] == "2026-11-27"
    assert res["data_date"] == "2026-11-27"
    assert res["is_stale_date"] is False
    assert res["latest"]["date"] == "2026-11-27"
    assert res["latest"]["trade_value_billion_twd"] == 9000.0
    assert res["prev_day_value_billion_twd"] == 4600.0

    # Prior 5 days strictly exclude T (9000): [3400, 4000, 4200, 4400, 4600] -> avg = 4120.0
    assert res["avg_5d_value_billion_twd"] == 4120.0

    # Prior 20 days strictly exclude T (9000):
    # 2 rows from Sep (1000 each) + 9 rows from Oct (2000 each) + 9 rows from Nov (3000..4600)
    expected_20 = (2 * 1000 + 9 * 2000 + 3000 + 3100 + 3200 + 3300 + 3400 + 4000 + 4200 + 4400 + 4600) / 20.0
    assert res["avg_20d_value_billion_twd"] == round(expected_20, 2)


def test_fmtqik_stale_date_flagging(monkeypatch) -> None:
    def fake_get(url: str, timeout: int = 20) -> dict[str, Any]:
        if "date=20261129" in url:
            return {
                "stat": "OK",
                "data": [["115/11/27", "100", "450,000,000,000", "10", "23500", "100"]],
            }
        return {"stat": "NO"}

    monkeypatch.setattr(twse_close, "_http_get_json", fake_get)
    res = twse_close.fetch_fmtqik_with_averages(_dt("2026-11-29"))
    assert res["requested_date"] == "2026-11-29"
    assert res["data_date"] == "2026-11-27"
    assert res["is_stale_date"] is True
    assert "回退" in res["status"]


def _sample_mi_index_payload(include_breadth_table: bool = True) -> dict[str, Any]:
    tables: list[dict[str, Any]] = []
    if include_breadth_table:
        tables.append(
            {
                "title": "115年11月27日 漲跌證券數合計",
                "fields": ["類型", "整體市場", "股票"],
                "data": [
                    ["上漲(漲停)", "500(22)", "440(20)"],
                    ["下跌(跌停)", "600(7)", "553(5)"],
                    ["持平", "110", "99"],
                ],
            }
        )
    tables.append(
        {
            "title": "大盤統計資訊",
            "fields": ["指數", "收盤指數", "漲跌(+/-)", "漲跌點數", "漲跌百分比(%)"],
            "data": [
                ["電子類兩倍槓桿指數", "100.0", "+", "5.0", "5.00"],
                ["建材營造類報酬指數", "200.0", "+", "4.0", "4.00"],
                ["半導體類報酬指數", "300.0", "+", "3.5", "3.50"],
                ["半導體類指數", "290.0", "+", "3.0", "3.00"],
                ["電腦及週邊設備類指數", "150.0", "+", "2.5", "2.50"],
                ["電機機械類指數", "140.0", "+", "1.5", "1.50"],
                ["航運類指數", "130.0", "+", "1.0", "1.00"],
                ["鋼鐵類指數", "120.0", "-", "0.5", "0.50"],
                ["塑膠類指數", "110.0", "-", "1.2", "1.20"],
                ["玻璃陶瓷類反向指數", "90.0", "-", "4.5", "4.50"],
            ],
        }
    )
    tables.append(
        {
            "title": "每日收盤行情(全部(不含權證、牛熊證))",
            "fields": [
                "證券代號",
                "證券名稱",
                "成交股數",
                "成交筆數",
                "成交金額",
                "開盤價",
                "最高價",
                "最低價",
                "收盤價",
                "漲跌(+/-)",
                "漲跌價差",
                "最後揭示買價",
                "最後揭示買量",
                "最後揭示賣價",
                "最後揭示賣量",
                "本益比",
            ],
            "data": [
                # 2330 TSMC
                ["2330", "台積電", "30,000,000", "50,000", "30,000,000,000", "1000", "1010", "995", "1005", "<p>+</p>", "10.00", "1005", "100", "1010", "50", "20"],
                # 2317 Hon Hai - normal watchlist stock
                ["2317", "鴻海", "50,000,000", "40,000", "10,000,000,000", "200", "205", "199", "204", "<p>+</p>", "4.00", "204", "200", "204.5", "100", "15"],
                # 2603 Ex-dividend "X" sign - MUST NOT be treated as negative!
                ["2603", "長榮", "20,000,000", "15,000", "4,000,000,000", "195", "198", "194", "196", "<p>X</p>", "5.00", "196", "50", "196.5", "30", "8"],
                # 3008 Limit-up lock (has last_bid, no last_ask, positive change)
                ["3008", "大立光", "500,000", "1,000", "1,100,000,000", "2200", "2200", "2200", "2200", "<p>+</p>", "200.00", "2200", "500", "--", "0", "18"],
                # 2498 Limit-down lock (no last_bid, has last_ask, negative change)
                ["2498", "宏達電", "10,000,000", "5,000", "450,000,000", "45", "45", "45", "45", "<p>-</p>", "5.00", "--", "0", "45", "900", "0"],
            ],
        }
    )
    return {"stat": "OK", "date": "20261127", "tables": tables}


def test_mi_index_real_limit_up_down_from_breadth_table_and_fallback(monkeypatch) -> None:
    monkeypatch.setattr(twse_close, "_http_get_json", lambda url, timeout=25: _sample_mi_index_payload(True))
    res = twse_close.fetch_mi_index_close(_dt("2026-11-27"), {"2317"})
    b = res["market_breadth_common_stocks"]
    assert b == {"up": 440, "down": 553, "flat": 99, "limit_up": 20, "limit_down": 5}

    # Fallback when breadth summary table is absent
    monkeypatch.setattr(twse_close, "_http_get_json", lambda url, timeout=25: _sample_mi_index_payload(False))
    res_fb = twse_close.fetch_mi_index_close(_dt("2026-11-27"), {"2317"})
    b_fb = res_fb["market_breadth_common_stocks"]
    # 2330 (+), 2317 (+), 3008 (+ limit_up), 2498 (- limit_down); 2603 is "X" ex-div so excluded from up/down
    assert b_fb["up"] == 3
    assert b_fb["down"] == 1
    assert b_fb["limit_up"] == 1
    assert b_fb["limit_down"] == 1


def test_mi_index_cleaned_sector_rankings_exclude_return_leveraged_inverse(monkeypatch) -> None:
    monkeypatch.setattr(twse_close, "_http_get_json", lambda url, timeout=25: _sample_mi_index_payload(True))
    res = twse_close.fetch_mi_index_close(_dt("2026-11-27"), set())
    all_ranked = (
        res["top_strong_sectors_5"]
        + res["top_weak_sectors_5"]
        + res["semiconductor_sector"]
    )
    for sec in all_ranked:
        assert "報酬指數" not in sec["name"]
        assert "兩倍槓桿" not in sec["name"]
        assert "反向" not in sec["name"]
    assert [s["name"] for s in res["semiconductor_sector"]] == ["半導體類指數"]


def test_mi_index_ex_div_x_sign_not_negative(monkeypatch) -> None:
    monkeypatch.setattr(twse_close, "_http_get_json", lambda url, timeout=25: _sample_mi_index_payload(True))
    res = twse_close.fetch_mi_index_close(_dt("2026-11-27"), {"2603"})
    q = res["watchlist_official_ohlc"]["2603"]
    assert q["is_ex_div"] is True
    assert q["change"] is None
    assert q["change_pct"] is None
    assert q["prev_close"] is None


def test_mi_index_separates_tsmc_2330_from_watchlist(monkeypatch) -> None:
    monkeypatch.setattr(twse_close, "_http_get_json", lambda url, timeout=25: _sample_mi_index_payload(True))

    res_empty = twse_close.fetch_mi_index_close(_dt("2026-11-27"), set())
    assert res_empty["tsmc_2330"]["code"] == "2330"
    assert res_empty["watchlist_official_ohlc"] == {}

    res_2317 = twse_close.fetch_mi_index_close(_dt("2026-11-27"), {"2317"})
    assert res_2317["tsmc_2330"]["code"] == "2330"
    assert set(res_2317["watchlist_official_ohlc"].keys()) == {"2317"}
    assert "2330" not in res_2317["watchlist_official_ohlc"]

    res_both = twse_close.fetch_mi_index_close(_dt("2026-11-27"), {"2330"})
    assert "2330" in res_both["watchlist_official_ohlc"]
    assert res_both["tsmc_2330"]["code"] == "2330"


def test_mi_index_stale_date_rollback_flagging(monkeypatch) -> None:
    def fake_get(url: str, timeout: int = 25) -> dict[str, Any]:
        if "date=20261127" in url:
            return {"stat": "很抱歉，沒有符合條件的資料!"}
        if "date=20261126" in url:
            p = _sample_mi_index_payload(True)
            p["date"] = "20261126"
            return p
        return {"stat": "NO"}

    monkeypatch.setattr(twse_close, "_http_get_json", fake_get)
    res = twse_close.fetch_mi_index_close(_dt("2026-11-27"), {"2317"})
    assert res["requested_date"] == "2026-11-27"
    assert res["data_date"] == "2026-11-26"
    assert res["is_stale_date"] is True
    assert "回退" in res["status"]


def test_tpex_date_aware_no_lookahead(monkeypatch) -> None:
    rows = [
        {"Date": "1151125", "Close": "250.0"},
        {"Date": "1151126", "Close": "252.0"},
        {"Date": "1151127", "Close": "255.0"},
        {"Date": "1151130", "Close": "260.0"},
    ]
    monkeypatch.setattr(twse_close, "_http_get_json", lambda url, timeout=18: rows)

    res_exact = twse_close.fetch_tpex_close(_dt("2026-11-26"))
    assert res_exact["data_date"] == "2026-11-26"
    assert res_exact["is_stale_date"] is False
    assert res_exact["latest"]["Close"] == "252.0"

    res_stale = twse_close.fetch_tpex_close(_dt("2026-11-28"))
    assert res_stale["data_date"] == "2026-11-27"
    assert res_stale["is_stale_date"] is True

    # Earlier than OpenAPI window: MUST NOT leak future 2026-11-25!
    res_too_old = twse_close.fetch_tpex_close(_dt("2026-11-24"))
    assert res_too_old["status"] == "無法確認"
    assert res_too_old["latest"] is None
    assert res_too_old["is_stale_date"] is True


def test_parse_t86_mi_margn_bwibbu_twtb4u_punish_notice() -> None:
    # T86 (19 cols)
    t86_payload = {
        "stat": "OK",
        "data": [
            [
                "2317", "鴻海", "1000", "500", "500,000",
                "100", "50", "50,000",
                "200", "100", "100,000",
                "-20,000", "0", "0", "0", "0", "0", "0", "630,000",
            ]
        ],
    }
    t86 = twse_close.parse_t86_per_stock(t86_payload)
    assert t86["2317"]["foreign_net_shares"] == 550000.0
    assert t86["2317"]["trust_net_shares"] == 100000.0
    assert t86["2317"]["dealer_net_shares"] == -20000.0
    assert t86["2317"]["inst_total_net_shares"] == 630000.0

    # MI_MARGN (duplicate headers handled by positional indexing)
    margn_payload = {
        "stat": "OK",
        "tables": [
            {
                "title": "115年11月27日 融資融券彙總",
                "data": [
                    ["2317", "鴻海", "500", "300", "0", "10,000", "10,200", "50,000", "10", "5", "0", "1,000", "980", "5,000", "0", ""]
                ],
            }
        ],
    }
    margn = twse_close.parse_mi_margn(margn_payload)
    assert margn["2317"]["margin_change"] == 200.0
    assert margn["2317"]["short_change"] == -20.0

    # BWIBBU_d
    bwibbu_payload = {
        "stat": "OK",
        "data": [["2317", "鴻海", "2026", "3.15", "115", "14.5", "1.82"]],
    }
    bw = twse_close.parse_bwibbu(bwibbu_payload)
    assert bw["2317"]["dividend_yield"] == 3.15
    assert bw["2317"]["pe_ratio"] == 14.5
    assert bw["2317"]["pb_ratio"] == 1.82

    # TWTB4U (requires len(fields) == 6; rejects holiday table with 5 fields)
    twtb_holiday = {
        "stat": "OK",
        "tables": [{"title": "當日沖銷交易標的及成交量值", "fields": ["a", "b", "c", "d", "e"], "data": [["2317", "鴻海", "Y", "100", "200"]]}],
    }
    assert twse_close.parse_twtb4u(twtb_holiday) == {}

    twtb_ok = {
        "stat": "OK",
        "tables": [
            {
                "title": "115年11月27日 當日沖銷交易標的及成交量值",
                "fields": ["證券代號", "證券名稱", "暫停現股賣出後現股當沖註記", "當日沖銷交易成交股數", "當日沖銷交易買進成交金額", "當日沖銷交易賣出成交金額"],
                "data": [["2317", "鴻海", "Y", "1,000,000", "200,000,000", "201,000,000"]],
            }
        ],
    }
    tb = twse_close.parse_twtb4u(twtb_ok)
    assert tb["2317"]["daytrade_suspended"] is True
    assert tb["2317"]["daytrade_volume_shares"] == 1000000.0

    # punish active ROC date range
    punish_payload = {
        "stat": "OK",
        "data": [
            ["1", "115/11/20", "3231", "緯創", "5", "處置", "115/11/21~115/12/04"],
            ["2", "115/11/01", "2382", "廣達", "5", "處置", "115/11/02~115/11/15"],
        ],
    }
    assert twse_close.parse_punish_active(punish_payload, "2026-11-27") == {"3231"}

    # notice dot-delimited ROC date (filters future)
    notice_payload = {
        "stat": "OK",
        "data": [
            ["1", "2317", "鴻海", "1", "原因", "115.11.27"],
            ["2", "2454", "聯發科", "1", "原因", "115.11.30"],
        ],
    }
    assert twse_close.parse_notice_recent(notice_payload, "2026-11-27") == {"2317"}


def test_parse_punish_active_fullwidth_tilde_real_twse_format() -> None:
    """Regression test: official TWSE punish JSON uses full-width tilde '～' (\uff5e)."""
    punish_payload = {
        "stat": "OK",
        "data": [
            ["1", "115/11/24", "3450", "聯鈞", "5", "處置", "115/11/25～115/12/01"],
            ["2", "115/11/05", "2382", "廣達", "5", "處置", "115/11/06～115/11/19"],
            ["3", "115/11/24", "6239", "力成", "5", "處置", "115/11/25~115/12/01"],
            ["4", "115/11/24", "3017", "奇鋐", "5", "處置", "115.11.25至115.12.01"],
            ["5", "115/11/28", "2454", "聯發科", "5", "處置", "115/11/30～115/12/11"],
            ["6", "115/11/24", "030852", "某權證", "5", "處置", "115/11/25～115/12/01"],
        ],
    }
    active = twse_close.parse_punish_active(punish_payload, "2026-11-27")
    assert active == {"3450", "6239", "3017"}
    assert "2382" not in active
    assert "2454" not in active
    assert "030852" not in active


def test_fetch_t86_rejects_future_payload_date_and_falls_back(monkeypatch: Any) -> None:
    """若 T86 payload 日期晚於請求日（未來資料），必須拒收並回退到前一交易日。"""
    row = ["2317", "鴻海", "1000", "500", "500,000", "100", "50", "50,000", "200", "100",
           "100,000", "-20,000", "0", "0", "0", "0", "0", "0", "630,000"]
    base = {"stat": "OK", "data": [row]}

    def fake_get(url: str, timeout: int = 20) -> Any:
        if "date=20261127" in url:
            return {**base, "date": "20261130"}  # 未來日期（誤導 payload）
        return {**base, "date": "20261126"}

    monkeypatch.setattr(twse_close, "_http_get_json", fake_get)
    res = twse_close.fetch_twse_t86_per_stock(datetime(2026, 11, 27, tzinfo=TAIPEI_TZ))
    assert res["data_date"] == "2026-11-26"
    assert res["is_stale_date"] is True


def test_fetch_tpex_dict_tables_and_snapshot_json_serializable(monkeypatch: Any) -> None:
    """TPEx 支援 tables 字典格式解析，且 collect_all_postmarket_facts 回傳值須完全可 JSON 序列化。"""
    import json

    tpex_payload = {"date": "115/11/27", "tables": [{"data": [["115/11/27", "265.40", "+2.10", "95,000,000,000"]]}]}
    monkeypatch.setattr(twse_close, "_http_get_json", lambda url, timeout=18: tpex_payload)
    tpex_res = twse_close.fetch_tpex_close(datetime(2026, 11, 27, tzinfo=TAIPEI_TZ))
    assert tpex_res["data_date"] == "2026-11-27"
    assert tpex_res["is_stale_date"] is False

    # Verify _market_snapshot uses JSON-serializable sorted lists, not sets
    monkeypatch.setattr(twse_close, "fetch_fmtqik_with_averages", lambda dt: {"is_stale_date": False, "data_date": "2026-11-27"})
    monkeypatch.setattr(twse_close, "fetch_mi_index_close", lambda dt, wl, include_all_stocks=True: {"is_stale_date": False, "data_date": "2026-11-27", "all_stocks_ohlc": {}})
    monkeypatch.setattr(twse_close, "fetch_twse_bfi82u_close", lambda dt: {"is_stale_date": True, "data_date": None, "summary": []})
    monkeypatch.setattr(twse_close, "fetch_twse_t86_per_stock", lambda dt, wl: {"is_stale_date": False, "data_date": "2026-11-27", "_all_stocks": {}})
    monkeypatch.setattr(twse_close, "fetch_twse_mi_margn", lambda dt, wl: {"is_stale_date": False, "data_date": "2026-11-27", "_all_stocks": {}})
    monkeypatch.setattr(twse_close, "fetch_twse_bwibbu", lambda dt, wl: {"is_stale_date": False, "data_date": "2026-11-27", "_all_stocks": {}})
    monkeypatch.setattr(twse_close, "fetch_twse_twtb4u", lambda dt, wl: {"is_stale_date": False, "data_date": "2026-11-27", "_all_stocks": {}})
    monkeypatch.setattr(twse_close, "fetch_twse_punish_notice", lambda dt: {"punish_codes": ["2409"], "notice_codes": ["2317"]})
    monkeypatch.setattr(twse_close, "fetch_tpex_close", lambda dt: {"is_stale_date": False, "data_date": "2026-11-27"})

    facts = twse_close.collect_all_postmarket_facts("2026-11-27", {"2317"})
    serialized = json.dumps(facts, ensure_ascii=False)
    assert isinstance(facts["_market_snapshot"]["punish_codes"], list)
    assert isinstance(facts["_market_snapshot"]["notice_codes"], list)
    assert facts["is_stale_date"] is False
    assert "2409" in serialized


@pytest.mark.parametrize(
    "fetcher_name",
    [
        "fetch_mi_index_close",
        "fetch_twse_bfi82u_close",
        "fetch_twse_mi_margn",
        "fetch_twse_bwibbu",
        "fetch_twse_twtb4u",
    ],
)
def test_twse_fetchers_reject_future_payload_date_and_rollback(monkeypatch: Any, fetcher_name: str) -> None:
    """Fix Spec 2: all 5 TWSE fetchers reject future payload date 20261130 when requesting 2026-11-27 and roll back to 2026-11-26."""

    def _payload_for(date_ymd: str) -> dict[str, Any]:
        if fetcher_name == "fetch_mi_index_close":
            p = _sample_mi_index_payload(True)
            p["date"] = date_ymd
            return p
        if fetcher_name == "fetch_twse_bfi82u_close":
            return {
                "stat": "OK",
                "date": date_ymd,
                "data": [["外資及陸資(不含外資自營商)", "100,000,000,000", "90,000,000,000", "10,000,000,000"]],
            }
        if fetcher_name == "fetch_twse_mi_margn":
            return {
                "stat": "OK",
                "date": date_ymd,
                "tables": [
                    {
                        "title": "115年11月26日 融資融券彙總",
                        "data": [
                            ["2317", "鴻海", "500", "300", "0", "10,000", "10,200", "50,000", "10", "5", "0", "1,000", "980", "5,000", "0", ""]
                        ],
                    }
                ],
            }
        if fetcher_name == "fetch_twse_bwibbu":
            return {
                "stat": "OK",
                "date": date_ymd,
                "fields": ["證券代號", "證券名稱", "收盤價", "殖利率(%)", "股利年度", "本益比", "股價淨值比", "財報年/季"],
                "data": [["2317", "鴻海", "200.0", "2.75", "114", "15.20", "1.85", "115/3"]],
            }
        if fetcher_name == "fetch_twse_twtb4u":
            return {
                "stat": "OK",
                "date": date_ymd,
                "tables": [
                    {
                        "title": "115年11月26日 當日沖銷交易標的及成交量值",
                        "fields": ["證券代號", "證券名稱", "暫停現股賣出後現股當沖註記", "當日沖銷交易成交股數", "當日沖銷交易買進成交金額", "當日沖銷交易賣出成交金額"],
                        "data": [["2317", "鴻海", "", "1,000,000", "200,000,000", "201,000,000"]],
                    }
                ],
            }
        raise AssertionError(f"Unknown fetcher: {fetcher_name}")

    def fake_get(url: str, timeout: int = 25) -> dict[str, Any]:
        if "20261127" in url:
            return _payload_for("20261130")  # future look-ahead payload!
        if "20261126" in url:
            return _payload_for("20261126")
        return {"stat": "NO"}

    monkeypatch.setattr(twse_close, "_http_get_json", fake_get)
    dt = _dt("2026-11-27")
    if fetcher_name == "fetch_mi_index_close":
        res = twse_close.fetch_mi_index_close(dt, {"2317"})
    elif fetcher_name == "fetch_twse_bfi82u_close":
        res = twse_close.fetch_twse_bfi82u_close(dt)
    else:
        res = getattr(twse_close, fetcher_name)(dt, {"2317"})

    assert res["requested_date"] == "2026-11-27"
    assert res["data_date"] == "2026-11-26"
    assert res["is_stale_date"] is True


def test_parse_bwibbu_supports_both_8_col_and_7_col_schemas() -> None:
    """Fix Spec 8: parse_bwibbu dynamically resolves columns for both 8-col (with 收盤價) and 7-col schemas."""
    payload_8col = {
        "stat": "OK",
        "fields": ["證券代號", "證券名稱", "收盤價", "殖利率(%)", "股利年度", "本益比", "股價淨值比", "財報年/季"],
        "data": [["2317", "鴻海", "200.0", "2.75", "114", "15.20", "1.85", "115/3"]],
    }
    res8 = twse_close.parse_bwibbu(payload_8col)
    assert res8["2317"]["name"] == "鴻海"
    assert res8["2317"]["dividend_yield"] == 2.75
    assert res8["2317"]["pe_ratio"] == 15.20
    assert res8["2317"]["pb_ratio"] == 1.85

    payload_7col = {
        "stat": "OK",
        "fields": ["證券代號", "證券名稱", "殖利率(%)", "股利年度", "本益比", "股價淨值比", "財報年/季"],
        "data": [["2317", "鴻海", "2.75", "114", "15.20", "1.85", "115/3"]],
    }
    res7 = twse_close.parse_bwibbu(payload_7col)
    assert res7["2317"]["name"] == "鴻海"
    assert res7["2317"]["dividend_yield"] == 2.75
    assert res7["2317"]["pe_ratio"] == 15.20
    assert res7["2317"]["pb_ratio"] == 1.85


def test_mi_index_sector_preserves_negative_sign_when_direction_cell_empty(monkeypatch: Any) -> None:
    """Iter 2 Fix Spec 5b: empty direction cell must NOT flip negative points/change_pct to positive."""
    payload = {
        "stat": "OK",
        "date": "20261127",
        "tables": [
            {
                "title": "大盤統計資訊",
                "fields": ["指數", "收盤指數", "漲跌(+/-)", "漲跌點數", "漲跌百分比(%)"],
                "data": [
                    ["半導體類指數", "600.0", "", "-10.0", "-1.64"],
                    ["航運類指數", "130.0", "+", "2.0", "1.56"],
                    ["鋼鐵類指數", "120.0", "-", "1.5", "1.23"],
                ],
            }
        ],
    }
    monkeypatch.setattr(twse_close, "_http_get_json", lambda url, timeout=25: payload)
    res = twse_close.fetch_mi_index_close(_dt("2026-11-27"), set())
    semi = res["semiconductor_sector"]
    assert len(semi) == 1
    assert semi[0]["points"] == -10.0
    assert semi[0]["change_pct"] == -1.64
    by_name = {s["name"]: s for s in (res["top_strong_sectors_5"] + res["top_weak_sectors_5"])}
    assert by_name["航運類指數"]["points"] == 2.0
    assert by_name["航運類指數"]["change_pct"] == 1.56
    assert by_name["鋼鐵類指數"]["points"] == -1.5
    assert by_name["鋼鐵類指數"]["change_pct"] == -1.23



