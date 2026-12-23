"""Shared synthetic workbook/market generators, HTTP mocks, and CLI runners for E2E tests.

All portfolio data, transactions, prices, and market time series are 100% synthetic
and anonymized (public repo hygiene: never embed real spreadsheet IDs, keys, or personal data).
All tests exercise production code strictly via CLI subprocesses and output contracts.
"""

from __future__ import annotations

import datetime as dt
import http.server
import json
import math
import os
import socketserver
import struct
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.comments import Comment
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PYTHON_BIN = sys.executable

# Canonical synthetic 16-holding portfolio (synthetic units & prices, real ticker structure)
DEFAULT_SYNTHETIC_HOLDINGS: list[dict[str, Any]] = [
    {"ticker": "VYM", "asset_class": "Foreign ETF", "currency": "USD", "units": 10.0, "cost_idr": 27_000_000.0, "price": 158.0, "fx": 18400.0, "div_idr": 0.0, "gf": "NYSEARCA:VYM", "note": ""},
    {"ticker": "HDV", "asset_class": "Foreign ETF", "currency": "USD", "units": 20.0, "cost_idr": 10_000_000.0, "price": 30.0, "fx": 18400.0, "div_idr": 25_000.0, "gf": "NYSEARCA:HDV", "note": ""},
    {"ticker": "SPY", "asset_class": "Foreign ETF", "currency": "USD", "units": 1.0, "cost_idr": 12_500_000.0, "price": 725.0, "fx": 18400.0, "div_idr": 20_000.0, "gf": "NYSEARCA:SPY", "note": ""},
    {"ticker": "QQQ", "asset_class": "Foreign ETF", "currency": "USD", "units": 0.5, "cost_idr": 5_800_000.0, "price": 670.0, "fx": 18400.0, "div_idr": 0.0, "gf": "NASDAQ:QQQ", "note": ""},
    {"ticker": "META", "asset_class": "Foreign stock", "currency": "USD", "units": 0.05, "cost_idr": 600_000.0, "price": 730.0, "fx": 18400.0, "div_idr": 0.0, "gf": "NASDAQ:META", "note": ""},
    {"ticker": "SGD", "asset_class": "FX cash", "currency": "SGD", "units": 600.0, "cost_idr": 8_200_000.0, "price": 1.0, "fx": 14150.0, "div_idr": 0.0, "gf": "", "note": ""},
    {"ticker": "CHF", "asset_class": "FX cash", "currency": "CHF", "units": 700.0, "cost_idr": 15_200_000.0, "price": 1.0, "fx": 21280.0, "div_idr": 0.0, "gf": "", "note": ""},
    {"ticker": "SOL", "asset_class": "Crypto", "currency": "IDR", "units": 1.0, "cost_idr": 1_500_000.0, "price": 1_104_000.0, "fx": 1.0, "div_idr": 0.0, "gf": "CRYPTO:SOL", "note": ""},
    {"ticker": "SUCOR-EQ", "asset_class": "Mutual fund (reksa dana)", "currency": "IDR", "units": 400.0, "cost_idr": 1_200_000.0, "price": 2_400.0, "fx": 1.0, "div_idr": 0.0, "gf": "", "note": "Sucorinvest Equity Fund"},
    {"ticker": "ABF-IBIF", "asset_class": "Mutual fund (reksa dana)", "currency": "IDR", "units": 150.0, "cost_idr": 9_000_000.0, "price": 58_500.0, "fx": 1.0, "div_idr": 0.0, "gf": "", "note": "ABF Indonesia Bond Index Fund"},
    {"ticker": "ES3", "asset_class": "Foreign ETF", "currency": "SGD", "units": 50.0, "cost_idr": 3_600_000.0, "price": 5.02, "fx": 14150.0, "div_idr": 0.0, "gf": "SGX:ES3", "note": "Manual SGX price"},
    {"ticker": "LION-SGD", "asset_class": "Money market", "currency": "SGD", "units": 300.0, "cost_idr": 6_300_000.0, "price": 1.50, "fx": 14150.0, "div_idr": 0.0, "gf": "", "note": ""},
    {"ticker": "SUCOR-USD", "asset_class": "Money market", "currency": "USD", "units": 1500.0, "cost_idr": 29_500_000.0, "price": 1.09, "fx": 18400.0, "div_idr": 0.0, "gf": "", "note": ""},
    {"ticker": "FUSD", "asset_class": "Foreign ETF", "currency": "USD", "units": 5.0, "cost_idr": 1_250_000.0, "price": 13.0, "fx": 18400.0, "div_idr": 0.0, "gf": "LON:FUSD", "note": ""},
    {"ticker": "USDC", "asset_class": "Crypto", "currency": "USD", "units": 200.0, "cost_idr": 3_670_000.0, "price": 1.0, "fx": 18400.0, "div_idr": 0.0, "gf": "", "note": "Binance Earn, APR 5.25% (synthetic). 1 unit = 1 USD"},
    {"ticker": "USD-IBKR", "asset_class": "FX cash", "currency": "USD", "units": 10.0, "cost_idr": 182_000.0, "price": None, "fx": 18400.0, "div_idr": 0.0, "gf": "", "note": ""},
]

DEFAULT_2027_PLAN: list[tuple[str, float]] = [
    ("2026-11", 0.0),
    ("2026-12", 0.0),
    ("2027-01", 0.0),
    ("2027-02", 0.0),
    ("2027-03", 10_000_000.0),
    ("2027-04", 5_000_000.0),
    ("2027-05", 5_000_000.0),
    ("2027-06", 5_000_000.0),
    ("2027-07", 5_000_000.0),
    ("2027-08", 5_000_000.0),
    ("2027-09", 40_000_000.0),
    ("2027-10", 5_000_000.0),
    ("2027-11", 5_000_000.0),
    ("2027-12", 35_000_000.0),
]

ALL_TABS = (
    "How to use",
    "PnL_History",
    "PnL_Chart",
    "Dashboard",
    "Holdings",
    "Transactions",
    "Prices",
    "Monthly",
    "Lists",
)


def date_to_serial(d: dt.date) -> int:
    return (d - dt.date(1899, 12, 30)).days


def safe_symbol(symbol: str) -> str:
    return symbol.replace("/", "_")


def _month_bounds(ym: str) -> tuple[dt.date, dt.date]:
    y, m = map(int, ym.split("-"))
    start = dt.date(y, m, 1)
    if m == 12:
        end = dt.date(y, 12, 31)
    else:
        end = dt.date(y, m + 1, 1) - dt.timedelta(days=1)
    return start, end


