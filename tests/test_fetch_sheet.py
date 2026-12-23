"""Unit and integration tests for fetch_sheet.py using synthetic/anonymized fixtures."""

from __future__ import annotations

import datetime as dt
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl
import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fetch_sheet


def _make_synthetic_tabs() -> dict[str, list[list]]:
    """Build synthetic raw tab grids mirroring the workbook structure (no real balances)."""
    dashboard = [
        ["Synthetic Portfolio Dashboard"],
        ["Updates live"],
        [],
        ["As of", 46378],  # 2026-12-22
        [],
        ["Measure", "Value"],
        ["Net invested (IDR)", 10000000.5],
        ["Portfolio value (IDR)", 10500123.75],
        ["Gain / loss (IDR)", 500123.25],
        ["Gain / loss %", 0.0500123],
        ["Dividends + interest, all time (IDR)", 12500.25],
        ["Dividends + interest, this year (IDR)", 12500.25],
        ["Total return % (incl. dividends)", 0.0512623],
        ["Portfolio value (USD)", 600.00707],
        [],
        ["Plan check", "Value"],
        ["Plan cumulative to this month (IDR)", 0],
        ["Actual cumulative to this month (IDR)", 5000000],
        ["Ahead / (behind) plan (IDR)", 5000000],
        [],
        [],
        ["Asset class", "Value (IDR)", "Net invested (IDR)", "Gain / loss (IDR)", "Weight"],
        ["Foreign ETF", 5500123.75, 5300000.5, 200123.25, 0.5238],
        ["Money market", 3000000.0, 2700000.0, 300000.0, 0.2857],
        ["FX cash", 2000000.0, 2000000.0, 0.0, 0.1905],
        ["Total", 10500123.75, 10000000.5, 500123.25, 1.0],
        [],
        [],
        ["Currency exposure", "Value (IDR)", "Weight", "Target (Base plan)"],
        ["IDR", 1000000.0, 0.0952, 0.10],
        ["USD", 5500123.75, 0.5238, 0.55],
        ["SGD", 2000000.0, 0.1905, 0.25],
        ["CHF", 2000000.0, 0.1905, 0.10],
        [
            "Targets (Nov 2026): FX-only new money. USD 55% (ETFs + USD MMF), "
            "SGD 25% (SGD MMF), CHF 10% (hold, no new buys), IDR 10% (local funds)."
        ],
    ]

    holdings = [
        ["Holdings (live)"],
        ["Desc"],
        [],
        [
            "Ticker",
            "Asset class",
            "Currency",
            "Units held",
            "Net invested (IDR)",
            "Price (native)",
            "Value (native)",
            "FX to IDR",
            "Value (IDR)",
            "Gain / loss (IDR)",
            "Gain / loss %",
            "Dividends + interest (IDR)",
            "Total return %",
            "Weight",
        ],
        [
            "ETF_A",
            "Foreign ETF",
            "USD",
            12.345678901,
            2500000.0,
            100.5,
            1240.7407295505,
            16000.0,
            19851851.67,
            123456.78,
            0.0362,
            0.0,
            0.0362,
            0.40,
        ],
        [
            "MMF_U",
            "Money market",
            "USD",
            2345.67,
            1000000.0,
            1.25,
            2932.0875,
            16000.0,
            1050000.0,
            50000.0,
            0.05,
            0.0,
            0.05,
            0.30,
        ],
        [
            "BOND_ID",
            "Mutual fund (reksa dana)",
            "IDR",
            100.0,
            4300000.0,
            43210.9876,
            4321098.76,
            1.0,
            4321098.76,
            21098.76,
            0.0049,
            0.0,
            0.0049,
            0.25,
        ],
        # Blank template rows (simulating rows 20..28)
        [None, None, None],
        ["", "", ""],
        # Trailing row after blank template rows
        [
            "CASH_U",
            "FX cash",
            "USD",
            2.5,
            40000.0,
            None,
            None,
            16000.0,
            40000.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.05,
        ],
        ["Total", None, None, None, 10000000.5, None, None, None, 10500123.75, 500123.25, 0.0500123, 12500.25, 0.0512623],
    ]

    transactions = [
        ["Transactions log"],
        ["Desc"],
        [],
        [
            "Date",
            "Platform",
            "Asset class",
            "Ticker",
            "Type",
            "Units",
            "Price (native)",
            "Currency",
            "Amount (native), optional",
            "FX to IDR, optional",
            "Amount (native)",
            "FX used",
            "Amount (IDR)",
            "Net invested (IDR)",
            "Units held change",
            "Note",
        ],
        # Intentionally out-of-order: Oct 31 comes before Aug 11
        [46326, "BrokerA", "Foreign ETF", "ETF_A", "Opening", 12.345678901, None, "USD", 500.0, 16000.0, 500.0, 16000.0, 8000000.0, 8000000.0, 12.345678901, "Opening lot"],
        # Blank fx_opt (genuine missing FX on foreign currency)
        [46260, "BrokerB", "Money market", "MMF_S", "Buy", 10.0, None, "SGD", 25.0, None, 25.0, 12000.0, 300000.0, 300000.0, 10.0, ""],
        # Formula error #N/A in fx_opt
        [46366, "ExchangeA", "Crypto", "CASH_YIELD", "Buy", 100.0, 1.0, "USD", None, "#N/A", 100.0, "#N/A", "#N/A", "#N/A", 100.0, "Yield Earn, APR 5.25%"],
        # Earliest transaction (2026-08-11) placed after later rows
        [46245, "BrokerB", "Foreign ETF", "ETF_S", "Buy", 10.0, 5.0, "SGD", 50.0, 13000.0, 50.0, 13000.0, 650000.0, 650000.0, 10.0, "First buy"],
    ]

    prices = [
        ["Prices and FX"],
        ["Desc"],
        [],
        ["Ticker", "Google Finance symbol", "Currency", "Live price", "Manual price", "Price used", "Note"],
        ["ETF_A", "NYSEARCA:ETFA", "USD", 100.5, None, 100.5, ""],
        ["BOND_ID", "", "IDR", None, 43210.9876, 43210.9876, "Local bond NAV"],
        ["CASH_YIELD", "", "USD", None, 1.0, 1.0, "Yield account, APR 5.25% (10 Dec 2026)"],
        # Blank template rows
        [None, None, None],
        ["", "", ""],
        # Trailing price row after blank rows
        ["ETF_UK", "LON:ETFUK", "USD", 13.0, None, 13.0, ""],
        [],
        ["FX rates to IDR"],
        ["Currency", "Google Finance symbol", "", "Live rate", "Manual rate", "Rate used", "Note"],
        ["IDR", "", "", None, 1.0, 1.0, "Base currency"],
        ["USD", "CURRENCY:USDIDR", "", 16000.0, 15500.0, 16000.0, ""],
        ["SGD", "CURRENCY:SGDIDR", "", 12000.0, 11800.0, 12000.0, ""],
        ["CHF", "CURRENCY:CHFIDR", "", 20000.0, 19800.0, 20000.0, ""],
        ["Google live rate wins when available."],
    ]

    monthly = [
        ["Plan vs actual by month"],
        ["Desc"],
        [],
        [
            "Month start",
            "Month end",
            "Plan new money (IDR)",
            "Plan cumulative (IDR)",
            "Actual new money (IDR)",
            "Actual cumulative (IDR)",
            "Portfolio value at month end (IDR)",
            "Ahead / (behind) plan (IDR)",
            "Dividends + interest (IDR)",
        ],
        [46327, 46356, 0, 0, 5000000, 5000000, None, 5000000, 12500.25],
        [46447, 46477, 10000000, 10000000, 0, 5000000, None, -5000000, 0],
        [],
        ["Plan for 2028 onward is 0 here."],
    ]

    pnl_history = [
        ["P&L history"],
        [],
        ["Start date", 46326],
        [],
        ["Date", "Net invested (IDR)", "Portfolio value (IDR)", "P&L (IDR)", "P&L %", "", "", "ETF_A", "", "USDIDR"],
        [46326, 10000000.5, 10200000.5, 200000.0, 0.02, "", "", "Date", "Close", "Date", "Close"],
        [46327, 10000000.5, 10500123.75, 500123.25, 0.05, "", "", 46326, 100.5, 46326.99861, 16000.0],
        # Blank Col A with spillover in Col H/J (must stop cleanly here!)
        [None, None, None, None, None, "", "", 46327, 101.0, 46327.99861, 16020.0],
    ]

    lists = [
        ["Asset class", "Type", "Currency"],
        ["Foreign ETF", "Opening", "IDR"],
        ["Money market", "Buy", "USD"],
        ["FX cash", "Dividend", "SGD"],
        ["Crypto", "Fee", "CHF"],
    ]

    return {
        "Dashboard": dashboard,
        "Holdings": holdings,
        "Transactions": transactions,
        "Prices": prices,
        "Monthly": monthly,
        "PnL_History": pnl_history,
        "Lists": lists,
    }


