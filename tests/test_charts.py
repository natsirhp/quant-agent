"""Unit and CLI tests for charts.py (F11)."""

from __future__ import annotations

import json
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
CHARTS_PY = ROOT / "charts.py"


def _inspect_png(path: Path) -> tuple[int, int, int, int]:
    """Validate PNG signature, IHDR, IDAT presence, and return (width, height, bit_depth, color_type)."""
    data = path.read_bytes()
    assert len(data) > 10_000, f"{path.name} unexpectedly small ({len(data)} bytes)"
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"{path.name} missing PNG magic header"
    ihdr_len = struct.unpack(">I", data[8:12])[0]
    assert ihdr_len == 13
    assert data[12:16] == b"IHDR"
    width, height, bit_depth, color_type = struct.unpack(">IIBB", data[16:26])
    assert b"IDAT" in data, f"{path.name} missing IDAT chunk"
    assert b"IEND" in data, f"{path.name} missing IEND chunk"
    return width, height, bit_depth, color_type


def _synthetic_summary(mode: str = "weekly") -> dict[str, Any]:
    dates = [f"2026-11-{d:02d}" for d in range(1, 21)]
    twr = [100.0 + i * 0.15 - (0.4 if i % 5 == 0 else 0.0) for i in range(20)]
    peak = 100.0
    dd = []
    for v in twr:
        peak = max(peak, v)
        dd.append(v / peak - 1.0)

    tickers = ["ALPHA-MMF", "BETA-ETF", "GAMMA-CASH", "DELTA-BOND", "EPSILON-EQ"]
    corr = [
        [1.0, 0.25, 0.85, 0.05, 0.15],
        [0.25, 1.0, 0.20, -0.10, 0.55],
        [0.85, 0.20, 1.0, 0.00, 0.10],
        [0.05, -0.10, 0.00, 1.0, 0.20],
        [0.15, 0.55, 0.10, 0.20, 1.0],
    ]

    return {
        "schema_version": 1,
        "meta": {
            "as_of_wib": "2026-12-23",
            "mode": mode,
            "inception_date": "2026-10-30",
            "first_tx_date": "2026-08-11",
            "data_sources": {"market": "offline_cache", "fx_history": "frankfurter_ecb"},
            "warnings": [],
        },
        "reconciliation": {
            "sheet_total_idr": 100_000_000.0,
            "rebuilt_total_idr": 100_500_000.0,
            "total_delta_idr": 500_000.0,
            "price_delta_idr": 400_000.0,
            "fx_delta_idr": 100_000.0,
            "holdings": [
                {
                    "ticker": "ALPHA-MMF",
                    "currency": "USD",
                    "econ_ccy": "USD",
                    "value_rebuilt_idr": 40_000_000.0,
                    "weight_rebuilt": 0.398,
                    "gain_loss_pct": 0.025,
                    "is_proxy": False,
                },
                {
                    "ticker": "BETA-ETF",
                    "currency": "USD",
                    "econ_ccy": "USD",
                    "value_rebuilt_idr": 30_000_000.0,
                    "weight_rebuilt": 0.2985,
                    "gain_loss_pct": 0.062,
                    "is_proxy": False,
                },
                {
                    "ticker": "GAMMA-CASH",
                    "currency": "CHF",
                    "econ_ccy": "CHF",
                    "value_rebuilt_idr": 18_000_000.0,
                    "weight_rebuilt": 0.1791,
                    "is_proxy": False,
                },
                {
                    "ticker": "DELTA-BOND",
                    "currency": "IDR",
                    "econ_ccy": "IDR",
                    "value_rebuilt_idr": 12_450_000.0,
                    "weight_rebuilt": 0.1239,
                    "is_proxy": True,
                },
                {
                    "ticker": "EPSILON-EQ",
                    "currency": "SGD",
                    "econ_ccy": "SGD",
                    "value_rebuilt_idr": 50_000.0,
                    "weight_rebuilt": 0.0005,
                    "is_proxy": True,
                },
            ],
        },
        "equity_curve": {
            "dates": dates,
            "portfolio_idr": [100_000_000.0] * 20,
            "net_invested_idr": [99_000_000.0] * 20,
            "twr_index": twr,
            "drawdown": dd,
            "benchmarks": {
                "BM_IDR_RF": [100.0 + i * 0.02 for i in range(20)],
                "BM_USD_CASH": [100.0 + i * 0.08 for i in range(20)],
                "BM_TARGET_BASKET": [100.0 + i * 0.10 for i in range(20)],
            },
        },
        "performance": {
            "twr_since_inception": twr[-1] / 100.0 - 1.0,
            "twr_since_first_tx": 0.03,
            "max_drawdown": min(dd),
            "current_drawdown": dd[-1],
        },
        "risk": {
            "windows": {
                "20d": {"vol_ann_idr": 0.07},
                "60d": {"vol_ann_idr": 0.08},
                "252d": {"vol_ann_idr": 0.092},
            },
            "euler_rc": [
                {"ticker": "BETA-ETF", "weight": 0.2985, "pct_rc": 0.48, "is_proxy": False},
                {"ticker": "ALPHA-MMF", "weight": 0.3980, "pct_rc": 0.31, "is_proxy": False},
                {"ticker": "GAMMA-CASH", "weight": 0.1791, "pct_rc": 0.14, "is_proxy": False},
                {"ticker": "DELTA-BOND", "weight": 0.1239, "pct_rc": 0.06, "is_proxy": True},
                {"ticker": "EPSILON-EQ", "weight": 0.0005, "pct_rc": 0.01, "is_proxy": True},
            ],
            "var_cvar": {
                "1d_95": {"var_hist_pct": 0.009, "cvar_hist_pct": 0.013, "var_hist_idr": 904_500.0, "cvar_hist_idr": 1_306_500.0},
                "1m_95": {"var_hist_pct": 0.038, "cvar_hist_pct": 0.052, "var_hist_idr": 3_819_000.0, "cvar_hist_idr": 5_226_000.0},
            },
            "stress_tests": [
                {"id": "usdidr_minus_5_isolated", "label": "USD/IDR -5% (Isolated)", "impact_pct": -0.041, "impact_idr": -4_120_500.0},
                {"id": "usdidr_minus_5_broad", "label": "Broad FX -5%", "impact_pct": -0.044, "impact_idr": -4_422_000.0},
                {"id": "equity_crash_spy15_qqq25", "label": "Equity Crash (SPY -15% / QQQ -25%)", "impact_pct": -0.048, "impact_idr": -4_824_000.0},
                {"id": "rates_plus_50bps", "label": "Yields +50 bps", "impact_pct": -0.0034, "impact_idr": -341_700.0},
                {"id": "chf_minus_5", "label": "CHF/IDR -5%", "impact_pct": -0.0090, "impact_idr": -904_500.0},
            ],
        },
        "exposure": {
            "economic_currency": {"USD": 0.6965, "SGD": 0.0005, "CHF": 0.1791, "IDR": 0.1239},
        },
        "correlation_and_factors": {
            "tickers": tickers,
            "corr_252d": corr,
            "n_eff_meucci_entropy": 2.34,
        },
        "rebalance_2027": {
            "disclaimer": "Model-implied allocation under Base Plan & CHF-hold rule (descriptive math, not advice)",
            "no_new_buys": ["CHF"],
            "target_weights": {"USD": 0.55, "SGD": 0.25, "CHF": 0.10, "IDR": 0.10},
            "monthly_schedule": [
                {
                    "month": "2027-03",
                    "inflow_idr": 15_000_000.0,
                    "allocations_idr": {"USD": 2_000_000.0, "SGD": 13_000_000.0, "IDR": 0.0, "CHF": 0.0},
                    "end_weights": {"USD": 0.62, "SGD": 0.12, "CHF": 0.15, "IDR": 0.11},
                },
                {
                    "month": "2027-09",
                    "inflow_idr": 45_000_000.0,
                    "allocations_idr": {"USD": 15_000_000.0, "SGD": 25_000_000.0, "IDR": 5_000_000.0, "CHF": 0.0},
                    "end_weights": {"USD": 0.56, "SGD": 0.25, "CHF": 0.11, "IDR": 0.08},
                },
            ],
            "projected_end_weights": {"USD": 0.56, "SGD": 0.25, "CHF": 0.11, "IDR": 0.08},
        },
    }