def build_synthetic_workbook(
    dest_xlsx: Path,
    *,
    as_of: str = "2026-12-22",
    holdings: list[dict[str, Any]] | None = None,
    include_tabs: tuple[str, ...] = ALL_TABS,
    unsorted_transactions: bool = True,
    missing_tx_fx_tickers: set[str] | None = None,
    error_tx_fx_by_ticker: dict[str, str] | None = None,
    holding_errors_by_ticker: dict[str, str] | None = None,
    extra_transactions: list[dict[str, Any]] | None = None,
    es3_price_override: float | None = None,
    usd_ibkr_blank_price: bool = True,
    usdc_note_override: str | None = None,
    rules_text: str = (
        "Targets (Nov 2026): FX-only new money. USD 55% (ETFs + USD money market), "
        "SGD 25% (SGD money market), CHF 10% (hold, no new buys), IDR 10% (existing Bibit funds, SOL)."
    ),
    currency_targets: dict[str, float] | None = None,
    monthly_2027_plan: list[tuple[str, float]] | None = None,
    inject_pnl_spikes: bool = False,
    cell_notes: dict[tuple[str, int, int], str] | None = None,
    pipe_newline_note: str | None = None,
    inject_bool_cell: bool = False,
    first_tx_date: str = "2026-08-11",
    inception_date: str = "2026-10-30",
) -> dict[str, Any]:
    """Create a synthetic Investment_Tracker-compatible .xlsx and Sheets API v4 payload."""
    h_list = [dict(x) for x in (holdings if holdings is not None else DEFAULT_SYNTHETIC_HOLDINGS)]
    missing_tx_fx = missing_tx_fx_tickers if missing_tx_fx_tickers is not None else {"LION-SGD"}
    error_tx_fx = error_tx_fx_by_ticker or {}
    holding_errs = holding_errors_by_ticker or {}
    targets = currency_targets or {"IDR": 0.10, "USD": 0.55, "SGD": 0.25, "CHF": 0.10}
    plan_rows = monthly_2027_plan if monthly_2027_plan is not None else DEFAULT_2027_PLAN
    as_of_date = dt.date.fromisoformat(as_of)

    for h in h_list:
        if h["ticker"] == "ES3" and es3_price_override is not None:
            h["price"] = es3_price_override
        if h["ticker"] == "USD-IBKR" and not usd_ibkr_blank_price and h["price"] is None:
            h["price"] = 1.0
        if h["ticker"] == "USDC" and usdc_note_override is not None:
            h["note"] = usdc_note_override

    wb = openpyxl.Workbook()
    default_ws = wb.active

    total_cost = 0.0
    total_val = 0.0
    total_div = 0.0
    by_ccy: dict[str, float] = {"IDR": 0.0, "USD": 0.0, "SGD": 0.0, "CHF": 0.0}
    by_class: dict[str, dict[str, float]] = {}

    for h in h_list:
        if h["price"] is None:
            val_native = None
            val_idr = float(h["cost_idr"])
        else:
            val_native = float(h["units"]) * float(h["price"])
            val_idr = val_native * float(h["fx"])
        h["val_native"] = val_native
        h["val_idr"] = val_idr
        h["gl_idr"] = val_idr - float(h["cost_idr"])
        h["gl_pct"] = (h["gl_idr"] / float(h["cost_idr"])) if float(h["cost_idr"]) else 0.0
        h["tot_ret_pct"] = ((h["gl_idr"] + float(h["div_idr"])) / float(h["cost_idr"])) if float(h["cost_idr"]) else 0.0
        total_cost += float(h["cost_idr"])
        total_val += val_idr
        total_div += float(h["div_idr"])
        by_ccy[h["currency"]] = by_ccy.get(h["currency"], 0.0) + val_idr
        cls = by_class.setdefault(h["asset_class"], {"val": 0.0, "cost": 0.0})
        cls["val"] += val_idr
        cls["cost"] += float(h["cost_idr"])

    for h in h_list:
        h["weight"] = (h["val_idr"] / total_val) if total_val else 0.0

    if "How to use" in include_tabs:
        ws = wb.create_sheet("How to use")
        ws["A1"] = "Investment Tracker Synthetic Workbook"
        ws["A2"] = f"Opening lots use {inception_date} values."

    if "PnL_History" in include_tabs:
        ws = wb.create_sheet("PnL_History")
        ws["A1"] = "daily value rebuilt from synthetic feed"
        ws["B3"] = dt.datetime.combine(dt.date.fromisoformat(inception_date), dt.time())
        ws["A6"] = "Date"
        ws["B6"] = "Portfolio Value (IDR)"
        ws["C6"] = "Net Invested (IDR)"
        ws["D6"] = "P&L (IDR)"
        start_hist = dt.date.fromisoformat(inception_date) + dt.timedelta(days=1)
        cur = start_hist
        r = 7
        while cur <= as_of_date:
            val = total_val * (0.99 + 0.0002 * (cur - start_hist).days)
            if inject_pnl_spikes and (cur - start_hist).days in (10, 22):
                val *= 0.958
            ws.cell(r, 1, dt.datetime.combine(cur, dt.time()))
            ws.cell(r, 2, val)
            ws.cell(r, 3, total_cost)
            ws.cell(r, 4, val - total_cost)
            r += 1
            cur += dt.timedelta(days=1)

    if "PnL_Chart" in include_tabs:
        ws = wb.create_sheet("PnL_Chart")
        ws["A5"] = "Date"
        ws["B5"] = "Value"
        ws["C5"] = "Net Invested"
        ws["D5"] = "P&L"

    if "Dashboard" in include_tabs:
        ws = wb.create_sheet("Dashboard")
        ws["A1"] = "Portfolio Dashboard"
        ws["A4"] = "As of"
        ws["B4"] = dt.datetime.combine(as_of_date, dt.time())
        ws["A6"] = "Metric"
        ws["B6"] = "Value"
        tot_gl = total_val - total_cost
        gl_pct = tot_gl / total_cost if total_cost else 0.0
        tr_pct = (tot_gl + total_div) / total_cost if total_cost else 0.0
        usd_fx = next((h["fx"] for h in h_list if h["currency"] == "USD"), 18400.0)
        kpi_rows = [
            (7, "Net invested (IDR)", total_cost),
            (8, "Portfolio value (IDR)", total_val),
            (9, "Gain / loss (IDR)", tot_gl),
            (10, "Gain / loss %", gl_pct),
            (11, "Dividends + interest, all time (IDR)", total_div),
            (12, "Dividends + interest, this year (IDR)", total_div),
            (13, "Total return % (incl. dividends)", tr_pct),
            (14, "Portfolio value (USD)", total_val / usd_fx if usd_fx else 0.0),
        ]
        for row_idx, label, val in kpi_rows:
            ws.cell(row_idx, 1, label)
            ws.cell(row_idx, 2, val)

        ws.cell(16, 1, "Plan vs actual")
        ws.cell(17, 1, "Plan cumulative to this month (IDR)")
        ws.cell(17, 2, 0.0)
        ws.cell(18, 1, "Actual cumulative to this month (IDR)")
        ws.cell(18, 2, total_cost)
        ws.cell(19, 1, "Ahead / (behind) plan (IDR)")
        ws.cell(19, 2, total_cost)

        ws.cell(22, 1, "Asset class")
        ws.cell(22, 2, "Value (IDR)")
        ws.cell(22, 3, "Net invested (IDR)")
        ws.cell(22, 4, "Gain / loss (IDR)")
        ws.cell(22, 5, "Weight")
        standard_classes = [
            "Foreign ETF",
            "Foreign stock",
            "Indonesian stock",
            "Mutual fund (reksa dana)",
            "Money market",
            "Government bond (SBN)",
            "FX cash",
            "Crypto",
            "Other",
        ]
        for idx, cls_name in enumerate(standard_classes, start=23):
            c_info = by_class.get(cls_name, {"val": 0.0, "cost": 0.0})
            ws.cell(idx, 1, cls_name)
            ws.cell(idx, 2, c_info["val"])
            ws.cell(idx, 3, c_info["cost"])
            ws.cell(idx, 4, c_info["val"] - c_info["cost"])
            ws.cell(idx, 5, (c_info["val"] / total_val) if total_val else 0.0)
        ws.cell(32, 1, "Total")
        ws.cell(32, 2, total_val)
        ws.cell(32, 3, total_cost)
        ws.cell(32, 4, tot_gl)
        ws.cell(32, 5, 1.0 if total_val else 0.0)

        ws.cell(35, 1, "Currency exposure")
        ws.cell(35, 2, "Value (IDR)")
        ws.cell(35, 3, "Weight")
        ws.cell(35, 4, "Target (Base plan)")
        for idx, ccy in enumerate(["IDR", "USD", "SGD", "CHF"], start=36):
            cval = by_ccy.get(ccy, 0.0)
            ws.cell(idx, 1, ccy)
            ws.cell(idx, 2, cval)
            ws.cell(idx, 3, (cval / total_val) if total_val else 0.0)
            ws.cell(idx, 4, targets.get(ccy, 0.0))
        ws.cell(40, 1, rules_text)
        if inject_bool_cell:
            ws.cell(41, 1, "Flag")
            ws.cell(41, 2, True)

    if "Holdings" in include_tabs:
        ws = wb.create_sheet("Holdings")
        headers = [
            "Ticker", "Asset class", "Currency", "Units held", "Net invested (IDR)",
            "Price (native)", "Value (native)", "FX to IDR", "Value (IDR)",
            "Gain / loss (IDR)", "Gain / loss %", "Dividends + interest (IDR)", "Total return %", "Weight",
        ]
        for c_idx, h_name in enumerate(headers, start=1):
            ws.cell(4, c_idx, h_name)

        for idx, h in enumerate(h_list):
            row_num = 5 + idx if idx < 15 else 14 + idx
            ws.cell(row_num, 1, h["ticker"])
            ws.cell(row_num, 2, h["asset_class"])
            ws.cell(row_num, 3, h["currency"])
            ws.cell(row_num, 4, h["units"])
            ws.cell(row_num, 5, h["cost_idr"])
            if h["price"] is not None:
                ws.cell(row_num, 6, h["price"])
            if h["val_native"] is not None:
                ws.cell(row_num, 7, h["val_native"])
            ws.cell(row_num, 8, h["fx"])
            ws.cell(row_num, 9, h["val_idr"])
            if h["ticker"] in holding_errs:
                ws.cell(row_num, 10, holding_errs[h["ticker"]])
            else:
                ws.cell(row_num, 10, h["gl_idr"])
            ws.cell(row_num, 11, h["gl_pct"])
            ws.cell(row_num, 12, h["div_idr"])
            ws.cell(row_num, 13, h["tot_ret_pct"])
            ws.cell(row_num, 14, h["weight"])

        total_row = 30 if len(h_list) <= 16 else 14 + len(h_list)
        ws.cell(total_row, 1, "Total")
        ws.cell(total_row, 5, total_cost)
        ws.cell(total_row, 9, total_val)
        ws.cell(total_row, 10, total_val - total_cost)
        ws.cell(total_row, 11, (total_val - total_cost) / total_cost if total_cost else 0.0)
        ws.cell(total_row, 12, total_div)
        ws.cell(total_row, 13, (total_val - total_cost + total_div) / total_cost if total_cost else 0.0)

    tx_rows_generated: list[dict[str, Any]] = []
    if "Transactions" in include_tabs:
        ws = wb.create_sheet("Transactions")
        tx_headers = [
            "Date", "Platform", "Asset class", "Ticker", "Type", "Units",
            "Price (native)", "Currency", "Amount (native), optional",
            "FX to IDR, optional", "Amount (native)", "FX used",
            "Amount (IDR)", "Net invested (IDR)", "Units held change", "Note",
        ]
        for c_idx, h_name in enumerate(tx_headers, start=1):
            ws.cell(4, c_idx, h_name)

        first_d = dt.date.fromisoformat(first_tx_date)
        inc_d = dt.date.fromisoformat(inception_date) + dt.timedelta(days=1)
        nov_d = dt.date(2026, 11, 5)
        dec_d = dt.date(2026, 12, 10)

        for idx, h in enumerate(h_list):
            tkr = h["ticker"]
            fx_used = float(h["fx"])
            cost_idr = float(h["cost_idr"])
            amt_native = cost_idr / fx_used if fx_used else cost_idr
            units = float(h["units"])
            price_tx = (amt_native / units) if units else 0.0

            if tkr in ("ES3", "LION-SGD"):
                tx_date = first_d if tkr == "ES3" else first_d + dt.timedelta(days=15)
                tx_type = "Buy"
            elif tkr in ("SUCOR-USD", "FUSD", "USD-IBKR"):
                tx_date = nov_d
                tx_type = "Buy"
            elif tkr == "USDC":
                tx_date = dec_d
                tx_type = "Buy"
            else:
                tx_date = inc_d
                tx_type = "Opening"

            tx_note = h["note"]
            if pipe_newline_note and idx == 0:
                tx_note = pipe_newline_note

            tx_rows_generated.append({
                "date": tx_date,
                "platform": "BrokerA",
                "asset_class": h["asset_class"],
                "ticker": tkr,
                "type": tx_type,
                "units": units,
                "price_native": price_tx,
                "currency": h["currency"],
                "amount_opt": amt_native,
                "fx_opt": "" if tkr in missing_tx_fx else error_tx_fx.get(tkr, fx_used),
                "amount_used": amt_native,
                "fx_used": fx_used,
                "amount_idr": cost_idr,
                "net_invested_idr": cost_idr,
                "units_change": units,
                "note": tx_note,
            })
            if float(h["div_idr"]) > 0:
                div_amt_native = float(h["div_idr"]) / fx_used if fx_used else float(h["div_idr"])
                tx_rows_generated.append({
                    "date": dt.date(2026, 11, 23),
                    "platform": "BrokerA",
                    "asset_class": h["asset_class"],
                    "ticker": tkr,
                    "type": "Dividend",
                    "units": 0.0,
                    "price_native": None,
                    "currency": h["currency"],
                    "amount_opt": div_amt_native,
                    "fx_opt": "" if tkr in missing_tx_fx else fx_used,
                    "amount_used": div_amt_native,
                    "fx_used": fx_used,
                    "amount_idr": float(h["div_idr"]),
                    "net_invested_idr": 0.0,
                    "units_change": 0.0,
                    "note": "Synthetic dividend",
                })

        if extra_transactions:
            tx_rows_generated.extend(extra_transactions)

        if unsorted_transactions:
            late = [t for t in tx_rows_generated if t["date"] >= inc_d]
            early = [t for t in tx_rows_generated if t["date"] < inc_d]
            ordered = late + early
        else:
            ordered = sorted(tx_rows_generated, key=lambda x: x["date"])

        for r_idx, tx in enumerate(ordered, start=5):
            ws.cell(r_idx, 1, dt.datetime.combine(tx["date"], dt.time()))
            ws.cell(r_idx, 2, tx["platform"])
            ws.cell(r_idx, 3, tx["asset_class"])
            ws.cell(r_idx, 4, tx["ticker"])
            ws.cell(r_idx, 5, tx["type"])
            ws.cell(r_idx, 6, tx["units"])
            if tx["price_native"] is not None:
                ws.cell(r_idx, 7, tx["price_native"])
            ws.cell(r_idx, 8, tx["currency"])
            if tx["amount_opt"] is not None:
                ws.cell(r_idx, 9, tx["amount_opt"])
            if tx["fx_opt"] != "":
                ws.cell(r_idx, 10, tx["fx_opt"])
            ws.cell(r_idx, 11, tx["amount_used"])
            ws.cell(r_idx, 12, tx["fx_used"])
            ws.cell(r_idx, 13, tx["amount_idr"])
            ws.cell(r_idx, 14, tx["net_invested_idr"])
            ws.cell(r_idx, 15, tx["units_change"])
            ws.cell(r_idx, 16, tx["note"])

    if "Prices" in include_tabs:
        ws = wb.create_sheet("Prices")
        p_headers = ["Ticker", "Google Finance symbol", "Live price", "Manual price", "Price used", "Currency", "Note"]
        for c_idx, h_name in enumerate(p_headers, start=1):
            ws.cell(4, c_idx, h_name)
        p_idx = 0
        for h in h_list:
            if h["price"] is None:
                continue
            row_num = 5 + p_idx if p_idx < 15 else 14 + p_idx
            ws.cell(row_num, 1, h["ticker"])
            ws.cell(row_num, 2, h["gf"])
            is_manual = h["gf"] == "" or h["ticker"] == "ES3"
            if is_manual:
                ws.cell(row_num, 4, h["price"])
            else:
                ws.cell(row_num, 3, h["price"])
            ws.cell(row_num, 5, h["price"])
            ws.cell(row_num, 6, h["currency"])
            ws.cell(row_num, 7, h["note"])
            p_idx += 1

        ws.cell(31, 1, "FX rates to IDR")
        fx_headers = ["Currency", "Google Finance", "Live", "Manual", "FX used", "Notes"]
        for c_idx, h_name in enumerate(fx_headers, start=1):
            ws.cell(32, c_idx, h_name)
        fx_defs = [
            (33, "IDR", "", None, 1.0, 1.0, "Base currency"),
            (34, "USD", "CURRENCY:USDIDR", 18400.0, 16000.0, 18400.0, "Fallback approx"),
            (35, "SGD", "CURRENCY:SGDIDR", 14150.0, 13600.0, 14150.0, "Fallback approx"),
            (36, "CHF", "CURRENCY:CHFIDR", 21280.0, 21900.0, 21280.0, "Fallback approx"),
        ]
        for r_idx, ccy, gf, live, man, used, note in fx_defs:
            ws.cell(r_idx, 1, ccy)
            ws.cell(r_idx, 2, gf)
            if live is not None:
                ws.cell(r_idx, 3, live)
            ws.cell(r_idx, 4, man)
            ws.cell(r_idx, 5, used)
            ws.cell(r_idx, 6, note)

    if "Monthly" in include_tabs:
        ws = wb.create_sheet("Monthly")
        m_headers = [
            "Month start", "Month end", "Month", "Plan new money (IDR)", "Plan cumulative (IDR)",
            "Actual new money (IDR)", "Actual cumulative (IDR)", "Ahead / (behind) plan (IDR)", "Dividends + interest (IDR)",
        ]
        for c_idx, h_name in enumerate(m_headers, start=1):
            ws.cell(4, c_idx, h_name)
        plan_cumul = 0.0
        actual_cumul = 0.0
        for idx, (ym, plan_new) in enumerate(plan_rows, start=5):
            s_d, e_d = _month_bounds(ym)
            plan_cumul += plan_new
            act_new = (total_cost * 0.75 if ym == "2026-11" else (total_cost * 0.25 if ym == "2026-12" else 0.0))
            actual_cumul += act_new
            ws.cell(idx, 1, dt.datetime.combine(s_d, dt.time()))
            ws.cell(idx, 2, dt.datetime.combine(e_d, dt.time()))
            ws.cell(idx, 3, ym)
            ws.cell(idx, 4, plan_new)
            ws.cell(idx, 5, plan_cumul)
            ws.cell(idx, 6, act_new)
            ws.cell(idx, 7, actual_cumul)
            ws.cell(idx, 8, actual_cumul - plan_cumul)
            ws.cell(idx, 9, total_div if ym == "2026-11" else 0.0)

    if "Lists" in include_tabs:
        ws = wb.create_sheet("Lists")
        ws.cell(1, 1, "Asset class")
        ws.cell(1, 2, "Type")
        ws.cell(1, 3, "Currency")
        for idx, ac in enumerate(["Foreign ETF", "Foreign stock", "Mutual fund (reksa dana)", "Money market", "FX cash", "Crypto"], start=2):
            ws.cell(idx, 1, ac)
        for idx, tp in enumerate(["Opening", "Buy", "Sell", "Dividend", "Interest", "Fee"], start=2):
            ws.cell(idx, 2, tp)
        for idx, ccy in enumerate(["IDR", "USD", "SGD", "CHF"], start=2):
            ws.cell(idx, 3, ccy)

    if cell_notes:
        for (tab_name, row_i, col_i), note_txt in cell_notes.items():
            if tab_name in wb.sheetnames:
                wb[tab_name].cell(row_i, col_i).comment = Comment(note_txt, "test")

    if default_ws.title in wb.sheetnames and len(wb.sheetnames) > 1:
        wb.remove(default_ws)

    dest_xlsx.parent.mkdir(parents=True, exist_ok=True)
    wb.save(dest_xlsx)

    def _encode_cell(v: Any) -> Any:
        if v is None:
            return ""
        if isinstance(v, dt.datetime):
            return date_to_serial(v.date())
        if isinstance(v, dt.date):
            return date_to_serial(v)
        return v

    value_ranges = []
    sheets_meta = []
    for s_idx, name in enumerate(wb.sheetnames):
        ws = wb[name]
        max_r = ws.max_row or 1
        max_c = ws.max_column or 1
        rows_vals: list[list[Any]] = []
        row_data_meta: list[dict[str, Any]] = []
        for r in range(1, max_r + 1):
            r_vals = []
            c_meta = []
            for c in range(1, max_c + 1):
                cell = ws.cell(r, c)
                r_vals.append(_encode_cell(cell.value))
                entry: dict[str, Any] = {}
                if cell.comment:
                    entry["note"] = cell.comment.text
                c_meta.append(entry)
            rows_vals.append(r_vals)
            row_data_meta.append({"values": c_meta})
        value_ranges.append({
            "range": f"'{name}'!A1:Z{max_r}",
            "majorDimension": "ROWS",
            "values": rows_vals,
        })
        sheets_meta.append({
            "properties": {"sheetId": 1000 + s_idx, "title": name},
            "data": [{"rowData": row_data_meta}],
        })

    sheets_api_payload = {
        "batchGet": {"spreadsheetId": "synthetic-sheet-id", "valueRanges": value_ranges},
        "metadata": {
            "spreadsheetId": "synthetic-sheet-id",
            "properties": {"title": "Synthetic_Investment_Tracker", "locale": "id_ID", "timeZone": "Asia/Jakarta"},
            "sheets": sheets_meta,
        },
        "xlsx_bytes": dest_xlsx.read_bytes(),
    }

    return {
        "xlsx_path": dest_xlsx,
        "holdings": h_list,
        "total_cost_idr": total_cost,
        "total_val_idr": total_val,
        "total_div_idr": total_div,
        "sheets_api_payload": sheets_api_payload,
    }