def _tabs_to_xlsx_bytes(tabs: dict[str, list[list]], comments: dict[str, str] | None = None) -> bytes:
    wb = openpyxl.Workbook()
    default_ws = wb.active
    first = True
    for name, rows in tabs.items():
        ws = default_ws if first else wb.create_sheet(title=name)
        if first:
            ws.title = name
            first = False
        for r_idx, row in enumerate(rows, start=1):
            for c_idx, val in enumerate(row, start=1):
                cell = ws.cell(row=r_idx, column=c_idx, value=val)
                if comments:
                    coord = f"{name}!{openpyxl.utils.get_column_letter(c_idx)}{r_idx}"
                    if coord in comments:
                        cell.comment = openpyxl.comments.Comment(comments[coord], "test")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_date_and_bool_safety():
    assert fetch_sheet.parse_date(46378) == "2026-12-22"
    assert fetch_sheet.parse_date(46245.0) == "2026-08-11"
    assert fetch_sheet.parse_date(46326.99861) == "2026-10-31"
    assert fetch_sheet.parse_date(dt.datetime(2026, 11, 5, 14, 30)) == "2026-11-05"
    assert fetch_sheet.parse_date(dt.date(2026, 8, 11)) == "2026-08-11"
    assert fetch_sheet.parse_date("2026-12-22T01:02:03Z") == "2026-12-22"
    # bool is a subclass of int in Python — must NEVER be treated as a serial date or number
    assert fetch_sheet.parse_date(True) is None
    assert fetch_sheet.parse_date(False) is None
    assert fetch_sheet.parse_number(True) == (None, None)
    assert fetch_sheet.parse_number(False) == (None, None)
    assert fetch_sheet.parse_date("#N/A") is None