def _run_charts_cli(summary_path: Path, out_dir: Path, mode: str = "auto") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHARTS_PY), "--summary", str(summary_path), "--out-dir", str(out_dir), "--mode", mode],
        capture_output=True,
        text=True,
        check=False,
    )


def test_charts_daily_mode_creates_only_overview(tmp_path: Path) -> None:
    summary_path = tmp_path / "quant_summary.json"
    out_dir = tmp_path / "out_daily"
    summary_path.write_text(json.dumps(_synthetic_summary(mode="daily")), encoding="utf-8")

    proc = _run_charts_cli(summary_path, out_dir, mode="auto")
    assert proc.returncode == 0, proc.stderr

    overview = out_dir / "chart_overview.png"
    assert overview.is_file()
    assert not (out_dir / "chart_risk.png").exists()
    assert not (out_dir / "chart_plan.png").exists()

    w, h, _, _ = _inspect_png(overview)
    assert w >= 1200 and h >= 1200
    assert h > w  # phone-readable portrait layout


def test_charts_weekly_mode_creates_all_three_pngs(tmp_path: Path) -> None:
    summary_path = tmp_path / "quant_summary.json"
    out_dir = tmp_path / "out_weekly"
    summary_path.write_text(json.dumps(_synthetic_summary(mode="weekly")), encoding="utf-8")

    proc = _run_charts_cli(summary_path, out_dir, mode="auto")
    assert proc.returncode == 0, proc.stderr

    for name in ("chart_overview.png", "chart_risk.png", "chart_plan.png"):
        p = out_dir / name
        assert p.is_file(), f"Missing expected weekly chart: {name}"
        w, h, _, _ = _inspect_png(p)
        assert (w, h) == (1620, 1890)