def _make_yahoo_chart_payload(
    symbol: str,
    currency: str,
    dates: list[dt.date],
    closes: list[float | None],
    *,
    adjcloses: list[float | None] | None = None,
    regular_market_price: float | None = None,
    regular_market_time: int | None = None,
    dividends: list[tuple[dt.date, float]] | None = None,
    splits: list[tuple[dt.date, int, int]] | None = None,
    exchange: str = "NYQ",
) -> dict[str, Any]:
    timestamps = [int(dt.datetime.combine(d, dt.time(21, 0), tzinfo=dt.timezone.utc).timestamp()) for d in dates]
    adj = adjcloses if adjcloses is not None else list(closes)
    last_valid = next((c for c in reversed(closes) if c is not None), 1.0)
    reg_price = regular_market_price if regular_market_price is not None else float(last_valid)
    reg_time = regular_market_time if regular_market_time is not None else timestamps[-1]

    events: dict[str, Any] = {}
    if dividends:
        div_map = {}
        for d_date, amt in dividends:
            ts = int(dt.datetime.combine(d_date, dt.time(14, 30), tzinfo=dt.timezone.utc).timestamp())
            div_map[str(ts)] = {"amount": float(amt), "date": ts}
        events["dividends"] = div_map
    if splits:
        split_map = {}
        for s_date, num, den in splits:
            ts = int(dt.datetime.combine(s_date, dt.time(14, 30), tzinfo=dt.timezone.utc).timestamp())
            split_map[str(ts)] = {"date": ts, "numerator": num, "denominator": den, "splitRatio": f"{num}:{den}"}
        events["splits"] = split_map

    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "currency": currency,
                        "symbol": symbol,
                        "exchangeName": exchange,
                        "regularMarketPrice": reg_price,
                        "regularMarketTime": reg_time,
                    },
                    "timestamp": timestamps,
                    "events": events,
                    "indicators": {
                        "quote": [{"open": closes, "high": closes, "low": closes, "close": closes, "volume": [100000] * len(closes)}],
                        "adjclose": [{"adjclose": adj}],
                    },
                }
            ],
            "error": None,
        }
    }