def test_full_precision_json_and_markdown():
    tabs = _make_synthetic_tabs()
    portfolio = fetch_sheet.build_portfolio_json(
        raw_tabs=tabs,
        source="sheets_api_v4",
        cell_notes={},
        spreadsheet_locale="id_ID",
        warnings=[],
    )
    md = fetch_sheet.render_markdown(raw_tabs=tabs, source="sheets_api_v4", warnings=[])

    # JSON retains exact floats
    etf_a = next(h for h in portfolio["holdings"] if h["ticker"] == "ETF_A")
    mmf_u = next(h for h in portfolio["holdings"] if h["ticker"] == "MMF_U")
    bond_id = next(h for h in portfolio["holdings"] if h["ticker"] == "BOND_ID")
    assert etf_a["units"] == 12.345678901
    assert mmf_u["units"] == 2345.67
    assert bond_id["price_native"] == 43210.9876

    # Markdown preserves full precision (never rounds 2345.67 -> 2,346 or 12.345678901 -> 12.34568)
    assert "## Holdings" in md
    assert "2345.67" in md
    assert "2,346" not in md
    assert "12.345678901" in md
    assert "43210.9876" in md
    assert "43,211" not in md


def test_blank_template_skipping_and_trailing_rows():
    tabs = _make_synthetic_tabs()
    portfolio = fetch_sheet.build_portfolio_json(
        raw_tabs=tabs,
        source="local_xlsx",
        cell_notes={},
        spreadsheet_locale=None,
        warnings=[],
    )
    holding_tickers = [h["ticker"] for h in portfolio["holdings"]]
    assert holding_tickers == ["ETF_A", "MMF_U", "BOND_ID", "CASH_U"]
    assert portfolio["holdings_total"]["value_idr"] == 10500123.75

    price_tickers = [p["ticker"] for p in portfolio["prices"]]
    assert price_tickers == ["ETF_A", "BOND_ID", "CASH_YIELD", "ETF_UK"]
    assert set(portfolio["fx_rates"].keys()) == {"IDR", "USD", "SGD", "CHF"}
    assert portfolio["fx_rates"]["USD"]["used"] == 16000.0