def test_charts_explicit_mode_overrides_summary_meta(tmp_path: Path) -> None:
    summary_path = tmp_path / "quant_summary.json"
    out_dir = tmp_path / "out_override"
    summary_path.write_text(json.dumps(_synthetic_summary(mode="weekly")), encoding="utf-8")

    proc = _run_charts_cli(summary_path, out_dir, mode="daily")
    assert proc.returncode == 0, proc.stderr
    assert (out_dir / "chart_overview.png").is_file()
    assert not (out_dir / "chart_risk.png").exists()
    assert not (out_dir / "chart_plan.png").exists()


def test_charts_graceful_edge_cases_one_holding_and_empty_series(tmp_path: Path) -> None:
    summary = {
        "schema_version": 1,
        "meta": {"as_of_wib": "2026-12-23", "mode": "weekly"},
        "reconciliation": {
            "rebuilt_total_idr": 10_000_000.0,
            "holdings": [
                {
                    "ticker": "USD-CASH",
                    "currency": "USD",
                    "econ_ccy": "USD",
                    "value_rebuilt_idr": 10_000_000.0,
                    "weight_rebuilt": 1.0,
                    "is_proxy": False,
                }
            ],
        },
        "equity_curve": {
            "dates": ["2026-12-23"],
            "twr_index": [100.0],
            "drawdown": [0.0],
            "benchmarks": {},
        },
        "performance": {"twr_since_inception": None},
        "risk": {
            "windows": {"252d": {"vol_ann_idr": 0.0}},
            "euler_rc": [{"ticker": "USD-CASH", "weight": 1.0, "pct_rc": 1.0, "is_proxy": False}],
            "var_cvar": {},
            "stress_tests": [],
        },
        "exposure": {"economic_currency": {"USD": 1.0}},
        "correlation_and_factors": {"tickers": ["USD-CASH"], "corr_252d": [[1.0]], "n_eff_meucci_entropy": 1.0},
        "rebalance_2027": {
            "no_new_buys": ["CHF"],
            "target_weights": {"USD": 1.0},
            "monthly_schedule": [],
            "projected_end_weights": {"USD": 1.0},
        },
    }
    summary_path = tmp_path / "edge_summary.json"
    out_dir = tmp_path / "out_edge"
    summary_path.write_text(json.dumps(summary), encoding="utf-8")

    proc = _run_charts_cli(summary_path, out_dir, mode="weekly")
    assert proc.returncode == 0, proc.stderr
    for name in ("chart_overview.png", "chart_risk.png", "chart_plan.png"):
        _inspect_png(out_dir / name)


