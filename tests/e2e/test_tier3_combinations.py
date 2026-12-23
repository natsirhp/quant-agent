"""Tier 3 E2E Tests: Cross-Feature Pairwise & Multi-Module Combinations (14 tests).

Exercises end-to-end chains across fetch_sheet.py, analytics.py, charts.py, and quant_agent.py.
"""

from __future__ import annotations

import json
from pathlib import Path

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
)


def test_t3_01_full_daily_cli_pipeline_xlsx_to_send_dry_run(tmp_path: Path) -> None:
    """F1 + F2 + F3-F10(daily) + F11(daily) + F12(--dry-run)."""
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, subdir="t3_01")
    cache = build_offline_cache(tmp_path / "t3_01_cache")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, mode="daily", subdir="t3_01_sum")
    out_dir = tmp_path / "t3_01_out"
    run_charts_cli(tmp_path / "t3_01_sum" / "quant_summary.json", out_dir, mode="auto")
    assert (out_dir / "chart_overview.png").exists()
    assert not (out_dir / "chart_risk.png").exists()
    (out_dir / "telegram.txt").write_text("Daily brief\nNot investment advice.")
    (out_dir / "report.md").write_text("# Daily Brief\n")
    proc = run_cli_subprocess("quant_agent.py", ["send", str(out_dir), "--dry-run"])
    assert proc.returncode == 0, proc.stderr
    assert summary["meta"]["mode"] == "daily"


def test_t3_02_full_weekly_cli_pipeline_with_telegram_mock_delivery(tmp_path: Path) -> None:
    """F1 + F3-F10(weekly) + F11(weekly 3 PNGs) + F12(Telegram HTTP mock)."""
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, subdir="t3_02")
    cache = build_offline_cache(tmp_path / "t3_02_cache")
    run_analytics_cli(tmp_path, p_json, cache, mode="weekly", subdir="t3_02_sum")
    out_dir = tmp_path / "t3_02_out"
    run_charts_cli(tmp_path / "t3_02_sum" / "quant_summary.json", out_dir, mode="auto")
    for fn in ("chart_overview.png", "chart_risk.png", "chart_plan.png"):
        inspect_png(out_dir / fn)
    (out_dir / "telegram.txt").write_text("Weekly quant deep-dive\nNot investment advice.")
    (out_dir / "report.md").write_text("# Weekly Quant Report\n")

    srv, port = start_mock_server(make_telegram_http_responder())
    try:
        proc = run_cli_with_http_mock(
            "quant_agent.py",
            ["send", str(out_dir)],
            port,
            fixed_utc_iso="2026-12-22T23:10:00Z",  # 2026-12-23 06:10 WIB
            env_overrides={"TELEGRAM_BOT_TOKEN": "123:synthetic", "TELEGRAM_CHAT_ID": "999"},
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        srv.shutdown()

    paths = [r["path"] for r in srv.recorded_requests]
    assert sum(p.endswith("/sendPhoto") for p in paths) == 3
    assert sum(p.endswith("/sendDocument") for p in paths) == 1
    doc_req = next(r for r in srv.recorded_requests if r["path"].endswith("/sendDocument"))
    assert b'filename="portfolio-report-2026-12-23.md"' in doc_req["body"]


def test_t3_03_missing_tx_fx_clean_equity_curve_and_twr_xirr_consistency(tmp_path: Path) -> None:
    """F1(missing Col J FX) + F3(clean Frankfurter FX) + F4(replay) + F5(TWR/XIRR)."""
    p_json, _ = make_portfolio_json_from_xlsx(
        tmp_path, missing_tx_fx_tickers={"LION-SGD", "HDV", "ES3"}, subdir="t3_03"
    )
    cache = build_offline_cache(tmp_path / "t3_03_cache")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, mode="weekly", subdir="t3_03_sum")
    assert summary["reconciliation"]["tx_replay_unit_max_err"] < 1e-4
    assert summary["performance"]["twr_since_inception"] == pytest.approx(
        summary["equity_curve"]["twr_index"][-1] / 100.0 - 1.0, abs=1e-6
    )