def test_transactions_chronological_sort_and_fx_missing_vs_error():
    tabs = _make_synthetic_tabs()
    portfolio = fetch_sheet.build_portfolio_json(
        raw_tabs=tabs,
        source="local_xlsx",
        cell_notes={},
        spreadsheet_locale=None,
        warnings=[],
    )
    txns = portfolio["transactions"]
    assert [t["date"] for t in txns] == ["2026-08-11", "2026-08-26", "2026-10-31", "2026-12-10"]
    assert txns[0]["ticker"] == "ETF_S"

    # Blank fx_opt on foreign-currency txn -> fx_opt_missing=True, fx_opt_error=None
    blank_fx_tx = txns[1]
    assert blank_fx_tx["fx_opt"] is None
    assert blank_fx_tx["fx_opt_missing"] is True
    assert blank_fx_tx["fx_opt_error"] is None

    # #N/A formula error -> fx_opt_missing=False, fx_opt_error="#N/A", captured in errors[]
    err_tx = txns[3]
    assert err_tx["fx_opt"] is None
    assert err_tx["fx_opt_missing"] is False
    assert err_tx["fx_opt_error"] == "#N/A"
    assert "fx_opt:#N/A" in err_tx["errors"]
    assert "amount_idr:#N/A" in err_tx["errors"]


def test_apr_note_and_dashboard_rule_parsing():
    tabs = _make_synthetic_tabs()
    portfolio = fetch_sheet.build_portfolio_json(
        raw_tabs=tabs,
        source="sheets_api_v4",
        cell_notes={},
        spreadsheet_locale="id_ID",
        warnings=[],
    )
    cash_yield = next(p for p in portfolio["prices"] if p["ticker"] == "CASH_YIELD")
    assert cash_yield["parsed_apr"] == 0.0525
    assert portfolio["dashboard"]["no_new_buys_currencies"] == ["CHF"]
    assert portfolio["dashboard"]["currency_targets"]["CHF"]["target"] == 0.10

    # Also test APR fallback from Transactions note when Prices note is blank
    tabs_no_price_note = _make_synthetic_tabs()
    tabs_no_price_note["Prices"][6][6] = ""
    portfolio2 = fetch_sheet.build_portfolio_json(
        raw_tabs=tabs_no_price_note,
        source="sheets_api_v4",
        cell_notes={},
        spreadsheet_locale="id_ID",
        warnings=[],
    )
    cash_yield2 = next(p for p in portfolio2["prices"] if p["ticker"] == "CASH_YIELD")
    assert cash_yield2["parsed_apr"] == 0.0525


def test_pnl_history_stops_when_col_a_blank():
    tabs = _make_synthetic_tabs()
    portfolio = fetch_sheet.build_portfolio_json(
        raw_tabs=tabs,
        source="local_xlsx",
        cell_notes={},
        spreadsheet_locale=None,
        warnings=[],
    )
    assert len(portfolio["pnl_history"]) == 2
    assert [r["date"] for r in portfolio["pnl_history"]] == ["2026-10-31", "2026-11-01"]
    assert len(portfolio["monthly"]) == 2
    assert portfolio["monthly"][1]["label"] == "2027-03"
    assert portfolio["monthly"][1]["plan_new_idr"] == 10000000


def test_mocked_sheets_api_v4_success_with_notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tabs = _make_synthetic_tabs()
    value_ranges = [
        {"range": f"'{name}'!A1:Z2004", "values": rows} for name, rows in tabs.items()
    ]
    meta_payload = {
        "properties": {"title": "Synthetic_Tracker", "locale": "id_ID", "timeZone": "Asia/Jakarta"},
        "sheets": [
            {
                "properties": {"sheetId": 1, "title": "Prices"},
                "data": [
                    {
                        "startRow": 0,
                        "startColumn": 0,
                        "rowData": [
                            {"values": []},
                            {"values": []},
                            {"values": []},
                            {"values": []},
                            {"values": []},
                            {"values": []},
                            {"values": [{}, {}, {}, {}, {}, {}, {"note": "Hover note APR 5.25%"}]},
                        ],
                    }
                ],
            }
        ],
    }

    def fake_get(url, params=None, headers=None, timeout=None):
        if "values:batchGet" in url:
            # Verify locale-safe render options are requested
            param_dict = dict(params)
            assert param_dict["valueRenderOption"] == "UNFORMATTED_VALUE"
            assert param_dict["dateTimeRenderOption"] == "SERIAL_NUMBER"
            return SimpleNamespace(status_code=200, text="ok", json=lambda: {"valueRanges": value_ranges})
        return SimpleNamespace(status_code=200, text="ok", json=lambda: meta_payload)

    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", json.dumps({"type": "service_account"}))
    monkeypatch.setenv("GOOGLE_SHEET_ID", "SYNTHETIC_SHEET_ID")
    with (
        patch("fetch_sheet._get_credentials", return_value="fake-token"),
        patch("fetch_sheet.requests.get", side_effect=fake_get),
    ):
        portfolio, md = fetch_sheet.fetch_and_parse()

    assert portfolio["source"] == "sheets_api_v4"
    assert portfolio["spreadsheet_locale"] == "id_ID"
    assert portfolio["as_of"] == "2026-12-22"
    assert portfolio["cell_notes"] == {"Prices!G7": "Hover note APR 5.25%"}
    assert "## Holdings" in md


