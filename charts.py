"""Phone-readable multi-panel chart generator for quant-agent v2.

CLI:
    python charts.py --summary work/quant_summary.json --out-dir out [--mode auto|daily|weekly]

Generates:
    - Daily & Weekly: <out-dir>/chart_overview.png
    - Weekly only:    <out-dir>/chart_risk.png, <out-dir>/chart_plan.png
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")

import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.gridspec import GridSpec  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

# Okabe-Ito colorblind-safe palette
OKABE_ITO = {
    "blue": "#0072B2",
    "orange": "#E69F00",
    "green": "#009E73",
    "vermilion": "#D55E00",
    "purple": "#CC79A7",
    "sky": "#56B4E9",
    "black": "#000000",
    "grey": "#999999",
}

CCY_COLORS = {
    "USD": OKABE_ITO["blue"],
    "SGD": OKABE_ITO["green"],
    "CHF": OKABE_ITO["purple"],
    "IDR": OKABE_ITO["orange"],
}

FIGSIZE = (9.0, 10.5)
DPI = 180


def _apply_style() -> None:
    plt.rcParams.update(
        {
            "figure.facecolor": "#FFFFFF",
            "axes.facecolor": "#FFFFFF",
            "savefig.facecolor": "#FFFFFF",
            "font.size": 11.0,
            "axes.titlesize": 13.0,
            "axes.titleweight": "bold",
            "axes.labelsize": 11.0,
            "xtick.labelsize": 10.0,
            "ytick.labelsize": 10.0,
            "legend.fontsize": 9.5,
            "figure.titlesize": 14.5,
            "figure.titleweight": "bold",
            "axes.edgecolor": "#CBD5E1",
            "axes.linewidth": 0.8,
        }
    )


def _despine(ax: Any) -> None:
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)


def _safe_num(val: Any, default: float | None = None) -> float | None:
    if val is None:
        return default
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return f


def _fmt_idr_short(val: float | None) -> str:
    if val is None or not math.isfinite(val):
        return "N/A"
    sign = "-" if val < 0 else ""
    av = abs(val)
    if av >= 1e9:
        return f"{sign}Rp{av / 1e9:.2f}b"
    if av >= 1e6:
        return f"{sign}Rp{av / 1e6:.2f}m"
    if av >= 1e3:
        return f"{sign}Rp{av / 1e3:.1f}k"
    return f"{sign}Rp{av:.0f}"


def _fmt_pct(val: float | None, decimals: int = 1, signed: bool = False) -> str:
    if val is None or not math.isfinite(val):
        return "N/A"
    pct = val * 100.0
    if signed:
        return f"{pct:+.{decimals}f}%"
    return f"{pct:.{decimals}f}%"


def _resolve_mode(summary: dict[str, Any], cli_mode: str) -> str:
    if cli_mode in ("daily", "weekly"):
        return cli_mode
    meta = summary.get("meta") or {}
    raw = str(meta.get("mode") or "daily").strip().lower()
    return raw if raw in ("daily", "weekly") else "daily"


def _empty_panel_note(ax: Any, title: str, message: str) -> None:
    ax.set_title(title, loc="left", pad=8)
    ax.text(
        0.5,
        0.5,
        message,
        ha="center",
        va="center",
        transform=ax.transAxes,
        fontsize=10.5,
        color="#475569",
        bbox=dict(boxstyle="round,pad=0.5", facecolor="#F8FAFC", edgecolor="#CBD5E1"),
    )
    ax.set_xticks([])
    ax.set_yticks([])
    _despine(ax)


def plot_overview(summary: dict[str, Any], out_path: Path) -> None:
    """Generate out/chart_overview.png (Daily & Weekly)."""
    _apply_style()
    meta = summary.get("meta") or {}
    as_of = str(meta.get("as_of_wib") or "N/A")
    rec = summary.get("reconciliation") or {}
    perf = summary.get("performance") or {}
    ec = summary.get("equity_curve") or {}
    exp = summary.get("exposure") or {}
    reb = summary.get("rebalance_2027") or {}

    fig = plt.figure(figsize=FIGSIZE, dpi=DPI, constrained_layout=True)
    gs = GridSpec(4, 1, figure=fig, height_ratios=[2.0, 0.72, 2.9, 1.75])

    rebuilt_total = _safe_num(rec.get("rebuilt_total_idr"))
    twr_inc = _safe_num(perf.get("twr_since_inception"))
    subtitle_parts = []
    if rebuilt_total is not None:
        subtitle_parts.append(f"Rebuilt Value: {_fmt_idr_short(rebuilt_total)}")
    if twr_inc is not None:
        subtitle_parts.append(f"TWR (inception): {_fmt_pct(twr_inc, 2, signed=True)}")
    fig.suptitle(
        f"Portfolio Overview — {as_of} (WIB)",
        fontsize=14.5,
        fontweight="bold",
    )

    # ---- Panel 1: TWR Equity Curve + Drawdown strip ----
    ax_eq = fig.add_subplot(gs[0])
    ax_dd = fig.add_subplot(gs[1], sharex=ax_eq)

    raw_dates = ec.get("dates") or []
    raw_twr = ec.get("twr_index") or []
    raw_dd = ec.get("drawdown") or []
    bms = ec.get("benchmarks") or {}

    valid_idx = []
    parsed_dates = []
    for i, d_str in enumerate(raw_dates):
        if i >= len(raw_twr):
            break
        v = _safe_num(raw_twr[i])
        if v is None:
            continue
        try:
            dt_obj = mdates.date2num(np.datetime64(str(d_str)[:10]))
        except Exception:
            continue
        valid_idx.append(i)
        parsed_dates.append((dt_obj, v))

    eq_title = "Rebuilt TWR Equity Curve (Rebased = 100) & Drawdown"
    if subtitle_parts:
        eq_title = f"{eq_title}\n{' | '.join(subtitle_parts)}"

    if len(parsed_dates) >= 2:
        x_dates = [p[0] for p in parsed_dates]
        y_twr = [p[1] for p in parsed_dates]

        ax_eq.plot(
            x_dates,
            y_twr,
            color=OKABE_ITO["blue"],
            linewidth=2.4,
            label=f"Portfolio ({y_twr[-1]:.2f})",
            zorder=4,
        )

        bm_styles = [
            ("BM_IDR_RF", "IDR RF (5.5%)", OKABE_ITO["green"], "--", 1.6),
            ("BM_USD_CASH", "USD Cash + FX", OKABE_ITO["orange"], "-.", 1.6),
            ("BM_TARGET_BASKET", "Target Basket", OKABE_ITO["purple"], ":", 1.9),
        ]
        for bm_key, bm_label, bm_col, bm_ls, bm_lw in bm_styles:
            bm_series = bms.get(bm_key)
            if isinstance(bm_series, list) and len(bm_series) >= len(raw_dates):
                bx, by = [], []
                for pos, orig_i in enumerate(valid_idx):
                    bv = _safe_num(bm_series[orig_i])
                    if bv is not None:
                        bx.append(x_dates[pos])
                        by.append(bv)
                if len(bx) >= 2:
                    ax_eq.plot(
                        bx,
                        by,
                        color=bm_col,
                        linestyle=bm_ls,
                        linewidth=bm_lw,
                        label=f"{bm_label} ({by[-1]:.2f})",
                        zorder=3,
                    )

        ax_eq.axhline(100.0, color="#CBD5E1", linewidth=0.9, linestyle="-", zorder=1)
        ax_eq.set_title(eq_title, loc="left", pad=38)
        ax_eq.set_ylabel("Index")
        ax_eq.grid(True, axis="y", alpha=0.25, linestyle="--")
        ax_eq.legend(
            loc="lower left",
            bbox_to_anchor=(0.0, 1.01),
            borderaxespad=0.0,
            frameon=True,
            facecolor="#F8FAFC",
            edgecolor="#E2E8F0",
            framealpha=0.95,
            ncol=2,
            fontsize=8.8,
        )
        ax_eq.tick_params(labelbottom=False)
        _despine(ax_eq)

        # Drawdown strip
        dd_x, dd_y = [], []
        for pos, orig_i in enumerate(valid_idx):
            dv = _safe_num(raw_dd[orig_i]) if orig_i < len(raw_dd) else 0.0
            dd_x.append(x_dates[pos])
            dd_y.append((dv if dv is not None else 0.0) * 100.0)
        ax_dd.fill_between(dd_x, dd_y, 0.0, color=OKABE_ITO["vermilion"], alpha=0.28)
        ax_dd.plot(dd_x, dd_y, color=OKABE_ITO["vermilion"], linewidth=1.2)
        ax_dd.axhline(0.0, color="#94A3B8", linewidth=0.8)
        min_dd = min(dd_y) if dd_y else 0.0
        ax_dd.set_ylim(min(min_dd * 1.25, -0.5), 0.15)
        ax_dd.set_ylabel("DD (%)")
        ax_dd.grid(True, axis="y", alpha=0.25, linestyle="--")
        ax_dd.xaxis_date()
        locator = mdates.AutoDateLocator(minticks=4, maxticks=6)
        ax_dd.xaxis.set_major_locator(locator)
        ax_dd.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
        _despine(ax_dd)
    else:
        _empty_panel_note(ax_eq, eq_title, "Equity curve unavailable (fewer than 2 valid data points)")
        ax_dd.text(
            0.5,
            0.5,
            "Drawdown requires >= 2 equity curve points",
            ha="center",
            va="center",
            transform=ax_dd.transAxes,
            fontsize=9.5,
            color="#64748B",
        )
        ax_dd.set_xticks([])
        ax_dd.set_yticks([])
        _despine(ax_dd)

    # ---- Panel 2: Holdings by IDR Value ----
    ax_h = fig.add_subplot(gs[2])
    holdings = list(rec.get("holdings") or [])
    if holdings:
        # Sort descending by value_rebuilt_idr (fallback value_sheet_idr)
        def _h_val(h: dict[str, Any]) -> float:
            v = _safe_num(h.get("value_rebuilt_idr"))
            if v is None:
                v = _safe_num(h.get("value_sheet_idr"), 0.0)
            return float(v if v is not None else 0.0)

        holdings_sorted = sorted(holdings, key=_h_val, reverse=True)
        labels = []
        values = []
        colors = []
        ann_texts = []
        total_v = sum(max(_h_val(h), 0.0) for h in holdings_sorted) or 1.0

        for h in holdings_sorted:
            tk = str(h.get("ticker") or "?")
            is_proxy = bool(h.get("is_proxy", False))
            labels.append(f"{tk} [P]" if is_proxy else tk)
            v = max(_h_val(h), 0.0)
            values.append(v)
            ccy = str(h.get("econ_ccy") or h.get("currency") or "USD").upper()
            colors.append(CCY_COLORS.get(ccy, OKABE_ITO["sky"]))

            w = _safe_num(h.get("weight_rebuilt"))
            if w is None:
                w = v / total_v if total_v > 0 else 0.0
            gl_pct = _safe_num(h.get("gain_loss_pct"))
            if gl_pct is not None:
                ann_texts.append(f"{_fmt_idr_short(v)} ({w * 100:.1f}%, {gl_pct * 100:+.1f}%)")
            else:
                ann_texts.append(f"{_fmt_idr_short(v)} ({w * 100:.1f}%)")

        y_pos = np.arange(len(labels))
        ax_h.barh(y_pos, values, color=colors, height=0.72, edgecolor="none", zorder=3)
        ax_h.set_yticks(y_pos)
        ax_h.set_yticklabels(labels, fontsize=9.8)
        ax_h.invert_yaxis()

        x_max = max(values) if values else 1.0
        if x_max <= 0:
            x_max = 1.0
        ax_h.set_xlim(0.0, x_max * 1.42)
        for idx, (v, txt) in enumerate(zip(values, ann_texts)):
            ax_h.text(
                v + 0.015 * x_max,
                idx,
                txt,
                va="center",
                ha="left",
                fontsize=9.3,
                color="#0F172A",
            )

        ax_h.set_title("Holdings by Rebuilt IDR Value ([P] = Proxy)", loc="left", pad=8)
        ax_h.set_xlabel("Value (IDR)")
        ax_h.xaxis.set_major_formatter(
            plt.FuncFormatter(lambda x, _: _fmt_idr_short(x) if x > 0 else "0")
        )
        ax_h.grid(True, axis="x", alpha=0.25, linestyle="--", zorder=0)

        present_ccys = []
        for h in holdings_sorted:
            c = str(h.get("econ_ccy") or h.get("currency") or "USD").upper()
            if c not in present_ccys:
                present_ccys.append(c)
        legend_handles = [
            Patch(facecolor=CCY_COLORS.get(c, OKABE_ITO["sky"]), label=c)
            for c in present_ccys
        ]
        if legend_handles:
            ax_h.legend(
                handles=legend_handles,
                title="Econ Ccy",
                title_fontsize=9.0,
                fontsize=8.8,
                loc="lower right",
                frameon=True,
                facecolor="#FFFFFF",
                framealpha=0.92,
                ncol=min(4, len(legend_handles)),
            )
        _despine(ax_h)
    else:
        _empty_panel_note(ax_h, "Holdings by Rebuilt IDR Value", "No holdings data available")

    # ---- Panel 3: Economic Currency Exposure vs Target ----
    ax_c = fig.add_subplot(gs[3])
    econ_ccy = exp.get("economic_currency") or {}
    targets = reb.get("target_weights") or {}
    no_new_buys = {str(c).upper() for c in (reb.get("no_new_buys") or [])}

    preferred_order = ["USD", "SGD", "CHF", "IDR"]
    all_ccys = [c for c in preferred_order if c in econ_ccy or c in targets]
    for c in list(econ_ccy.keys()) + list(targets.keys()):
        cu = str(c).upper()
        if cu not in all_ccys:
            all_ccys.append(cu)

    if all_ccys:
        actual_pct = [(_safe_num(econ_ccy.get(c), 0.0) or 0.0) * 100.0 for c in all_ccys]
        target_pct = [(_safe_num(targets.get(c), 0.0) or 0.0) * 100.0 for c in all_ccys]
        ccy_labels = [
            f"{c} (no new buys)" if c in no_new_buys else c for c in all_ccys
        ]

        y = np.arange(len(all_ccys))
        h_bar = 0.36
        ax_c.barh(
            y - h_bar / 2,
            actual_pct,
            height=h_bar,
            color=OKABE_ITO["blue"],
            label="Actual (Economic)",
            zorder=3,
        )
        ax_c.barh(
            y + h_bar / 2,
            target_pct,
            height=h_bar,
            color=OKABE_ITO["orange"],
            label="Target",
            zorder=3,
        )
        ax_c.set_yticks(y)
        ax_c.set_yticklabels(ccy_labels, fontsize=10.0)
        ax_c.invert_yaxis()

        max_pct = max(actual_pct + target_pct + [10.0])
        ax_c.set_xlim(0.0, max_pct * 1.25)
        for idx, (ap, tp) in enumerate(zip(actual_pct, target_pct)):
            ax_c.text(
                ap + 0.015 * max_pct,
                idx - h_bar / 2,
                f"{ap:.1f}%",
                va="center",
                ha="left",
                fontsize=9.5,
                color="#0F172A",
            )
            ax_c.text(
                tp + 0.015 * max_pct,
                idx + h_bar / 2,
                f"{tp:.1f}%",
                va="center",
                ha="left",
                fontsize=9.5,
                color="#475569",
            )

        ax_c.set_title("Economic Currency Exposure vs Target", loc="left", pad=8)
        ax_c.set_xlabel("Share (%)")
        ax_c.grid(True, axis="x", alpha=0.25, linestyle="--", zorder=0)
        ax_c.legend(loc="lower right", frameon=True, facecolor="#FFFFFF", framealpha=0.92)
        _despine(ax_c)
    else:
        _empty_panel_note(
            ax_c,
            "Economic Currency Exposure vs Target",
            "No currency exposure data available",
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=DPI)
    plt.close(fig)


def plot_risk(summary: dict[str, Any], out_path: Path) -> None:
    """Generate out/chart_risk.png (Weekly only)."""
    _apply_style()
    meta = summary.get("meta") or {}
    as_of = str(meta.get("as_of_wib") or "N/A")
    risk = summary.get("risk") or {}
    caf = summary.get("correlation_and_factors") or {}

    fig = plt.figure(figsize=FIGSIZE, dpi=DPI, constrained_layout=True)
    gs = GridSpec(3, 1, figure=fig, height_ratios=[1.50, 0.42, 1.05])
    fig.suptitle(
        f"Look-Through Risk & Stress Tests — {as_of} (WIB)",
        fontsize=14.5,
        fontweight="bold",
    )

    # ---- Top Panel: Weight % vs Euler Risk Contribution %RC ----
    ax_rc = fig.add_subplot(gs[0])
    euler_raw = list(risk.get("euler_rc") or [])
    if euler_raw:
        euler_sorted = sorted(
            euler_raw,
            key=lambda x: _safe_num(x.get("pct_rc"), 0.0) or 0.0,
            reverse=True,
        )
        labels = []
        w_pct = []
        rc_pct = []
        for item in euler_sorted:
            tk = str(item.get("ticker") or "?")
            is_proxy = bool(item.get("is_proxy", False))
            labels.append(f"{tk} [proxy]" if is_proxy else tk)
            w_pct.append((_safe_num(item.get("weight"), 0.0) or 0.0) * 100.0)
            rc_pct.append((_safe_num(item.get("pct_rc"), 0.0) or 0.0) * 100.0)

        y = np.arange(len(labels))
        h_bar = 0.38
        ax_rc.barh(
            y - h_bar / 2,
            w_pct,
            height=h_bar,
            color=OKABE_ITO["sky"],
            label="Portfolio Weight %",
            zorder=3,
        )
        ax_rc.barh(
            y + h_bar / 2,
            rc_pct,
            height=h_bar,
            color=OKABE_ITO["vermilion"],
            label="Euler Risk Contrib %RC",
            zorder=3,
        )
        ax_rc.set_yticks(y)
        ax_rc.set_yticklabels(labels, fontsize=9.6)
        ax_rc.invert_yaxis()

        min_x = min(w_pct + rc_pct + [0.0])
        max_x = max(w_pct + rc_pct + [10.0])
        x_left = min_x - max(abs(min_x) * 0.2, max_x * 0.03) if min_x < 0.0 else 0.0
        ax_rc.set_xlim(x_left, max_x * 1.32)
        if min_x < 0.0:
            ax_rc.axvline(0.0, color="#94A3B8", linewidth=0.8, zorder=2)
        for idx, (wv, rcv) in enumerate(zip(w_pct, rc_pct)):
            anchor = max(wv, rcv, 0.0)
            ax_rc.text(
                anchor + 0.015 * max_x,
                idx,
                f"w {wv:.1f}% | RC {rcv:.1f}%",
                va="center",
                ha="left",
                fontsize=9.2,
                color="#0F172A",
            )

        ax_rc.set_title("Weight % vs 252d Euler Risk Contribution (%RC)", loc="left", pad=8)
        ax_rc.set_xlabel("Share (%)")
        ax_rc.grid(True, axis="x", alpha=0.25, linestyle="--", zorder=0)
        ax_rc.legend(loc="lower right", frameon=True, facecolor="#FFFFFF", framealpha=0.92)
        _despine(ax_rc)
    else:
        _empty_panel_note(
            ax_rc,
            "Portfolio Weight vs 252d Euler Risk Contribution (%RC)",
            "No Euler risk contribution data available",
        )

    # ---- Middle KPI Callout Box (Zero overlap with bars) ----
    ax_kpi = fig.add_subplot(gs[1])
    ax_kpi.axis("off")

    n_eff = _safe_num(caf.get("n_eff_meucci_entropy"))
    vol_252 = _safe_num(((risk.get("windows") or {}).get("252d") or {}).get("vol_ann_idr"))
    vc = risk.get("var_cvar") or {}
    v1d = vc.get("1d_95") or {}
    v1m = vc.get("1m_95") or {}

    var1d = _safe_num(v1d.get("var_hist_pct"))
    cvar1d = _safe_num(v1d.get("cvar_hist_pct"))
    var1m = _safe_num(v1m.get("var_hist_pct"))
    cvar1m = _safe_num(v1m.get("cvar_hist_pct"))
    var1m_idr = _safe_num(v1m.get("var_hist_idr"))
    cvar1m_idr = _safe_num(v1m.get("cvar_hist_idr"))

    kpi_line1 = (
        f"N_eff (Meucci entropy): {f'{n_eff:.2f}' if n_eff is not None else 'N/A'}"
        f"   |   252d Vol (IDR): {_fmt_pct(vol_252, 2)}"
    )
    kpi_line2 = f"1D 95% VaR / CVaR: {_fmt_pct(var1d, 2)} / {_fmt_pct(cvar1d, 2)}"
    kpi_line3 = (
        f"1M 95% VaR / CVaR: {_fmt_pct(var1m, 2)} ({_fmt_idr_short(var1m_idr)})"
        f" / {_fmt_pct(cvar1m, 2)} ({_fmt_idr_short(cvar1m_idr)})"
    )
    ax_kpi.text(
        0.5,
        0.5,
        f"{kpi_line1}\n{kpi_line2}\n{kpi_line3}",
        ha="center",
        va="center",
        transform=ax_kpi.transAxes,
        fontsize=9.6,
        color="#0F172A",
        linespacing=1.45,
        bbox=dict(boxstyle="round,pad=0.55", facecolor="#F8FAFC", edgecolor="#94A3B8", linewidth=1.0),
    )

    # ---- Bottom Panel: Tail Stress Tests ----
    ax_st = fig.add_subplot(gs[2])
    stresses = list(risk.get("stress_tests") or [])
    if stresses:
        st_labels = [str(s.get("label") or s.get("id") or "Scenario") for s in stresses]
        st_pct = [(_safe_num(s.get("impact_pct"), 0.0) or 0.0) * 100.0 for s in stresses]
        st_idr = [_safe_num(s.get("impact_idr"), 0.0) or 0.0 for s in stresses]
        st_cols = [
            OKABE_ITO["vermilion"] if p < 0 else OKABE_ITO["green"] for p in st_pct
        ]

        y = np.arange(len(st_labels))
        ax_st.barh(y, st_pct, height=0.58, color=st_cols, zorder=3)
        ax_st.axvline(0.0, color="#64748B", linewidth=1.0, zorder=2)
        ax_st.set_yticks(y)
        ax_st.set_yticklabels(st_labels, fontsize=9.8)
        ax_st.invert_yaxis()

        min_p = min(st_pct + [0.0])
        max_p = max(st_pct + [0.0])
        span = max(max_p - min_p, 1.0)
        # Ensure room on left or right for annotations
        left_pad = span * 0.45 if min_p < 0 else span * 0.12
        right_pad = span * 0.45 if max_p > 0 else span * 0.12
        ax_st.set_xlim(min_p - left_pad, max_p + right_pad)

        for idx, (pv, iv) in enumerate(zip(st_pct, st_idr)):
            txt = f"{pv:+.2f}% ({_fmt_idr_short(iv)})"
            if pv < 0:
                ax_st.text(
                    pv - 0.02 * span,
                    idx,
                    txt,
                    va="center",
                    ha="right",
                    fontsize=9.5,
                    color="#0F172A",
                )
            else:
                ax_st.text(
                    pv + 0.02 * span,
                    idx,
                    txt,
                    va="center",
                    ha="left",
                    fontsize=9.5,
                    color="#0F172A",
                )

        ax_st.set_title("Tail Stress Tests (IDR P&L Impact)", loc="left", pad=8)
        ax_st.set_xlabel("Portfolio Impact (%)")
        ax_st.grid(True, axis="x", alpha=0.25, linestyle="--", zorder=0)
        _despine(ax_st)
    else:
        _empty_panel_note(ax_st, "Tail Stress Tests (IDR P&L Impact)", "No stress test data available")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=DPI)
    plt.close(fig)


def plot_plan(summary: dict[str, Any], out_path: Path) -> None:
    """Generate out/chart_plan.png (Weekly only)."""
    _apply_style()
    meta = summary.get("meta") or {}
    as_of = str(meta.get("as_of_wib") or "N/A")
    reb = summary.get("rebalance_2027") or {}
    caf = summary.get("correlation_and_factors") or {}

    schedule = list(reb.get("monthly_schedule") or [])
    targets = reb.get("target_weights") or {}
    proj_end = reb.get("projected_end_weights") or {}
    no_new_buys = {str(c).upper() for c in (reb.get("no_new_buys") or [])}

    targets_norm = {str(k).upper(): v for k, v in targets.items()}
    proj_end_norm = {str(k).upper(): v for k, v in proj_end.items()}
    preferred_order = ["USD", "SGD", "IDR", "CHF"]
    ccy_order = list(preferred_order)
    extra_sources: list[dict[str, Any]] = [targets, proj_end]
    for m in schedule:
        alloc = m.get("allocations_idr")
        if isinstance(alloc, dict):
            extra_sources.append(alloc)
        ew = m.get("end_weights")
        if isinstance(ew, dict):
            extra_sources.append(ew)
    for src in extra_sources:
        for c in src.keys():
            cu = str(c).upper()
            if cu and cu not in ccy_order:
                ccy_order.append(cu)

    summary_items: list[str] = []
    for c in ccy_order:
        if c in proj_end_norm or c in targets_norm:
            pw = (_safe_num(proj_end_norm.get(c), 0.0) or 0.0) * 100.0
            tw = (_safe_num(targets_norm.get(c), 0.0) or 0.0) * 100.0
            tag = " (hold)" if c in no_new_buys else ""
            summary_items.append(f"{c}: {pw:.1f}% vs {tw:.0f}%{tag}")

    per_row = 3 if len(summary_items) >= 5 else 2
    summary_rows = [
        "   |   ".join(summary_items[i : i + per_row])
        for i in range(0, len(summary_items), per_row)
    ]
    summary_text = (
        "Dec 2027 Projected vs Target:\n" + "\n".join(summary_rows)
        if summary_rows
        else ""
    )
    summary_ratio = 0.22 + 0.055 * max(0, len(summary_rows) - 1) if summary_text else 0.05

    fig = plt.figure(figsize=FIGSIZE, dpi=DPI, constrained_layout=True)
    gs = GridSpec(3, 1, figure=fig, height_ratios=[1.00, summary_ratio, 1.32])
    fig.suptitle(
        f"2027 Inflow Plan & Correlation — {as_of} (WIB)",
        fontsize=14.5,
        fontweight="bold",
    )

    # ---- Top Panel: 2027 Monthly Cash-Flow Allocation Projection ----
    ax_plan = fig.add_subplot(gs[0])

    extra_palette = [OKABE_ITO["sky"], OKABE_ITO["vermilion"], OKABE_ITO["grey"], OKABE_ITO["black"]]
    ccy_color_map = dict(CCY_COLORS)
    extra_idx = 0
    for c in ccy_order:
        if c not in ccy_color_map:
            ccy_color_map[c] = extra_palette[extra_idx % len(extra_palette)]
            extra_idx += 1

    if schedule:
        months = [str(m.get("month") or "?") for m in schedule]
        x = np.arange(len(months))
        bottoms = np.zeros(len(months), dtype="float64")
        sched_allocs = [
            {str(k).upper(): v for k, v in (m.get("allocations_idr") or {}).items()}
            for m in schedule
        ]
        used_ccys = [
            c
            for c in ccy_order
            if any((_safe_num(alloc.get(c), 0.0) or 0.0) > 0.0 for alloc in sched_allocs)
        ]
        if not used_ccys:
            used_ccys = ["USD", "SGD", "IDR"]

        for ccy in used_ccys:
            vals_m = np.array(
                [(_safe_num(alloc.get(ccy), 0.0) or 0.0) / 1e6 for alloc in sched_allocs],
                dtype="float64",
            )
            ax_plan.bar(
                x,
                vals_m,
                bottom=bottoms,
                width=0.62,
                color=ccy_color_map.get(ccy, OKABE_ITO["sky"]),
                label=f"{ccy} Inflow",
                zorder=3,
            )
            bottoms += vals_m

        ax_plan.set_xticks(x)
        ax_plan.set_xticklabels(months, rotation=30, ha="right", fontsize=9.5)
        ax_plan.set_ylabel("Planned Inflow (IDR Millions)")
        max_bar = float(np.max(bottoms)) if len(bottoms) else 1.0
        ax_plan.set_ylim(0.0, max(max_bar * 1.18, 1.0))
        for xi, tot_m in enumerate(bottoms):
            if tot_m > 0:
                ax_plan.text(
                    xi,
                    tot_m + 0.02 * max(max_bar, 1.0),
                    f"{tot_m:.1f}m",
                    ha="center",
                    va="bottom",
                    fontsize=8.8,
                    color="#0F172A",
                )

        ax_plan.grid(True, axis="y", alpha=0.25, linestyle="--", zorder=0)
        ncol = min(4, max(1, len(used_ccys)))
        legend_rows = max(1, math.ceil(len(used_ccys) / ncol))
        ax_plan.legend(
            loc="lower left",
            bbox_to_anchor=(0.0, 1.01),
            borderaxespad=0.0,
            frameon=True,
            facecolor="#F8FAFC",
            edgecolor="#E2E8F0",
            framealpha=0.95,
            ncol=ncol,
            fontsize=8.8,
        )
        _despine(ax_plan)
        title_pad = 24 + (legend_rows - 1) * 16
        ax_plan.set_title("2027 Monthly Cash-Flow Allocation Projection", loc="left", pad=title_pad)
        ax_plan.set_xlabel("Model-implied under Base Plan & CHF-hold rule — not advice", fontsize=9.2, color="#475569")
    else:
        _empty_panel_note(
            ax_plan,
            "2027 Monthly Cash-Flow Allocation Projection",
            "No planned 2027 monthly inflows in schedule\n"
            "(Model-implied under Base Plan & CHF-hold rule — not advice)",
        )

    # ---- Middle Summary Callout Strip (Zero overlap with bars or value labels) ----
    ax_summary = fig.add_subplot(gs[1])
    ax_summary.axis("off")
    if summary_text:
        ax_summary.text(
            0.5,
            0.5,
            summary_text,
            ha="center",
            va="center",
            transform=ax_summary.transAxes,
            fontsize=9.1,
            color="#0F172A",
            linespacing=1.42,
            bbox=dict(boxstyle="round,pad=0.50", facecolor="#F8FAFC", edgecolor="#CBD5E1", linewidth=1.0),
        )

    # ---- Bottom Panel: 252d IDR Correlation Matrix Heatmap ----
    ax_corr = fig.add_subplot(gs[2])
    tickers = list(caf.get("tickers") or [])
    corr_raw = caf.get("corr_252d") or []

    if tickers and corr_raw and len(corr_raw) == len(tickers):
        n = len(tickers)
        mat = np.zeros((n, n), dtype="float64")
        for i in range(n):
            row = corr_raw[i] if i < len(corr_raw) else []
            for j in range(n):
                val = _safe_num(row[j] if j < len(row) else None, 0.0)
                mat[i, j] = max(-1.0, min(1.0, float(val if val is not None else 0.0)))

        im = ax_corr.imshow(mat, cmap="RdBu_r", vmin=-1.0, vmax=1.0, aspect="auto")
        cbar = fig.colorbar(im, ax=ax_corr, fraction=0.042, pad=0.03)
        cbar.ax.tick_params(labelsize=9.0)
        cbar.set_label("252d IDR Corr", fontsize=9.5)

        ax_corr.set_xticks(np.arange(n))
        ax_corr.set_yticks(np.arange(n))
        tick_fs = 8.5 if n > 12 else 9.5
        ax_corr.set_xticklabels(tickers, rotation=45, ha="right", fontsize=tick_fs)
        ax_corr.set_yticklabels(tickers, fontsize=tick_fs)

        if n <= 18:
            ann_fs = 7.2 if n >= 14 else (8.2 if n >= 10 else 9.2)
            for i in range(n):
                for j in range(n):
                    val = mat[i, j]
                    txt_col = "#FFFFFF" if abs(val) >= 0.58 else "#0F172A"
                    ax_corr.text(
                        j,
                        i,
                        f"{val:.2f}",
                        ha="center",
                        va="center",
                        fontsize=ann_fs,
                        color=txt_col,
                    )

        ax_corr.set_title("252d IDR Return Correlation Matrix", loc="left", pad=8)
    else:
        _empty_panel_note(
            ax_corr,
            "252d IDR Return Correlation Matrix",
            "Correlation matrix unavailable",
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=DPI)
    plt.close(fig)


def generate_charts(summary: dict[str, Any], out_dir: Path, mode: str = "auto") -> list[Path]:
    resolved_mode = _resolve_mode(summary, mode)
    out_dir.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []

    overview_path = out_dir / "chart_overview.png"
    plot_overview(summary, overview_path)
    created.append(overview_path)

    if resolved_mode == "weekly":
        risk_path = out_dir / "chart_risk.png"
        plan_path = out_dir / "chart_plan.png"
        plot_risk(summary, risk_path)
        plot_plan(summary, plan_path)
        created.extend([risk_path, plan_path])

    return created


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--summary", required=True, help="Path to work/quant_summary.json")
    p.add_argument("--out-dir", required=True, help="Output directory for chart PNGs")
    p.add_argument(
        "--mode",
        choices=["auto", "daily", "weekly"],
        default="auto",
        help="Chart cadence mode (auto reads summary['meta']['mode'])",
    )
    args = p.parse_args()

    summary_path = Path(args.summary)
    if not summary_path.is_file():
        print(f"Error: summary file not found: {summary_path}", file=sys.stderr)
        sys.exit(1)

    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"Error: failed to parse summary JSON {summary_path}: {exc}", file=sys.stderr)
        sys.exit(1)

    if not isinstance(summary, dict):
        print("Error: summary JSON root must be an object", file=sys.stderr)
        sys.exit(1)

    created = generate_charts(summary, Path(args.out_dir), mode=args.mode)
    print(f"Generated {len(created)} chart(s): {', '.join(str(c) for c in created)}")


if __name__ == "__main__":
    main()