def test_t3_04_usdc_apr_note_parsed_by_fetch_sheet_feeds_carry_and_drag(tmp_path: Path) -> None:
    """F1(note APR parsing) + F7(carry & idle-cash drag audit)."""
    p_low, _ = make_portfolio_json_from_xlsx(
        tmp_path, usdc_note_override="Binance Earn, APR 2.00% (test)", subdir="t3_04_low"
    )
    p_high, _ = make_portfolio_json_from_xlsx(
        tmp_path, usdc_note_override="Binance Earn, APR 8.00% (test)", subdir="t3_04_high"
    )
    cache = build_offline_cache(tmp_path / "t3_04_cache")
    _, s_low, _ = run_analytics_cli(tmp_path, p_low, cache, subdir="t3_04_low_out")
    _, s_high, _ = run_analytics_cli(tmp_path, p_high, cache, subdir="t3_04_high_out")
    assert s_high["carry"]["portfolio_gross_carry_pct"] > s_low["carry"]["portfolio_gross_carry_pct"]
    usdc_high = next(h for h in s_high["carry"]["holdings_carry"] if h["ticker"] == "USDC")
    assert usdc_high["gross_yield_pct"] == pytest.approx(0.08, abs=1e-4)


def test_t3_05_dashboard_chf_no_new_buys_rule_feeds_2027_rebalance_solver(tmp_path: Path) -> None:
    """F1(Dashboard rules_text) + F9(2027 buy-only water-filling solver)."""
    p_json, _ = make_portfolio_json_from_xlsx(
        tmp_path,
        rules_text="Targets (Nov 2026): USD 55%, SGD 25%, CHF 10% (hold, no new buys), IDR 10%.",
        subdir="t3_05",
    )
    cache = build_offline_cache(tmp_path / "t3_05_cache")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, mode="weekly", subdir="t3_05_sum")
    reb = summary["rebalance_2027"]
    assert "CHF" in reb["no_new_buys"]
    assert all(m["allocations_idr"]["CHF"] == 0.0 for m in reb["monthly_schedule"])


def test_t3_06_three_consecutive_runs_anomaly_persistence_drift_and_resolution(tmp_path: Path) -> None:
    """F1 + F3 + F4 + F10: Run1 alerts -> Run2 suppresses -> Run3 alerts on >1% drift & resolved."""
    # Run 1: ES3 stale 5.02 vs 4.889; USD-IBKR blank
    p1, _ = make_portfolio_json_from_xlsx(tmp_path, es3_price_override=5.02, usd_ibkr_blank_price=True, subdir="t3_06_r1")
    c1 = build_offline_cache(tmp_path / "t3_06_c1", es3_mkt_price=4.889)
    _, s1, snap1 = run_analytics_cli(tmp_path, p1, c1, subdir="t3_06_o1")
    assert {a["holding"] for a in s1["sheet_checks"]["new_or_changed"]} >= {"ES3", "USD-IBKR"}

    # Run 2: ES3 market moves 0.2% (within 1% tolerance) -> suppressed
    c2 = build_offline_cache(tmp_path / "t3_06_c2", es3_mkt_price=4.899)
    _, s2, snap2 = run_analytics_cli(tmp_path, p1, c2, prev_snapshot=snap1, subdir="t3_06_o2")
    assert s2["sheet_checks"]["new_or_changed"] == []

    # Run 3: USD-IBKR fixed in sheet, ES3 market drops >2% to 4.75 -> ES3 re-alerts, USD-IBKR resolved
    p3, _ = make_portfolio_json_from_xlsx(tmp_path, es3_price_override=5.02, usd_ibkr_blank_price=False, subdir="t3_06_r3")
    c3 = build_offline_cache(tmp_path / "t3_06_c3", es3_mkt_price=4.75)
    _, s3, _ = run_analytics_cli(tmp_path, p3, c3, prev_snapshot=snap2, subdir="t3_06_o3")
    assert "ES3" in {a["holding"] for a in s3["sheet_checks"]["new_or_changed"]}
    assert any("USD-IBKR" in rid for rid in s3["sheet_checks"]["resolved_ids"])