def test_mocked_sheets_api_403_falls_back_to_drive_xlsx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    tabs = _make_synthetic_tabs()
    xlsx_bytes = _tabs_to_xlsx_bytes(tabs)

    def fake_get(url, params=None, headers=None, timeout=None):
        if "sheets.googleapis.com" in url:
            return SimpleNamespace(status_code=403, text="Google Sheets API has not been used in project", json=dict)
        if "drive/v3/files" in url:
            return SimpleNamespace(status_code=200, content=xlsx_bytes, raise_for_status=lambda: None)
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", json.dumps({"type": "service_account"}))
    monkeypatch.setenv("GOOGLE_SHEET_ID", "SYNTHETIC_SHEET_ID")
    with (
        patch("fetch_sheet._get_credentials", return_value="fake-token"),
        patch("fetch_sheet.requests.get", side_effect=fake_get),
    ):
        portfolio, md = fetch_sheet.fetch_and_parse()

    assert portfolio["source"] == "drive_xlsx_fallback"
    assert len(portfolio["warnings"]) >= 1
    assert "falling back to Google Drive .xlsx export" in portfolio["warnings"][0]
    captured = capsys.readouterr()
    assert "WARNING:" in captured.err
    assert len(portfolio["holdings"]) == 4
    assert "## Holdings" in md


def test_xlsx_cli_round_trip_and_default_json_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tabs = _make_synthetic_tabs()
    xlsx_path = tmp_path / "synthetic.xlsx"
    xlsx_path.write_bytes(_tabs_to_xlsx_bytes(tabs, comments={"Dashboard!A4": "As of date comment"}))

    out_md = tmp_path / "out" / "portfolio.md"
    monkeypatch.setattr(sys, "argv", ["fetch_sheet.py", str(out_md), "--xlsx", str(xlsx_path)])
    fetch_sheet.main()

    expected_json = tmp_path / "out" / "portfolio.json"
    assert out_md.exists()
    assert expected_json.exists()

    data = json.loads(expected_json.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert data["source"] == "local_xlsx"
    assert data["as_of"] == "2026-12-22"
    assert data["cell_notes"] == {"Dashboard!A4": "As of date comment"}
    assert len(data["holdings"]) == 4
    assert len(data["transactions"]) == 4
    assert len(data["pnl_history"]) == 2


def test_missing_optional_tabs_and_soft_notes_failure(monkeypatch: pytest.MonkeyPatch):
    tabs = _make_synthetic_tabs()
    del tabs["PnL_History"]
    del tabs["Lists"]
    value_ranges = [
        {"range": f"'{name}'!A1:Z2004", "values": rows} for name, rows in tabs.items()
    ]

    def fake_get(url, params=None, headers=None, timeout=None):
        if "values:batchGet" in url:
            ranges = [v for k, v in params if k == "ranges"]
            if any("PnL_History" in r for r in ranges):
                return SimpleNamespace(
                    status_code=400,
                    text="Unable to parse range: 'PnL_History'!A1:AN1000",
                    json=dict,
                )
            return SimpleNamespace(status_code=200, text="ok", json=lambda: {"valueRanges": value_ranges})
        # Discovery metadata call succeeds, bounded notes call fails softly
        param_dict = dict(params)
        if param_dict.get("fields") == "sheets.properties.title":
            return SimpleNamespace(
                status_code=200,
                text="ok",
                json=lambda: {"sheets": [{"properties": {"title": t}} for t in tabs]},
            )
        return SimpleNamespace(status_code=500, text="Internal error", json=dict)

    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", json.dumps({"type": "service_account"}))
    monkeypatch.setenv("GOOGLE_SHEET_ID", "SYNTHETIC_SHEET_ID")
    with (
        patch("fetch_sheet._get_credentials", return_value="fake-token"),
        patch("fetch_sheet.requests.get", side_effect=fake_get),
    ):
        portfolio, md = fetch_sheet.fetch_and_parse()

    assert portfolio["source"] == "sheets_api_v4"
    assert portfolio["pnl_history"] == []
    assert portfolio["lists"] == {"asset_classes": [], "types": [], "currencies": []}
    assert any("Optional tab(s) absent" in w for w in portfolio["warnings"])
    assert any("metadata/notes fetch returned HTTP 500" in w for w in portfolio["warnings"])
    assert "## Holdings" in md


def test_explicit_json_flag_and_id_locale_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tabs = _make_synthetic_tabs()
    xlsx_path = tmp_path / "synthetic.xlsx"
    xlsx_path.write_bytes(_tabs_to_xlsx_bytes(tabs))

    out_md = tmp_path / "sub" / "custom.md"
    out_json = tmp_path / "other" / "explicit.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["fetch_sheet.py", str(out_md), "--json", str(out_json), "--xlsx", str(xlsx_path)],
    )
    fetch_sheet.main()

    assert out_md.exists()
    assert out_json.exists()
    assert not out_md.with_suffix(".json").exists()
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["dashboard"]["kpis"]["net_invested_idr"] == 10000000.5
    assert data["holdings"][0]["units"] == 12.345678901


