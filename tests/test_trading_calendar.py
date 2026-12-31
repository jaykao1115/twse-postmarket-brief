"""Unit and CLI tests for TWSE trading-day & weekly window gate (twse-postmarket-brief).

Designed with zero PIL/Pillow dependency so it runs cleanly in all environments.
"""

from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.collectors import trading_calendar as tc

SAMPLE_RWD_ZH_2026 = {
    "stat": "ok",
    "title": "115 年市場開休市日期",
    "fields": ["日期", "名稱", "說明"],
    "data": [
        ["2026-01-01", "中華民國開國紀念日", "依規定放假1日。"],
        ["2026-01-02", "國曆新年開始交易日", "國曆新年開始交易。"],
        ["2026-02-11", "農曆春節前最後交易日", "農曆春節前最後交易。\r\n"],
        ["2026-02-12", "市場無交易，僅辦理結算交割作業", ""],
        ["2026-02-13", "市場無交易，僅辦理結算交割作業", ""],
        ["2026-02-16", "農曆除夕及春節", "依規定放假。"],
        ["2026-02-17", "農曆除夕及春節", "依規定放假。"],
        ["2026-02-18", "農曆除夕及春節", "依規定放假。"],
        ["2026-02-19", "農曆除夕及春節", "依規定放假。"],
        ["2026-02-20", "農曆除夕及春節", "依規定放假。"],
        ["2026-02-23", "農曆春節後開始交易日", "農曆春節後開始交易。"],
        ["2026-12-25", "行憲紀念日", "依規定放假1日。"],
    ],
}


# ---------------------------------------------------------------------------
# 1. Daily trading-day checks & row classification
# ---------------------------------------------------------------------------


def test_is_twse_closure_row_edge_cases():
    assert tc.is_twse_closure_row("國曆新年開始交易日", "國曆新年開始交易。") is False
    assert (
        tc.is_twse_closure_row(
            "農曆春節前最後交易日",
            "農曆春節前最後交易。\r\n2月2日及2月3日市場無交易，僅辦理結算交割作業。\r\n",
        )
        is False
    )
    assert (
        tc.is_twse_closure_row(
            "農曆春節前最後交易日",
            "2月8日市場無交易，僅辦理結算交割作業。",
        )
        is True
    )
    assert tc.is_twse_closure_row("市場無交易，僅辦理結算交割作業", "") is True
    assert tc.is_twse_closure_row("行憲紀念日", "依規定放假1日。") is True


def test_daily_check_holiday_open_weekend_and_override(monkeypatch):
    def fake_fetcher(url: str, timeout: float):
        if "rwd/zh" in url and "date=20260101" in url:
            return SAMPLE_RWD_ZH_2026
        raise RuntimeError("unexpected")

    assert tc.check_twse_trading_day("2026-12-25", fetcher=fake_fetcher)["is_trading_day"] is False
    assert tc.check_twse_trading_day("2026-12-24", fetcher=fake_fetcher)["is_trading_day"] is True
    assert tc.check_twse_trading_day("2026-01-02", fetcher=fake_fetcher)["is_trading_day"] is True
    assert tc.check_twse_trading_day("2026-02-12", fetcher=fake_fetcher)["is_trading_day"] is False
    assert tc.check_twse_trading_day("2026-12-26", fetcher=fake_fetcher)["is_trading_day"] is False

    monkeypatch.setenv("TWSE_EXTRA_CLOSED_DATES", "2026-07-24")
    res_typhoon = tc.check_twse_trading_day("2026-07-24", fetcher=fake_fetcher)
    assert res_typhoon["is_trading_day"] is False
    assert res_typhoon["source"] == "env_override"


def test_fallback_chain_static_and_fail_open(capsys):
    def always_fail(url: str, timeout: float):
        raise OSError("offline")

    assert tc.check_twse_trading_day("2026-12-25", fetcher=always_fail)["source"] == "static_fallback"
    assert tc.check_twse_trading_day("2026-12-25", fetcher=always_fail)["is_trading_day"] is False
    assert tc.check_twse_trading_day("2027-02-02", fetcher=always_fail)["is_trading_day"] is False

    res_unknown = tc.check_twse_trading_day("2030-05-15", fetcher=always_fail)
    assert res_unknown["is_trading_day"] is True
    assert res_unknown["source"] == "fallback_fail_open"
    assert "fail-open" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 2. Weekly window checks (Mon–Fri)
# ---------------------------------------------------------------------------