def build_offline_cache(
    cache_dir: Path,
    *,
    as_of: str = "2026-12-22",
    n_days: int = 620,
    include_frankfurter: bool = True,
    include_er_api: bool = True,
    trailing_none_tickers: set[str] | None = None,
    regular_price_only_tickers: set[str] | None = None,
    yahoo_fx_spikes: bool = False,
    yahoo_spot_bad_cross: bool = False,
    hdv_split_and_monthly: bool = False,
    vym_yearend_shift: bool = False,
    equity_drawdown_pct: float = 0.0,
    mover_spike: tuple[str, float] | None = None,
    zero_div_tickers: set[str] | None = None,
    fx_at_3y_extreme: str | None = None,
    monotonic_trend_ticker: tuple[str, str] | None = None,
    corrupt_tickers: set[str] | None = None,
    es3_mkt_price: float = 4.889,
    usdidr_spot: float = 18432.75,
    sgdidr_spot: float = 14158.78,
    chfidr_spot: float = 21288.50,
    collinear_pair_mode: bool = False,
    zero_vol_mode: bool = False,
) -> Path:
    """Build deterministic Yahoo v8 + Frankfurter + open.er-api offline cache."""
    yahoo_dir = cache_dir / "yahoo"
    yahoo_dir.mkdir(parents=True, exist_ok=True)

    end_d = dt.date.fromisoformat(as_of)
    all_dates = [end_d - dt.timedelta(days=i) for i in range(int(n_days * 1.45), -1, -1)]
    biz_dates = [d for d in all_dates if d.weekday() < 5][-n_days:]
    crypto_dates = [d for d in all_dates if d >= biz_dates[0]]
    n_biz = len(biz_dates)

    def _series(base: float, drift: float, vol: float, phase: float, freq: float = 0.17) -> list[float]:
        if zero_vol_mode:
            return [base] * n_biz
        vals = [base]
        for i in range(1, n_biz):
            shock = drift + vol * math.sin(i * freq + phase) + (vol * 0.5) * math.cos(i * (freq * 1.7) + phase)
            vals.append(max(0.01, vals[-1] * (1.0 + shock)))
        return vals

    usdidr_raw = _series(16000.0, 0.00008, 0.0028, 0.3)
    usdidr_vals = [v * (usdidr_spot / usdidr_raw[-1]) for v in usdidr_raw]

    if fx_at_3y_extreme == "max":
        usdidr_vals = [17200.0 + i * 1.8 for i in range(n_biz - 1)] + [18950.0]
    elif fx_at_3y_extreme == "min":
        usdidr_vals = [18900.0 - i * 1.8 for i in range(n_biz - 1)] + [17100.0]

    usdsgd_vals = _series(1.32, -0.00002, 0.0018, 1.1)
    usdsgd_vals = [v * ((usdidr_vals[-1] / sgdidr_spot) / usdsgd_vals[-1]) for v in usdsgd_vals]

    usdchf_vals = _series(0.88, -0.00003, 0.0022, 2.0)
    usdchf_vals = [v * ((usdidr_vals[-1] / chfidr_spot) / usdchf_vals[-1]) for v in usdchf_vals]

    sgdidr_vals = [u / s for u, s in zip(usdidr_vals, usdsgd_vals)]
    chfidr_vals = [u / c for u, c in zip(usdidr_vals, usdchf_vals)]

    if include_frankfurter:
        rates = {
            d.isoformat(): {"IDR": round(idr_v, 4), "SGD": round(sgd_v, 6), "CHF": round(chf_v, 6)}
            for d, idr_v, sgd_v, chf_v in zip(biz_dates, usdidr_vals, usdsgd_vals, usdchf_vals)
        }
        (cache_dir / "frankfurter_fx.json").write_text(json.dumps({
            "amount": 1.0,
            "base": "USD",
            "start_date": biz_dates[0].isoformat(),
            "end_date": biz_dates[-1].isoformat(),
            "rates": rates,
        }, indent=2))

    if include_er_api:
        (cache_dir / "er_api_latest.json").write_text(json.dumps({
            "result": "success",
            "base_code": "USD",
            "rates": {
                "IDR": round(usdidr_vals[-1], 4),
                "SGD": round(usdsgd_vals[-1], 6),
                "CHF": round(usdchf_vals[-1], 6),
            },
        }, indent=2))

    y_usdidr = list(usdidr_vals)
    y_sgdidr = list(sgdidr_vals)
    y_chfidr = list(chfidr_vals)
    if yahoo_fx_spikes:
        for idx in (n_biz - 35, n_biz - 20, n_biz - 8):
            if 5 < idx < n_biz - 2:
                y_usdidr[idx] *= 0.958
                y_sgdidr[idx] *= 0.956
                y_chfidr[idx] *= 0.955

    fx_spot_usdidr = y_usdidr[-1] * (1.04 if yahoo_spot_bad_cross else 1.0)
    for sym, ccy, vals, reg_p in [
        ("USDIDR=X", "IDR", y_usdidr, fx_spot_usdidr),
        ("IDR=X", "IDR", y_usdidr, fx_spot_usdidr),
        ("SGDIDR=X", "IDR", y_sgdidr, y_sgdidr[-1]),
        ("CHFIDR=X", "IDR", y_chfidr, y_chfidr[-1]),
        ("USDSGD=X", "SGD", usdsgd_vals, usdsgd_vals[-1]),
        ("USDCHF=X", "CHF", usdchf_vals, usdchf_vals[-1]),
    ]:
        (yahoo_dir / f"{safe_symbol(sym)}_1d.json").write_text(
            json.dumps(_make_yahoo_chart_payload(sym, ccy, biz_dates, vals, regular_market_price=reg_p, exchange="CCY"))
        )

    trailing_none = trailing_none_tickers or set()
    reg_only = regular_price_only_tickers or set()
    zero_divs = zero_div_tickers or set()
    corrupt = corrupt_tickers or set()

    ticker_defs: dict[str, tuple[str, float, float, float, float, str]] = {
        "SPY": ("USD", 728.70, 0.0004, 0.0085, 0.1, "PCX"),
        "QQQ": ("USD", 669.19, 0.0005, 0.0115, 0.4, "NGM"),
        "VYM": ("USD", 158.70, 0.0003, 0.0070, 0.8, "PCX"),
        "HDV": ("USD", 29.97, 0.00025, 0.0068, 1.3, "PCX"),
        "META": ("USD", 732.04, 0.0006, 0.0150, 1.9, "NMS"),
        "FUSD.L": ("USD", 12.9775, 0.0003, 0.0075, 2.3, "LSE"),
        "ES3.SI": ("SGD", es3_mkt_price, 0.0002, 0.0065, 2.7, "SES"),
        "^JKSE": ("IDR", 5220.65, 0.00015, 0.0075, 3.1, "JKT"),
        "EMLC": ("USD", 23.91, 0.0001, 0.0045, 3.5, "PCX"),
        "^GSPC": ("USD", 7349.16, 0.0004, 0.0085, 0.1, "SNP"),
        "^IXIC": ("USD", 24745.98, 0.0005, 0.0115, 0.4, "NIM"),
        "^STI": ("SGD", 4794.76, 0.0002, 0.0065, 2.7, "SES"),
    }

    spy_series = None
    for sym, (ccy, target_last, drift, vol, phase, exch) in ticker_defs.items():
        if sym in corrupt:
            (yahoo_dir / f"{safe_symbol(sym)}_1d.json").write_text("{corrupt json")
            continue

        if collinear_pair_mode and sym == "VYM" and spy_series is not None:
            closes: list[float | None] = [round(float(v) * (target_last / float(spy_series[-1])), 4) for v in spy_series]
        else:
            raw = _series(target_last * 0.82, drift, vol, phase)
            scale = target_last / raw[-1]
            closes = [round(v * scale, 4) for v in raw]
            if sym == "SPY":
                spy_series = list(closes)

        if monotonic_trend_ticker and monotonic_trend_ticker[0] == sym:
            direction = monotonic_trend_ticker[1]
            if direction == "up":
                closes = [round(target_last * (0.65 + 0.35 * (i / (n_biz - 1))), 4) for i in range(n_biz)]
            else:
                closes = [round(target_last * (1.35 - 0.35 * (i / (n_biz - 1))), 4) for i in range(n_biz)]

        if equity_drawdown_pct > 0 and sym in ("SPY", "QQQ", "VYM", "HDV", "META", "FUSD.L"):
            closes[-1] = round(float(closes[-2]) * (1.0 - equity_drawdown_pct), 4)

        if mover_spike and mover_spike[0] == sym:
            closes[-1] = round(float(closes[-2]) * (1.0 + mover_spike[1]), 4)

        divs: list[tuple[dt.date, float]] = []
        splits: list[tuple[dt.date, int, int]] = []
        adj_for_payload = list(closes)

        if sym not in zero_divs:
            if sym == "VYM":
                if vym_yearend_shift:
                    divs = [
                        (end_d - dt.timedelta(days=465), 0.85),
                        (end_d - dt.timedelta(days=375), 0.86),
                        (end_d - dt.timedelta(days=280), 0.87),
                        (end_d - dt.timedelta(days=185), 0.88),
                        (end_d - dt.timedelta(days=95), 0.89),
                    ]
                else:
                    divs = [
                        (end_d - dt.timedelta(days=360), 0.85),
                        (end_d - dt.timedelta(days=270), 0.86),
                        (end_d - dt.timedelta(days=180), 0.87),
                        (end_d - dt.timedelta(days=90), 0.89),
                    ]
            elif sym == "HDV":
                if hdv_split_and_monthly:
                    split_d = dt.date(2026, 4, 29)
                    splits = [(split_d, 5, 1)]
                    adj_for_payload = list(closes)
                    closes = [round(float(c_v) * 5.0, 4) if d_i < split_d else c_v for d_i, c_v in zip(biz_dates, closes)]
                    divs = [
                        (dt.date(2025, 12, 18), 1.10),
                        (dt.date(2026, 3, 20), 1.15),
                        (dt.date(2026, 7, 15), 0.08),
                        (dt.date(2026, 8, 15), 0.08),
                        (dt.date(2026, 9, 15), 0.08),
                        (dt.date(2026, 10, 15), 0.09),
                        (dt.date(2026, 11, 15), 0.09),
                        (dt.date(2026, 12, 15), 0.10),
                    ]
                else:
                    divs = [
                        (end_d - dt.timedelta(days=90), 0.10),
                        (end_d - dt.timedelta(days=60), 0.10),
                        (end_d - dt.timedelta(days=30), 0.10),
                        (end_d - dt.timedelta(days=5), 0.10),
                    ]
            elif sym == "SPY":
                divs = [
                    (end_d - dt.timedelta(days=275), 1.80),
                    (end_d - dt.timedelta(days=185), 1.85),
                    (end_d - dt.timedelta(days=95), 1.90),
                    (end_d - dt.timedelta(days=4), 2.30),
                ]
            elif sym == "ES3.SI":
                divs = [
                    (end_d - dt.timedelta(days=310), 0.085),
                    (end_d - dt.timedelta(days=130), 0.093),
                ]

        true_last_close = float(closes[-1])
        true_prev_close = float(closes[-2]) if len(closes) >= 2 and closes[-2] is not None else true_last_close * 0.999
        true_prev2_close = float(closes[-3]) if len(closes) >= 3 and closes[-3] is not None else true_prev_close

        if sym in trailing_none:
            closes[-1] = None
            adj_for_payload[-1] = None
            if sym == "FUSD.L" and len(closes) >= 3:
                closes[-2] = None
                adj_for_payload[-2] = None
            h1_dates = [biz_dates[-3], biz_dates[-2], biz_dates[-1]]
            h1_closes = [true_prev2_close, true_prev_close, true_last_close]
            (yahoo_dir / f"{safe_symbol(sym)}_1h.json").write_text(
                json.dumps(_make_yahoo_chart_payload(
                    sym, ccy, h1_dates, h1_closes,
                    regular_market_price=true_last_close, exchange=exch,
                ))
            )

        if sym in reg_only:
            closes[-1] = None
            adj_for_payload[-1] = None
            reg_ts = int(dt.datetime.combine(biz_dates[-1], dt.time(21, 30), tzinfo=dt.timezone.utc).timestamp())
        else:
            reg_ts = int(dt.datetime.combine(biz_dates[-1], dt.time(21, 0), tzinfo=dt.timezone.utc).timestamp())

        payload = _make_yahoo_chart_payload(
            sym, ccy, biz_dates, closes,
            adjcloses=adj_for_payload,
            regular_market_price=true_last_close,
            regular_market_time=reg_ts,
            dividends=divs,
            splits=splits,
            exchange=exch,
        )
        (yahoo_dir / f"{safe_symbol(sym)}_1d.json").write_text(json.dumps(payload))

    tnx_vals: list[float | None] = [5.0 if zero_vol_mode else round(4.5 + 0.5 * math.sin(i * 0.05), 3) for i in range(n_biz)]
    tnx_vals[-1] = 5.011
    (yahoo_dir / "^TNX_1d.json").write_text(
        json.dumps(_make_yahoo_chart_payload("^TNX", "USD", biz_dates, tnx_vals, regular_market_price=5.011, exchange="CGI"))
    )

    n_cry = len(crypto_dates)
    sol_vals: list[float | None] = [60.0]
    for i in range(1, n_cry):
        step = 0.0 if zero_vol_mode else 0.018 * math.sin(i * 0.29)
        sol_vals.append(round(max(5.0, float(sol_vals[-1]) * (1.0 + step)), 4))
    sol_scale = 60.0 / float(sol_vals[-1])
    sol_vals = [round(float(v) * sol_scale, 4) for v in sol_vals]
    if mover_spike and mover_spike[0] == "SOL-USD":
        sol_vals[-1] = round(float(sol_vals[-2]) * (1.0 + mover_spike[1]), 4)
    (yahoo_dir / "SOL-USD_1d.json").write_text(
        json.dumps(_make_yahoo_chart_payload("SOL-USD", "USD", crypto_dates, sol_vals, regular_market_price=float(sol_vals[-1]), exchange="CCC"))
    )

    return cache_dir