def test_parse_apr_both_formats_and_decimal_precision():
    assert fetch_sheet.parse_apr("12.5% APR") == 0.125
    assert fetch_sheet.parse_apr("APR 5.25%") == 0.0525
    assert fetch_sheet.parse_apr("apr 3.2%") == 0.032
    assert fetch_sheet.parse_apr("Yield (5.25% APR)") == 0.0525
    assert fetch_sheet.parse_apr("no APR") is None
    assert fetch_sheet.parse_apr("") is None
    assert fetch_sheet.parse_apr(None) is None


def test_fmt_full_sanitizes_crlf_cr_lf_and_pipes():
    sanitized = fetch_sheet.fmt_full("alpha | beta\r\ngamma\rdelta\nepsilon")
    assert sanitized == "alpha / beta gamma delta epsilon"
    assert "\r" not in sanitized
    assert "\n" not in sanitized
    assert "|" not in sanitized

    tabs = _make_synthetic_tabs()
    tabs["Transactions"][4][15] = "alpha | beta\r\ngamma\rdelta"
    md = fetch_sheet.render_markdown(raw_tabs=tabs, source="sheets_api_v4", warnings=[])
    tx_lines = [ln for ln in md.splitlines() if "alpha / beta" in ln]
    assert len(tx_lines) == 1
    assert "alpha / beta gamma delta" in tx_lines[0]


def test_dashboard_rules_without_targets_prefix_and_no_new_buys_phrases():
    assert fetch_sheet.parse_no_new_buys_currencies("CHF 10% (hold, no new buys)") == ["CHF"]
    assert fetch_sheet.parse_no_new_buys_currencies("USD 55% (no new buys in CHF)") == ["CHF"]
    assert fetch_sheet.parse_no_new_buys_currencies("No new buys: CHF, SGD.") == ["CHF", "SGD"]
    assert (
        fetch_sheet.parse_no_new_buys_currencies("CHF 10% (hold, no new buys), IDR 10% (no new buys)")
        == ["CHF", "IDR"]
    )
    assert fetch_sheet.parse_no_new_buys_currencies("Targets: USD 55% (no new buys for CHF)") == ["CHF"]

    tabs = _make_synthetic_tabs()
    tabs["Dashboard"][-1] = ["USD 55%, SGD 25%, CHF 10% (hold, no new buys), IDR 10% (no new buys)"]
    dash, _ = fetch_sheet.parse_dashboard(tabs["Dashboard"])
    assert list(dash["currency_targets"].keys()) == ["IDR", "USD", "SGD", "CHF"]
    assert dash["rules_text"] == "USD 55%, SGD 25%, CHF 10% (hold, no new buys), IDR 10% (no new buys)"
    assert dash["no_new_buys_currencies"] == ["CHF", "IDR"]