def test_check_twse_trading_week_partial_holiday_week_2026_w52_should_run():
    fetch_count = {"n": 0}

    def fake_fetcher(url: str, timeout: float):
        fetch_count["n"] += 1
        return SAMPLE_RWD_ZH_2026

    # 2026-W52: Mon 12/21 .. Thu 12/24 open, Fri 12/25 行憲紀念日 closed -> MUST RUN
    week = tc.check_twse_trading_week("2026-12-25", fetcher=fake_fetcher)
    assert week["week_id"] == "2026-W52"
    assert week["has_trading_day"] is True
    assert week["trading_days"] == ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"]
    assert len(week["closed_days"]) == 1
    assert week["closed_days"][0]["date"] == "2026-12-25"
    # URL caching ensures TWSE is fetched only once for all 5 days of the same year
    assert fetch_count["n"] == 1


def test_check_twse_trading_week_full_lny_week_2026_w08_should_skip():
    def fake_fetcher(url: str, timeout: float):
        return SAMPLE_RWD_ZH_2026

    # 2026-W08: Mon 02/16 .. Fri 02/20 all closed for Lunar New Year -> MUST SKIP
    week = tc.check_twse_trading_week("2026-02-20", fetcher=fake_fetcher)
    assert week["week_id"] == "2026-W08"
    assert week["has_trading_day"] is False
    assert week["trading_days"] == []
    assert len(week["closed_days"]) == 5


# ---------------------------------------------------------------------------
# 3. CLI --github-output (daily & --week-end)
# ---------------------------------------------------------------------------