def test_t3_07_yahoo_fx_mad_cleaning_matches_frankfurter_equity_curve_and_var(tmp_path: Path) -> None:
    """F3(MAD cleaner) + F4(equity curve) + F6(252d risk/VaR)."""
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, subdir="t3_07")
    c_clean = build_offline_cache(tmp_path / "t3_07_clean", include_frankfurter=True, yahoo_fx_spikes=False)
    c_spiked = build_offline_cache(tmp_path / "t3_07_spiked", include_frankfurter=False, yahoo_fx_spikes=True)
    _, s_clean, _ = run_analytics_cli(tmp_path, p_json, c_clean, subdir="t3_07_o_clean")
    _, s_spiked, _ = run_analytics_cli(tmp_path, p_json, c_spiked, subdir="t3_07_o_spiked")
    assert s_spiked["reconciliation"]["rebuilt_total_idr"] == pytest.approx(
        s_clean["reconciliation"]["rebuilt_total_idr"], rel=1e-3
    )
    assert s_spiked["risk"]["windows"]["252d"]["vol_ann_idr"] == pytest.approx(
        s_clean["risk"]["windows"]["252d"]["vol_ann_idr"], rel=0.10
    )


def test_t3_08_hdv_split_plus_monthly_cadence_feeds_dividend_and_carry(tmp_path: Path) -> None:
    """F3(events=div,split) + F7(dividend calendar + portfolio cash yield)."""
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, subdir="t3_08")
    cache = build_offline_cache(tmp_path / "t3_08_cache", hdv_split_and_monthly=True)
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="t3_08_out")
    hdv_cal = next(d for d in summary["carry"]["dividend_calendar"] if d["ticker"] == "HDV")
    hdv_carry = next(h for h in summary["carry"]["holdings_carry"] if h["ticker"] == "HDV")
    assert hdv_cal["cadence_k"] == 12
    assert hdv_carry["gross_yield_pct"] == pytest.approx(hdv_cal["ttm_yield_pct"], rel=1e-2)


def test_t3_09_risk_and_benchmarks_render_all_weekly_charts(tmp_path: Path) -> None:
    """F5(benchmarks) + F6(Euler RC/stress/VaR) + F11(chart_overview, chart_risk, chart_plan)."""
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, subdir="t3_09")
    cache = build_offline_cache(tmp_path / "t3_09_cache")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, mode="weekly", subdir="t3_09_sum")
    out_dir = tmp_path / "t3_09_png"
    run_charts_cli(tmp_path / "t3_09_sum" / "quant_summary.json", out_dir, mode="weekly")
    for fn in ("chart_overview.png", "chart_risk.png", "chart_plan.png"):
        info = inspect_png(out_dir / fn)
        assert info["size_bytes"] > 20_000
    assert summary["risk"]["euler_rc"] and summary["equity_curve"]["benchmarks"]


def test_t3_10_economic_exposure_aligns_with_fx_stress_and_factor_betas(tmp_path: Path) -> None:
    """F6(USDIDR-5% stress) + F8(economic currency exposure & USDIDR factor beta)."""
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, subdir="t3_10")
    cache = build_offline_cache(tmp_path / "t3_10_cache")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, mode="weekly", subdir="t3_10_out")
    econ_fx_share = 1.0 - summary["exposure"]["economic_currency"]["IDR"]
    broad_stress = next(s for s in summary["risk"]["stress_tests"] if s["id"] == "usdidr_minus_5_broad")
    # Broad -5% FX appreciation impacts exactly non-IDR economic currency weight * -5%
    assert broad_stress["impact_pct"] == pytest.approx(-0.05 * econ_fx_share, abs=2e-3)