def test_hover_notes_combined_and_prices_uses_idx_ticker():
    tabs = _make_synthetic_tabs()
    # Both Prices cell note text AND hover note present -> combine instead of shadowing
    tabs["Prices"][6][6] = "Yield Earn"
    # Transaction row (row 7 in 1-based sheet coords = index 6) with both cell text and hover note
    tabs["Transactions"][6][15] = "Staking"
    cell_notes = {
        "Prices!G7": "APR 5.25%",
        "Transactions!P7": "12.5% APR",
    }
    portfolio = fetch_sheet.build_portfolio_json(
        raw_tabs=tabs,
        source="sheets_api_v4",
        cell_notes=cell_notes,
        spreadsheet_locale="id_ID",
        warnings=[],
    )
    cash_yield = next(p for p in portfolio["prices"] if p["ticker"] == "CASH_YIELD")
    assert cash_yield["note"] == "Yield Earn; APR 5.25%"
    assert cash_yield["parsed_apr"] == 0.0525

    err_tx = next(t for t in portfolio["transactions"] if t["ticker"] == "CASH_YIELD")
    assert err_tx["note"] == "Staking; 12.5% APR"

    # Shifted Prices table (blank column 0, Ticker in column 1)
    shifted_prices = [
        [None, "Ticker", "Google Finance symbol", "Currency", "Live price", "Manual price", "Price used", "Note"],
        [None, "CASH_Y", "", "USD", None, 1.0, 1.0, "5.25% APR"],
        [None, None],
        [None, "FX rates to IDR"],
        [None, "Currency", "Google Finance symbol", "", "Live rate", "Manual rate", "Rate used"],
        [None, "USD", "CURRENCY:USDIDR", "", 16000.0, 15500.0, 16000.0],
    ]
    parsed_prices, parsed_fx = fetch_sheet.parse_prices(shifted_prices)
    assert len(parsed_prices) == 1
    assert parsed_prices[0]["ticker"] == "CASH_Y"
    assert parsed_prices[0]["parsed_apr"] == 0.0525
    assert parsed_fx["USD"]["used"] == 16000.0


def test_error_tokens_captured_in_monthly_dashboard_and_pnl_history():
    # Clean synthetic tabs have dashboard.errors == [] and no row errors on monthly/pnl_history
    clean_tabs = _make_synthetic_tabs()
    clean_portfolio = fetch_sheet.build_portfolio_json(
        raw_tabs=clean_tabs,
        source="local_xlsx",
        cell_notes={},
        spreadsheet_locale=None,
        warnings=[],
    )
    assert clean_portfolio["dashboard"]["errors"] == []
    assert all("errors" not in m for m in clean_portfolio["monthly"])
    assert all("errors" not in r for r in clean_portfolio["pnl_history"])

    # Monthly #N/A error repro
    monthly_rows = [
        ["Month start", "Month end", "Plan new money (IDR)", "Actual new money (IDR)"],
        [46327, 46356, 0, "#N/A"],
    ]
    parsed_monthly = fetch_sheet.parse_monthly(monthly_rows)
    assert parsed_monthly[0]["actual_new_idr"] is None
    assert parsed_monthly[0]["errors"] == ["actual_new_idr:#N/A"]

    # Dashboard errors across KPIs, plan_vs_actual, asset_classes, currency_targets
    dirty_tabs = _make_synthetic_tabs()
    dirty_tabs["Dashboard"][7][1] = "#N/A"  # Portfolio value (IDR)
    dirty_tabs["Dashboard"][17][1] = "#REF!"  # Actual cumulative to this month (IDR)
    dirty_tabs["Dashboard"][22][1] = "#VALUE!"  # Foreign ETF Value (IDR)
    dirty_tabs["Dashboard"][30][1] = "#DIV/0!"  # USD Value (IDR)
    dirty_tabs["PnL_History"][6][3] = "#DIV/0!"  # P&L (IDR)

    dirty_portfolio = fetch_sheet.build_portfolio_json(
        raw_tabs=dirty_tabs,
        source="drive_xlsx_fallback",
        cell_notes={},
        spreadsheet_locale=None,
        warnings=[],
    )
    dash_errs = dirty_portfolio["dashboard"]["errors"]
    assert "kpis.portfolio_value_idr:#N/A" in dash_errs
    assert "plan_vs_actual.actual_cumul_idr:#REF!" in dash_errs
    assert "asset_classes.Foreign ETF.value_idr:#VALUE!" in dash_errs
    assert "currency_targets.USD.value_idr:#DIV/0!" in dash_errs
    assert "errors" not in dirty_portfolio["pnl_history"][0]
    assert dirty_portfolio["pnl_history"][1]["errors"] == ["pnl_idr:#DIV/0!"]