def test_charts_missing_or_invalid_summary_exits_nonzero(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    out_dir = tmp_path / "out_err"
    proc = _run_charts_cli(missing, out_dir, mode="daily")
    assert proc.returncode != 0

    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    proc2 = _run_charts_cli(bad, out_dir, mode="daily")
    assert proc2.returncode != 0


def test_plot_risk_widens_xlim_left_for_negative_pct_rc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys.path.insert(0, str(ROOT))
    import charts  # noqa: E402

    captured_xlims: list[tuple[float, float]] = []
    orig_subplots = charts.plt.Figure.add_subplot

    def spy_add_subplot(self, *args, **kwargs):
        ax = orig_subplots(self, *args, **kwargs)
        if len(captured_xlims) == 0:
            orig_set_xlim = ax.set_xlim

            def record_xlim(*xargs, **xkwargs):
                res = orig_set_xlim(*xargs, **xkwargs)
                captured_xlims.append(ax.get_xlim())
                return res

            ax.set_xlim = record_xlim
        return ax

    monkeypatch.setattr(charts.plt.Figure, "add_subplot", spy_add_subplot)

    summary = _synthetic_summary(mode="weekly")
    summary["risk"]["euler_rc"][-1]["pct_rc"] = -0.005  # -0.5% e.g. SUCOR-EQ [proxy]
    out_png = tmp_path / "chart_risk_neg.png"
    charts.plot_risk(summary, out_png)

    _inspect_png(out_png)
    assert captured_xlims, "Expected ax_rc.set_xlim to be called"
    x_left, x_right = captured_xlims[0]
    assert x_left < -0.5, f"Expected left xlim < -0.5 so -0.5% bar stub is visible, got {x_left}"
    assert x_right > 48.0


def test_plot_plan_dynamically_includes_extra_currencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys.path.insert(0, str(ROOT))
    import charts  # noqa: E402

    captured_axes: list[Any] = []
    orig_add_subplot = charts.plt.Figure.add_subplot

    def spy_add_subplot(self, *args, **kwargs):
        ax = orig_add_subplot(self, *args, **kwargs)
        captured_axes.append(ax)
        return ax

    monkeypatch.setattr(charts.plt.Figure, "add_subplot", spy_add_subplot)

    summary = _synthetic_summary(mode="weekly")
    summary["rebalance_2027"]["target_weights"]["EUR"] = 0.05
    summary["rebalance_2027"]["projected_end_weights"]["EUR"] = 0.04
    summary["rebalance_2027"]["monthly_schedule"][0]["allocations_idr"]["EUR"] = 1_500_000.0
    summary["rebalance_2027"]["monthly_schedule"][1]["allocations_idr"]["EUR"] = 2_500_000.0

    out_png = tmp_path / "chart_plan_extra_ccy.png"
    charts.plot_plan(summary, out_png)

    _inspect_png(out_png)
    ax_plan = captured_axes[0]
    legend_texts = [t.get_text() for t in ax_plan.get_legend().get_texts()]
    assert "EUR Inflow" in legend_texts
    box_texts = [
        t.get_text()
        for ax in captured_axes
        for t in ax.texts
        if "Dec 2027 Projected vs Target" in t.get_text()
    ]
    assert len(box_texts) == 1
    assert "EUR: 4.0% vs 5%" in box_texts[0]


def test_plot_plan_summary_box_and_legend_never_overlap_bars_or_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys.path.insert(0, str(ROOT))
    import charts  # noqa: E402

    def _run_and_check(summary: dict[str, Any], out_png: Path, expected_substrings: list[str]) -> None:
        captured: dict[str, Any] = {}
        orig_savefig = charts.plt.Figure.savefig

        def spy_savefig(fig_self, fname, *args, **kwargs):
            fig_self.canvas.draw()
            renderer = fig_self.canvas.get_renderer()
            axes = fig_self.get_axes()
            ax_plan = axes[0]
            ax_summary = axes[1]

            bar_bboxes = [p.get_window_extent(renderer) for p in ax_plan.patches]
            label_bboxes = [t.get_window_extent(renderer) for t in ax_plan.texts]
            summary_texts = [
                t for t in ax_summary.texts if "Dec 2027 Projected vs Target" in t.get_text()
            ]
            assert len(summary_texts) == 1
            summary_txt = summary_texts[0]
            summary_patch = summary_txt.get_bbox_patch()
            summary_bbox = (
                summary_patch.get_window_extent(renderer)
                if summary_patch is not None
                else summary_txt.get_window_extent(renderer)
            )
            legend = ax_plan.get_legend()
            assert legend is not None
            legend_bbox = legend.get_window_extent(renderer)
            title_bbox = ax_plan.title.get_window_extent(renderer)

            captured["summary_text"] = summary_txt.get_text()
            captured["bar_count"] = len(bar_bboxes)
            captured["label_count"] = len(label_bboxes)
            captured["summary_overlaps_bars"] = any(summary_bbox.overlaps(b) for b in bar_bboxes)
            captured["summary_overlaps_labels"] = any(summary_bbox.overlaps(b) for b in label_bboxes)
            captured["legend_overlaps_bars"] = any(legend_bbox.overlaps(b) for b in bar_bboxes)
            captured["legend_overlaps_labels"] = any(legend_bbox.overlaps(b) for b in label_bboxes)
            captured["legend_overlaps_title"] = legend_bbox.overlaps(title_bbox)
            return orig_savefig(fig_self, fname, *args, **kwargs)

        monkeypatch.setattr(charts.plt.Figure, "savefig", spy_savefig)
        charts.plot_plan(summary, out_png)
        _inspect_png(out_png)

        assert captured["bar_count"] > 0
        assert captured["label_count"] > 0
        assert not captured["summary_overlaps_bars"]
        assert not captured["summary_overlaps_labels"]
        assert not captured["legend_overlaps_bars"]
        assert not captured["legend_overlaps_labels"]
        assert not captured["legend_overlaps_title"]
        for substr in expected_substrings:
            assert substr in captured["summary_text"]

    # Case 1: 12-month schedule with tall 2027-09 (60.0m) & 2027-12 (45.0m) bars
    live_like = _synthetic_summary(mode="weekly")
    live_like["rebalance_2027"]["projected_end_weights"] = {
        "USD": 0.52, "SGD": 0.28, "IDR": 0.12, "CHF": 0.08,
    }
    live_like["rebalance_2027"]["monthly_schedule"] = [
        {"month": f"2027-{m:02d}", "allocations_idr": {"USD": amt_usd, "SGD": amt_sgd, "IDR": amt_idr, "CHF": 0.0}}
        for m, amt_usd, amt_sgd, amt_idr in [
            (1, 0.0, 0.0, 0.0),
            (2, 0.0, 0.0, 0.0),
            (3, 4_000_000.0, 4_000_000.0, 2_000_000.0),
            (4, 1_500_000.0, 1_500_000.0, 1_000_000.0),
            (5, 1_500_000.0, 1_500_000.0, 1_000_000.0),
            (6, 1_500_000.0, 1_500_000.0, 1_000_000.0),
            (7, 1_500_000.0, 1_500_000.0, 1_000_000.0),
            (8, 1_500_000.0, 1_500_000.0, 1_000_000.0),
            (9, 24_000_000.0, 26_000_000.0, 10_000_000.0),
            (10, 1_500_000.0, 1_500_000.0, 1_000_000.0),
            (11, 1_500_000.0, 1_500_000.0, 1_000_000.0),
            (12, 18_000_000.0, 20_000_000.0, 7_000_000.0),
        ]
    ]
    _run_and_check(
        live_like,
        tmp_path / "chart_plan_live_like.png",
        ["USD: 52.0% vs 55%", "CHF: 8.0% vs 10% (hold)"],
    )

    # Case 2: 2-bar + 6-currency (USD, SGD, IDR, CHF, EUR, JPY) edge case
    edge_6ccy = _synthetic_summary(mode="weekly")
    edge_6ccy["rebalance_2027"]["target_weights"].update({"EUR": 0.05, "JPY": 0.05})
    edge_6ccy["rebalance_2027"]["projected_end_weights"] = {
        "USD": 0.50, "SGD": 0.23, "IDR": 0.10, "CHF": 0.09, "EUR": 0.04, "JPY": 0.04,
    }
    edge_6ccy["rebalance_2027"]["monthly_schedule"][0]["allocations_idr"].update({"EUR": 1_000_000.0, "JPY": 500_000.0})
    edge_6ccy["rebalance_2027"]["monthly_schedule"][1]["allocations_idr"].update({"EUR": 1_500_000.0, "JPY": 1_000_000.0})
    _run_and_check(
        edge_6ccy,
        tmp_path / "chart_plan_2bar_6ccy.png",
        ["EUR: 4.0% vs 5%", "JPY: 4.0% vs 5%", "CHF: 9.0% vs 10% (hold)"],
    )