def test_cli_github_output_daily_and_weekly(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr(
        tc,
        "_default_fetch_json",
        lambda url, timeout=10.0, retries=2: SAMPLE_RWD_ZH_2026,
    )

    gh_daily = tmp_path / "daily_out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_daily))
    assert tc.main(["--date", "2026-12-25", "--github-output"]) == 0
    out_daily = json.loads(capsys.readouterr().out)
    assert out_daily["is_trading_day"] is False
    daily_kv = dict(line.split("=", 1) for line in gh_daily.read_text(encoding="utf-8").splitlines())
    assert daily_kv["should_run"] == "false"
    assert daily_kv["is_trading_day"] == "false"

    # Weekly partial holiday week (2026-W52) -> should_run=true
    gh_w52 = tmp_path / "w52_out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_w52))
    assert tc.main(["--week-end", "2026-12-25", "--github-output"]) == 0
    out_w52 = json.loads(capsys.readouterr().out)
    assert out_w52["has_trading_day"] is True
    w52_kv = dict(line.split("=", 1) for line in gh_w52.read_text(encoding="utf-8").splitlines())
    assert w52_kv["should_run"] == "true"
    assert w52_kv["has_trading_day"] == "true"
    assert w52_kv["week_id"] == "2026-W52"

    # Weekly full holiday week (2026-W08) -> should_run=false
    gh_w08 = tmp_path / "w08_out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_w08))
    assert tc.main(["--week-end", "2026-02-20", "--github-output"]) == 0
    out_w08 = json.loads(capsys.readouterr().out)
    assert out_w08["has_trading_day"] is False
    w08_kv = dict(line.split("=", 1) for line in gh_w08.read_text(encoding="utf-8").splitlines())
    assert w08_kv["should_run"] == "false"
    assert w08_kv["has_trading_day"] == "false"


# ---------------------------------------------------------------------------
# 4. src/main.py early gate vs --force (PIL-free)
# ---------------------------------------------------------------------------


def _import_main_without_pil(monkeypatch):
    if "src.pdf.verifier" not in sys.modules:
        try:
            import PIL  # noqa: F401
        except ModuleNotFoundError:
            stub = types.ModuleType("src.pdf.verifier")
            stub.verify_mobile_pdf = MagicMock()
            monkeypatch.setitem(sys.modules, "src.pdf.verifier", stub)
    if "src.main" in sys.modules:
        return importlib.reload(sys.modules["src.main"])
    return importlib.import_module("src.main")


def test_main_skips_on_non_trading_day_without_side_effects(monkeypatch, tmp_path: Path, capsys):
    main_mod = _import_main_without_pil(monkeypatch)
    monkeypatch.setattr(main_mod, "SCRATCH_DIR", tmp_path / "scratch")
    monkeypatch.setattr(main_mod, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(
        main_mod,
        "check_twse_trading_day",
        lambda d: {
            "target_date": d,
            "is_trading_day": False,
            "reason": "台股休市（行憲紀念日）",
            "source": "twse_rwd_zh",
        },
    )
    load_mock = MagicMock(side_effect=AssertionError("Should not load premarket on non-trading day"))
    monkeypatch.setattr(main_mod, "load_today_premarket_brief", load_mock)
    monkeypatch.setattr(sys, "argv", ["src.main", "--date", "2026-12-25"])

    rc = main_mod.main()
    assert rc == 0
    assert not (tmp_path / "reports").exists()
    assert not (tmp_path / "scratch").exists()
    assert load_mock.call_count == 0
    assert "[SKIP]" in capsys.readouterr().out


def test_main_force_bypasses_trading_day_gate(monkeypatch, tmp_path: Path):
    main_mod = _import_main_without_pil(monkeypatch)
    monkeypatch.setattr(main_mod, "SCRATCH_DIR", tmp_path / "scratch")
    monkeypatch.setattr(main_mod, "REPORTS_DIR", tmp_path / "reports")

    check_mock = MagicMock(side_effect=AssertionError("--force must bypass check_twse_trading_day"))
    monkeypatch.setattr(main_mod, "check_twse_trading_day", check_mock)

    sentinel = RuntimeError("REACHED_PIPELINE")
    load_mock = MagicMock(side_effect=sentinel)
    monkeypatch.setattr(main_mod, "load_today_premarket_brief", load_mock)
    monkeypatch.setattr(sys, "argv", ["src.main", "--date", "2026-12-25", "--force", "--dry-run"])

    rc = main_mod.main()
    assert rc == 1  # caught sentinel RuntimeError inside pipeline try/except
    assert load_mock.call_count == 1
    assert check_mock.call_count == 0


# ---------------------------------------------------------------------------
# 5. DGPA natural disaster work-suspension & weekly caching tests
# ---------------------------------------------------------------------------

DGPA_FIXTURE_1_NORMAL = """<HTML lang="zh-TW"><HEAD><META http-equiv=Content-Type content="text/html; charset=UTF-8"></HEAD><BODY>
<div class="Header_Div"><div class="Header_YMD">115年 12月 28日 天然災害停止上班及上課情形</div></div>
<div id="Content">
  <div class="f_right Content_Updata"><h4 style="font-weight:normal">更新時間：2026/12/28 07:30:05</h4></div>
  <TABLE id="Table" rules="ALL">
    <TR class="Table_Head"><TH>縣市名稱</TH><TH>是否停止上班上課情形</TH></TR>
    <TBODY class="Table_Body">
      <TR><TD headers='city_Name' vAlign=center align=left width='100%' colspan='2'><FONT color=#000000 ><h2>無停班停課訊息。</h2><br></FONT></TD></TR>
    </TBODY>
  </TABLE>
</div></BODY></HTML>"""

DGPA_FIXTURE_2_FULLDAY = """<HTML lang="zh-TW"><HEAD><META http-equiv=Content-Type content="text/html; charset=UTF-8"></HEAD><BODY>
<div class="Header_Div"><div class="Header_YMD">115年 07月 24日 天然災害停止上班及上課情形</div></div>
<div id="Content">
  <div class="f_right Content_Updata"><h4 style="font-weight:normal">更新時間：2026/07/24 06:15:10</h4></div>
  <TABLE id="Table" rules="ALL">
    <TR class="Table_Head"><TH>縣市名稱</TH><TH>是否停止上班上課情形</TH></TR>
    <TBODY class="Table_Body">
      <TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >基隆市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#FF0000 >今天停止上班、停止上課。  </FONT></TD></TR><TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >臺北市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#FF0000 >今天停止上班、停止上課。  </FONT></TD></TR>
    </TBODY>
  </TABLE>
</div></BODY></HTML>"""

DGPA_FIXTURE_3_MORNING = """<HTML lang="zh-TW"><HEAD><META http-equiv=Content-Type content="text/html; charset=UTF-8"></HEAD><BODY>
<div class="Header_Div"><div class="Header_YMD">115年 07月 24日 天然災害停止上班及上課情形</div></div>
<div id="Content">
  <div class="f_right Content_Updata"><h4 style="font-weight:normal">更新時間：2026/07/24 05:00:00</h4></div>
  <TABLE id="Table" rules="ALL"><TBODY class="Table_Body">
    <TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >臺北市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#FF0000 >今天上午停止上班、停止上課。  </FONT></TD></TR>
  </TBODY></TABLE>
</div></BODY></HTML>"""

DGPA_FIXTURE_4_SCHOOL_ONLY = """<HTML lang="zh-TW"><HEAD><META http-equiv=Content-Type content="text/html; charset=UTF-8"></HEAD><BODY>
<div class="Header_Div"><div class="Header_YMD">115年 07月 24日 天然災害停止上班及上課情形</div></div>
<div id="Content">
  <div class="f_right Content_Updata"><h4 style="font-weight:normal">更新時間：2026/07/24 06:30:00</h4></div>
  <TABLE id="Table" rules="ALL"><TBODY class="Table_Body">
    <TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >臺北市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#FF0000 >今天照常上班、停止上課。  </FONT></TD></TR>
  </TBODY></TABLE>
</div></BODY></HTML>"""

DGPA_FIXTURE_5_TOMORROW = """<HTML lang="zh-TW"><HEAD><META http-equiv=Content-Type content="text/html; charset=UTF-8"></HEAD><BODY>
<div class="Header_Div"><div class="Header_YMD">115年 07月 23日 天然災害停止上班及上課情形</div></div>
<div id="Content">
  <div class="f_right Content_Updata"><h4 style="font-weight:normal">更新時間：2026/07/23 20:31:11</h4></div>
  <TABLE id="Table" rules="ALL"><TBODY class="Table_Body">
    <TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >臺北市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#000000 >尚未列入警戒區。  </FONT><br><FONT color=#FF0000 >明天停止上班、停止上課。  </FONT></TD></TR>
  </TBODY></TABLE>
</div></BODY></HTML>"""

DGPA_FIXTURE_6_EVENING = """<HTML lang="zh-TW"><HEAD><META http-equiv=Content-Type content="text/html; charset=UTF-8"></HEAD><BODY>
<div class="Header_Div"><div class="Header_YMD">115年 07月 24日 天然災害停止上班及上課情形</div></div>
<div id="Content">
  <div class="f_right Content_Updata"><h4 style="font-weight:normal">更新時間：2026/07/24 10:35:00</h4></div>
  <TABLE id="Table" rules="ALL"><TBODY class="Table_Body">
    <TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >臺北市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#FF0000 >今天晚上06:00起停止上班、停止上課。  </FONT></TD></TR>
  </TBODY></TABLE>
</div></BODY></HTML>"""

DGPA_FIXTURE_7_OTHER_COUNTY = """<HTML lang="zh-TW"><HEAD><META http-equiv=Content-Type content="text/html; charset=UTF-8"></HEAD><BODY>
<div class="Header_Div"><div class="Header_YMD">115年 07月 24日 天然災害停止上班及上課情形</div></div>
<div id="Content">
  <div class="f_right Content_Updata"><h4 style="font-weight:normal">更新時間：2026/07/24 07:00:00</h4></div>
  <TABLE id="Table" rules="ALL"><TBODY class="Table_Body">
    <TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >臺北市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#000080 >今天照常上班、照常上課。  </FONT></TD></TR><TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >新北市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#FF0000 >今天停止上班、停止上課。  </FONT></TD></TR><TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >高雄市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#FF0000 >今天停止上班、停止上課。  </FONT></TD></TR>
  </TBODY></TABLE>
</div></BODY></HTML>"""

DGPA_FIXTURE_8_SUBAREA = """<HTML lang="zh-TW"><HEAD><META http-equiv=Content-Type content="text/html; charset=UTF-8"></HEAD><BODY>
<div class="Header_Div"><div class="Header_YMD">115年 10月 25日 天然災害停止上班及上課情形</div></div>
<div id="Content">
  <div class="f_right Content_Updata"><h4 style="font-weight:normal">更新時間：2026/10/25 06:45:00</h4></div>
  <TABLE id="Table" rules="ALL"><TBODY class="Table_Body">
    <TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >臺北市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#000080 >今天照常上班、照常上課。  </FONT><br><FONT color=#FF0000 >陽明山國小:今天停止上班、停止上課。  </FONT></TD></TR>
  </TBODY></TABLE>
</div></BODY></HTML>"""

DGPA_FIXTURE_9_STALE = """<HTML lang="zh-TW"><HEAD><META http-equiv=Content-Type content="text/html; charset=UTF-8"></HEAD><BODY>
<div class="Header_Div"><div class="Header_YMD">115年 07月 20日 天然災害停止上班及上課情形</div></div>
<div id="Content">
  <div class="f_right Content_Updata"><h4 style="font-weight:normal">更新時間：2026/07/20 20:00:00</h4></div>
  <TABLE id="Table" rules="ALL"><TBODY class="Table_Body">
    <TR><TD headers='city_Name' vAlign=center align=middle width='13%'><FONT >臺北市</FONT></TD><TD headers='StopWorkSchool_Info' vAlign=center align=left width='70%'><FONT color=#FF0000 >今天停止上班、停止上課。  </FONT></TD></TR>
  </TBODY></TABLE>
</div></BODY></HTML>"""


@pytest.mark.parametrize(
    ("html_doc", "target_date", "expected_closed"),
    [
        (DGPA_FIXTURE_1_NORMAL, "2026-12-28", False),
        (DGPA_FIXTURE_2_FULLDAY, "2026-07-24", True),
        (DGPA_FIXTURE_3_MORNING, "2026-07-24", True),
        (DGPA_FIXTURE_4_SCHOOL_ONLY, "2026-07-24", False),
        (DGPA_FIXTURE_5_TOMORROW, "2026-07-23", False),
        (DGPA_FIXTURE_5_TOMORROW, "2026-07-24", True),
        (DGPA_FIXTURE_6_EVENING, "2026-07-24", False),
        (DGPA_FIXTURE_7_OTHER_COUNTY, "2026-07-24", False),
        (DGPA_FIXTURE_8_SUBAREA, "2026-10-25", False),
        (DGPA_FIXTURE_9_STALE, "2026-07-24", False),
    ],
)
def test_parse_dgpa_all_nine_fixtures(html_doc: str, target_date: str, expected_closed: bool):
    parsed = tc.parse_dgpa_taipei_work_suspension(html_doc, target_date)
    assert parsed["ok"] is True
    assert parsed["is_closed"] is expected_closed


def test_dgpa_daily_precedence_and_fail_open(capsys):
    twse_fetcher = lambda url, timeout: SAMPLE_RWD_ZH_2026

    res_typhoon = tc.check_twse_trading_day(
        "2026-07-24",
        fetcher=twse_fetcher,
        dgpa_fetcher=lambda url, timeout: DGPA_FIXTURE_2_FULLDAY,
    )
    assert res_typhoon["is_trading_day"] is False
    assert res_typhoon["source"] == "dgpa_nds"
    assert res_typhoon["holiday_name"] == "天然災害停止上班（臺北市）"

    def forbid_dgpa(url: str, timeout: float) -> str:
        raise AssertionError("DGPA must not be fetched when already closed")

    assert tc.check_twse_trading_day("2026-12-25", fetcher=twse_fetcher, dgpa_fetcher=forbid_dgpa)["source"] == "twse_rwd_zh"
    assert tc.check_twse_trading_day("2026-12-26", fetcher=twse_fetcher, dgpa_fetcher=forbid_dgpa)["source"] == "weekday_rule"

    capsys.readouterr()
    res_fail_open = tc.check_twse_trading_day(
        "2026-07-24",
        fetcher=twse_fetcher,
        dgpa_fetcher=lambda url, timeout: (_ for _ in ()).throw(OSError("DGPA down")),
    )
    assert res_fail_open["is_trading_day"] is True
    assert res_fail_open["source"] == "twse_rwd_zh"
    assert "fail-open" in capsys.readouterr().err


def test_check_twse_trading_week_dgpa_caching_and_closure():
    twse_calls = {"n": 0}
    dgpa_calls = {"n": 0}

    def fake_twse(url: str, timeout: float):
        twse_calls["n"] += 1
        return SAMPLE_RWD_ZH_2026

    def fake_dgpa(url: str, timeout: float) -> str:
        dgpa_calls["n"] += 1
        return DGPA_FIXTURE_2_FULLDAY  # closes Fri 2026-07-24 only

    # Week 2026-W30: Mon 07/20 .. Thu 07/23 open, Fri 07/24 typhoon closed
    week = tc.check_twse_trading_week(
        "2026-07-24",
        fetcher=fake_twse,
        dgpa_fetcher=fake_dgpa,
    )
    assert week["week_id"] == "2026-W30"
    assert week["has_trading_day"] is True
    assert week["trading_days"] == ["2026-07-20", "2026-07-21", "2026-07-22", "2026-07-23"]
    assert len(week["closed_days"]) == 1
    assert week["closed_days"][0]["date"] == "2026-07-24"
    assert week["closed_days"][0]["source"] == "dgpa_nds"
    # Per-call caching ensures both TWSE and DGPA are fetched at most once across Mon–Fri
    assert twse_calls["n"] == 1
    assert dgpa_calls["n"] == 1


def _make_taipei_dgpa_html(
    taipei_cell_html: str,
    *,
    update_line: str = "更新時間：2026/07/24 08:00:00",
    header_roc: str = "115年 07月 24日 天然災害停止上班及上課情形",
) -> str:
    return (
        f'<HTML lang="zh-TW"><BODY>'
        f'<div class="Header_YMD">{header_roc}</div>'
        f"<div>{update_line}</div>"
        f'<TABLE><TBODY class="Table_Body">'
        f"<TR><TD><FONT>臺北市</FONT></TD><TD>{taipei_cell_html}</TD></TR>"
        f"</TBODY></TABLE></BODY></HTML>"
    )


def test_dgpa_r2_regression_fixes():
    import time

    # 1. Inline </FONT> must NOT split clauses; <br clear="all"> MUST split
    for inline_html in (
        "<FONT>明天</FONT><FONT color=red>停止上班、停止上課。</FONT>",
        "<FONT>陽明山國小:</FONT><FONT color=red>今天停止上班、停止上課。</FONT>",
        "<FONT>今天下午</FONT><FONT color=red>停止上班、停止上課。</FONT>",
        "<FONT>今天未達</FONT><FONT color=red>停止上班及上課標準。</FONT>",
    ):
        parsed = tc.parse_dgpa_taipei_work_suspension(
            _make_taipei_dgpa_html(inline_html), "2026-07-24"
        )
        assert parsed["ok"] is True
        assert parsed["is_closed"] is False

    parsed_br_attr = tc.parse_dgpa_taipei_work_suspension(
        _make_taipei_dgpa_html(
            '<FONT>尚未列入警戒區。</FONT><br clear="all"><FONT>明天停止上班、停止上課。</FONT>',
            update_line="更新時間：2026/07/23 20:00:00",
        ),
        "2026-07-24",
    )
    assert parsed_br_attr["ok"] is True
    assert parsed_br_attr["is_closed"] is True

    # 2. Morning suspension + afternoon normal/resume -> CLOSED; morning normal + afternoon suspension -> OPEN
    for clause, expected in (
        ("今天上午停止上班、停止上課，下午照常上班、照常上課。", True),
        ("今天上午停止上班、停止上課，下午恢復上班、上課。", True),
        ("今天上午照常上班、照常上課，下午停止上班、停止上課。", False),
    ):
        assert tc.parse_dgpa_taipei_work_suspension(
            _make_taipei_dgpa_html(clause), "2026-07-24"
        )["is_closed"] is expected

    # 3. Sub-area colon filter must NOT drop city-wide closures with notes/URLs/timestamps
    for clause, expected in (
        ("今天停止上班、停止上課。（備註：詳見本府官網）", True),
        ("今天停止上班、停止上課。詳情請見 https://www.gov.taipei", True),
        ("今天停止上班、停止上課。(發布時間：08:00)", True),
        ("陽明山國小:今天上午08:00起停止上班、停止上課。", False),
        ("陽明山國小：今天停止上班、停止上課。", False),
    ):
        assert tc.parse_dgpa_taipei_work_suspension(
            _make_taipei_dgpa_html(clause), "2026-07-24"
        )["is_closed"] is expected

    # 4. Short-form negations -> OPEN
    for clause in (
        "今天未達停班停課標準。",
        "今天未達停班標準。",
        "今天無停班停課。",
        "今天不停班、不停課。",
        "今天照常辦公、停止上課。",
    ):
        assert tc.parse_dgpa_taipei_work_suspension(
            _make_taipei_dgpa_html(clause), "2026-07-24"
        )["is_closed"] is False

    # 5. ReDoS linear-time guard (< 50 ms)
    evil_html = (
        "更新時間：2026/07/24 08:00:00 <tbody "
        + "class=foo " * 5000
        + "Table_Body "
        + "x=1 " * 5000
    )
    t0 = time.perf_counter()
    parsed_evil = tc.parse_dgpa_taipei_work_suspension(evil_html, "2026-07-24")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert parsed_evil["ok"] is False
    assert elapsed_ms < 50.0, f"ReDoS regression: took {elapsed_ms:.2f} ms"

    # 6. Full-width digits and slash normalization
    assert tc.parse_dgpa_taipei_work_suspension(
        _make_taipei_dgpa_html("今天１２時起停止上班、停止上課。"), "2026-07-24"
    )["is_closed"] is False
    assert tc.parse_dgpa_taipei_work_suspension(
        _make_taipei_dgpa_html("今天０８：００起停止上班、停止上課。"), "2026-07-24"
    )["is_closed"] is True
    assert tc.parse_dgpa_taipei_work_suspension(
        _make_taipei_dgpa_html(
            "７月２４日停止上班、停止上課。", update_line="更新時間：2026/07/23 20:00:00"
        ),
        "2026-07-24",
    )["is_closed"] is True

    # 7. Parenthesized relative dates
    html_paren_tmrw = _make_taipei_dgpa_html(
        "明(24)日停止上班、停止上課。", update_line="更新時間：2026/07/23 20:00:00"
    )
    assert tc.parse_dgpa_taipei_work_suspension(html_paren_tmrw, "2026-07-23")["is_closed"] is False
    assert tc.parse_dgpa_taipei_work_suspension(html_paren_tmrw, "2026-07-24")["is_closed"] is True

    # 8. Entity in 更新時間, ROC slash date 115/07/24, 24h 開始
    assert tc.parse_dgpa_taipei_work_suspension(
        _make_taipei_dgpa_html(
            "今天停止上班、停止上課。", update_line="更新時間&#65306;2026/07/24 08:00:00"
        ),
        "2026-07-24",
    )["is_closed"] is True

    html_roc_slash = _make_taipei_dgpa_html(
        "115/07/24停止上班、停止上課。", update_line="更新時間：2025/07/24 08:00:00"
    )
    assert tc.parse_dgpa_taipei_work_suspension(html_roc_slash, "2025-07-24")["is_closed"] is False
    assert tc.parse_dgpa_taipei_work_suspension(html_roc_slash, "2026-07-24")["is_closed"] is True

    assert tc.parse_dgpa_taipei_work_suspension(
        _make_taipei_dgpa_html("今天14:00開始停止上班、停止上課。"), "2026-07-24"
    )["is_closed"] is False


def test_dgpa_r3_regression_fixes():
    import time

    # 1. All 4 ReDoS payloads must finish in < 100 ms
    redos_payloads = [
        ("10k_unclosed_tbody", "更新時間：2026/07/24 08:00:00 " + "<tbody " * 10000, False),
        (
            "10k_unclosed_tr",
            '更新時間：2026/07/24 08:00:00 <tbody class="Table_Body">' + "<tr>" * 10000 + "</tbody>",
            True,
        ),
        (
            "10k_unclosed_td",
            '更新時間：2026/07/24 08:00:00 <tbody class="Table_Body"><tr>' + "<td>" * 10000 + "</tr></tbody>",
            True,
        ),
        (
            "20k_open_angles",
            '更新時間：2026/07/24 08:00:00 <tbody class="Table_Body"><tr><td>臺北市</td><td>' + "<" * 20000 + "</td></tr></tbody>",
            True,
        ),
    ]
    for label, payload, expected_ok in redos_payloads:
        t0 = time.perf_counter()
        res = tc.parse_dgpa_taipei_work_suspension(payload, "2026-07-24")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res["ok"] is expected_ok, f"{label}: unexpected ok={res['ok']}"
        assert elapsed_ms < 100.0, f"ReDoS regression ({label}): took {elapsed_ms:.2f} ms"

    # 2. Exact CSS class token matching
    html_tbody_collision = (
        '更新時間：2026/07/24 08:00:00 '
        '<tbody class="MyTable_Body2"><tr><td>臺北市</td><td>照常上班</td></tr></tbody>'
        '<tbody data-class="Table_Body"><tr><td>臺北市</td><td>照常上班</td></tr></tbody>'
        '<tbody class="foo Table_Body bar"><tr><td>臺北市</td><td>今天停止上班。</td></tr></tbody>'
    )
    res_tbody_col = tc.parse_dgpa_taipei_work_suspension(html_tbody_collision, "2026-07-24")
    assert res_tbody_col["ok"] is True
    assert res_tbody_col["is_closed"] is True

    html_tbody_fake_only = (
        '更新時間：2026/07/24 08:00:00 '
        '<tbody class="MyTable_Body2"><tr><td>臺北市</td><td>照常上班</td></tr></tbody>'
        '<tbody data-class="Table_Body"><tr><td>臺北市</td><td>照常上班</td></tr></tbody>'
    )
    assert tc.parse_dgpa_taipei_work_suspension(html_tbody_fake_only, "2026-07-24")["ok"] is False

    html_header_collision = (
        '<div class="MyHeader_YMD2">民國114年01月01日</div>'
        '<div data-class="Header_YMD">民國114年02月02日</div>'
        '<div class="Header_YMD">民國115年07月24日</div>'
        '<tbody class="Table_Body"><tr><td>臺北市</td><td>今天停止上班。</td></tr></tbody>'
    )
    res_hdr_col = tc.parse_dgpa_taipei_work_suspension(html_header_collision, "2026-07-24")
    assert res_hdr_col["ok"] is True
    assert res_hdr_col["page_date"] == "2026-07-24"
    assert res_hdr_col["is_closed"] is True

    # 3. Scan Taipei row BEFORE "無停班停課訊息" short-circuit
    html_no_msg_other = (
        '更新時間：2026/07/24 08:00:00 <tbody class="Table_Body">'
        "<!-- 無停班停課訊息 -->"
        "<tr><td>嘉義縣</td><td>無停班停課訊息</td></tr>"
        "<tr><td>臺北市</td><td>今天停止上班、停止上課。</td></tr>"
        "</tbody>"
    )
    assert tc.parse_dgpa_taipei_work_suspension(html_no_msg_other, "2026-07-24")["is_closed"] is True

    html_no_msg_comment_only = (
        '更新時間：2026/07/24 08:00:00 <tbody class="Table_Body">'
        "<!-- 無停班停課訊息 -->"
        "<tr><td>嘉義縣</td><td>照常上班</td></tr>"
        "</tbody>"
    )
    res_comment_only = tc.parse_dgpa_taipei_work_suspension(html_no_msg_comment_only, "2026-07-24")
    assert res_comment_only["ok"] is True
    assert res_comment_only["is_closed"] is False
    assert "未列臺北市" in res_comment_only["reason"]

    # 4. Leading note/citywide prefix keywords
    for prefix in ("備註", "說明", "公告", "全區", "全市"):
        assert tc.parse_dgpa_taipei_work_suspension(
            _make_taipei_dgpa_html(f"{prefix}：今天停止上班、停止上課。"), "2026-07-24"
        )["is_closed"] is True

    # 5. Unicode & HTML entity parity
    res_fw_hyphen = tc.parse_dgpa_taipei_work_suspension(
        _make_taipei_dgpa_html(
            "２０２６－０７－２４停止上班。",
            update_line="更新時間：２０２６－０７－２４ ０８：００：００",
        ),
        "2026-07-24",
    )
    assert res_fw_hyphen["ok"] is True
    assert res_fw_hyphen["is_closed"] is True

    for city_html, clause_html in (
        ("臺\u200b北市", "今天停止\u200b上班、停止上課。"),
        ("\ufeff臺北市", "今天停止上班、停止上課。"),
        ("臺&emsp;北&ensp;市", "今天停止上班、停止上課。"),
    ):
        html_uni = (
            '更新時間：2026/07/24 08:00:00 <tbody class="Table_Body">'
            f"<tr><td>{city_html}</td><td>{clause_html}</td></tr></tbody>"
        )
        assert tc.parse_dgpa_taipei_work_suspension(html_uni, "2026-07-24")["is_closed"] is True

    # 6. Period-separated morning suspension + afternoon normal -> CLOSED
    assert tc.parse_dgpa_taipei_work_suspension(
        _make_taipei_dgpa_html("今天上午停止上班、停止上課。下午照常上班、照常上課。"),
        "2026-07-24",
    )["is_closed"] is True


def test_resolve_previous_twse_trading_day_reuses_url_cache_across_holiday_lookback():
    # 1. Successful TWSE response cached across 11-day Lunar New Year lookback (Mon 2026-02-23 -> Wed 2026-02-11)
    success_calls: list[str] = []

    def counting_success_fetcher(url: str, timeout: float):
        success_calls.append(url)
        return {
            "stat": "ok",
            "data": [
                ["2026-02-12", "農曆春節前最後交易日無交易", "市場無交易，僅辦理結算交割作業。"],
                ["2026-02-13", "農曆春節前最後交易日無交易", "市場無交易，僅辦理結算交割作業。"],
                ["2026-02-16", "農曆除夕", "放假一日。"],
                ["2026-02-17", "農曆春節", "放假一日。"],
                ["2026-02-18", "農曆春節", "放假一日。"],
                ["2026-02-19", "農曆春節", "放假一日。"],
                ["2026-02-20", "農曆春節調整放假", "放假一日。"],
            ],
        }

    prev_ok = tc.resolve_previous_twse_trading_day("2026-02-23", fetcher=counting_success_fetcher)
    assert prev_ok == "2026-02-11"
    # Across 8 weekday checks in 2026 (Feb 20,19,18,17,16,13,12,11), the 2026 TWSE URL must be fetched only ONCE
    assert len(success_calls) == 1

    # 2. Failed TWSE endpoints are also cached so multi-day holiday lookback falls back to STATIC_TWSE_HOLIDAYS
    #    without repeating failed HTTP requests on every weekday
    fail_calls: list[str] = []

    def counting_fail_fetcher(url: str, timeout: float):
        fail_calls.append(url)
        raise RuntimeError("simulated network outage")

    prev_offline = tc.resolve_previous_twse_trading_day("2026-02-23", fetcher=counting_fail_fetcher)
    assert prev_offline == "2026-02-11"
    assert len(fail_calls) == len(set(fail_calls))
    assert len(fail_calls) <= 3