# ---------------------------------------------------------------------------
# Ephemeral local HTTP mock servers + subprocess CLI runners
# ---------------------------------------------------------------------------

class _MockHTTPHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length > 0 else b""
        parsed = urllib.parse.urlparse(self.path)
        self.server.recorded_requests.append({
            "method": method,
            "path": parsed.path,
            "query": urllib.parse.parse_qs(parsed.query),
            "headers": dict(self.headers),
            "body": body,
        })
        status, ctype, payload = self.server.responder(method, parsed.path, parsed.query, body, self.headers)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")


class _MockServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def start_mock_server(responder: Any) -> tuple[_MockServer, int]:
    srv = _MockServer(("127.0.0.1", 0), _MockHTTPHandler)
    srv.responder = responder
    srv.recorded_requests = []
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def make_sheets_http_responder(payload: dict[str, Any], *, sheets_status: int = 200, drive_status: int = 200):
    def responder(method: str, path: str, query: str, body: bytes, headers: Any) -> tuple[int, str, bytes]:
        if path.startswith("/sheets.googleapis.com/"):
            if sheets_status != 200:
                return sheets_status, "application/json", json.dumps({"error": {"code": sheets_status, "message": "Mock error"}}).encode()
            if "values:batchGet" in path:
                return 200, "application/json", json.dumps(payload["batchGet"]).encode()
            return 200, "application/json", json.dumps(payload["metadata"]).encode()
        if path.startswith("/www.googleapis.com/drive/"):
            if drive_status != 200:
                return drive_status, "application/json", json.dumps({"error": {"code": drive_status}}).encode()
            return 200, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", payload["xlsx_bytes"]
        return 404, "application/json", b'{"error":"not found"}'
    return responder


