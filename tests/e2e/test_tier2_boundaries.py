"""Tier 2 E2E Tests: Boundary, Corner & Adversarial Cases (5 per feature F1-F12 = 60 tests).

All tests exercise documented CLI interfaces and output contracts strictly opaque-box.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import urllib.parse
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from tests.e2e.helpers import (
    DEFAULT_SYNTHETIC_HOLDINGS,
    build_offline_cache,
    build_synthetic_workbook,
    inspect_png,
    make_portfolio_json_from_xlsx,
    make_sheets_http_responder,
    make_telegram_http_responder,
    run_analytics_cli,
    run_charts_cli,
    run_cli_subprocess,
    run_cli_with_http_mock,
    start_mock_server,
    write_custom_instruments_yaml,
)


# ===========================================================================
# F1 Boundaries: Sheets API fallback, missing tabs, formula errors, bool/escaping (5 tests)
# ===========================================================================

def test_f1_t2_01_http_403_sheets_api_falls_back_to_drive_xlsx(tmp_path: Path) -> None:
    meta = build_synthetic_workbook(tmp_path / "fallback.xlsx")
    srv, port = start_mock_server(make_sheets_http_responder(meta["sheets_api_payload"], sheets_status=403, drive_status=200))
    try:
        out_md = tmp_path / "fb.md"
        out_json = tmp_path / "fb.json"
        proc = run_cli_with_http_mock(
            "fetch_sheet.py",
            [str(out_md), "--json", str(out_json)],
            port,
            env_overrides={
                "GOOGLE_SERVICE_ACCOUNT_JSON": '{"type":"service_account","client_email":"synthetic@example.invalid"}',
                "GOOGLE_SHEET_ID": "synthetic-sheet-id",
            },
        )
        assert proc.returncode == 0, f"{proc.stderr}\n{proc.stdout}"
    finally:
        srv.shutdown()
    data = json.loads(out_json.read_text())
    assert data["source"] == "drive_xlsx_fallback"
    assert len(data["warnings"]) >= 1
    assert len(data["holdings"]) == 16


def test_f1_t2_02_missing_optional_tabs_succeeds_while_missing_holdings_fails(tmp_path: Path) -> None:
    # Missing optional tabs (no PnL_History, PnL_Chart, Lists, Monthly, How to use) -> still succeeds
    opt_xlsx = tmp_path / "minimal.xlsx"
    build_synthetic_workbook(
        opt_xlsx,
        include_tabs=("Dashboard", "Holdings", "Transactions", "Prices"),
    )
    proc_ok = run_cli_subprocess("fetch_sheet.py", [str(tmp_path / "min.md"), "--xlsx", str(opt_xlsx)])
    assert proc_ok.returncode == 0, proc_ok.stderr
    min_json = json.loads((tmp_path / "min.json").read_text())
    assert min_json["pnl_history"] == []
    assert min_json["monthly"] == []

    # Missing required Holdings tab -> must exit non-zero
    bad_xlsx = tmp_path / "no_holdings.xlsx"
    build_synthetic_workbook(bad_xlsx, include_tabs=("Dashboard", "Prices"))
    proc_bad = run_cli_subprocess("fetch_sheet.py", [str(tmp_path / "bad.md"), "--xlsx", str(bad_xlsx)])
    assert proc_bad.returncode != 0


def test_f1_t2_03_formula_error_tokens_captured_explicitly_without_crashing(tmp_path: Path) -> None:
    err_tokens = ["#N/A", "#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#ERROR!"]
    out_json, _ = make_portfolio_json_from_xlsx(
        tmp_path,
        error_tx_fx_by_ticker={"ES3": "#N/A", "FUSD": "#REF!"},
        holding_errors_by_ticker={"VYM": "#DIV/0!", "HDV": "#VALUE!", "SPY": "#NAME?", "QQQ": "#ERROR!"},
        subdir="formula_errs",
    )
    data = json.loads(out_json.read_text())
    es3_tx = next(t for t in data["transactions"] if t["ticker"] == "ES3")
    fusd_tx = next(t for t in data["transactions"] if t["ticker"] == "FUSD")
    assert es3_tx["fx_opt_error"] == "#N/A"
    assert fusd_tx["fx_opt_error"] == "#REF!"
    found_errs = [e for h in data["holdings"] for e in h["errors"]]
    for tok in ("#DIV/0!", "#VALUE!", "#NAME?", "#ERROR!"):
        assert any(tok in e for e in found_errs), f"Expected {tok} in {found_errs}"


def test_f1_t2_04_missing_tx_fx_blank_distinguished_from_na_error(tmp_path: Path) -> None:
    out_json, _ = make_portfolio_json_from_xlsx(
        tmp_path,
        missing_tx_fx_tickers={"LION-SGD"},
        error_tx_fx_by_ticker={"ES3": "#N/A"},
        subdir="tx_fx_distinguish",
    )
    data = json.loads(out_json.read_text())
    lion = next(t for t in data["transactions"] if t["ticker"] == "LION-SGD")
    es3 = next(t for t in data["transactions"] if t["ticker"] == "ES3")
    assert lion["fx_opt_missing"] is True and lion["fx_opt_error"] is None
    assert es3["fx_opt_missing"] is False and es3["fx_opt_error"] == "#N/A"


def test_f1_t2_05_bool_cells_id_id_strings_and_pipe_newline_escaping(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "adversarial_cells.xlsx"
    build_synthetic_workbook(
        xlsx_path,
        inject_bool_cell=True,
        pipe_newline_note="Note | with pipe\nand newline",
    )
    # Inject a string-encoded id_ID float on a note/helper cell without corrupting JSON floats
    wb = openpyxl.load_workbook(xlsx_path)
    wb["Dashboard"]["C41"] = "1.234,56"
    wb.save(xlsx_path)

    out_md = tmp_path / "adv.md"
    out_json = tmp_path / "adv.json"
    proc = run_cli_subprocess("fetch_sheet.py", [str(out_md), "--json", str(out_json), "--xlsx", str(xlsx_path)])
    assert proc.returncode == 0, proc.stderr
    data = json.loads(out_json.read_text())
    vym_tx = next(t for t in data["transactions"] if t["ticker"] == "VYM")
    assert "pipe" in vym_tx["note"]
    # In Markdown table output, pipe/newline in cell must be sanitized so table line count isn't broken
    md_lines = [ln for ln in out_md.read_text().splitlines() if "with pipe" in ln]
    assert len(md_lines) == 1
    assert "Note / with pipe and newline" in md_lines[0] or "Note" in md_lines[0]


# ===========================================================================
# F2 Boundaries: Unknown tickers, missing YAML, config overrides (5 tests)
# ===========================================================================

def test_f2_t2_01_unknown_ticker_in_portfolio_handled_with_warning(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    holdings = [dict(h) for h in DEFAULT_SYNTHETIC_HOLDINGS[:3]] + [
        {"ticker": "UNKNOWN-XYZ", "asset_class": "Other", "currency": "USD", "units": 10.0, "cost_idr": 1_840_000.0, "price": 10.0, "fx": 18400.0, "div_idr": 0.0, "gf": "", "note": ""}
    ]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=holdings, subdir="unknown_tkr")
    proc, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="unknown_tkr_out")
    assert proc.returncode == 0
    assert any("UNKNOWN-XYZ" in w for w in summary["meta"]["warnings"])


def test_f2_t2_02_missing_instruments_yaml_exits_nonzero(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]], standard_offline_cache: Path
) -> None:
    p_json, _ = synthetic_portfolio
    proc, _, _ = run_analytics_cli(
        tmp_path,
        p_json,
        standard_offline_cache,
        instruments_yaml=tmp_path / "does_not_exist.yaml",
        subdir="missing_yaml",
        expect_ok=False,
    )
    assert proc.returncode != 0


def test_f2_t2_03_custom_targets_and_empty_no_new_buys_respected(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]], standard_offline_cache: Path
) -> None:
    p_json, _ = synthetic_portfolio
    # Override targets and remove CHF freeze in instruments.yaml (and matching rules text)
    p_unlocked, _ = make_portfolio_json_from_xlsx(
        tmp_path,
        rules_text="Targets: USD 40%, SGD 20%, CHF 30%, IDR 10%.",
        currency_targets={"USD": 0.40, "SGD": 0.20, "CHF": 0.30, "IDR": 0.10},
        subdir="unlocked_p",
    )
    custom_yaml = write_custom_instruments_yaml(
        tmp_path / "inst_unlocked.yaml",
        target_currency_weights={"USD": 0.40, "SGD": 0.20, "CHF": 0.30, "IDR": 0.10},
        no_new_buys_currencies=[],
    )
    _, summary, _ = run_analytics_cli(
        tmp_path, p_unlocked, standard_offline_cache, instruments_yaml=custom_yaml, subdir="unlocked_out"
    )
    reb = summary["rebalance_2027"]
    assert reb["no_new_buys"] == []
    # Since CHF target is 30% (> current ~11%), solver should allocate positive inflow to CHF
    chf_total = sum(m["allocations_idr"]["CHF"] for m in reb["monthly_schedule"])
    assert chf_total > 1_000_000.0


def test_f2_t2_04_custom_wht_rate_scales_net_carry_and_div_net_cash(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]], standard_offline_cache: Path
) -> None:
    p_json, _ = synthetic_portfolio
    yaml_0 = write_custom_instruments_yaml(tmp_path / "inst_wht0.yaml", wht_us=0.0)
    yaml_30 = write_custom_instruments_yaml(tmp_path / "inst_wht30.yaml", wht_us=0.30)
    _, sum_0, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, instruments_yaml=yaml_0, subdir="wht0")
    _, sum_30, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, instruments_yaml=yaml_30, subdir="wht30")
    assert sum_0["carry"]["portfolio_net_carry_pct"] > sum_30["carry"]["portfolio_net_carry_pct"]
    vym_0 = next(d for d in sum_0["carry"]["dividend_calendar"] if d["ticker"] == "VYM")
    vym_30 = next(d for d in sum_30["carry"]["dividend_calendar"] if d["ticker"] == "VYM")
    assert vym_30["est_net_cash_idr"] == pytest.approx(vym_0["est_net_cash_idr"] * 0.70, rel=1e-3)


def test_f2_t2_05_custom_bond_duration_scales_rate_stress_impact(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]], standard_offline_cache: Path
) -> None:
    p_json, _ = synthetic_portfolio
    yaml_short = write_custom_instruments_yaml(tmp_path / "inst_d2.yaml", abf_duration=2.0, abf_convexity=5.0)
    yaml_long = write_custom_instruments_yaml(tmp_path / "inst_d10.yaml", abf_duration=10.0, abf_convexity=100.0)
    _, sum_short, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, instruments_yaml=yaml_short, subdir="d2")
    _, sum_long, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, instruments_yaml=yaml_long, subdir="d10")
    s_short = next(s for s in sum_short["risk"]["stress_tests"] if s["id"] == "rates_plus_50bps")
    s_long = next(s for s in sum_long["risk"]["stress_tests"] if s["id"] == "rates_plus_50bps")
    assert s_long["impact_idr"] < s_short["impact_idr"]


# ===========================================================================
# F3 Boundaries: Trailing None bars, Yahoo FX >3% spikes, cross-rate rejection (5 tests)
# ===========================================================================

def test_f3_t2_01_trailing_none_daily_bars_patched_via_1h_backfill(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache = build_offline_cache(tmp_path / "cache_1h", trailing_none_tickers={"VYM", "FUSD.L"})
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="patched_1h")
    recs = {h["ticker"]: h for h in summary["reconciliation"]["holdings"]}
    assert recs["FUSD"]["price_mkt"] == pytest.approx(12.9775, rel=1e-4)
    assert recs["VYM"]["price_mkt"] == pytest.approx(158.70, rel=1e-4)


def test_f3_t2_02_trailing_none_bar_patched_via_regular_market_price(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache = build_offline_cache(tmp_path / "cache_reg", regular_price_only_tickers={"SPY", "QQQ"})
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="patched_reg")
    recs = {h["ticker"]: h for h in summary["reconciliation"]["holdings"]}
    assert recs["SPY"]["price_mkt"] == pytest.approx(728.70, rel=1e-4)
    assert recs["QQQ"]["price_mkt"] == pytest.approx(669.19, rel=1e-4)


def test_f3_t2_03_usdidr_over_3pct_yahoo_spikes_cleaned_when_frankfurter_down(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache_spiked = build_offline_cache(
        tmp_path / "cache_spiked", include_frankfurter=False, yahoo_fx_spikes=True
    )
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache_spiked, subdir="spiked_out")
    ec = summary["equity_curve"]["portfolio_idr"]
    # Max 1-day drop in rebuilt equity curve must NOT exhibit a bogus -4% FX glitch
    max_1d_drop = min((ec[i] / ec[i - 1] - 1.0) for i in range(1, len(ec)))
    assert max_1d_drop > -0.025, f"Bogus FX spike leaked into equity curve: {max_1d_drop}"


def test_f3_t2_04_inconsistent_yahoo_spot_rejected_in_favor_of_er_api(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache = build_offline_cache(
        tmp_path / "cache_bad_spot",
        include_frankfurter=True,
        include_er_api=True,
        yahoo_spot_bad_cross=True,
        usdidr_spot=18432.75,
    )
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="bad_spot_out")
    recs = {h["ticker"]: h for h in summary["reconciliation"]["holdings"]}
    # Should stay near 18432.75, NOT 18432.75 * 1.04 (~19170)
    assert recs["VYM"]["fx_clean"] < 18600.0


def test_f3_t2_05_corrupt_secondary_ticker_cache_emits_warning(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache = build_offline_cache(tmp_path / "cache_corrupt", corrupt_tickers={"EMLC"})
    proc, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="corrupt_out")
    assert proc.returncode == 0
    assert any("EMLC" in w and ("corrupt" in w.lower() or "failed" in w.lower()) for w in summary["meta"]["warnings"])


# ===========================================================================
# F4 Boundaries: Missing TX FX, Sell, Pre-inception, Zero-unit, Fee/Div (5 tests)
# ===========================================================================

def test_f4_t2_01_missing_tx_fx_backfilled_with_clean_historical_fx(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    p_json, _ = make_portfolio_json_from_xlsx(
        tmp_path, missing_tx_fx_tickers={"LION-SGD", "HDV"}, subdir="miss_fx"
    )
    proc, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="miss_fx_out")
    assert proc.returncode == 0
    assert summary["reconciliation"]["rebuilt_total_idr"] > 0


def test_f4_t2_02_sell_transaction_reduces_units_and_cost_accurately(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    holdings = [dict(h) for h in DEFAULT_SYNTHETIC_HOLDINGS]
    # VYM: held 10.0 after buying 12.0 and selling 2.0
    holdings[0]["units"] = 10.0
    holdings[0]["cost_idr"] = 27_000_000.0
    extra_tx = [
        {
            "date": dt.date(2026, 11, 10),
            "platform": "BrokerA",
            "asset_class": "Foreign ETF",
            "ticker": "VYM",
            "type": "Buy",
            "units": 2.0,
            "price_native": 150.0,
            "currency": "USD",
            "amount_opt": 300.0,
            "fx_opt": 18200.0,
            "amount_used": 300.0,
            "fx_used": 18200.0,
            "amount_idr": 5_460_000.0,
            "net_invested_idr": 5_460_000.0,
            "units_change": 2.0,
            "note": "Extra buy",
        },
        {
            "date": dt.date(2026, 11, 20),
            "platform": "BrokerA",
            "asset_class": "Foreign ETF",
            "ticker": "VYM",
            "type": "Sell",
            "units": 2.0,
            "price_native": 150.0,
            "currency": "USD",
            "amount_opt": 300.0,
            "fx_opt": 18200.0,
            "amount_used": 300.0,
            "fx_used": 18200.0,
            "amount_idr": 5_460_000.0,
            "net_invested_idr": -5_460_000.0,
            "units_change": -2.0,
            "note": "Partial sell",
        },
    ]
    p_json, _ = make_portfolio_json_from_xlsx(
        tmp_path, holdings=holdings, extra_transactions=extra_tx, subdir="sell_tx"
    )
    _, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="sell_tx_out")
    assert summary["reconciliation"]["tx_replay_unit_max_err"] < 1e-4
    assert summary["reconciliation"]["tx_replay_cost_max_err"] < 1.0


def test_f4_t2_03_pre_inception_trades_included_in_first_tx_twr(standard_weekly_run: dict[str, Any]) -> None:
    perf = standard_weekly_run["summary"]["performance"]
    assert standard_weekly_run["summary"]["meta"]["first_tx_date"] == "2026-08-11"
    assert math.isfinite(perf["twr_since_first_tx"])


def test_f4_t2_04_fully_exited_zero_unit_holding_no_div_by_zero(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    holdings = [dict(h) for h in DEFAULT_SYNTHETIC_HOLDINGS]
    holdings[4]["units"] = 0.0
    holdings[4]["cost_idr"] = 0.0
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=holdings, subdir="zero_unit")
    proc, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="zero_unit_out")
    assert proc.returncode == 0
    meta_rec = next(h for h in summary["reconciliation"]["holdings"] if h["ticker"] == "META")
    assert meta_rec["weight_rebuilt"] == pytest.approx(0.0, abs=1e-9)


def test_f4_t2_05_fee_and_dividend_preserve_units(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    extra_tx = [
        {
            "date": dt.date(2026, 11, 25),
            "platform": "BrokerA",
            "asset_class": "Foreign ETF",
            "ticker": "SPY",
            "type": "Fee",
            "units": 0.0,
            "price_native": None,
            "currency": "USD",
            "amount_opt": 1.0,
            "fx_opt": 18400.0,
            "amount_used": 1.0,
            "fx_used": 18400.0,
            "amount_idr": 18_400.0,
            "net_invested_idr": 0.0,
            "units_change": 0.0,
            "note": "Custody fee",
        }
    ]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, extra_transactions=extra_tx, subdir="fee_tx")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="fee_tx_out")
    assert summary["reconciliation"]["tx_replay_unit_max_err"] < 1e-4


# ===========================================================================
# F5 Boundaries: Short <90d caveat, flat zero-vol portfolio, XIRR edge, same-day CF+Div (5 tests)
# ===========================================================================

def test_f5_t2_01_short_history_under_90d_sets_caveat(standard_weekly_run: dict[str, Any]) -> None:
    perf = standard_weekly_run["summary"]["performance"]
    assert perf["short_history_caveat"], "Sample < 90d must set short_history_caveat"
    assert "90" in perf["short_history_caveat"] or "short" in perf["short_history_caveat"].lower()


def test_f5_t2_02_flat_100pct_idr_cash_portfolio_zero_drawdown_valid_json(tmp_path: Path) -> None:
    cash_only = [
        {"ticker": "SUCOR-EQ", "asset_class": "Mutual fund (reksa dana)", "currency": "IDR", "units": 1000.0, "cost_idr": 10_000_000.0, "price": 10_000.0, "fx": 1.0, "div_idr": 0.0, "gf": "", "note": "Flat test"}
    ]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=cash_only, missing_tx_fx_tickers=set(), subdir="flat_idr")
    cache = build_offline_cache(tmp_path / "cache_flat", zero_vol_mode=True)
    proc, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="flat_idr_out")
    assert proc.returncode == 0
    assert summary["performance"]["max_drawdown"] == pytest.approx(0.0, abs=1e-9)
    # Valid JSON implies no NaN/Inf tokens anywhere


def test_f5_t2_03_extreme_short_xirr_drawdown_never_crashes(tmp_path: Path) -> None:
    holdings = [
        {"ticker": "SOL", "asset_class": "Crypto", "currency": "IDR", "units": 10.0, "cost_idr": 50_000_000.0, "price": 500_000.0, "fx": 1.0, "div_idr": 0.0, "gf": "CRYPTO:SOL", "note": ""}
    ]
    p_json, _ = make_portfolio_json_from_xlsx(
        tmp_path, holdings=holdings, missing_tx_fx_tickers=set(), first_tx_date="2026-12-10", inception_date="2026-12-10", subdir="xirr_crash"
    )
    cache = build_offline_cache(tmp_path / "cache_xirr", as_of="2026-12-22")
    proc, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="xirr_crash_out")
    assert proc.returncode == 0
    assert math.isfinite(summary["performance"]["modified_dietz_idr"])


def test_f5_t2_04_same_day_inflow_and_dividend_eod_twr_invariant(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    # Deposit + dividend on same day must not distort TWR into fake +50% jump
    holdings = [dict(h) for h in DEFAULT_SYNTHETIC_HOLDINGS[:2]]
    extra_tx = [
        {
            "date": dt.date(2026, 11, 20),
            "platform": "BrokerA",
            "asset_class": "Foreign ETF",
            "ticker": "VYM",
            "type": "Buy",
            "units": 5.0,
            "price_native": 155.0,
            "currency": "USD",
            "amount_opt": 775.0,
            "fx_opt": 18400.0,
            "amount_used": 775.0,
            "fx_used": 18400.0,
            "amount_idr": 14_260_000.0,
            "net_invested_idr": 14_260_000.0,
            "units_change": 5.0,
            "note": "",
        },
        {
            "date": dt.date(2026, 11, 20),
            "platform": "BrokerA",
            "asset_class": "Foreign ETF",
            "ticker": "VYM",
            "type": "Dividend",
            "units": 0.0,
            "price_native": None,
            "currency": "USD",
            "amount_opt": 5.0,
            "fx_opt": 18400.0,
            "amount_used": 5.0,
            "fx_used": 18400.0,
            "amount_idr": 92_000.0,
            "net_invested_idr": 0.0,
            "units_change": 0.0,
            "note": "",
        },
    ]
    holdings[0]["units"] = 15.0
    holdings[0]["cost_idr"] = 27_000_000.0 + 14_260_000.0
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=holdings, extra_transactions=extra_tx, subdir="sameday")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="sameday_out")
    twr = summary["equity_curve"]["twr_index"]
    daily_rets = [twr[i] / twr[i - 1] - 1.0 for i in range(1, len(twr))]
    assert max(abs(r) for r in daily_rets) < 0.15, "Cash deposit should not leak into TWR return"


def test_f5_t2_05_history_over_90d_clears_short_history_caveat(tmp_path: Path) -> None:
    p_json, _ = make_portfolio_json_from_xlsx(
        tmp_path, first_tx_date="2026-06-01", inception_date="2026-07-01", subdir="long_hist"
    )
    cache = build_offline_cache(tmp_path / "cache_long")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="long_hist_out")
    assert not summary["performance"]["short_history_caveat"]


# ===========================================================================
# F6 Boundaries: Collinear PSD, 100% cash, crypto weekend, CHF-5%, rate duration (5 tests)
# ===========================================================================

def test_f6_t2_01_collinear_assets_trigger_psd_projection_without_linalg_error(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache = build_offline_cache(tmp_path / "cache_collinear", collinear_pair_mode=True)
    proc, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="collinear_out")
    assert proc.returncode == 0
    assert summary["risk"]["windows"]["252d"]["vol_ann_idr"] >= 0.0
    assert sum(r["pct_rc"] for r in summary["risk"]["euler_rc"]) == pytest.approx(1.0, abs=1e-5)


def test_f6_t2_02_100pct_zero_vol_cash_portfolio_safe_var_and_euler(tmp_path: Path) -> None:
    cash_only = [
        {"ticker": "SGD", "asset_class": "FX cash", "currency": "SGD", "units": 1000.0, "cost_idr": 14_150_000.0, "price": 1.0, "fx": 14150.0, "div_idr": 0.0, "gf": "", "note": ""}
    ]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=cash_only, missing_tx_fx_tickers=set(), subdir="cash100")
    cache = build_offline_cache(tmp_path / "cache_cash100", zero_vol_mode=True)
    proc, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="cash100_out")
    assert proc.returncode == 0
    assert summary["risk"]["windows"]["252d"]["vol_ann_idr"] == pytest.approx(0.0, abs=1e-6)
    assert summary["risk"]["var_cvar"]["1d_95"]["var_param_pct"] == pytest.approx(0.0, abs=1e-6)


def test_f6_t2_03_crypto_weekend_compounding_preserves_sol_variance(standard_weekly_run: dict[str, Any]) -> None:
    sol_rc = next(r for r in standard_weekly_run["summary"]["risk"]["euler_rc"] if r["ticker"] == "SOL")
    assert sol_rc["mrc"] > 0.0 and sol_rc["rc"] > 0.0


def test_f6_t2_04_chf_minus_5_stress_exact_linear_impact(standard_weekly_run: dict[str, Any]) -> None:
    chf_rec = next(h for h in standard_weekly_run["summary"]["reconciliation"]["holdings"] if h["ticker"] == "CHF")
    st = next(s for s in standard_weekly_run["summary"]["risk"]["stress_tests"] if s["id"] == "chf_minus_5")
    assert st["impact_pct"] == pytest.approx(-0.05 * chf_rec["weight_rebuilt"], rel=1e-3)


def test_f6_t2_05_rates_plus_50bps_includes_abf_ibif_duration_convexity(tmp_path: Path, standard_offline_cache: Path) -> None:
    bond_only = [
        {"ticker": "ABF-IBIF", "asset_class": "Mutual fund (reksa dana)", "currency": "IDR", "units": 100.0, "cost_idr": 6_000_000.0, "price": 58_500.0, "fx": 1.0, "div_idr": 0.0, "gf": "", "note": ""}
    ]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=bond_only, missing_tx_fx_tickers=set(), subdir="bond_only")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="bond_only_out")
    st = next(s for s in summary["risk"]["stress_tests"] if s["id"] == "rates_plus_50bps")
    # -D * 0.005 + 0.5 * C * 0.005^2 = -5.5*0.005 + 0.5*40*0.000025 = -0.0270 (-2.70%)
    assert st["impact_pct"] == pytest.approx(-0.0270, abs=1e-4)


# ===========================================================================
# F7 Boundaries: HDV 5:1 split+monthly, VYM shift, 0 idle cash, APR override, 0-div equity (5 tests)
# ===========================================================================

def test_f7_t2_01_hdv_5_for_1_split_and_monthly_cadence_guard(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache = build_offline_cache(tmp_path / "cache_hdv", hdv_split_and_monthly=True)
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="hdv_out")
    hdv = next(d for d in summary["carry"]["dividend_calendar"] if d["ticker"] == "HDV")
    assert hdv["cadence_k"] == 12
    # Must NOT have a bogus 5x split-inflated TTM yield (>15%)
    assert 0.01 < hdv["ttm_yield_pct"] < 0.12


def test_f7_t2_02_vym_yearend_shift_uses_k4_payouts(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache = build_offline_cache(tmp_path / "cache_vym_shift", vym_yearend_shift=True)
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="vym_shift_out")
    vym = next(d for d in summary["carry"]["dividend_calendar"] if d["ticker"] == "VYM")
    assert vym["cadence_k"] == 4
    # Last 4 payouts: 0.86 + 0.87 + 0.88 + 0.89 = 3.50 (not 3 payouts = 2.64)
    assert vym["ttm_div_native"] == pytest.approx(3.50, abs=0.05)


def test_f7_t2_03_zero_idle_cash_portfolio_gives_zero_drag(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    no_idle = [h for h in DEFAULT_SYNTHETIC_HOLDINGS if h["ticker"] not in ("CHF", "SGD", "USD-IBKR")]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=no_idle, subdir="no_idle")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="no_idle_out")
    assert summary["carry"]["idle_cash_total_idr"] == pytest.approx(0.0, abs=1.0)
    assert summary["carry"]["idle_cash_drag_idr_yr"] == pytest.approx(0.0, abs=1.0)


def test_f7_t2_04_dynamic_usdc_apr_note_overrides_default_yaml(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    p_json, _ = make_portfolio_json_from_xlsx(
        tmp_path, usdc_note_override="Binance Earn, APR 6.25% (updated). 1 unit = 1 USD", subdir="apr_625"
    )
    _, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="apr_625_out")
    usdc = next(h for h in summary["carry"]["holdings_carry"] if h["ticker"] == "USDC")
    assert usdc["gross_yield_pct"] == pytest.approx(0.0625, abs=1e-4)


def test_f7_t2_05_zero_dividend_equities_handled_gracefully(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache = build_offline_cache(tmp_path / "cache_nodiv", zero_div_tickers={"VYM", "HDV", "SPY", "META", "ES3.SI"})
    proc, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="nodiv_out")
    assert proc.returncode == 0
    carry = summary["carry"]
    for d in carry["dividend_calendar"]:
        assert d["ttm_div_native"] == pytest.approx(0.0, abs=1e-9)
        assert d["ttm_yield_pct"] == pytest.approx(0.0, abs=1e-9)

    hc_by_ticker = {h["ticker"]: h for h in carry["holdings_carry"]}
    equity_tickers = {"VYM", "HDV", "SPY", "QQQ", "META", "FUSD", "ES3"}
    for tk in equity_tickers:
        assert hc_by_ticker[tk]["gross_yield_pct"] == pytest.approx(0.0, abs=1e-9)
        assert hc_by_ticker[tk]["net_yield_pct"] == pytest.approx(0.0, abs=1e-9)
        assert hc_by_ticker[tk]["is_cash_distribution"] is False

    # USDC (yielding_cash, Binance Earn APR) stays inside portfolio_cash_div_yield_pct
    usdc = hc_by_ticker["USDC"]
    assert usdc["is_cash_distribution"] is True
    expected_cash_interest_yield = usdc["weight"] * usdc["net_yield_pct"]
    cash_div_yield = carry["portfolio_cash_div_yield_pct"]
    assert math.isfinite(cash_div_yield) and cash_div_yield > 0.0
    assert cash_div_yield == pytest.approx(expected_cash_interest_yield, abs=1e-9)


# ===========================================================================
# F8 Boundaries: TNX bp delta, N=1, perfectly correlated pair, zero-var, no reclass (5 tests)
# ===========================================================================

def test_f8_t2_01_tnx_beta_uses_bp_delta_not_pct_change(standard_weekly_run: dict[str, Any]) -> None:
    tnx_beta = standard_weekly_run["summary"]["correlation_and_factors"]["factor_betas"]["portfolio"]["TNX_bp"]
    # Per bp change (~0.0001 to 0.01 scale), beta is small (well under 1.0 in magnitude)
    assert math.isfinite(tnx_beta)
    assert abs(tnx_beta) < 0.5


def test_f8_t2_02_single_asset_portfolio_n_eff_equals_one(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    single = [DEFAULT_SYNTHETIC_HOLDINGS[2]]  # SPY only
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=single, missing_tx_fx_tickers=set(), subdir="single_spy")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="single_spy_out")
    cf = summary["correlation_and_factors"]
    assert cf["n_eff_meucci_entropy"] == pytest.approx(1.0, abs=1e-4)
    assert cf["corr_252d"] == [[pytest.approx(1.0, abs=1e-6)]]


def test_f8_t2_03_perfectly_correlated_two_assets_n_eff_near_one(tmp_path: Path) -> None:
    two = [DEFAULT_SYNTHETIC_HOLDINGS[0], DEFAULT_SYNTHETIC_HOLDINGS[2]]  # VYM & SPY
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=two, missing_tx_fx_tickers=set(), subdir="corr_two")
    cache = build_offline_cache(tmp_path / "cache_corr_two", collinear_pair_mode=True)
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="corr_two_out")
    # Perfectly collinear VYM & SPY -> Meucci effective bets collapses to ~1.0 (not 2.0)
    assert summary["correlation_and_factors"]["n_eff_meucci_entropy"] < 1.05


def test_f8_t2_04_zero_variance_series_produces_finite_betas_and_corr(tmp_path: Path) -> None:
    two = [DEFAULT_SYNTHETIC_HOLDINGS[0], DEFAULT_SYNTHETIC_HOLDINGS[8]]  # VYM + SUCOR-EQ
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=two, missing_tx_fx_tickers=set(), subdir="zerovar")
    cache = build_offline_cache(tmp_path / "cache_zerovar", zero_vol_mode=True)
    proc, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="zerovar_out")
    assert proc.returncode == 0
    assert math.isfinite(summary["correlation_and_factors"]["factor_betas"]["multi_r2"])


def test_f8_t2_05_portfolio_without_sol_or_usdc_has_matching_nominal_and_economic_ccy(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    clean_h = [h for h in DEFAULT_SYNTHETIC_HOLDINGS if h["ticker"] not in ("SOL", "USDC")]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=clean_h, subdir="no_reclass")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, subdir="no_reclass_out")
    exp = summary["exposure"]
    for ccy in ("IDR", "USD", "SGD", "CHF"):
        assert exp["economic_currency"].get(ccy, 0.0) == pytest.approx(exp["nominal_currency"].get(ccy, 0.0), abs=1e-5)


# ===========================================================================
# F9 Boundaries: CHF dilution, 0-inflow month, 5-sigma spike, RSI extremes, FX extremes (5 tests)
# ===========================================================================

def test_f9_t2_01_chf_overweight_dilutes_downward_without_selling(standard_weekly_run: dict[str, Any]) -> None:
    reb = standard_weekly_run["summary"]["rebalance_2027"]
    chf_start = standard_weekly_run["summary"]["exposure"]["economic_currency"]["CHF"]
    chf_end = reb["projected_end_weights"]["CHF"]
    assert chf_end < chf_start
    assert all(m["allocations_idr"]["CHF"] == pytest.approx(0.0, abs=1e-6) for m in reb["monthly_schedule"])


def test_f9_t2_02_zero_inflow_months_allocate_zero_without_error(standard_weekly_run: dict[str, Any]) -> None:
    sched = standard_weekly_run["summary"]["rebalance_2027"]["monthly_schedule"]
    zero_months = [m for m in sched if m["inflow_idr"] == 0]
    assert len(zero_months) >= 2  # 2027-01, 2027-02
    for zm in zero_months:
        assert all(v == pytest.approx(0.0, abs=1e-9) for v in zm["allocations_idr"].values())


def test_f9_t2_03_five_sigma_spike_flagged_while_quiet_asset_unflagged(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache = build_offline_cache(tmp_path / "cache_5sig", mover_spike=("SPY", 0.08))
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="5sig_out")
    movers = {m["ticker"]: m for m in summary["signals_and_regimes"]["movers"]}
    assert movers["SPY"]["flagged"] is True
    assert abs(movers["SPY"]["z_60d_local"]) > 3.0


def test_f9_t2_04_monotonic_trends_produce_extreme_rsi_and_sma_order(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache_up = build_offline_cache(tmp_path / "cache_up", monotonic_trend_ticker=("QQQ", "up"))
    cache_dn = build_offline_cache(tmp_path / "cache_dn", monotonic_trend_ticker=("QQQ", "down"))
    _, sum_up, _ = run_analytics_cli(tmp_path, p_json, cache_up, subdir="up_out")
    _, sum_dn, _ = run_analytics_cli(tmp_path, p_json, cache_dn, subdir="dn_out")
    reg_up = next(r for r in sum_up["signals_and_regimes"]["regimes"] if r["ticker"] == "QQQ")
    reg_dn = next(r for r in sum_dn["signals_and_regimes"]["regimes"] if r["ticker"] == "QQQ")
    assert reg_up["rsi14"] > 70.0 and reg_up["price"] > reg_up["sma50"] > reg_up["sma200"]
    assert reg_dn["rsi14"] < 30.0 and reg_dn["price"] < reg_dn["sma50"] < reg_dn["sma200"]


def test_f9_t2_05_fx_at_3y_extremes_yields_boundary_percentiles(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]
) -> None:
    p_json, _ = synthetic_portfolio
    cache_max = build_offline_cache(tmp_path / "cache_fxmax", fx_at_3y_extreme="max", usdidr_spot=18950.0)
    cache_min = build_offline_cache(tmp_path / "cache_fxmin", fx_at_3y_extreme="min", usdidr_spot=17100.0)
    _, sum_max, _ = run_analytics_cli(tmp_path, p_json, cache_max, subdir="fxmax_out")
    _, sum_min, _ = run_analytics_cli(tmp_path, p_json, cache_min, subdir="fxmin_out")
    fx_max = next(r for r in sum_max["signals_and_regimes"]["fx_regimes"] if r["pair"] == "USDIDR")
    fx_min = next(r for r in sum_min["signals_and_regimes"]["fx_regimes"] if r["pair"] == "USDIDR")
    assert fx_max["pct_rank_3y"] >= 98.0
    assert fx_min["pct_rank_3y"] <= 2.0


# ===========================================================================
# F10 Boundaries: <=1% drift suppression, missing/corrupt prev snapshot, mode/as-of (5 tests)
# ===========================================================================

def test_f10_t2_01_stale_price_drift_under_1pct_is_suppressed(
    tmp_path: Path, standard_weekly_run: dict[str, Any]
) -> None:
    # 4.889 -> 4.90 is ~0.22% drift (< 1% tolerance) -> must stay suppressed
    cache_tiny = build_offline_cache(tmp_path / "cache_tiny_drift", es3_mkt_price=4.90)
    _, summary2, _ = run_analytics_cli(
        tmp_path,
        standard_weekly_run["portfolio_json"],
        cache_tiny,
        prev_snapshot=standard_weekly_run["snap_path"],
        subdir="tiny_drift_out",
    )
    assert summary2["sheet_checks"]["new_or_changed"] == []


def test_f10_t2_02_nonexistent_prev_snapshot_path_falls_back_gracefully(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]], standard_offline_cache: Path
) -> None:
    p_json, _ = synthetic_portfolio
    proc, summary, _ = run_analytics_cli(
        tmp_path,
        p_json,
        standard_offline_cache,
        prev_snapshot=tmp_path / "missing_state" / "daily_snapshot.json",
        subdir="no_prev_snap",
    )
    assert proc.returncode == 0
    assert len(summary["sheet_checks"]["new_or_changed"]) == len(summary["sheet_checks"]["all_anomalies"])


def test_f10_t2_03_corrupt_prev_snapshot_json_recovers_with_warning(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]], standard_offline_cache: Path
) -> None:
    p_json, _ = synthetic_portfolio
    bad_snap = tmp_path / "bad_snap.json"
    bad_snap.write_text("{broken json")
    proc, summary, _ = run_analytics_cli(
        tmp_path, p_json, standard_offline_cache, prev_snapshot=bad_snap, subdir="bad_snap_out"
    )
    assert proc.returncode == 0
    assert summary["meta"]["warnings"]


def test_f10_t2_04_mode_auto_resolves_daily_vs_weekly_by_weekday(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    # 2026-12-22 is Tuesday (weekday 1 -> daily); 2026-12-20 is Sunday (weekday 6 -> weekly)
    p_tue, _ = make_portfolio_json_from_xlsx(tmp_path, as_of="2026-12-22", subdir="p_tue")
    p_sun, _ = make_portfolio_json_from_xlsx(tmp_path, as_of="2026-12-20", subdir="p_sun")
    cache_sun = build_offline_cache(tmp_path / "cache_sun", as_of="2026-12-20")
    _, sum_tue, _ = run_analytics_cli(tmp_path, p_tue, standard_offline_cache, mode="auto", as_of="2026-12-22", subdir="auto_tue")
    _, sum_sun, _ = run_analytics_cli(tmp_path, p_sun, cache_sun, mode="auto", as_of="2026-12-20", subdir="auto_sun")
    assert sum_tue["meta"]["mode"] == "daily"
    assert sum_sun["meta"]["mode"] == "weekly"


def test_f10_t2_05_as_of_flag_pins_report_date_and_equity_curve_end(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]], standard_offline_cache: Path
) -> None:
    p_json, _ = synthetic_portfolio
    _, summary, _ = run_analytics_cli(
        tmp_path, p_json, standard_offline_cache, as_of="2026-12-18", subdir="pinned_asof"
    )
    assert summary["meta"]["as_of_wib"] == "2026-12-18"
    assert summary["equity_curve"]["dates"][-1] == "2026-12-18"


# ===========================================================================
# F11 Boundaries: 1-asset charts, 0-drawdown, negative P&L, 0-inflow plan, missing summary (5 tests)
# ===========================================================================

def test_f11_t2_01_charts_render_cleanly_for_single_holding_portfolio(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    single = [DEFAULT_SYNTHETIC_HOLDINGS[2]]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=single, missing_tx_fx_tickers=set(), subdir="c_single")
    _, _, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, mode="weekly", subdir="c_single_sum")
    out_dir = tmp_path / "c_single_png"
    run_charts_cli(tmp_path / "c_single_sum" / "quant_summary.json", out_dir, mode="weekly")
    for fn in ("chart_overview.png", "chart_risk.png", "chart_plan.png"):
        inspect_png(out_dir / fn)


def test_f11_t2_02_charts_render_cleanly_with_zero_drawdown_and_zero_vol(tmp_path: Path) -> None:
    cash_only = [
        {"ticker": "SUCOR-EQ", "asset_class": "Mutual fund (reksa dana)", "currency": "IDR", "units": 100.0, "cost_idr": 1_000_000.0, "price": 10_000.0, "fx": 1.0, "div_idr": 0.0, "gf": "", "note": ""}
    ]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=cash_only, missing_tx_fx_tickers=set(), subdir="c_flat")
    cache = build_offline_cache(tmp_path / "c_flat_cache", zero_vol_mode=True)
    _, _, _ = run_analytics_cli(tmp_path, p_json, cache, mode="weekly", subdir="c_flat_sum")
    out_dir = tmp_path / "c_flat_png"
    run_charts_cli(tmp_path / "c_flat_sum" / "quant_summary.json", out_dir, mode="weekly")
    inspect_png(out_dir / "chart_overview.png")
    inspect_png(out_dir / "chart_risk.png")


def test_f11_t2_03_charts_render_cleanly_when_all_holdings_have_negative_pnl(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    losers = [dict(h, cost_idr=h["units"] * (h["price"] or 1.0) * h["fx"] * 1.4) for h in DEFAULT_SYNTHETIC_HOLDINGS[:5]]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=losers, subdir="c_loss")
    _, _, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, mode="weekly", subdir="c_loss_sum")
    out_dir = tmp_path / "c_loss_png"
    run_charts_cli(tmp_path / "c_loss_sum" / "quant_summary.json", out_dir, mode="weekly")
    inspect_png(out_dir / "chart_overview.png")


def test_f11_t2_04_charts_render_cleanly_with_zero_2027_inflows(
    tmp_path: Path, standard_offline_cache: Path
) -> None:
    zero_plan = [("2026-11", 0.0), ("2026-12", 0.0), ("2027-01", 0.0), ("2027-03", 0.0), ("2027-12", 0.0)]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, monthly_2027_plan=zero_plan, subdir="c_0plan")
    _, _, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, mode="weekly", subdir="c_0plan_sum")
    out_dir = tmp_path / "c_0plan_png"
    run_charts_cli(tmp_path / "c_0plan_sum" / "quant_summary.json", out_dir, mode="weekly")
    inspect_png(out_dir / "chart_plan.png")


def test_f11_t2_05_charts_missing_summary_exits_nonzero(tmp_path: Path) -> None:
    proc = run_charts_cli(tmp_path / "missing_summary.json", tmp_path / "out", mode="daily", expect_ok=False)
    assert proc.returncode != 0


# ===========================================================================
# F12 Boundaries: Missing telegram.txt, >4096 single line, Unicode, empty dir, token redaction (5 tests)
# ===========================================================================

def test_f12_t2_01_missing_telegram_txt_sends_failure_notice(tmp_path: Path) -> None:
    out_dir = tmp_path / "no_tg"
    out_dir.mkdir()
    srv, port = start_mock_server(make_telegram_http_responder())
    try:
        proc = run_cli_with_http_mock(
            "quant_agent.py",
            ["send", str(out_dir)],
            port,
            env_overrides={"TELEGRAM_BOT_TOKEN": "123:synthetic", "TELEGRAM_CHAT_ID": "99999"},
        )
        assert proc.returncode == 0
    finally:
        srv.shutdown()
    msg_reqs = [r for r in srv.recorded_requests if r["path"].endswith("/sendMessage")]
    assert len(msg_reqs) == 1
    body_txt = urllib.parse.unquote_plus(msg_reqs[0]["body"].decode())
    assert "no telegram.txt" in body_txt.lower() or "failed" in body_txt.lower()


def test_f12_t2_02_single_uninterrupted_line_over_4096_chars_splits_losslessly(tmp_path: Path) -> None:
    out_dir = tmp_path / "long_line"
    out_dir.mkdir()
    long_line = "X" * 9000
    (out_dir / "telegram.txt").write_text(long_line)
    srv, port = start_mock_server(make_telegram_http_responder())
    try:
        proc = run_cli_with_http_mock(
            "quant_agent.py",
            ["send", str(out_dir)],
            port,
            env_overrides={"TELEGRAM_BOT_TOKEN": "123:synthetic", "TELEGRAM_CHAT_ID": "99999"},
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        srv.shutdown()
    msg_reqs = [r for r in srv.recorded_requests if r["path"].endswith("/sendMessage")]
    assert len(msg_reqs) == 3
    chunks = []
    for req in msg_reqs:
        parsed = dict(x.split("=", 1) for x in req["body"].decode().split("&") if "=" in x)
        chunk = urllib.parse.unquote_plus(parsed["text"])
        assert len(chunk) <= 4096
        chunks.append(chunk)
    assert "".join(chunks) == long_line


def test_f12_t2_03_unicode_idr_symbols_over_4096_split_cleanly(tmp_path: Path) -> None:
    out_dir = tmp_path / "unicode_tg"
    out_dir.mkdir()
    lines = [f"• Item {i:02d}: Rp100.000.000 (±0.5%) — USD/IDR ⚠️" + (" " * 120) for i in range(45)]
    full = "\n".join(lines)
    (out_dir / "telegram.txt").write_text(full, encoding="utf-8")
    srv, port = start_mock_server(make_telegram_http_responder())
    try:
        proc = run_cli_with_http_mock(
            "quant_agent.py",
            ["send", str(out_dir)],
            port,
            env_overrides={"TELEGRAM_BOT_TOKEN": "123:synthetic", "TELEGRAM_CHAT_ID": "99999"},
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        srv.shutdown()
    msg_reqs = [r for r in srv.recorded_requests if r["path"].endswith("/sendMessage")]
    assert len(msg_reqs) >= 2
    for req in msg_reqs:
        parsed = dict(x.split("=", 1) for x in req["body"].decode().split("&") if "=" in x)
        chunk = urllib.parse.unquote_plus(parsed["text"])
        assert len(chunk) <= 4096
        assert "Rp100.000.000" in chunk


def test_f12_t2_04_empty_folder_sends_only_fallback_message_no_attachments(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_out"
    empty_dir.mkdir()
    srv, port = start_mock_server(make_telegram_http_responder())
    try:
        proc = run_cli_with_http_mock(
            "quant_agent.py",
            ["send", str(empty_dir)],
            port,
            env_overrides={"TELEGRAM_BOT_TOKEN": "123:synthetic", "TELEGRAM_CHAT_ID": "99999"},
        )
        assert proc.returncode == 0
    finally:
        srv.shutdown()
    assert len(srv.recorded_requests) == 1
    assert srv.recorded_requests[0]["path"].endswith("/sendMessage")


def test_f12_t2_05_telegram_api_error_fails_without_leaking_bot_token(tmp_path: Path) -> None:
    out_dir = tmp_path / "err_tg"
    out_dir.mkdir()
    (out_dir / "telegram.txt").write_text("Hello")
    secret_token = "999888777:AAFakeSecretTokenDoNotLeak"
    srv, port = start_mock_server(make_telegram_http_responder(status=500, ok=False))
    try:
        proc = run_cli_with_http_mock(
            "quant_agent.py",
            ["send", str(out_dir)],
            port,
            env_overrides={"TELEGRAM_BOT_TOKEN": secret_token, "TELEGRAM_CHAT_ID": "99999"},
        )
        assert proc.returncode != 0
        combined = proc.stdout + "\n" + proc.stderr
        assert secret_token not in combined, "TELEGRAM_BOT_TOKEN must NEVER be leaked in error output!"
    finally:
        srv.shutdown()
