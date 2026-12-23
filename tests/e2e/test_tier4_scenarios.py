"""Tier 4 E2E Tests: Real-World Application Scenarios & Security Audit (7 scenarios).

Exercises full multi-step investor workflows and public-repository hygiene invariants.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path

import pytest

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
    run_cli_with_http_mock,
    start_mock_server,
)


def test_t4_s1_full_multi_currency_idr_investor_daily_workflow(tmp_path: Path) -> None:
    """Scenario 1: Sheets API v4 -> analytics(daily) -> charts(auto) -> Telegram mock delivery."""
    meta = build_synthetic_workbook(tmp_path / "src.xlsx", as_of="2026-12-22")
    sheets_srv, sheets_port = start_mock_server(make_sheets_http_responder(meta["sheets_api_payload"], sheets_status=200))
    work_dir = tmp_path / "work"
    out_dir = tmp_path / "out"
    work_dir.mkdir()
    out_dir.mkdir()
    try:
        p_proc = run_cli_with_http_mock(
            "fetch_sheet.py",
            [str(work_dir / "portfolio.md"), "--json", str(work_dir / "portfolio.json")],
            sheets_port,
            env_overrides={
                "GOOGLE_SERVICE_ACCOUNT_JSON": '{"type":"service_account","client_email":"synthetic@example.invalid"}',
                "GOOGLE_SHEET_ID": "synthetic-sheet-id",
            },
        )
        assert p_proc.returncode == 0, p_proc.stderr
    finally:
        sheets_srv.shutdown()

    cache = build_offline_cache(tmp_path / "cache", as_of="2026-12-22", trailing_none_tickers={"FUSD.L", "VYM"})
    _, summary, snap = run_analytics_cli(
        tmp_path, work_dir / "portfolio.json", cache, mode="daily", as_of="2026-12-22", subdir="s1_sum"
    )
    assert snap.exists()
    assert summary["reconciliation"]["tx_replay_unit_max_err"] < 1e-4
    run_charts_cli(tmp_path / "s1_sum" / "quant_summary.json", out_dir, mode="auto")
    assert sorted(p.name for p in out_dir.glob("*.png")) == ["chart_overview.png"]
    inspect_png(out_dir / "chart_overview.png")

    tg_msg = (
        f"Portfolio report - Tue, 22 Dec 2026 (WIB)\n"
        f"Value: Rp{summary['reconciliation']['rebuilt_total_idr']:,.0f}\n"
        f"Research from public data. Not investment advice."
    )
    assert len(tg_msg) <= 3500
    (out_dir / "telegram.txt").write_text(tg_msg)
    (out_dir / "report.md").write_text("# Daily Portfolio Report\nResearch from public data. Not investment advice.\n")

    tg_srv, tg_port = start_mock_server(make_telegram_http_responder())
    try:
        s_proc = run_cli_with_http_mock(
            "quant_agent.py",
            ["send", str(out_dir)],
            tg_port,
            fixed_utc_iso="2026-12-22T22:50:00Z",
            env_overrides={"TELEGRAM_BOT_TOKEN": "123:synthetic", "TELEGRAM_CHAT_ID": "10001"},
        )
        assert s_proc.returncode == 0, s_proc.stderr
    finally:
        tg_srv.shutdown()
    assert [r["path"].split("/")[-1] for r in tg_srv.recorded_requests] == ["sendMessage", "sendPhoto", "sendDocument"]


def test_t4_s2_full_weekly_quant_deep_dive_workflow(tmp_path: Path) -> None:
    """Scenario 2: Weekly deep-dive (mode=weekly, 3 PNGs generated & valid, all math invariants)."""
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, as_of="2026-12-20", subdir="s2_p")
    cache = build_offline_cache(tmp_path / "s2_cache", as_of="2026-12-20", hdv_split_and_monthly=True)
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, mode="weekly", as_of="2026-12-20", subdir="s2_sum")
    out_dir = tmp_path / "s2_out"
    run_charts_cli(tmp_path / "s2_sum" / "quant_summary.json", out_dir, mode="auto")

    pngs = sorted(p.name for p in out_dir.glob("*.png"))
    assert pngs == ["chart_overview.png", "chart_plan.png", "chart_risk.png"]
    for fn in pngs:
        info = inspect_png(out_dir / fn)
        assert info["width"] >= 1200 and info["height"] >= info["width"]

    assert (tmp_path / "s2_sum" / "analytics_summary.md").stat().st_size > 500
    assert sum(r["pct_rc"] for r in summary["risk"]["euler_rc"]) == pytest.approx(1.0, abs=1e-6)
    assert len(summary["risk"]["stress_tests"]) >= 4
    assert summary["correlation_and_factors"]["n_eff_meucci_entropy"] > 1.0
    assert summary["rebalance_2027"]["total_planned_inflow_idr"] == pytest.approx(120_000_000.0, abs=1.0)


def test_t4_s3_multi_month_2027_inflow_convergence_under_equity_drawdown(tmp_path: Path) -> None:
    """Scenario 3: -20% equity drawdown pushes CHF weight higher; 2027 inflows dilute CHF without selling."""
    shocked_h = [dict(h) for h in DEFAULT_SYNTHETIC_HOLDINGS]
    for h in shocked_h:
        if h["asset_class"] in ("Foreign ETF", "Foreign stock") and h["currency"] == "USD":
            h["price"] = float(h["price"]) * 0.80
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, holdings=shocked_h, subdir="s3_p")
    cache = build_offline_cache(tmp_path / "s3_cache", equity_drawdown_pct=0.20)
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, mode="weekly", subdir="s3_sum")

    reb = summary["rebalance_2027"]
    chf_start = summary["exposure"]["economic_currency"]["CHF"]
    chf_end = reb["projected_end_weights"]["CHF"]
    assert chf_start > 0.10
    assert chf_end < chf_start
    assert all(m["allocations_idr"]["CHF"] == pytest.approx(0.0, abs=1e-6) for m in reb["monthly_schedule"])
    # End weights move closer to 55/25/10/10 target for USD/SGD/IDR
    usd_gap_before = abs(summary["exposure"]["economic_currency"]["USD"] - 0.55)
    usd_gap_after = abs(reb["projected_end_weights"]["USD"] - 0.55)
    assert usd_gap_after < usd_gap_before


def test_t4_s4_fx_shock_and_bogus_data_spike_stress_scenario(tmp_path: Path) -> None:
    """Scenario 4: Bogus -4.2% FX spikes in PnL_History & Yahoo FX rejected while -5% FX stress is exact."""
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, inject_pnl_spikes=True, subdir="s4_p")
    cache = build_offline_cache(tmp_path / "s4_cache", include_frankfurter=False, yahoo_fx_spikes=True)
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, mode="weekly", subdir="s4_sum")

    ec = summary["equity_curve"]["portfolio_idr"]
    max_1d_drop = min((ec[i] / ec[i - 1] - 1.0) for i in range(1, len(ec)))
    assert max_1d_drop > -0.025, "Bogus FX data spikes must not create fake equity drawdowns"

    broad_fx_stress = next(s for s in summary["risk"]["stress_tests"] if s["id"] == "usdidr_minus_5_broad")
    non_idr_weight = 1.0 - summary["exposure"]["economic_currency"]["IDR"]
    assert broad_fx_stress["impact_pct"] == pytest.approx(-0.05 * non_idr_weight, abs=2e-3)


def test_t4_s5_dividend_cadence_change_and_split_continuity(tmp_path: Path) -> None:
    """Scenario 5: HDV 5:1 split + quarterly->monthly transition + VYM year-end shift."""
    p_json, _ = make_portfolio_json_from_xlsx(tmp_path, subdir="s5_p")
    cache = build_offline_cache(
        tmp_path / "s5_cache", hdv_split_and_monthly=True, vym_yearend_shift=True
    )
    _, summary, _ = run_analytics_cli(tmp_path, p_json, cache, mode="weekly", subdir="s5_sum")
    cal = {d["ticker"]: d for d in summary["carry"]["dividend_calendar"]}
    assert cal["HDV"]["cadence_k"] == 12
    assert cal["VYM"]["cadence_k"] == 4
    assert 0.01 < cal["HDV"]["ttm_yield_pct"] < 0.12
    assert cal["VYM"]["ttm_div_native"] == pytest.approx(3.50, abs=0.05)


def test_t4_s6_multi_run_ci_artifact_state_lifecycle(tmp_path: Path) -> None:
    """Scenario 6: Day 1 -> Day 2 -> Day 3 CI snapshot persistence & delta-only alerting."""
    p_d1, _ = make_portfolio_json_from_xlsx(
        tmp_path, as_of="2026-12-20", es3_price_override=5.02, usd_ibkr_blank_price=True, subdir="s6_p1"
    )
    c_d1 = build_offline_cache(tmp_path / "s6_c1", as_of="2026-12-20", es3_mkt_price=4.889)
    _, sum_d1, snap_d1 = run_analytics_cli(tmp_path, p_d1, c_d1, mode="daily", as_of="2026-12-20", subdir="s6_o1")
    assert len(sum_d1["sheet_checks"]["new_or_changed"]) >= 2

    # Day 2: minor 0.3% ES3 move -> zero new alerts
    p_d2, _ = make_portfolio_json_from_xlsx(
        tmp_path, as_of="2026-12-21", es3_price_override=5.02, usd_ibkr_blank_price=True, subdir="s6_p2"
    )
    c_d2 = build_offline_cache(tmp_path / "s6_c2", as_of="2026-12-21", es3_mkt_price=4.904)
    _, sum_d2, snap_d2 = run_analytics_cli(
        tmp_path, p_d2, c_d2, prev_snapshot=snap_d1, mode="daily", as_of="2026-12-21", subdir="s6_o2"
    )
    assert sum_d2["sheet_checks"]["new_or_changed"] == []

    # Day 3: USD-IBKR resolved, ES3 moves >2% -> ES3 re-alerts and USD-IBKR appears in resolved_ids
    p_d3, _ = make_portfolio_json_from_xlsx(
        tmp_path, as_of="2026-12-22", es3_price_override=5.02, usd_ibkr_blank_price=False, subdir="s6_p3"
    )
    c_d3 = build_offline_cache(tmp_path / "s6_c3", as_of="2026-12-22", es3_mkt_price=4.76)
    _, sum_d3, _ = run_analytics_cli(
        tmp_path, p_d3, c_d3, prev_snapshot=snap_d2, mode="daily", as_of="2026-12-22", subdir="s6_o3"
    )
    assert "ES3" in {a["holding"] for a in sum_d3["sheet_checks"]["new_or_changed"]}
    assert any("USD-IBKR" in rid for rid in sum_d3["sheet_checks"]["resolved_ids"])


def test_t4_s7_public_repo_privacy_and_secret_hygiene_audit() -> None:
    """Scenario 7: Ensure committed/candidate repo files contain zero secrets, PII, local paths, or non-synthetic fixtures."""
    secret_patterns = [
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.iam\.gserviceaccount\.com"),
        re.compile(r"[a-zA-Z0-9_.+-]+@(?:gmail|yahoo|outlook|hotmail)\.[a-z]{2,}"),
        re.compile(r"\b\d{8,12}:AA[A-Za-z0-9_-]{25,}\b"),
        re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b"),
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
        re.compile(r"docs\.google\.com/spreadsheets/d/[A-Za-z0-9_-]{25,}"),
        re.compile(r"GOOGLE_SHEET_ID\s*[:=]\s*['\"][A-Za-z0-9_-]{25,}['\"]"),
        re.compile(r"/(?:home|Users)/[a-zA-Z0-9._-]+/"),
    ]

    tracked = subprocess.check_output(["git", "ls-files"], cwd=REPO_ROOT, text=True).splitlines()
    untracked = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=REPO_ROOT, text=True
    ).splitlines()
    candidate_paths = sorted({REPO_ROOT / p for p in tracked + untracked if p.strip()})
    assert candidate_paths, "Expected candidate repository files from git ls-files"

    # Exclude local-only planning docs ignored via .git/info/exclude
    excluded_names = {"PROJECT.md", "TEST_INFRA.md", "TEST_READY.md"}
    forbidden_suffixes = {".xlsx", ".xls", ".pem", ".key", ".p12"}
    text_suffixes = {".py", ".yaml", ".yml", ".md", ".txt", ".json"}
    for fpath in candidate_paths:
        if fpath.name in excluded_names or "__pycache__" in fpath.parts or not fpath.is_file():
            continue
        assert fpath.suffix.lower() not in forbidden_suffixes, f"Forbidden binary/key file in candidate repo: {fpath}"
        assert fpath.name != ".env" and not fpath.name.startswith(".env."), f"Env file must never be committed: {fpath}"
        if fpath.suffix.lower() in text_suffixes:
            txt = fpath.read_text(errors="ignore")
            for pat in secret_patterns:
                assert not pat.search(txt), f"Sensitive pattern {pat.pattern!r} matched in {fpath}"

    gitignore_lines = {
        ln.strip() for ln in (REPO_ROOT / ".gitignore").read_text().splitlines() if ln.strip() and not ln.strip().startswith("#")
    }
    for required_ignore in (".env", "out/", "work/", ".venv/", "__pycache__/"):
        assert required_ignore in gitignore_lines, f"Missing {required_ignore!r} in .gitignore"

    # Structural AST check on canonical synthetic E2E fixtures in tests/e2e/helpers.py
    helpers_tree = ast.parse((REPO_ROOT / "tests" / "e2e" / "helpers.py").read_text(), filename="helpers.py")
    extracted: dict[str, object] = {}
    for node in helpers_tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            if node.target.id in {"DEFAULT_2027_PLAN", "DEFAULT_SYNTHETIC_HOLDINGS"}:
                extracted[node.target.id] = ast.literal_eval(node.value)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in {"DEFAULT_2027_PLAN", "DEFAULT_SYNTHETIC_HOLDINGS"}:
                extracted[node.targets[0].id] = ast.literal_eval(node.value)

    assert "DEFAULT_2027_PLAN" in extracted and "DEFAULT_SYNTHETIC_HOLDINGS" in extracted
    plan = extracted["DEFAULT_2027_PLAN"]
    assert isinstance(plan, list) and len(plan) >= 12
    for ym, inflow in plan:
        assert isinstance(ym, str) and isinstance(inflow, (int, float))
        if inflow != 0.0:
            assert inflow % 1_000_000.0 == 0.0, f"Non-zero DEFAULT_2027_PLAN inflow for {ym} must be round million: {inflow}"

    holdings = extracted["DEFAULT_SYNTHETIC_HOLDINGS"]
    assert isinstance(holdings, list) and len(holdings) == 16
    for h in holdings:
        assert isinstance(h, dict)
        assert float(h["cost_idr"]) % 1_000.0 == 0.0, f"Synthetic cost_idr for {h['ticker']} must be round thousand: {h['cost_idr']}"
        assert round(float(h["units"]), 2) == float(h["units"]), f"Synthetic units for {h['ticker']} must have <=2 decimals: {h['units']}"