def make_telegram_http_responder(*, status: int = 200, ok: bool = True):
    def responder(method: str, path: str, query: str, body: bytes, headers: Any) -> tuple[int, str, bytes]:
        if status != 200 or not ok:
            return status, "application/json", json.dumps({"ok": False, "description": "Mock Telegram error"}).encode()
        return 200, "application/json", json.dumps({"ok": True, "result": {"message_id": 1}}).encode()
    return responder


def run_cli_subprocess(
    script_name: str,
    args: list[str],
    *,
    env_overrides: dict[str, str] | None = None,
    cwd: Path = REPO_ROOT,
    offline_no_net: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if offline_no_net:
        env["HTTP_PROXY"] = "http://127.0.0.1:1"
        env["HTTPS_PROXY"] = "http://127.0.0.1:1"
        env["ALL_PROXY"] = "http://127.0.0.1:1"
    if env_overrides:
        env.update(env_overrides)
    cmd = [PYTHON_BIN, str(REPO_ROOT / script_name), *args]
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=90)


def run_cli_with_http_mock(
    script_name: str,
    args: list[str],
    mock_port: int,
    *,
    env_overrides: dict[str, str] | None = None,
    block_imports: tuple[str, ...] = (),
    fixed_utc_iso: str | None = None,
    cwd: Path = REPO_ROOT,
) -> subprocess.CompletedProcess[str]:
    """Run a CLI script as __main__ in a subprocess with HTTP redirected to local mock_port."""
    harness = f"""
import datetime as _dt
import importlib.abc
import runpy
import sys
import urllib.parse

_PORT = {mock_port}
_BLOCKED = set({list(block_imports)!r})
_FIXED_UTC = {fixed_utc_iso!r}

if _BLOCKED:
    class _Blocker(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path, target=None):
            if fullname.split(".")[0] in _BLOCKED:
                raise ImportError(f"Blocked import in E2E test: {{fullname}}")
            return None
    sys.meta_path.insert(0, _Blocker())

if _FIXED_UTC:
    _target_dt = _dt.datetime.fromisoformat(_FIXED_UTC.replace("Z", "+00:00"))
    _orig_dt = _dt.datetime
    class _FrozenDatetime(_orig_dt):
        @classmethod
        def now(cls, tz=None):
            return _target_dt.replace(tzinfo=None) if tz is None else _target_dt.astimezone(tz)
        @classmethod
        def utcnow(cls):
            return _target_dt.replace(tzinfo=None)
    _orig_date = _dt.date
    class _FrozenDate(_orig_date):
        @classmethod
        def today(cls):
            return _target_dt.date()
    _dt.datetime = _FrozenDatetime
    _dt.date = _FrozenDate

import requests
_orig_request = requests.Session.request
def _mock_request(self, method, url, **kwargs):
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc in ("sheets.googleapis.com", "www.googleapis.com", "oauth2.googleapis.com", "api.telegram.org"):
        new_url = f"http://127.0.0.1:{{_PORT}}/{{parsed.netloc}}{{parsed.path}}"
        if parsed.query:
            new_url += f"?{{parsed.query}}"
        url = new_url
    return _orig_request(self, method, url, **kwargs)
requests.Session.request = _mock_request

try:
    from google.oauth2 import service_account
    class _DummyCreds:
        def __init__(self):
            self.token = "synthetic-e2e-token"
        def refresh(self, request):
            self.token = "synthetic-e2e-token"
    service_account.Credentials.from_service_account_info = classmethod(lambda cls, info, scopes=None: _DummyCreds())
except ImportError:
    pass

sys.argv = [{str(REPO_ROOT / script_name)!r}] + {args!r}
runpy.run_path({str(REPO_ROOT / script_name)!r}, run_name="__main__")
"""
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [PYTHON_BIN, "-c", harness],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )


