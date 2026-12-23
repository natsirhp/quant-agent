"""Tier 1 E2E Tests: Isolated Feature Coverage (5 happy-path tests per feature F1-F12 = 60 tests).

All tests exercise documented CLI interfaces and output contracts strictly opaque-box.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.e2e.helpers import (
    DEFAULT_SYNTHETIC_HOLDINGS,
    REPO_ROOT,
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
# F1: Sheets API v4 + .xlsx fallback + full precision (5 tests)
# ===========================================================================

def test_f1_t1_01_xlsx_cli_emits_schema_v1_and_default_json_path(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "tracker.xlsx"
    build_synthetic_workbook(xlsx_path)
    out_md = tmp_path / "work" / "portfolio.md"
    proc = run_cli_subprocess("fetch_sheet.py", [str(out_md), "--xlsx", str(xlsx_path)])
    assert proc.returncode == 0, proc.stderr
    default_json = tmp_path / "work" / "portfolio.json"
    assert out_md.exists() and default_json.exists()
    data = json.loads(default_json.read_text())
    assert data["schema_version"] == 1
    assert data["source"] == "local_xlsx"
    assert data["as_of"] == "2026-12-22"
    assert len(data["holdings"]) == 16


def test_f1_t1_02_full_precision_preserved_in_json_and_md(tmp_path: Path) -> None:
    custom_holdings = [dict(h) for h in DEFAULT_SYNTHETIC_HOLDINGS]
    custom_holdings[0]["units"] = 12.345678901
    custom_holdings[0]["cost_idr"] = 24_680_135.75
    custom_holdings[12]["units"] = 1234.56
    custom_holdings[12]["price"] = 1.0525
    xlsx_path = tmp_path / "precision.xlsx"
    build_synthetic_workbook(xlsx_path, holdings=custom_holdings)
    out_md = tmp_path / "portfolio.md"
    out_json = tmp_path / "portfolio.json"
    proc = run_cli_subprocess("fetch_sheet.py", [str(out_md), "--json", str(out_json), "--xlsx", str(xlsx_path)])
    assert proc.returncode == 0, proc.stderr
    data = json.loads(out_json.read_text())
    vym = next(h for h in data["holdings"] if h["ticker"] == "VYM")
    sucor = next(h for h in data["holdings"] if h["ticker"] == "SUCOR-USD")
    assert vym["units"] == pytest.approx(12.345678901, abs=1e-9)
    assert vym["net_invested_idr"] == pytest.approx(24_680_135.75, abs=1e-6)
    assert sucor["units"] == pytest.approx(1234.56, abs=1e-6)
    md_text = out_md.read_text()
    assert "12.345678901" in md_text
    assert "1234.56" in md_text or "1,234.56" in md_text


def test_f1_t1_03_chronological_tx_sorting_and_template_row_skipping(tmp_path: Path) -> None:
    out_json, _ = make_portfolio_json_from_xlsx(tmp_path, unsorted_transactions=True)
    data = json.loads(out_json.read_text())
    tickers = [h["ticker"] for h in data["holdings"]]
    assert "USD-IBKR" in tickers
    assert "" not in tickers and None not in tickers
    assert len(tickers) == 16
    txs = data["transactions"]
    keys = [(t["date"], t["row"]) for t in txs]
    assert keys == sorted(keys), "Transactions must be sorted chronologically by (date, row)"
    assert txs[0]["date"] == "2026-08-11"


def test_f1_t1_04_all_tabs_dashboard_rules_prices_apr_and_notes_parsed(tmp_path: Path) -> None:
    out_json, _ = make_portfolio_json_from_xlsx(
        tmp_path,
        cell_notes={("Holdings", 5, 1): "Hover note test"},
    )
    data = json.loads(out_json.read_text())
    assert "CHF" in data["dashboard"]["no_new_buys_currencies"]
    assert data["dashboard"]["currency_targets"]["USD"]["target"] == pytest.approx(0.55)
    usdc_price = next(p for p in data["prices"] if p["ticker"] == "USDC")
    assert usdc_price["parsed_apr"] == pytest.approx(0.0525, abs=1e-5)
    assert len(data["monthly"]) >= 12
    assert len(data["pnl_history"]) > 0
    assert "Foreign ETF" in data["lists"]["asset_classes"]
    assert data["cell_notes"], "Cell comments/notes should be captured in cell_notes"


def test_f1_t1_05_sheets_api_v4_primary_path_and_serial_dates(tmp_path: Path) -> None:
    meta = build_synthetic_workbook(tmp_path / "src.xlsx", as_of="2026-12-22")
    srv, port = start_mock_server(make_sheets_http_responder(meta["sheets_api_payload"], sheets_status=200))
    try:
        out_md = tmp_path / "api_portfolio.md"
        out_json = tmp_path / "api_portfolio.json"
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
    assert data["source"] == "sheets_api_v4"
    assert data["as_of"] == "2026-12-22"
    assert data["spreadsheet_locale"] == "id_ID"
    assert any(r["path"].startswith("/sheets.googleapis.com/") for r in srv.recorded_requests)


# ===========================================================================
# F2: Instrument registry & Python env (5 tests)
# ===========================================================================

def test_f2_t1_01_instruments_yaml_settings_contract() -> None:
    cfg = yaml.safe_load((REPO_ROOT / "instruments.yaml").read_text())
    settings = cfg["settings"]
    assert settings["base_currency"] == "IDR"
    assert settings["risk_free_rate_idr"] > 0
    assert settings["risk_free_rate_usd"] > 0
    assert sum(settings["target_currency_weights"].values()) == pytest.approx(1.0, abs=1e-6)
    assert "CHF" in settings["no_new_buys_currencies"]


def test_f2_t1_02_instruments_yaml_covers_all_16_holdings_and_classifications() -> None:
    cfg = yaml.safe_load((REPO_ROOT / "instruments.yaml").read_text())
    inst = cfg["instruments"]
    expected = {h["ticker"] for h in DEFAULT_SYNTHETIC_HOLDINGS}
    assert expected.issubset(inst.keys())
    assert inst["FUSD"]["yahoo"] == "FUSD.L" and inst["FUSD"]["quote_ccy"] == "USD"
    assert inst["ES3"]["yahoo"] == "ES3.SI" and inst["ES3"]["quote_ccy"] == "SGD"
    assert inst["SOL"]["yahoo"] == "SOL-USD" and inst["SOL"]["econ_ccy"] == "USD"
    assert inst["USDC"]["econ_ccy"] == "USD" and inst["USDC"]["econ_class"] != "crypto"
    assert inst["CHF"].get("no_new_buys") is True
    assert inst["SUCOR-EQ"].get("is_proxy") is True
    assert inst["ABF-IBIF"].get("is_proxy") is True


def test_f2_t1_03_instruments_yaml_defines_three_idr_benchmarks() -> None:
    cfg = yaml.safe_load((REPO_ROOT / "instruments.yaml").read_text())
    bms = {b["id"]: b for b in cfg["settings"]["benchmarks"]}
    assert {"BM_IDR_RF", "BM_USD_CASH", "BM_TARGET_BASKET"}.issubset(bms.keys())
    assert sum(bms["BM_TARGET_BASKET"]["components"].values()) == pytest.approx(1.0, abs=1e-6)


def test_f2_t1_04_requirements_and_gitignore_hygiene() -> None:
    req = (REPO_ROOT / "requirements.txt").read_text().lower()
    req_dev = (REPO_ROOT / "requirements-dev.txt").read_text().lower()
    for pkg in ("requests", "google-auth", "openpyxl", "pyyaml", "pandas", "numpy", "scipy", "matplotlib", "yfinance"):
        assert pkg in req, f"Missing {pkg} in requirements.txt"
    assert "pytest" in req_dev
    gi = (REPO_ROOT / ".gitignore").read_text()
    for pat in ("out/", "work/", ".env", ".venv", "__pycache__/"):
        assert pat in gi, f"Missing {pat} in .gitignore"


def test_f2_t1_05_custom_risk_free_rate_propagates_to_benchmark(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]], standard_offline_cache: Path
) -> None:
    portfolio_json, _ = synthetic_portfolio
    custom_yaml = write_custom_instruments_yaml(tmp_path / "inst_rf.yaml", risk_free_rate_idr=0.080)
    _, summary_high, _ = run_analytics_cli(
        tmp_path, portfolio_json, standard_offline_cache, instruments_yaml=custom_yaml, subdir="rf_high"
    )
    _, summary_std, _ = run_analytics_cli(
        tmp_path, portfolio_json, standard_offline_cache, subdir="rf_std"
    )
    assert summary_high["performance"]["benchmark_returns"]["BM_IDR_RF"] > summary_std["performance"]["benchmark_returns"]["BM_IDR_RF"]


# ===========================================================================
# F3: Clean market & FX ingestion (5 tests)
# ===========================================================================

def test_f3_t1_01_yahoo_1d_prices_extracted_into_reconciliation(
    standard_weekly_run: dict[str, Any]
) -> None:
    recs = {h["ticker"]: h for h in standard_weekly_run["summary"]["reconciliation"]["holdings"]}
    assert recs["FUSD"]["price_mkt"] == pytest.approx(12.9775, rel=1e-4)
    assert recs["ES3"]["price_mkt"] == pytest.approx(4.889, rel=1e-4)
    assert recs["VYM"]["price_mkt"] == pytest.approx(158.70, rel=1e-4)


def test_f3_t1_02_frankfurter_fx_populates_clean_fx_and_regimes(
    standard_weekly_run: dict[str, Any]
) -> None:
    recs = {h["ticker"]: h for h in standard_weekly_run["summary"]["reconciliation"]["holdings"]}
    assert recs["VYM"]["fx_clean"] == pytest.approx(18432.75, rel=1e-3)
    assert recs["ES3"]["fx_clean"] == pytest.approx(14158.78, rel=1e-3)
    assert recs["CHF"]["fx_clean"] == pytest.approx(21288.50, rel=1e-3)
    fx_pairs = {r["pair"] for r in standard_weekly_run["summary"]["signals_and_regimes"]["fx_regimes"]}
    assert {"USDIDR", "SGDIDR", "CHFIDR"}.issubset(fx_pairs)


def test_f3_t1_03_er_api_spot_used_when_available_and_consistent(tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]]) -> None:
    portfolio_json, _ = synthetic_portfolio
    cache = build_offline_cache(
        tmp_path / "cache_er",
        include_frankfurter=True,
        include_er_api=True,
        yahoo_spot_bad_cross=True,
        usdidr_spot=18450.0,
    )
    _, summary, _ = run_analytics_cli(tmp_path, portfolio_json, cache, subdir="er_spot")
    recs = {h["ticker"]: h for h in summary["reconciliation"]["holdings"]}
    assert recs["VYM"]["fx_clean"] == pytest.approx(18450.0, rel=1e-2)


def test_f3_t1_04_offline_cache_requires_zero_external_network(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]], standard_offline_cache: Path
) -> None:
    portfolio_json, _ = synthetic_portfolio
    proc, summary, _ = run_analytics_cli(
        tmp_path, portfolio_json, standard_offline_cache, subdir="offline_strict"
    )
    assert proc.returncode == 0
    assert summary["schema_version"] == 1


def test_f3_t1_05_data_sources_and_warnings_recorded_in_meta(standard_weekly_run: dict[str, Any]) -> None:
    meta = standard_weekly_run["summary"]["meta"]
    assert meta["data_sources"], "meta.data_sources must be populated"
    assert isinstance(meta["warnings"], list)


# ===========================================================================
# F4: Rebuilt daily equity curve & reconciliation (5 tests)
# ===========================================================================

def test_f4_t1_01_tx_replay_reconciles_units_and_cost(standard_weekly_run: dict[str, Any]) -> None:
    recon = standard_weekly_run["summary"]["reconciliation"]
    assert recon["tx_replay_unit_max_err"] < 1e-4
    assert recon["tx_replay_cost_max_err"] < 1.0


def test_f4_t1_02_reconciliation_identity_holds_exactly(standard_weekly_run: dict[str, Any]) -> None:
    recon = standard_weekly_run["summary"]["reconciliation"]
    assert recon["rebuilt_total_idr"] - recon["sheet_total_idr"] == pytest.approx(recon["total_delta_idr"], abs=1.0)
    assert recon["price_delta_idr"] + recon["fx_delta_idr"] == pytest.approx(recon["total_delta_idr"], abs=1.0)
    for h in recon["holdings"]:
        assert h["price_delta_idr"] + h["fx_delta_idr"] == pytest.approx(h["total_delta_idr"], abs=1.0)


def test_f4_t1_03_stale_es3_price_produces_exact_negative_price_delta(standard_weekly_run: dict[str, Any]) -> None:
    es3 = next(h for h in standard_weekly_run["summary"]["reconciliation"]["holdings"] if h["ticker"] == "ES3")
    expected_price_delta = 50.0 * (4.889 - 5.02) * 14150.0
    assert es3["price_delta_idr"] == pytest.approx(expected_price_delta, abs=5.0)
    assert es3["price_delta_idr"] < 0


def test_f4_t1_04_missing_usd_ibkr_price_rebuilt_from_clean_fx(standard_weekly_run: dict[str, Any]) -> None:
    ibkr = next(h for h in standard_weekly_run["summary"]["reconciliation"]["holdings"] if h["ticker"] == "USD-IBKR")
    # Sheet value was cost 182,000; rebuilt is 10.0 * 1.0 * ~18432.75 = ~184,327.5
    assert ibkr["total_delta_idr"] > 2_000.0


def test_f4_t1_05_equity_curve_smooth_and_tracks_canonical_dates(standard_weekly_run: dict[str, Any]) -> None:
    meta = standard_weekly_run["summary"]["meta"]
    ec = standard_weekly_run["summary"]["equity_curve"]
    assert meta["inception_date"] == "2026-10-30"
    assert meta["first_tx_date"] == "2026-08-11"
    assert len(ec["dates"]) == len(ec["portfolio_idr"]) == len(ec["twr_index"]) == len(ec["drawdown"])
    assert ec["dates"][0] == "2026-10-30"
    assert ec["dates"][-1] == "2026-12-22"
    assert all(v > 0 for v in ec["portfolio_idr"])


# ===========================================================================
# F5: Returns, risk-adjusted ratios & IDR benchmarks (5 tests)
# ===========================================================================

def test_f5_t1_01_twr_index_starts_at_100_and_matches_cumulative_return(standard_weekly_run: dict[str, Any]) -> None:
    ec = standard_weekly_run["summary"]["equity_curve"]
    perf = standard_weekly_run["summary"]["performance"]
    assert ec["twr_index"][0] == pytest.approx(100.0, abs=1e-6)
    assert perf["twr_since_inception"] == pytest.approx(ec["twr_index"][-1] / 100.0 - 1.0, abs=1e-6)
    assert math.isfinite(perf["twr_since_first_tx"])


def test_f5_t1_02_xirr_and_modified_dietz_computed_for_idr_and_usd(standard_weekly_run: dict[str, Any]) -> None:
    perf = standard_weekly_run["summary"]["performance"]
    for k in ("xirr_idr", "xirr_usd", "modified_dietz_idr", "modified_dietz_usd"):
        assert math.isfinite(perf[k]), f"{k} must be finite"
    # Analytical sign check: IDR total gain positive vs net cost -> modified_dietz_idr > 0
    rebuilt = standard_weekly_run["summary"]["reconciliation"]["rebuilt_total_idr"]
    cost = standard_weekly_run["portfolio_meta"]["total_cost_idr"]
    if rebuilt > cost:
        assert perf["modified_dietz_idr"] > 0


def test_f5_t1_03_sharpe_and_sortino_realized_and_lookthrough_finite(standard_weekly_run: dict[str, Any]) -> None:
    perf = standard_weekly_run["summary"]["performance"]
    for k in ("sharpe_realized", "sortino_realized", "sharpe_lookthrough_252d", "sortino_lookthrough_252d"):
        assert math.isfinite(perf[k]), f"{k} must be finite"


def test_f5_t1_04_drawdown_invariants_hold(standard_weekly_run: dict[str, Any]) -> None:
    ec = standard_weekly_run["summary"]["equity_curve"]
    perf = standard_weekly_run["summary"]["performance"]
    assert perf["max_drawdown"] <= perf["current_drawdown"] <= 0.0
    assert perf["max_drawdown"] == pytest.approx(min(ec["drawdown"]), abs=1e-6)
    assert perf["current_drawdown"] == pytest.approx(ec["drawdown"][-1], abs=1e-6)


def test_f5_t1_05_three_idr_benchmarks_aligned_to_100_at_inception(standard_weekly_run: dict[str, Any]) -> None:
    bms = standard_weekly_run["summary"]["equity_curve"]["benchmarks"]
    bm_rets = standard_weekly_run["summary"]["performance"]["benchmark_returns"]
    for bm_id in ("BM_IDR_RF", "BM_USD_CASH", "BM_TARGET_BASKET"):
        assert bm_id in bms and bm_id in bm_rets
        assert bms[bm_id][0] == pytest.approx(100.0, abs=1e-6)
        assert bm_rets[bm_id] == pytest.approx(bms[bm_id][-1] / 100.0 - 1.0, abs=1e-5)


# ===========================================================================
# F6: Look-through risk model & VaR/CVaR/stress (5 tests)
# ===========================================================================

def test_f6_t1_01_risk_windows_20d_60d_252d_positive_vol(standard_weekly_run: dict[str, Any]) -> None:
    windows = standard_weekly_run["summary"]["risk"]["windows"]
    for w in ("20d", "60d", "252d"):
        assert windows[w]["vol_ann_idr"] > 0.0


def test_f6_t1_02_euler_risk_contributions_sum_to_unity_and_total_vol(standard_weekly_run: dict[str, Any]) -> None:
    risk = standard_weekly_run["summary"]["risk"]
    euler = risk["euler_rc"]
    assert len(euler) == 16
    assert sum(r["weight"] for r in euler) == pytest.approx(1.0, abs=1e-6)
    assert sum(r["pct_rc"] for r in euler) == pytest.approx(1.0, abs=1e-6)
    assert sum(r["rc"] for r in euler) == pytest.approx(risk["windows"]["252d"]["vol_ann_idr"], rel=1e-4)


def test_f6_t1_03_var_and_cvar_monotonicity_across_confidence_and_horizon(standard_weekly_run: dict[str, Any]) -> None:
    vc = standard_weekly_run["summary"]["risk"]["var_cvar"]
    rebuilt = standard_weekly_run["summary"]["reconciliation"]["rebuilt_total_idr"]
    for key in ("1d_95", "1d_99", "1m_95", "1m_99"):
        row = vc[key]
        assert row["cvar_hist_pct"] >= row["var_hist_pct"] >= 0.0
        assert row["cvar_param_pct"] >= row["var_param_pct"] >= 0.0
        assert row["var_hist_idr"] == pytest.approx(row["var_hist_pct"] * rebuilt, rel=1e-3)
    assert vc["1d_99"]["var_param_pct"] >= vc["1d_95"]["var_param_pct"]
    assert vc["1m_95"]["var_param_pct"] > vc["1d_95"]["var_param_pct"]


def test_f6_t1_04_all_four_tail_stress_scenarios_present_and_consistent(standard_weekly_run: dict[str, Any]) -> None:
    stresses = {s["id"]: s for s in standard_weekly_run["summary"]["risk"]["stress_tests"]}
    rebuilt = standard_weekly_run["summary"]["reconciliation"]["rebuilt_total_idr"]
    for sid in ("usdidr_minus_5_isolated", "usdidr_minus_5_broad", "equity_crash_spy15_qqq25", "rates_plus_50bps", "chf_minus_5"):
        assert sid in stresses
        s = stresses[sid]
        assert s["impact_idr"] == pytest.approx(s["impact_pct"] * rebuilt, rel=1e-3)
        assert s["impact_idr"] < 0


def test_f6_t1_05_proxy_holdings_marked_is_proxy_true(standard_weekly_run: dict[str, Any]) -> None:
    euler = {r["ticker"]: r for r in standard_weekly_run["summary"]["risk"]["euler_rc"]}
    assert euler["SUCOR-EQ"]["is_proxy"] is True
    assert euler["ABF-IBIF"]["is_proxy"] is True
    assert euler["VYM"]["is_proxy"] is False


# ===========================================================================
# F7: Carry/yield, idle-cash drag & dividend calendar (5 tests)
# ===========================================================================

def test_f7_t1_01_carry_splits_total_return_carry_from_cash_div_yield(standard_weekly_run: dict[str, Any]) -> None:
    carry = standard_weekly_run["summary"]["carry"]
    assert carry["portfolio_gross_carry_pct"] >= carry["portfolio_net_carry_pct"] > 0.0
    # ABF-IBIF accumulates 7.2% YTM without cash distribution -> total carry > cash div yield
    assert carry["portfolio_net_carry_pct"] > carry["portfolio_cash_div_yield_pct"]


def test_f7_t1_02_usdc_apr_note_flows_into_holdings_carry(standard_weekly_run: dict[str, Any]) -> None:
    hc = {h["ticker"]: h for h in standard_weekly_run["summary"]["carry"]["holdings_carry"]}
    assert hc["USDC"]["gross_yield_pct"] == pytest.approx(0.0525, abs=1e-4)
    assert hc["USDC"]["annual_carry_idr"] == pytest.approx(hc["USDC"]["value_idr"] * 0.0525, rel=1e-3)


def test_f7_t1_03_idle_cash_drag_captures_zero_yield_fx_cash_bucket(standard_weekly_run: dict[str, Any]) -> None:
    carry = standard_weekly_run["summary"]["carry"]
    rebuilt = standard_weekly_run["summary"]["reconciliation"]["rebuilt_total_idr"]
    assert carry["idle_cash_total_idr"] > 20_000_000.0
    assert carry["idle_cash_pct"] == pytest.approx(carry["idle_cash_total_idr"] / rebuilt, rel=1e-3)
    assert carry["idle_cash_drag_idr_yr"] > 0.0


def test_f7_t1_04_fx_breakeven_matches_analytical_ratio(standard_weekly_run: dict[str, Any]) -> None:
    be = {r["currency"]: r for r in standard_weekly_run["summary"]["carry"]["fx_breakeven"]}
    assert "CHF" in be and "SGD" in be
    for row in be.values():
        expected = (1.0 + row["alt_yield_pct"]) / (1.0 + row["current_yield_pct"]) - 1.0
        assert row["fx_breakeven_pct"] == pytest.approx(expected, abs=1e-5)


def test_f7_t1_05_dividend_calendar_projects_next_ex_date_and_net_cash(standard_weekly_run: dict[str, Any]) -> None:
    cal = {d["ticker"]: d for d in standard_weekly_run["summary"]["carry"]["dividend_calendar"]}
    assert {"VYM", "HDV", "SPY", "ES3"}.issubset(cal.keys())
    for tkr in ("VYM", "HDV", "SPY"):
        assert cal[tkr]["wht"] == pytest.approx(0.15)
        assert cal[tkr]["est_net_cash_idr"] > 0
        assert cal[tkr]["next_ex_date"] > cal[tkr]["last_ex_date"]
    assert cal["ES3"]["wht"] == pytest.approx(0.0)


# ===========================================================================
# F8: Economic exposure, correlation, PCA N_eff & factor betas (5 tests)
# ===========================================================================

def test_f8_t1_01_economic_vs_nominal_exposure_reclassifies_sol_and_usdc(standard_weekly_run: dict[str, Any]) -> None:
    exp = standard_weekly_run["summary"]["exposure"]
    assert sum(exp["nominal_currency"].values()) == pytest.approx(1.0, abs=1e-6)
    assert sum(exp["economic_currency"].values()) == pytest.approx(1.0, abs=1e-6)
    # SOL moves IDR -> USD so economic USD > nominal USD and economic IDR < nominal IDR
    assert exp["economic_currency"]["USD"] > exp["nominal_currency"]["USD"]
    assert exp["economic_currency"]["IDR"] < exp["nominal_currency"]["IDR"]
    reclass_tickers = {r["ticker"] for r in exp["reclassifications"]}
    assert {"SOL", "USDC"}.issubset(reclass_tickers)


def test_f8_t1_02_correlation_matrices_symmetric_with_unit_diagonal(standard_weekly_run: dict[str, Any]) -> None:
    cf = standard_weekly_run["summary"]["correlation_and_factors"]
    n = len(cf["tickers"])
    assert n == 16
    for mat in (cf["corr_252d"], cf["corr_60d"]):
        assert len(mat) == n and all(len(row) == n for row in mat)
        for i in range(n):
            assert mat[i][i] == pytest.approx(1.0, abs=1e-6)
            for j in range(n):
                assert mat[i][j] == pytest.approx(mat[j][i], abs=1e-6)
                assert -1.0 - 1e-6 <= mat[i][j] <= 1.0 + 1e-6


def test_f8_t1_03_meucci_pca_n_eff_within_theoretical_bounds(standard_weekly_run: dict[str, Any]) -> None:
    cf = standard_weekly_run["summary"]["correlation_and_factors"]
    n = len(cf["tickers"])
    assert 1.0 <= cf["n_eff_meucci_entropy"] <= n
    assert 1.0 <= cf["n_eff_meucci_pr"] <= n
    assert 1.0 <= cf["n_eff_corr_unweighted_pr"] <= n


def test_f8_t1_04_portfolio_factor_betas_and_r2_populated(standard_weekly_run: dict[str, Any]) -> None:
    fb = standard_weekly_run["summary"]["correlation_and_factors"]["factor_betas"]
    p_betas = fb["portfolio"]
    for factor in ("SPY", "QQQ", "TNX_bp", "USDIDR", "JKSE"):
        assert factor in p_betas and math.isfinite(p_betas[factor])
    assert 0.0 <= fb["multi_r2"] <= 1.0


def test_f8_t1_05_per_holding_factor_betas_populated(standard_weekly_run: dict[str, Any]) -> None:
    by_h = standard_weekly_run["summary"]["correlation_and_factors"]["factor_betas"]["by_holding"]
    assert {"VYM", "QQQ", "ABF-IBIF", "SUCOR-EQ"}.issubset(by_h.keys())
    assert math.isfinite(by_h["QQQ"]["QQQ"])


# ===========================================================================
# F9: Z-score movers, regimes & 2027 inflow rebalance solver (5 tests)
# ===========================================================================

def test_f9_t1_01_movers_compute_z_scores_and_flag_threshold(standard_weekly_run: dict[str, Any]) -> None:
    movers = standard_weekly_run["summary"]["signals_and_regimes"]["movers"]
    assert len(movers) > 0
    for m in movers:
        assert math.isfinite(m["z_60d_local"]) and math.isfinite(m["z_60d_idr"])
        expected_flag = (abs(m["z_60d_local"]) > 1.5) or (abs(m["z_60d_idr"]) > 1.5)
        assert m["flagged"] is expected_flag


def test_f9_t1_02_market_regimes_compute_sma_rsi_and_vol_regime(standard_weekly_run: dict[str, Any]) -> None:
    regimes = standard_weekly_run["summary"]["signals_and_regimes"]["regimes"]
    assert len(regimes) >= 7
    for r in regimes:
        assert r["sma50"] > 0 and r["sma200"] > 0
        assert 0.0 <= r["rsi14"] <= 100.0
        assert r["vol_ratio"] == pytest.approx(r["vol_20d"] / r["vol_252d"], rel=1e-3)
        assert r["vol_regime"] in ("Low", "Normal", "Elevated", "Crisis")


def test_f9_t1_03_fx_regimes_compute_1y_and_3y_percentiles(standard_weekly_run: dict[str, Any]) -> None:
    fx_reg = standard_weekly_run["summary"]["signals_and_regimes"]["fx_regimes"]
    assert len(fx_reg) == 3
    for r in fx_reg:
        assert 0.0 <= r["pct_rank_1y"] <= 100.0
        assert 0.0 <= r["pct_rank_3y"] <= 100.0


def test_f9_t1_04_rebalance_2027_respects_chf_freeze_and_inflow_sum(standard_weekly_run: dict[str, Any]) -> None:
    reb = standard_weekly_run["summary"]["rebalance_2027"]
    assert "CHF" in reb["no_new_buys"]
    assert reb["total_planned_inflow_idr"] == pytest.approx(120_000_000.0, abs=1.0)
    for row in reb["monthly_schedule"]:
        assert row["allocations_idr"]["CHF"] == pytest.approx(0.0, abs=1e-6)
        assert all(v >= -1e-6 for v in row["allocations_idr"].values())
        assert sum(row["allocations_idr"].values()) == pytest.approx(row["inflow_idr"], abs=1.0)
    assert sum(reb["projected_end_weights"].values()) == pytest.approx(1.0, abs=1e-6)


def test_f9_t1_05_rebalance_2027_disclaimer_is_non_advice(standard_weekly_run: dict[str, Any]) -> None:
    disc = standard_weekly_run["summary"]["rebalance_2027"]["disclaimer"].lower()
    assert "not investment advice" in disc or "not financial advice" in disc or "descriptive" in disc


# ===========================================================================
# F10: Snapshot persistence & anomaly diffing (5 tests)
# ===========================================================================

def test_f10_t1_01_first_run_writes_snapshot_and_alerts_all_anomalies(standard_weekly_run: dict[str, Any]) -> None:
    snap = json.loads(standard_weekly_run["snap_path"].read_text())
    assert snap["schema_version"] == 1
    assert snap["as_of_wib"] == "2026-12-22"
    assert len(snap["active_anomalies"]) >= 2  # stale ES3 + missing USD-IBKR price + missing tx FX
    checks = standard_weekly_run["summary"]["sheet_checks"]
    assert len(checks["new_or_changed"]) == len(checks["all_anomalies"])
    assert checks["resolved_ids"] == []


def test_f10_t1_02_second_unchanged_run_suppresses_static_anomalies(
    tmp_path: Path, standard_weekly_run: dict[str, Any]
) -> None:
    _, summary2, _ = run_analytics_cli(
        tmp_path,
        standard_weekly_run["portfolio_json"],
        standard_weekly_run["cache_dir"],
        prev_snapshot=standard_weekly_run["snap_path"],
        subdir="run2_unchanged",
    )
    assert summary2["sheet_checks"]["new_or_changed"] == []
    assert summary2["sheet_checks"]["resolved_ids"] == []


def test_f10_t1_03_new_anomaly_alerts_only_the_new_issue(
    tmp_path: Path, standard_weekly_run: dict[str, Any]
) -> None:
    custom_h = [dict(h) for h in DEFAULT_SYNTHETIC_HOLDINGS]
    custom_h[4]["price"] = None  # META becomes missing price too
    p2_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=custom_h, subdir="run2_new_err")
    _, summary2, _ = run_analytics_cli(
        tmp_path,
        p2_json,
        standard_weekly_run["cache_dir"],
        prev_snapshot=standard_weekly_run["snap_path"],
        subdir="run2_new_err_out",
    )
    new_holdings = {a["holding"] for a in summary2["sheet_checks"]["new_or_changed"]}
    assert "META" in new_holdings
    assert "USD-IBKR" not in new_holdings  # unchanged -> suppressed


def test_f10_t1_04_fixed_anomaly_appears_in_resolved_ids(
    tmp_path: Path, standard_weekly_run: dict[str, Any]
) -> None:
    p_fixed, _ = make_portfolio_json_from_xlsx(
        tmp_path, es3_price_override=4.889, usd_ibkr_blank_price=False, subdir="run2_fixed"
    )
    _, summary2, _ = run_analytics_cli(
        tmp_path,
        p_fixed,
        standard_weekly_run["cache_dir"],
        prev_snapshot=standard_weekly_run["snap_path"],
        subdir="run2_fixed_out",
    )
    assert len(summary2["sheet_checks"]["resolved_ids"]) >= 2


def test_f10_t1_05_stale_price_drift_over_1pct_realerts(
    tmp_path: Path, standard_weekly_run: dict[str, Any]
) -> None:
    cache_drifted = build_offline_cache(tmp_path / "cache_drift", es3_mkt_price=4.70)  # >1% drift vs 4.889
    _, summary2, _ = run_analytics_cli(
        tmp_path,
        standard_weekly_run["portfolio_json"],
        cache_drifted,
        prev_snapshot=standard_weekly_run["snap_path"],
        subdir="run2_drift",
    )
    changed_holdings = {a["holding"] for a in summary2["sheet_checks"]["new_or_changed"]}
    assert "ES3" in changed_holdings


# ===========================================================================
# F11: Phone-readable multi-panel charts (5 tests)
# ===========================================================================

def test_f11_t1_01_daily_mode_renders_only_chart_overview(
    tmp_path: Path, standard_weekly_run: dict[str, Any]
) -> None:
    out_dir = tmp_path / "charts_daily"
    run_charts_cli(standard_weekly_run["summary_path"], out_dir, mode="daily")
    assert (out_dir / "chart_overview.png").exists()
    assert not (out_dir / "chart_risk.png").exists()
    assert not (out_dir / "chart_plan.png").exists()


def test_f11_t1_02_weekly_mode_renders_all_three_charts(
    tmp_path: Path, standard_weekly_run: dict[str, Any]
) -> None:
    out_dir = tmp_path / "charts_weekly"
    run_charts_cli(standard_weekly_run["summary_path"], out_dir, mode="weekly")
    for name in ("chart_overview.png", "chart_risk.png", "chart_plan.png"):
        assert (out_dir / name).exists(), f"Missing {name}"


def test_f11_t1_03_generated_pngs_have_valid_ihdr_and_phone_readable_geometry(
    tmp_path: Path, standard_weekly_run: dict[str, Any]
) -> None:
    out_dir = tmp_path / "charts_geo"
    run_charts_cli(standard_weekly_run["summary_path"], out_dir, mode="weekly")
    for name in ("chart_overview.png", "chart_risk.png", "chart_plan.png"):
        info = inspect_png(out_dir / name)
        assert info["width"] >= 1200
        assert info["height"] >= info["width"], f"{name} should use vertical phone-readable geometry"


def test_f11_t1_04_auto_mode_follows_summary_meta_mode(
    tmp_path: Path, synthetic_portfolio: tuple[Path, dict[str, Any]], standard_offline_cache: Path
) -> None:
    p_json, _ = synthetic_portfolio
    _, _, _ = run_analytics_cli(tmp_path, p_json, standard_offline_cache, mode="daily", subdir="daily_sum")
    out_daily = tmp_path / "auto_daily_out"
    run_charts_cli(tmp_path / "daily_sum" / "quant_summary.json", out_daily, mode="auto")
    assert (out_daily / "chart_overview.png").exists()
    assert not (out_daily / "chart_risk.png").exists()


def test_f11_t1_05_charts_creates_missing_out_dir_and_overwrites_cleanly(
    tmp_path: Path, standard_weekly_run: dict[str, Any]
) -> None:
    nested = tmp_path / "nested" / "deep" / "out"
    run_charts_cli(standard_weekly_run["summary_path"], nested, mode="daily")
    first_mtime = (nested / "chart_overview.png").stat().st_mtime_ns
    run_charts_cli(standard_weekly_run["summary_path"], nested, mode="daily")
    assert (nested / "chart_overview.png").stat().st_mtime_ns >= first_mtime


# ===========================================================================
# F12: Delivery, prompts, CI cadence & docs (5 tests)
# ===========================================================================

def test_f12_t1_01_send_dry_run_works_without_anthropic_or_yaml(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "telegram.txt").write_text("Portfolio report\nValue: Rp100m\nResearch from public data. Not investment advice.")
    (out_dir / "report.md").write_text("# Report\nResearch from public data. Not investment advice.\n")
    srv, port = start_mock_server(make_telegram_http_responder())
    try:
        proc = run_cli_with_http_mock(
            "quant_agent.py",
            ["send", str(out_dir), "--dry-run"],
            port,
            block_imports=("anthropic", "yaml"),
        )
        assert proc.returncode == 0, f"{proc.stderr}\n{proc.stdout}"
    finally:
        srv.shutdown()
    assert len(srv.recorded_requests) == 0, "--dry-run must not call Telegram API"


def test_f12_t1_02_newline_aware_4096_char_splitting(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    paragraphs = [f"Line {i:03d}: " + ("A" * 180) for i in range(45)]
    full_text = "\n".join(paragraphs)
    assert len(full_text) > 8000
    (out_dir / "telegram.txt").write_text(full_text)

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
    sent_chunks = []
    for req in msg_reqs:
        parsed = dict(x.split("=", 1) for x in req["body"].decode().split("&") if "=" in x)
        import urllib.parse
        chunk = urllib.parse.unquote_plus(parsed["text"])
        assert len(chunk) <= 4096
        # Must not slice mid-line: every chunk starts with "Line " and ends cleanly on complete line
        assert chunk.startswith("Line ")
        sent_chunks.append(chunk)
    assert "\n".join(sent_chunks) == full_text


def test_f12_t1_03_all_pngs_uploaded_alphabetically_via_send_photo(
    tmp_path: Path, standard_weekly_run: dict[str, Any]
) -> None:
    out_dir = tmp_path / "out_weekly_send"
    run_charts_cli(standard_weekly_run["summary_path"], out_dir, mode="weekly")
    (out_dir / "telegram.txt").write_text("Weekly summary.\nNot investment advice.")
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
    photo_reqs = [r for r in srv.recorded_requests if r["path"].endswith("/sendPhoto")]
    assert len(photo_reqs) == 3
    uploaded_names = []
    for r in photo_reqs:
        body_str = r["body"].decode("latin1")
        for fname in ("chart_overview.png", "chart_plan.png", "chart_risk.png"):
            if f'filename="{fname}"' in body_str:
                uploaded_names.append(fname)
    assert uploaded_names == ["chart_overview.png", "chart_plan.png", "chart_risk.png"]


def test_f12_t1_04_report_attachment_uses_wib_asia_jakarta_date(tmp_path: Path) -> None:
    out_dir = tmp_path / "out_wib"
    out_dir.mkdir()
    (out_dir / "telegram.txt").write_text("Summary")
    (out_dir / "report.md").write_text("# Report")
    srv, port = start_mock_server(make_telegram_http_responder())
    try:
        # 2026-12-22 22:47 UTC == 2026-12-23 05:47 WIB!
        proc = run_cli_with_http_mock(
            "quant_agent.py",
            ["send", str(out_dir)],
            port,
            fixed_utc_iso="2026-12-22T22:47:00Z",
            env_overrides={"TELEGRAM_BOT_TOKEN": "123:synthetic", "TELEGRAM_CHAT_ID": "99999"},
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        srv.shutdown()
    doc_reqs = [r for r in srv.recorded_requests if r["path"].endswith("/sendDocument")]
    assert len(doc_reqs) == 1
    assert b'filename="portfolio-report-2026-12-23.md"' in doc_reqs[0]["body"]


def test_f12_t1_05_prompts_workflow_and_readme_v2_contracts() -> None:
    daily_prompt = (REPO_ROOT / "prompts" / "daily-report.md").read_text()
    weekly_prompt = (REPO_ROOT / "prompts" / "weekly-report.md").read_text()
    for p_txt in (daily_prompt, weekly_prompt):
        assert "3500" in p_txt
        assert "Not investment advice" in p_txt
        assert "analytics_summary.md" in p_txt or "quant_summary.json" in p_txt
    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "daily-report.yml").read_text())
    wf_raw = (REPO_ROOT / ".github" / "workflows" / "daily-report.yml").read_text()
    assert wf["permissions"]["actions"] == "read"
    assert "analytics.py" in wf_raw and "charts.py" in wf_raw and "quant-state" in wf_raw
    readme = (REPO_ROOT / "README.md").read_text()
    assert "analytics.py" in readme and "Sheets API" in readme