def test_sheets_api_note_ranges_and_fields_mask(monkeypatch: pytest.MonkeyPatch):
    tabs = _make_synthetic_tabs()
    value_ranges = [
        {"range": f"'{name}'!A1:Z2004", "values": rows} for name, rows in tabs.items()
    ]
    seen_meta_params: list[tuple[str, str]] = []
    meta_payload = {
        "properties": {"title": "Synthetic_Tracker", "locale": "id_ID", "timeZone": "Asia/Jakarta"},
        "sheets": [
            {
                "properties": {"sheetId": 1, "title": "Transactions"},
                "data": [
                    {
                        "startRow": 6,
                        "startColumn": 15,
                        "rowData": [{"values": [{"note": "Offset note"}]}],
                    }
                ],
            }
        ],
    }

    def fake_get(url, params=None, headers=None, timeout=None):
        if "values:batchGet" in url:
            return SimpleNamespace(status_code=200, text="ok", json=lambda: {"valueRanges": value_ranges})
        seen_meta_params.extend(params or [])
        return SimpleNamespace(status_code=200, text="ok", json=lambda: meta_payload)

    with (
        patch("fetch_sheet._get_credentials", return_value="fake-token"),
        patch("fetch_sheet.requests.get", side_effect=fake_get),
    ):
        _, cell_notes, _, warnings = fetch_sheet.fetch_via_sheets_api("SYNTHETIC_SHEET_ID", '{"type":"service_account"}')

    assert warnings == []
    fields_val = next(v for k, v in seen_meta_params if k == "fields")
    assert "data(startRow,startColumn,rowData.values(note))" in fields_val
    ranges_vals = [v for k, v in seen_meta_params if k == "ranges"]
    assert "Transactions!A1:Q500" in ranges_vals
    assert cell_notes == {"Transactions!P7": "Offset note"}


def test_fetch_and_parse_validates_secrets_json_missing_xlsx_and_headerless_holdings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    # Whitespace-only env vars fail missing check before any network call
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "   ")
    monkeypatch.setenv("GOOGLE_SHEET_ID", "   ")
    with pytest.raises(SystemExit) as exc_ws:
        fetch_sheet.fetch_and_parse()
    assert "GOOGLE_SERVICE_ACCOUNT_JSON" in str(exc_ws.value)
    assert "GOOGLE_SHEET_ID" in str(exc_ws.value)

    # Malformed JSON or empty object must exit cleanly WITHOUT Drive fallback warning
    for bad_json in ("{not-valid-json", "{}", json.dumps({"type": "service_account"})):
        monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", bad_json)
        monkeypatch.setenv("GOOGLE_SHEET_ID", "FAKE_ID")
        with (
            patch("fetch_sheet.download_xlsx", side_effect=AssertionError("Drive fallback should not be called")),
            pytest.raises(SystemExit),
        ):
            fetch_sheet.fetch_and_parse()
        captured = capsys.readouterr()
        assert "falling back to Google Drive .xlsx export" not in captured.err

    # Nonexistent --xlsx exits cleanly via SystemExit (not FileNotFoundError)
    missing_xlsx = tmp_path / "does_not_exist.xlsx"
    with pytest.raises(SystemExit) as exc_missing_file:
        fetch_sheet.fetch_and_parse(xlsx_path=str(missing_xlsx))
    assert "not found" in str(exc_missing_file.value).lower()

    # Workbook with headerless Holdings tab exits non-zero cleanly
    bad_tabs = _make_synthetic_tabs()
    bad_tabs["Holdings"] = [["Holdings (live)"], ["No header row here"]]
    bad_xlsx = tmp_path / "headerless_holdings.xlsx"
    bad_xlsx.write_bytes(_tabs_to_xlsx_bytes(bad_tabs))
    with pytest.raises(SystemExit) as exc_hdr:
        fetch_sheet.fetch_and_parse(xlsx_path=str(bad_xlsx))
    assert "header row" in str(exc_hdr.value).lower()