def inspect_png(path: Path) -> dict[str, Any]:
    """Pure-Python PNG header/IHDR/chunk validator (zero Pillow dependency)."""
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"{path} missing PNG magic header"
    assert len(data) > 10_000, f"{path} unexpectedly small ({len(data)} bytes)"
    ihdr_len, ihdr_type = struct.unpack(">I4s", data[8:16])
    assert ihdr_type == b"IHDR" and ihdr_len == 13
    width, height, bit_depth, color_type, _, _, _ = struct.unpack(">IIBBBBB", data[16:29])
    assert b"IDAT" in data, f"{path} missing IDAT chunk"
    assert b"IEND" in data, f"{path} missing IEND chunk"
    return {
        "width": width,
        "height": height,
        "bit_depth": bit_depth,
        "color_type": color_type,
        "size_bytes": len(data),
    }


def make_portfolio_json_from_xlsx(
    tmp_path: Path,
    *,
    holdings: list[dict[str, Any]] | None = None,
    as_of: str = "2026-12-22",
    subdir: str = "base",
    **wb_kwargs: Any,
) -> tuple[Path, dict[str, Any]]:
    """Build synthetic .xlsx and run fetch_sheet.py --xlsx, returning (portfolio_json_path, build_meta)."""
    base = tmp_path / subdir
    xlsx_path = base / "synthetic_tracker.xlsx"
    meta = build_synthetic_workbook(xlsx_path, as_of=as_of, holdings=holdings, **wb_kwargs)
    out_md = base / "work" / "portfolio.md"
    out_json = base / "work" / "portfolio.json"
    proc = run_cli_subprocess("fetch_sheet.py", [str(out_md), "--json", str(out_json), "--xlsx", str(xlsx_path)])
    assert proc.returncode == 0, f"fetch_sheet.py failed: {proc.stderr}\n{proc.stdout}"
    return out_json, meta