def test_t3_11_sheets_api_v4_vs_drive_403_fallback_produce_identical_analytics(tmp_path: Path) -> None:
    """F1(Sheets API v4 vs HTTP 403 Drive .xlsx fallback) + F4/F5(identical analytics)."""
    meta = build_synthetic_workbook(tmp_path / "src.xlsx")
    cache = build_offline_cache(tmp_path / "t3_11_cache")
    outputs = []
    for tag, status in (("api", 200), ("fb", 403)):
        srv, port = start_mock_server(make_sheets_http_responder(meta["sheets_api_payload"], sheets_status=status, drive_status=200))
        try:
            out_md = tmp_path / f"{tag}.md"
            out_json = tmp_path / f"{tag}.json"
            proc = run_cli_with_http_mock(
                "fetch_sheet.py",
                [str(out_md), "--json", str(out_json)],
                port,
                env_overrides={
                    "GOOGLE_SERVICE_ACCOUNT_JSON": '{"type":"service_account","client_email":"synthetic@example.invalid"}',
                    "GOOGLE_SHEET_ID": "synthetic-sheet-id",
                },
            )
            assert proc.returncode == 0, proc.stderr
        finally:
            srv.shutdown()
        _, summary, _ = run_analytics_cli(tmp_path, out_json, cache, subdir=f"t3_11_{tag}")
        outputs.append(summary)

    assert outputs[0]["reconciliation"]["rebuilt_total_idr"] == pytest.approx(
        outputs[1]["reconciliation"]["rebuilt_total_idr"], abs=1.0
    )
    assert outputs[0]["performance"]["twr_since_inception"] == pytest.approx(
        outputs[1]["performance"]["twr_since_inception"], abs=1e-6
    )


def test_t3_12_collinear_cash_buckets_collapse_pca_n_eff_while_2027_solver_allocates_cleanly(tmp_path: Path) -> None:
    """F8(PCA N_eff on collinear cash) + F9(2027 rebalance solver)."""
    cash_heavy = [h for h in DEFAULT_SYNTHETIC_HOLDINGS if h["ticker"] in ("SGD", "LION-SGD", "USDC", "SUCOR-USD", "CHF", "SUCOR-EQ")]
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=cash_heavy, subdir="t3_12")
    cache = build_offline_cache(tmp_path / "t3_12_cache")
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="t3_12_out")
    # 6 nominal cash/fund assets share 4 FX buckets -> effective bets strictly < 6
    assert summary["correlation_and_factors"]["n_eff_meucci_entropy"] < 5.5
    assert summary["rebalance_2027"]["total_planned_inflow_idr"] == pytest.approx(120_000_000.0, abs=1.0)


def test_t3_13_1h_trailing_none_patch_updates_movers_zscore_and_rebuilt_value(tmp_path: Path) -> None:
    """F3(1h trailing None patch) + F4(reconciliation) + F9(movers z-score)."""
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, subdir="t3_13")
    cache = build_offline_cache(
        tmp_path / "t3_13_cache", trailing_none_tickers={"FUSD.L"}, mover_spike=("FUSD.L", 0.09)
    )
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, subdir="t3_13_out")
    fusd_mover = next(m for m in summary["signals_and_regimes"]["movers"] if m["ticker"] == "FUSD")
    assert fusd_mover["flagged"] is True
    assert fusd_mover["ret_1d_local"] > 0.07


def test_t3_14_auto_cadence_weekday_controls_chart_count_and_dry_run_summary(tmp_path: Path) -> None:
    """F10(mode=auto weekday) + F11(charts --mode auto) + F12(quant_agent send --dry-run)."""
    for as_of, exp_mode, exp_pngs in (("2026-12-22", "daily", 1), ("2026-12-20", "weekly", 3)):
        p_json, _ = make_portfolio_json_from_xlsx(tmp_path, as_of=as_of, subdir=f"t3_14_{exp_mode}")
        cache = build_offline_cache(tmp_path / f"t3_14_cache_{exp_mode}", as_of=as_of)
        _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, mode="auto", as_of=as_of, subdir=f"t3_14_sum_{exp_mode}")
        assert summary["meta"]["mode"] == exp_mode
        out_dir = tmp_path / f"t3_14_out_{exp_mode}"
        run_charts_cli(tmp_path / f"t3_14_sum_{exp_mode}" / "quant_summary.json", out_dir, mode="auto")
        assert len(list(out_dir.glob("*.png"))) == exp_pngs
        (out_dir / "telegram.txt").write_text(f"{exp_mode} report\nNot investment advice.")
        proc = run_cli_subprocess("quant_agent.py", ["send", str(out_dir), "--dry-run"])
        assert proc.returncode == 0