def write_custom_instruments_yaml(
    dest: Path,
    *,
    risk_free_rate_idr: float = 0.055,
    risk_free_rate_usd: float = 0.040,
    target_currency_weights: dict[str, float] | None = None,
    no_new_buys_currencies: list[str] | None = None,
    wht_us: float = 0.15,
    abf_duration: float = 5.5,
    abf_convexity: float = 40.0,
    weekly_weekday: int = 6,
    extra_instruments: dict[str, dict[str, Any]] | None = None,
) -> Path:
    """Create a valid instruments.yaml matching PROJECT.md / survey_3 spec in tmp_path."""
    targets = target_currency_weights or {"USD": 0.55, "SGD": 0.25, "CHF": 0.10, "IDR": 0.10}
    no_buys = no_new_buys_currencies if no_new_buys_currencies is not None else ["CHF"]
    doc: dict[str, Any] = {
        "settings": {
            "base_currency": "IDR",
            "risk_free_rate_idr": risk_free_rate_idr,
            "risk_free_rate_usd": risk_free_rate_usd,
            "weekly_deep_dive_weekday": weekly_weekday,
            "target_currency_weights": targets,
            "no_new_buys_currencies": no_buys,
            "benchmarks": [
                {"id": "BM_IDR_RF", "type": "constant_rate", "rate_annual": risk_free_rate_idr, "label": "IDR Risk-Free"},
                {"id": "BM_USD_CASH", "type": "fx_plus_rate", "fx_ccy": "USD", "rate_annual": risk_free_rate_usd, "label": "USD Cash + T-Bill"},
                {
                    "id": "BM_TARGET_BASKET",
                    "type": "weighted_proxies",
                    "label": "Target Basket (55/25/10/10)",
                    "components": {
                        "SPY": 0.385,
                        "USD_MMF": 0.165,
                        "ES3.SI": 0.050,
                        "SGD_MMF": 0.200,
                        "CHF_CASH": 0.100,
                        "ABF_PROXY": 0.085,
                        "^JKSE": 0.015,
                    },
                },
            ],
        },
        "instruments": {
            "VYM": {"yahoo": "VYM", "quote_ccy": "USD", "econ_ccy": "USD", "econ_class": "equity_us", "risk_mode": "market_total_return", "wht": wht_us},
            "HDV": {"yahoo": "HDV", "quote_ccy": "USD", "econ_ccy": "USD", "econ_class": "equity_us", "risk_mode": "market_total_return", "wht": wht_us},
            "SPY": {"yahoo": "SPY", "quote_ccy": "USD", "econ_ccy": "USD", "econ_class": "equity_us", "risk_mode": "market_total_return", "wht": wht_us},
            "QQQ": {"yahoo": "QQQ", "quote_ccy": "USD", "econ_ccy": "USD", "econ_class": "equity_us", "risk_mode": "market_total_return", "wht": wht_us},
            "META": {"yahoo": "META", "quote_ccy": "USD", "econ_ccy": "USD", "econ_class": "equity_us", "risk_mode": "market_total_return", "wht": wht_us},
            "FUSD": {"yahoo": "FUSD.L", "quote_ccy": "USD", "econ_ccy": "USD", "econ_class": "equity_us", "risk_mode": "market_total_return", "wht": wht_us},
            "ES3": {"yahoo": "ES3.SI", "quote_ccy": "SGD", "econ_ccy": "SGD", "econ_class": "equity_sg", "risk_mode": "market_total_return", "wht": 0.00},
            "SOL": {"yahoo": "SOL-USD", "quote_ccy": "USD", "econ_ccy": "USD", "econ_class": "crypto", "risk_mode": "crypto_usd", "wht": 0.00},
            "USDC": {"yahoo": None, "quote_ccy": "USD", "econ_ccy": "USD", "econ_class": "yielding_cash", "risk_mode": "constant_yield_fx", "carry_apr": 0.0525},
            "SUCOR-USD": {"yahoo": None, "quote_ccy": "USD", "econ_ccy": "USD", "econ_class": "mmf_usd", "risk_mode": "constant_yield_fx", "carry_apr": 0.0450, "nav_vol_ann": 0.002},
            "LION-SGD": {"yahoo": None, "quote_ccy": "SGD", "econ_ccy": "SGD", "econ_class": "mmf_sgd", "risk_mode": "constant_yield_fx", "carry_apr": 0.0280, "nav_vol_ann": 0.002},
            "USD-IBKR": {"yahoo": None, "quote_ccy": "USD", "econ_ccy": "USD", "econ_class": "zero_cash", "risk_mode": "fx_only", "carry_apr": 0.0},
            "SGD": {"yahoo": None, "quote_ccy": "SGD", "econ_ccy": "SGD", "econ_class": "zero_cash", "risk_mode": "fx_only", "carry_apr": 0.0},
            "CHF": {"yahoo": None, "quote_ccy": "CHF", "econ_ccy": "CHF", "econ_class": "zero_cash", "risk_mode": "fx_only", "carry_apr": 0.0, "no_new_buys": ("CHF" in no_buys)},
            "SUCOR-EQ": {"yahoo": None, "quote_ccy": "IDR", "econ_ccy": "IDR", "econ_class": "equity_id", "risk_mode": "proxy_ticker", "proxy_yahoo": "^JKSE", "is_proxy": True, "carry_apr": 0.0},
            "ABF-IBIF": {"yahoo": None, "quote_ccy": "IDR", "econ_ccy": "IDR", "econ_class": "bond_id", "risk_mode": "synthetic_bond", "proxy_yahoo": "EMLC", "is_proxy": True, "duration_years": abf_duration, "convexity": abf_convexity, "ytm_apr": 0.072},
        },
    }
    if extra_instruments:
        doc["instruments"].update(extra_instruments)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(yaml.safe_dump(doc, sort_keys=False))
    return dest


def run_analytics_cli(
    tmp_path: Path,
    portfolio_json: Path,
    cache_dir: Path,
    *,
    instruments_yaml: Path | None = None,
    prev_snapshot: Path | None = None,
    mode: str = "weekly",
    as_of: str = "2026-12-22",
    subdir: str = "analytics_out",
    expect_ok: bool = True,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None, Path]:
    out_dir = tmp_path / subdir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / "quant_summary.json"
    out_md = out_dir / "analytics_summary.md"
    snap_out = out_dir / "daily_snapshot.json"
    inst = instruments_yaml if instruments_yaml is not None else (REPO_ROOT / "instruments.yaml")
    args = [
        "--portfolio", str(portfolio_json),
        "--instruments", str(inst),
        "--out-json", str(out_json),
        "--out-md", str(out_md),
        "--snapshot-out", str(snap_out),
        "--mode", mode,
        "--as-of", as_of,
        "--offline-cache", str(cache_dir),
    ]
    if prev_snapshot is not None:
        args.extend(["--prev-snapshot", str(prev_snapshot)])
    proc = run_cli_subprocess("analytics.py", args, offline_no_net=True)
    if expect_ok:
        assert proc.returncode == 0, f"analytics.py failed: {proc.stderr}\n{proc.stdout}"
        return proc, json.loads(out_json.read_text()), snap_out
    return proc, None, snap_out


def run_charts_cli(
    summary_json: Path,
    out_dir: Path,
    *,
    mode: str = "auto",
    expect_ok: bool = True,
) -> subprocess.CompletedProcess[str]:
    args = ["--summary", str(summary_json), "--out-dir", str(out_dir), "--mode", mode]
    proc = run_cli_subprocess("charts.py", args, offline_no_net=True)
    if expect_ok:
        assert proc.returncode == 0, f"charts.py failed: {proc.stderr}\n{proc.stdout}"
    return proc
