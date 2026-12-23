"""Deterministic quantitative analytics engine for quant-agent v2.

Consumes `work/portfolio.json`, `instruments.yaml`, market/FX feeds (live or
`--offline-cache`), and optional `prev_snapshot.json` to emit:
  - `work/quant_summary.json` (single source of truth, full precision)
  - `work/analytics_summary.md` (phone-scannable digest with [proxy] labels)
  - `work/daily_snapshot.json` (state & anomaly fingerprints for delta checks)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml
from scipy import optimize, stats

from market_data import MarketDataClient, TickerSeries

WIB_TZ = ZoneInfo("Asia/Jakarta")
DEFAULT_INCEPTION_DATE = "2026-10-30"
DISCLAIMER_2027 = (
    "Model-implied allocation under your stated Base Plan & CHF-hold constraint "
    "(descriptive math, not investment advice)"
)


def sanitize_json(obj: Any) -> Any:
    """Recursively convert NaN/Infinity/numpy scalars to strict JSON-safe Python types."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        f = float(obj)
        return f if math.isfinite(f) else None
    if isinstance(obj, dict):
        return {str(k): sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_json(v) for v in obj]
    return str(obj)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _solve_xirr(cashflows: list[tuple[dt.date, float]]) -> float | None:
    """Solve annualized XIRR via brentq over [-0.9999, 50.0] with bisection fallback."""
    if len(cashflows) < 2:
        return None
    non_zero = [(d, c) for d, c in cashflows if abs(c) > 1e-9]
    if len(non_zero) < 2:
        return None
    has_pos = any(c > 0 for _, c in non_zero)
    has_neg = any(c < 0 for _, c in non_zero)
    if not (has_pos and has_neg):
        return None

    d0 = min(d for d, _ in non_zero)
    # If all flows are on the exact same day, XIRR is undefined
    if all(d == d0 for d, _ in non_zero):
        return None

    taus = [((d - d0).days / 365.0, c) for d, c in non_zero]

    def npv(rate: float) -> float:
        base = 1.0 + rate
        if base <= 0.0:
            return float("inf")
        total = 0.0
        for t_yr, cf in taus:
            total += cf * (base ** (-t_yr))
        return total

    # Search bracketing sub-intervals across [-0.9999, 50.0]
    grid = [-0.9999, -0.99, -0.95, -0.9, -0.7, -0.5, -0.2, 0.0, 0.1, 0.5, 1.0, 3.0, 10.0, 50.0]
    for a, b in zip(grid[:-1], grid[1:]):
        try:
            fa, fb = npv(a), npv(b)
        except OverflowError:
            continue
        if math.isfinite(fa) and math.isfinite(fb):
            if abs(fa) < 1e-9:
                return float(a)
            if fa * fb <= 0:
                try:
                    return float(optimize.brentq(npv, a, b, xtol=1e-9, maxiter=200))
                except Exception:
                    # Bisection fallback
                    lo, hi = a, b
                    flo = fa
                    for _ in range(120):
                        mid = 0.5 * (lo + hi)
                        fmid = npv(mid)
                        if abs(fmid) < 1e-9 or (hi - lo) < 1e-9:
                            return float(mid)
                        if flo * fmid <= 0:
                            hi = mid
                        else:
                            lo, flo = mid, fmid
                    return float(0.5 * (lo + hi))
    return None


def _modified_dietz(cashflows_inflow_sign: list[tuple[dt.date, float]], end_date: dt.date, v_end: float) -> float | None:
    """Compute unannualized Modified Dietz return.

    cashflows_inflow_sign uses +amount for buys/openings/fees, -amount for sells/divs/interest.
    """
    if not cashflows_inflow_sign:
        return None
    d0 = min(d for d, _ in cashflows_inflow_sign)
    total_days = max((end_date - d0).days, 1)
    net_cf = sum(cf for _, cf in cashflows_inflow_sign)
    weighted_cf = 0.0
    for d, cf in cashflows_inflow_sign:
        w = (end_date - d).days / total_days
        weighted_cf += w * cf
    # Avoid zero denominator if initial flow happened on end_date
    if abs(weighted_cf) <= 1e-9:
        denom = sum(cf for _, cf in cashflows_inflow_sign if cf > 0)
    else:
        denom = weighted_cf
    if abs(denom) <= 1e-9:
        return None
    return float((v_end - net_cf) / denom)


def _wilder_rsi(prices: pd.Series, period: int = 14) -> float | None:
    s = prices.dropna().astype("float64")
    if len(s) < period + 1:
        return None
    delta = s.diff().dropna()
    gains = delta.clip(lower=0.0)
    losses = (-delta).clip(lower=0.0)
    avg_gain = float(gains.iloc[:period].mean())
    avg_loss = float(losses.iloc[:period].mean())
    for g, l in zip(gains.iloc[period:], losses.iloc[period:]):
        avg_gain = (avg_gain * (period - 1) + float(g)) / period
        avg_loss = (avg_loss * (period - 1) + float(l)) / period
    if avg_loss <= 1e-12 and avg_gain <= 1e-12:
        return 50.0
    if avg_loss <= 1e-12:
        return 100.0
    rs = avg_gain / avg_loss
    return float(100.0 - 100.0 / (1.0 + rs))


def _vol_regime_label(pct_rank_0_100: float | None) -> str:
    if pct_rank_0_100 is None:
        return "Normal"
    if pct_rank_0_100 < 25.0:
        return "Low"
    if pct_rank_0_100 <= 75.0:
        return "Normal"
    if pct_rank_0_100 <= 90.0:
        return "Elevated"
    return "Crisis"


def _waterfill_simplex(
    values: dict[str, float],
    inflow: float,
    target_weights: dict[str, float],
    no_new_buys: set[str],
) -> dict[str, float]:
    """Exact Euclidean projection onto simplex minimizing squared target weight drift."""
    ccys = list(target_weights.keys())
    alloc = {c: 0.0 for c in ccys}
    if inflow <= 0.0:
        return alloc

    buyable = [c for c in ccys if c not in no_new_buys]
    if not buyable:
        # Degenerate case: if all currencies frozen, keep 0 allocations
        return alloc

    v_new = sum(values.get(c, 0.0) for c in ccys) + inflow
    # Target shortfall d_c = w*_c * V_new - V_c
    shortfalls = [(c, target_weights[c] * v_new - values.get(c, 0.0)) for c in buyable]
    shortfalls.sort(key=lambda x: x[1], reverse=True)

    d_vals = [d for _, d in shortfalls]
    cum = 0.0
    k_star = 0
    tau_star = 0.0
    for j, d_j in enumerate(d_vals, start=1):
        cum += d_j
        tau = (cum - inflow) / j
        if d_j - tau > 0.0:
            k_star = j
            tau_star = tau

    if k_star == 0:
        # Should only happen if inflow == 0; distribute proportionally as guard
        share = inflow / len(buyable)
        for c in buyable:
            alloc[c] = share
        return alloc

    for c, d_c in shortfalls:
        alloc[c] = max(d_c - tau_star, 0.0)

    # Absorb any tiny floating-point residual on the largest positive allocation
    diff = inflow - sum(alloc[c] for c in buyable)
    if abs(diff) > 0.0:
        top_c = shortfalls[0][0]
        alloc[top_c] = max(0.0, alloc[top_c] + diff)

    return alloc


def _resolve_instrument(ticker: str, instruments_cfg: dict[str, Any], sheet_ccy: str, price_native: float | None, warnings: list[str]) -> dict[str, Any]:
    if ticker in instruments_cfg:
        return dict(instruments_cfg[ticker])
    warnings.append(f"Instrument '{ticker}' not in instruments.yaml; inferred fallback metadata")
    is_cash = price_native is not None and abs(price_native - 1.0) < 1e-9
    return {
        "yahoo": None if is_cash else ticker,
        "quote_ccy": sheet_ccy or "USD",
        "econ_ccy": sheet_ccy or "USD",
        "econ_class": "zero_cash" if is_cash else "other",
        "risk_mode": "fx_only" if is_cash else "market_total_return",
        "wht": 0.0,
        "carry_apr": 0.0,
        "is_proxy": False,
    }


def _compute_sharpe_sortino(returns: np.ndarray, rf_annual: float) -> tuple[float | None, float | None]:
    if len(returns) < 2:
        return None, None
    rf_d = (1.0 + rf_annual) ** (1.0 / 252.0) - 1.0
    excess = returns - rf_d
    std = float(np.std(excess, ddof=1))
    mean_ex = float(np.mean(excess))
    sharpe = (mean_ex / std) * math.sqrt(252.0) if std > 1e-12 else None

    downside = np.minimum(excess, 0.0)
    dd_rms = float(np.sqrt(np.mean(downside ** 2)))
    sortino = (mean_ex / dd_rms) * math.sqrt(252.0) if dd_rms > 1e-12 else None
    return sharpe, sortino


def _ols_beta(y: np.ndarray, x: np.ndarray) -> float:
    if len(y) < 3 or len(x) != len(y):
        return 0.0
    vx = float(np.var(x, ddof=1))
    if vx <= 1e-16:
        return 0.0
    cov = float(np.cov(y, x, ddof=1)[0, 1])
    return cov / vx


def _parse_stale_fingerprint(fp: str) -> tuple[float | None, float | None]:
    sheet_v = None
    mkt_v = None
    for part in fp.split("|"):
        if part.startswith("sheet="):
            try:
                sheet_v = float(part.split("=", 1)[1])
            except ValueError:
                pass
        elif part.startswith("mkt="):
            try:
                mkt_v = float(part.split("=", 1)[1])
            except ValueError:
                pass
    return sheet_v, mkt_v


def run_analytics(
    portfolio: dict[str, Any],
    instruments_raw: dict[str, Any],
    as_of_wib: dt.date,
    mode: str = "auto",
    prev_snapshot: dict[str, Any] | None = None,
    offline_cache_dir: str | Path | None = None,
    extra_warnings: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    settings = instruments_raw.get("settings") or {}
    instruments_cfg = instruments_raw.get("instruments") or {}

    if mode == "auto":
        weekly_wd = int(settings.get("weekly_deep_dive_weekday", 6))
        mode = "weekly" if as_of_wib.weekday() == weekly_wd else "daily"

    warnings: list[str] = list(portfolio.get("warnings") or [])
    if extra_warnings:
        for w in extra_warnings:
            if w and w not in warnings:
                warnings.append(w)
    client = MarketDataClient(offline_cache_dir=offline_cache_dir)

    # 1. Determine canonical dates & sort transactions chronologically
    raw_txns = list(portfolio.get("transactions") or [])
    as_of_str = as_of_wib.isoformat()
    txns = [t for t in raw_txns if t.get("date") and str(t["date"]) <= as_of_str]
    txns.sort(key=lambda t: (str(t.get("date") or "9999-99-99"), int(t.get("row") or 0)))

    first_tx_date = (
        dt.date.fromisoformat(txns[0]["date"]) if txns else as_of_wib
    )
    has_opening_on_or_after_oct30 = any(
        str(t.get("type", "")).lower() == "opening" and str(t.get("date", "")) >= DEFAULT_INCEPTION_DATE
        for t in txns
    )
    if txns and first_tx_date <= dt.date.fromisoformat(DEFAULT_INCEPTION_DATE) and has_opening_on_or_after_oct30:
        inception_date = dt.date.fromisoformat(DEFAULT_INCEPTION_DATE)
    elif has_opening_on_or_after_oct30:
        opening_dates = [
            dt.date.fromisoformat(t["date"])
            for t in txns
            if str(t.get("type", "")).lower() == "opening" and str(t.get("date", "")) >= DEFAULT_INCEPTION_DATE
        ]
        min_open = min(opening_dates)
        inception_date = min(dt.date.fromisoformat(DEFAULT_INCEPTION_DATE), min_open)
    else:
        inception_date = first_tx_date

    # 2. Fetch FX bundle & all required Yahoo series
    lookback_days = max(1120, (as_of_wib - first_tx_date).days + 60)
    fx_bundle = client.get_fx_bundle(as_of=as_of_wib, lookback_days=lookback_days)
    warnings.extend(client.warnings)

    # Daily FX lookup across all calendar days [min(first_tx_date - 7d, fx_start), as_of_wib]
    cal_start = min(first_tx_date - dt.timedelta(days=7), dt.date.fromisoformat(str(fx_bundle.rates.index[0])))
    full_cal_idx = pd.date_range(start=cal_start, end=as_of_wib, freq="D").strftime("%Y-%m-%d")
    fx_cal_df = fx_bundle.rates.reindex(sorted(set(full_cal_idx) | set(fx_bundle.rates.index))).ffill().bfill()
    fx_cal_df = fx_cal_df.reindex(full_cal_idx)
    fx_cal_df["IDR"] = 1.0

    def _clean_fx(ccy: str, d_str: str) -> float:
        c = (ccy or "IDR").upper()
        if c == "IDR":
            return 1.0
        col = f"{c}IDR"
        if col in fx_cal_df.columns:
            if d_str in fx_cal_df.index:
                return float(fx_cal_df.loc[d_str, col])
            sub = fx_cal_df.loc[fx_cal_df.index <= d_str, col]
            if not sub.empty:
                return float(sub.iloc[-1])
            return float(fx_cal_df[col].iloc[0])
        return 1.0

    holdings_raw = list(portfolio.get("holdings") or [])
    inst_meta: dict[str, dict[str, Any]] = {}
    holding_by_ticker: dict[str, dict[str, Any]] = {}
    for h in holdings_raw:
        tk = h["ticker"]
        holding_by_ticker[tk] = h
        inst_meta[tk] = _resolve_instrument(
            tk, instruments_cfg, h.get("currency", "USD"), h.get("price_native"), warnings
        )

    # Collect all Yahoo symbols needed (holdings, proxies, benchmarks, factors)
    yahoo_symbols_needed: set[str] = {"SPY", "QQQ", "^TNX", "^JKSE", "EMLC", "ES3.SI"}
    for tk, meta in inst_meta.items():
        if meta.get("yahoo"):
            yahoo_symbols_needed.add(meta["yahoo"])
        if meta.get("proxy_yahoo"):
            yahoo_symbols_needed.add(meta["proxy_yahoo"])

    # Also check benchmark weighted_proxies components
    for bm in settings.get("benchmarks") or []:
        if bm.get("type") == "weighted_proxies":
            for comp in (bm.get("components") or {}).keys():
                if comp not in {"USD_MMF", "SGD_MMF", "CHF_CASH", "ABF_PROXY"}:
                    yahoo_symbols_needed.add(comp)

    ticker_data: dict[str, TickerSeries | None] = {}
    for sym in sorted(yahoo_symbols_needed):
        ticker_data[sym] = client.get_ticker_series(sym, as_of=as_of_wib)
    # Capture any new warnings emitted during symbol fetches
    for w in client.warnings:
        if w not in warnings:
            warnings.append(w)

    # Helper to get daily spot close series on full calendar (for equity curve)
    def _cal_close_series(sym: str, fallback_px: float | None = None) -> pd.Series:
        ts = ticker_data.get(sym)
        fb_valid = (
            float(fallback_px)
            if fallback_px is not None
            and not isinstance(fallback_px, bool)
            and math.isfinite(float(fallback_px))
            and float(fallback_px) > 0.0
            else None
        )
        if ts is None or ts.close.empty:
            if fb_valid is not None:
                return pd.Series(fb_valid, index=full_cal_idx, dtype="float64")
            return pd.Series(dtype="float64")
        c_clean = ts.close.astype("float64").replace([np.inf, -np.inf], np.nan)
        c_clean = c_clean.where(c_clean > 0.0).dropna()
        if c_clean.empty:
            if fb_valid is not None:
                return pd.Series(fb_valid, index=full_cal_idx, dtype="float64")
            return pd.Series(dtype="float64")
        all_d = sorted(set(full_cal_idx) | set(c_clean.index))
        s = c_clean.reindex(all_d).ffill().bfill().reindex(full_cal_idx)
        return s.astype("float64")

    # 3. F4: Transaction replay & daily equity curve
    replay_units: dict[str, float] = {}
    replay_cost: dict[str, float] = {}
    for t in txns:
        tk = t["ticker"]
        replay_units[tk] = replay_units.get(tk, 0.0) + _safe_float(t.get("units_change"), 0.0)
        replay_cost[tk] = replay_cost.get(tk, 0.0) + _safe_float(t.get("net_invested_idr"), 0.0)

    unit_errs = []
    cost_errs = []
    for h in holdings_raw:
        tk = h["ticker"]
        if h.get("units") is not None:
            unit_errs.append(abs(replay_units.get(tk, 0.0) - float(h["units"])))
        if h.get("net_invested_idr") is not None:
            cost_errs.append(abs(replay_cost.get(tk, 0.0) - float(h["net_invested_idr"])))
    tx_replay_unit_max_err = max(unit_errs) if unit_errs else 0.0
    tx_replay_cost_max_err = max(cost_errs) if cost_errs else 0.0

    # Parse APR notes from Prices & Transactions
    sheet_apr_by_ticker: dict[str, float] = {}
    for p in portfolio.get("prices") or []:
        if p.get("parsed_apr") is not None:
            sheet_apr_by_ticker[p["ticker"]] = float(p["parsed_apr"])
    for t in txns:
        # fallback only if not already in Prices
        if t["ticker"] not in sheet_apr_by_ticker and t.get("note"):
            import re

            m = re.search(
                r"(?:\bAPR\s*([0-9]+(?:\.[0-9]+)?)\s*%|\b([0-9]+(?:\.[0-9]+)?)\s*%\s*APR\b)",
                str(t["note"]),
                re.IGNORECASE,
            )
            if m:
                apr_str = m.group(1) if m.group(1) is not None else m.group(2)
                sheet_apr_by_ticker[t["ticker"]] = float(apr_str) / 100.0

    # Determine transaction-level clean IDR cash flow
    tx_clean_idr: list[float] = []
    for t in txns:
        d_str = str(t["date"])
        amt_used = _safe_float(t.get("amount_used"), 0.0)
        ccy = (t.get("currency") or "IDR").upper()
        if t.get("fx_opt_missing") or t.get("fx_used") is None or t.get("amount_idr") is None:
            fx_use = _clean_fx(ccy, d_str)
            amt_idr = amt_used * fx_use
        else:
            amt_idr = float(t["amount_idr"])
        tx_clean_idr.append(amt_idr)

    # Build local daily price paths on [first_tx_date, as_of_wib] for each holding
    curve_dates = pd.date_range(start=first_tx_date, end=as_of_wib, freq="D").strftime("%Y-%m-%d")
    holding_daily_px_local: dict[str, pd.Series] = {}

    # Track earliest tx date & NAV per ticker for unlisted funds
    first_tx_nav: dict[str, tuple[str, float]] = {}
    for t in txns:
        tk = t["ticker"]
        if tk not in first_tx_nav and _safe_float(t.get("units_change"), 0.0) > 0:
            p_nat = t.get("price_native")
            if p_nat is not None and float(p_nat) > 0:
                first_tx_nav[tk] = (str(t["date"]), float(p_nat))
            elif _safe_float(t.get("amount_used"), 0.0) > 0 and _safe_float(t.get("units"), 0.0) > 0:
                first_tx_nav[tk] = (str(t["date"]), float(t["amount_used"]) / float(t["units"]))

    for h in holdings_raw:
        tk = h["ticker"]
        meta = inst_meta[tk]
        rmode = meta.get("risk_mode", "market_total_return")
        sheet_px = float(h["price_native"]) if h.get("price_native") is not None else None
        sheet_ccy = (h.get("currency") or "IDR").upper()
        quote_ccy = (meta.get("quote_ccy") or sheet_ccy).upper()
        fallback_quote_px = sheet_px
        if fallback_quote_px is not None and sheet_ccy == "IDR" and quote_ccy != "IDR":
            fx_q = _clean_fx(quote_ccy, as_of_str)
            if fx_q > 0:
                fallback_quote_px = fallback_quote_px / fx_q

        if rmode in {"market_total_return", "crypto_usd"} and meta.get("yahoo"):
            sym = meta["yahoo"]
            s_cal = _cal_close_series(sym, fallback_px=fallback_quote_px)
            if s_cal.empty:
                s_cal = pd.Series(
                    fallback_quote_px if fallback_quote_px is not None else 1.0,
                    index=full_cal_idx,
                    dtype="float64",
                )
            holding_daily_px_local[tk] = s_cal.reindex(curve_dates).ffill().bfill()
        elif rmode == "fx_only" or (rmode == "constant_yield_fx" and tk == "USDC"):
            holding_daily_px_local[tk] = pd.Series(1.0, index=curve_dates, dtype="float64")
        elif rmode == "constant_yield_fx":
            # Unlisted MMF: log-NAV interpolation between first_tx_nav and sheet_px (no look-ahead)
            p_end = sheet_px if sheet_px is not None and sheet_px > 0 else 1.0
            if tk in first_tx_nav and first_tx_nav[tk][0] < as_of_str:
                d0_s, p0 = first_tx_nav[tk]
                d0_dt = dt.date.fromisoformat(d0_s)
                span = max((as_of_wib - d0_dt).days, 1)
                vals = {}
                for ds in curve_dates:
                    d_dt = dt.date.fromisoformat(ds)
                    if d_dt <= d0_dt:
                        vals[ds] = p0
                    else:
                        frac = min(1.0, (d_dt - d0_dt).days / span)
                        vals[ds] = math.exp(math.log(p0) * (1.0 - frac) + math.log(p_end) * frac)
                holding_daily_px_local[tk] = pd.Series(vals, dtype="float64")
            else:
                holding_daily_px_local[tk] = pd.Series(p_end, index=curve_dates, dtype="float64")
        elif rmode in {"proxy_ticker", "synthetic_bond"}:
            p_end = sheet_px if sheet_px is not None and sheet_px > 0 else 1.0
            proxy_sym = meta.get("proxy_yahoo")
            proxy_cal = _cal_close_series(proxy_sym) if proxy_sym else pd.Series(dtype="float64")
            if not proxy_cal.empty and meta.get("quote_ccy", "IDR") == "IDR" and proxy_sym:
                # Convert USD proxy (e.g. EMLC) to IDR if proxy ticker is quoted in USD
                proxy_meta = ticker_data.get(proxy_sym)
                if proxy_meta and (proxy_meta.currency or "").upper() == "USD":
                    proxy_cal = proxy_cal * fx_cal_df["USDIDR"]

            if not proxy_cal.empty and tk in first_tx_nav and first_tx_nav[tk][0] < as_of_str:
                d0_s, p0 = first_tx_nav[tk]
                d0_dt = dt.date.fromisoformat(d0_s)
                px_p0 = float(proxy_cal.loc[d0_s]) if d0_s in proxy_cal.index else float(proxy_cal.iloc[0])
                px_pend = float(proxy_cal.loc[as_of_str]) if as_of_str in proxy_cal.index else float(proxy_cal.iloc[-1])
                r0 = p0 / px_p0 if px_p0 > 0 else 1.0
                r1 = p_end / px_pend if px_pend > 0 else 1.0
                span = max((as_of_wib - d0_dt).days, 1)
                vals = {}
                for ds in curve_dates:
                    d_dt = dt.date.fromisoformat(ds)
                    px_pt = float(proxy_cal.loc[ds]) if ds in proxy_cal.index else px_pend
                    if d_dt <= d0_dt:
                        vals[ds] = px_pt * r0
                    else:
                        frac = min(1.0, (d_dt - d0_dt).days / span)
                        vals[ds] = px_pt * (r0 * (1.0 - frac) + r1 * frac)
                holding_daily_px_local[tk] = pd.Series(vals, dtype="float64")
            elif tk in first_tx_nav and first_tx_nav[tk][0] < as_of_str:
                d0_s, p0 = first_tx_nav[tk]
                d0_dt = dt.date.fromisoformat(d0_s)
                span = max((as_of_wib - d0_dt).days, 1)
                vals = {}
                for ds in curve_dates:
                    d_dt = dt.date.fromisoformat(ds)
                    frac = max(0.0, min(1.0, (d_dt - d0_dt).days / span))
                    vals[ds] = p0 * ((p_end / p0) ** frac)
                holding_daily_px_local[tk] = pd.Series(vals, dtype="float64")
            else:
                holding_daily_px_local[tk] = pd.Series(p_end, index=curve_dates, dtype="float64")
        else:
            p_end = sheet_px if sheet_px is not None and sheet_px > 0 else 1.0
            holding_daily_px_local[tk] = pd.Series(p_end, index=curve_dates, dtype="float64")

    # Build daily portfolio value & net_invested from first_tx_date to as_of_wib
    tx_by_date: dict[str, list[tuple[dict[str, Any], float]]] = {}
    for t, c_idr in zip(txns, tx_clean_idr):
        tx_by_date.setdefault(str(t["date"]), []).append((t, c_idr))

    cum_units: dict[str, float] = {}
    cum_net_inv = 0.0
    daily_val_idr: list[float] = []
    daily_net_inv_idr: list[float] = []
    daily_cf_idr: list[float] = []  # external buy/opening/sell cash flows (using mkt value for Opening)
    daily_div_idr: list[float] = []

    for ds in curve_dates:
        cf_day = 0.0
        div_day = 0.0
        for t, c_idr in tx_by_date.get(ds, []):
            tk = t["ticker"]
            u_chg = _safe_float(t.get("units_change"), 0.0)
            cum_units[tk] = cum_units.get(tk, 0.0) + u_chg
            cum_net_inv += _safe_float(t.get("net_invested_idr"), 0.0)

            ttype = str(t.get("type", "")).strip().lower()
            if ttype == "opening":
                # Value Opening lots at day-ds rebuilt market value for TWR so pre-tracking gains
                # do not create a spurious 1-day jump on Opening date.
                if tk in holding_daily_px_local and tk in inst_meta:
                    q_ccy = inst_meta[tk].get("quote_ccy", t.get("currency", "IDR"))
                    px_loc = float(holding_daily_px_local[tk].loc[ds])
                    cf_day += u_chg * px_loc * _clean_fx(q_ccy, ds)
                else:
                    cf_day += abs(c_idr)
            elif ttype in {"buy", "fee"}:
                cf_day += abs(c_idr)
            elif ttype == "sell":
                cf_day -= abs(c_idr)
            elif ttype in {"dividend", "interest"}:
                div_day += abs(c_idr)

        val_day = 0.0
        for tk, u in cum_units.items():
            if abs(u) <= 1e-12:
                continue
            if tk in holding_daily_px_local and tk in inst_meta:
                q_ccy = inst_meta[tk].get("quote_ccy", "IDR")
                px_loc = float(holding_daily_px_local[tk].loc[ds])
                val_day += u * px_loc * _clean_fx(q_ccy, ds)
            elif tk in holding_by_ticker:
                val_day += _safe_float(holding_by_ticker[tk].get("value_idr"), 0.0)

        daily_val_idr.append(val_day)
        daily_net_inv_idr.append(cum_net_inv)
        daily_cf_idr.append(cf_day)
        daily_div_idr.append(div_day)

    # Link TWR from first_tx_date AND from inception_date
    def _link_twr(start_idx: int) -> tuple[list[float], list[float], list[float]]:
        idx_series = [100.0]
        rets = [0.0]
        dd = [0.0]
        peak = 100.0
        for i in range(start_idx + 1, len(curve_dates)):
            v_prev = daily_val_idr[i - 1]
            v_curr = daily_val_idr[i]
            cf = daily_cf_idr[i]
            div = daily_div_idr[i]
            if v_prev > 1e-6:
                r = (v_curr + div - cf) / v_prev - 1.0
            else:
                r = 0.0
            new_idx = idx_series[-1] * (1.0 + r)
            peak = max(peak, new_idx)
            idx_series.append(new_idx)
            rets.append(r)
            dd.append(new_idx / peak - 1.0)
        return idx_series, rets, dd

    twr_full_idx, _, _ = _link_twr(0)
    twr_since_first_tx = twr_full_idx[-1] / 100.0 - 1.0

    inc_str = inception_date.isoformat()
    inc_idx_pos = 0
    for idx_i, ds in enumerate(curve_dates):
        if ds >= inc_str:
            inc_idx_pos = idx_i
            break

    ec_dates = list(curve_dates[inc_idx_pos:])
    ec_port_idr = list(daily_val_idr[inc_idx_pos:])
    ec_net_inv_idr = list(daily_net_inv_idr[inc_idx_pos:])
    ec_twr_idx, ec_twr_rets, ec_dd = _link_twr(inc_idx_pos)
    twr_since_inception = ec_twr_idx[-1] / 100.0 - 1.0

    # 4. Exact Sheet Reconciliation at as_of_wib
    recon_holdings: list[dict[str, Any]] = []
    rebuilt_total_idr = 0.0
    sheet_total_idr = 0.0
    total_price_delta_idr = 0.0
    total_fx_delta_idr = 0.0

    for h in holdings_raw:
        tk = h["ticker"]
        meta = inst_meta[tk]
        units = _safe_float(h.get("units"), 0.0)
        sheet_ccy = (h.get("currency") or "IDR").upper()
        quote_ccy = (meta.get("quote_ccy") or sheet_ccy).upper()
        is_proxy = bool(meta.get("is_proxy", False))

        v_sheet = _safe_float(h.get("value_idr"), 0.0)
        sheet_total_idr += v_sheet

        # Determine clean market price in quote_ccy
        rmode = meta.get("risk_mode", "market_total_return")
        if rmode in {"market_total_return", "crypto_usd"} and tk in holding_daily_px_local:
            px_quote_mkt = float(holding_daily_px_local[tk].iloc[-1])
        elif rmode in {"fx_only"} or tk == "USDC":
            px_quote_mkt = 1.0
        else:
            px_quote_mkt = (
                float(h["price_native"])
                if h.get("price_native") is not None
                else 1.0
            )

        fx_quote_clean = _clean_fx(quote_ccy, as_of_str)
        v_rebuilt = units * px_quote_mkt * fx_quote_clean
        rebuilt_total_idr += v_rebuilt

        # Express in sheet's currency convention for exact algebraic reconciliation
        if sheet_ccy == "IDR" and quote_ccy != "IDR":
            px_mkt_recon = px_quote_mkt * fx_quote_clean
            fx_clean_recon = 1.0
            fx_sheet_recon = 1.0
        else:
            px_mkt_recon = px_quote_mkt
            fx_clean_recon = fx_quote_clean
            fx_sheet_recon = _safe_float(h.get("fx"), fx_clean_recon)
            if fx_sheet_recon <= 0.0:
                fx_sheet_recon = fx_clean_recon

        if h.get("price_native") is not None:
            px_sheet_recon = float(h["price_native"])
        elif abs(units * fx_sheet_recon) > 1e-12:
            px_sheet_recon = v_sheet / (units * fx_sheet_recon)
        else:
            px_sheet_recon = px_mkt_recon

        total_delta = v_rebuilt - v_sheet
        fx_delta = units * px_mkt_recon * (fx_clean_recon - fx_sheet_recon)
        price_delta = total_delta - fx_delta

        total_price_delta_idr += price_delta
        total_fx_delta_idr += fx_delta

        recon_holdings.append(
            {
                "ticker": tk,
                "currency": sheet_ccy,
                "econ_ccy": meta.get("econ_ccy", sheet_ccy),
                "units": units,
                "value_sheet_idr": v_sheet,
                "value_rebuilt_idr": v_rebuilt,
                "weight_rebuilt": 0.0,  # populated below once total known
                "price_mkt": px_mkt_recon,
                "price_sheet": px_sheet_recon,
                "price_sheet_raw": h.get("price_native"),
                "fx_clean": fx_clean_recon,
                "fx_sheet": fx_sheet_recon,
                "price_delta_idr": price_delta,
                "fx_delta_idr": fx_delta,
                "total_delta_idr": total_delta,
                "is_proxy": is_proxy,
            }
        )

    # Prefer holdings_total.value_idr if present and finite (fallback to sum)
    ht_val = (portfolio.get("holdings_total") or {}).get("value_idr")
    if ht_val is not None and math.isfinite(float(ht_val)):
        # If minor rounding difference vs sum(holdings), absorb nothing; keep consistent sum
        if abs(float(ht_val) - sheet_total_idr) < 1.0:
            sheet_total_idr = float(ht_val)

    for rh in recon_holdings:
        rh["weight_rebuilt"] = (
            rh["value_rebuilt_idr"] / rebuilt_total_idr if rebuilt_total_idr > 0.0 else 0.0
        )

    reconciliation = {
        "sheet_total_idr": sheet_total_idr,
        "rebuilt_total_idr": rebuilt_total_idr,
        "total_delta_idr": rebuilt_total_idr - sheet_total_idr,
        "price_delta_idr": total_price_delta_idr,
        "fx_delta_idr": total_fx_delta_idr,
        "tx_replay_unit_max_err": tx_replay_unit_max_err,
        "tx_replay_cost_max_err": tx_replay_cost_max_err,
        "holdings": recon_holdings,
    }

    # 5. Benchmarks & Performance (F5)
    # Build business-day lookback return matrix R first so we have BM_TARGET_BASKET & look-through Sharpe
    b_dates = list(fx_bundle.rates.index)
    # Keep up to 520 business days ending at last bday <= as_of
    b_dates = [d for d in b_dates if d <= as_of_str][-520:]
    b_index = pd.Index(b_dates)

    # Helper to compute local business-day return series (with crypto weekend compounding!)
    def _local_bday_returns(sym: str | None) -> pd.Series:
        if sym is None or sym not in ticker_data or ticker_data[sym] is None or ticker_data[sym].adjclose.empty:
            return pd.Series(0.0, index=b_index, dtype="float64")
        adj = ticker_data[sym].adjclose.astype("float64").replace([np.inf, -np.inf], np.nan)
        adj = adj.where(adj > 0.0).dropna()
        if adj.empty:
            return pd.Series(0.0, index=b_index, dtype="float64")
        # Reindex onto union of adj dates and b_dates, ffill ONLY across missing bdays (not forward over crypto weekends!)
        # Sampling crypto at b_dates automatically compounds Sat/Sun returns into Monday's return.
        all_d = sorted(set(adj.index) | set(b_dates))
        aligned = adj.reindex(all_d).ffill().bfill().reindex(b_dates).astype("float64")
        rets = aligned.pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0)
        return rets

    fx_b = fx_bundle.rates.astype("float64").replace([np.inf, -np.inf], np.nan)
    fx_b = fx_b.where(fx_b > 0.0).reindex(b_dates).ffill().bfill()
    fx_ret_b: dict[str, pd.Series] = {
        "IDR": pd.Series(0.0, index=b_index, dtype="float64"),
        "USD": fx_b["USDIDR"].pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0),
        "SGD": fx_b["SGDIDR"].pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0),
        "CHF": fx_b["CHFIDR"].pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0),
    }

    # Build IDR total-return series on b_dates for every holding
    active_holdings = [rh for rh in recon_holdings if rh["weight_rebuilt"] > 0.0]
    if not active_holdings and recon_holdings:
        active_holdings = list(recon_holdings)

    holding_ret_local_b: dict[str, pd.Series] = {}
    holding_ret_idr_b: dict[str, pd.Series] = {}
    tnx_series = ticker_data.get("^TNX")
    if tnx_series is not None and not tnx_series.close.empty:
        tnx_clean = tnx_series.close.astype("float64").replace([np.inf, -np.inf], np.nan).dropna()
        if not tnx_clean.empty:
            all_tnx = sorted(set(tnx_clean.index) | set(b_dates))
            tnx_b = tnx_clean.reindex(all_tnx).ffill().bfill().reindex(b_dates).astype("float64")
            tnx_delta_bp_b = tnx_b.diff().replace([np.inf, -np.inf], np.nan).fillna(0.0) * 100.0  # daily bp change
        else:
            tnx_delta_bp_b = pd.Series(0.0, index=b_index, dtype="float64")
    else:
        tnx_delta_bp_b = pd.Series(0.0, index=b_index, dtype="float64")

    for rh in active_holdings:
        tk = rh["ticker"]
        meta = inst_meta[tk]
        rmode = meta.get("risk_mode", "market_total_return")
        q_ccy = (meta.get("quote_ccy") or rh["currency"]).upper()
        apr_val = sheet_apr_by_ticker.get(tk, _safe_float(meta.get("carry_apr"), _safe_float(meta.get("ytm_apr"), 0.0)))

        if rmode in {"market_total_return", "crypto_usd"}:
            r_loc = _local_bday_returns(meta.get("yahoo"))
            r_fx = fx_ret_b.get(q_ccy, fx_ret_b["IDR"])
            r_idr = (1.0 + r_loc) * (1.0 + r_fx) - 1.0
        elif rmode in {"constant_yield_fx", "fx_only"}:
            r_loc = pd.Series(apr_val / 252.0, index=b_index, dtype="float64")
            r_fx = fx_ret_b.get(q_ccy, fx_ret_b["IDR"])
            r_idr = (1.0 + r_loc) * (1.0 + r_fx) - 1.0
        elif rmode == "proxy_ticker":
            proxy_sym = meta.get("proxy_yahoo") or "^JKSE"
            r_loc = _local_bday_returns(proxy_sym)
            p_ts = ticker_data.get(proxy_sym)
            p_ccy = ((p_ts.currency if p_ts else None) or "IDR").upper()
            r_fx = fx_ret_b.get(p_ccy, fx_ret_b["IDR"])
            r_idr = (1.0 + r_loc) * (1.0 + r_fx) - 1.0
        elif rmode == "synthetic_bond":
            proxy_sym = meta.get("proxy_yahoo") or "EMLC"
            p_ts = ticker_data.get(proxy_sym)
            if p_ts is not None and not p_ts.adjclose.empty:
                r_proxy = _local_bday_returns(proxy_sym)
                p_ccy = (p_ts.currency or "USD").upper()
                r_fx = fx_ret_b.get(p_ccy, fx_ret_b["IDR"])
                r_loc = (1.0 + r_proxy) * (1.0 + r_fx) - 1.0
            else:
                dur = _safe_float(meta.get("duration_years"), 5.5)
                conv = _safe_float(meta.get("convexity"), 40.0)
                dy = tnx_delta_bp_b / 10000.0
                r_loc = apr_val / 252.0 - dur * dy + 0.5 * conv * (dy ** 2)
            r_idr = r_loc
        else:
            r_loc = pd.Series(0.0, index=b_index, dtype="float64")
            r_fx = fx_ret_b.get(q_ccy, fx_ret_b["IDR"])
            r_idr = (1.0 + r_loc) * (1.0 + r_fx) - 1.0

        holding_ret_local_b[tk] = r_loc
        holding_ret_idr_b[tk] = r_idr

    # Benchmarks over equity_curve [inception_date, as_of_wib]
    rf_idr = _safe_float(settings.get("risk_free_rate_idr"), 0.055)
    rf_usd = _safe_float(settings.get("risk_free_rate_usd"), 0.040)

    def _compute_benchmark_curve(bm_cfg: dict[str, Any]) -> list[float]:
        bm_type = bm_cfg.get("type")
        if bm_type == "constant_rate":
            rate = _safe_float(bm_cfg.get("rate_annual"), rf_idr)
            d0 = dt.date.fromisoformat(ec_dates[0])
            return [
                100.0 * ((1.0 + rate) ** ((dt.date.fromisoformat(d) - d0).days / 365.0))
                for d in ec_dates
            ]
        if bm_type == "fx_plus_rate":
            rate = _safe_float(bm_cfg.get("rate_annual"), rf_usd)
            ccy = (bm_cfg.get("fx_ccy") or "USD").upper()
            d0 = dt.date.fromisoformat(ec_dates[0])
            fx0 = _clean_fx(ccy, ec_dates[0])
            return [
                100.0 * (_clean_fx(ccy, d) / fx0) * ((1.0 + rate) ** ((dt.date.fromisoformat(d) - d0).days / 365.0))
                for d in ec_dates
            ]
        if bm_type == "weighted_proxies":
            comps = bm_cfg.get("components") or {}
            # Build daily calendar index series for each component rebased to 1.0 at ec_dates[0]
            comp_curves: dict[str, list[float]] = {}
            d0 = dt.date.fromisoformat(ec_dates[0])
            for comp_name in comps:
                if comp_name == "USD_MMF":
                    apr = _safe_float((instruments_cfg.get("SUCOR-USD") or {}).get("carry_apr"), 0.045)
                    fx0 = _clean_fx("USD", ec_dates[0])
                    comp_curves[comp_name] = [
                        (_clean_fx("USD", d) / fx0) * ((1.0 + apr) ** ((dt.date.fromisoformat(d) - d0).days / 365.0))
                        for d in ec_dates
                    ]
                elif comp_name == "SGD_MMF":
                    apr = _safe_float((instruments_cfg.get("LION-SGD") or {}).get("carry_apr"), 0.028)
                    fx0 = _clean_fx("SGD", ec_dates[0])
                    comp_curves[comp_name] = [
                        (_clean_fx("SGD", d) / fx0) * ((1.0 + apr) ** ((dt.date.fromisoformat(d) - d0).days / 365.0))
                        for d in ec_dates
                    ]
                elif comp_name == "CHF_CASH":
                    fx0 = _clean_fx("CHF", ec_dates[0])
                    comp_curves[comp_name] = [_clean_fx("CHF", d) / fx0 for d in ec_dates]
                elif comp_name == "ABF_PROXY":
                    abf_cfg = instruments_cfg.get("ABF-IBIF") or {}
                    p_sym = abf_cfg.get("proxy_yahoo") or "EMLC"
                    ts = ticker_data.get(p_sym)
                    adj_clean = (
                        ts.adjclose.astype("float64").replace([np.inf, -np.inf], np.nan)
                        if ts is not None and not ts.adjclose.empty
                        else pd.Series(dtype="float64")
                    )
                    adj_clean = adj_clean.where(adj_clean > 0.0).dropna()
                    if not adj_clean.empty:
                        all_d = sorted(set(ec_dates) | set(adj_clean.index))
                        s = adj_clean.reindex(all_d).ffill().bfill().reindex(ec_dates).astype("float64")
                        p_ccy = (ts.currency or "USD").upper()
                        fx_s = pd.Series([_clean_fx(p_ccy, d) for d in ec_dates], index=ec_dates)
                        idr_s = s * fx_s
                        base_v = float(idr_s.iloc[0])
                        if math.isfinite(base_v) and base_v > 0.0:
                            comp_curves[comp_name] = (idr_s / base_v).tolist()
                        else:
                            ytm = _safe_float(abf_cfg.get("ytm_apr"), 0.072)
                            comp_curves[comp_name] = [
                                (1.0 + ytm) ** ((dt.date.fromisoformat(d) - d0).days / 365.0)
                                for d in ec_dates
                            ]
                    else:
                        ytm = _safe_float(abf_cfg.get("ytm_apr"), 0.072)
                        comp_curves[comp_name] = [
                            (1.0 + ytm) ** ((dt.date.fromisoformat(d) - d0).days / 365.0)
                            for d in ec_dates
                        ]
                else:
                    # Yahoo symbol (e.g. SPY, ES3.SI, ^JKSE)
                    ts = ticker_data.get(comp_name)
                    adj_clean = (
                        ts.adjclose.astype("float64").replace([np.inf, -np.inf], np.nan)
                        if ts is not None and not ts.adjclose.empty
                        else pd.Series(dtype="float64")
                    )
                    adj_clean = adj_clean.where(adj_clean > 0.0).dropna()
                    if not adj_clean.empty:
                        all_d = sorted(set(ec_dates) | set(adj_clean.index))
                        s = adj_clean.reindex(all_d).ffill().bfill().reindex(ec_dates).astype("float64")
                        p_ccy = (ts.currency or "USD").upper()
                        if comp_name.endswith(".SI"):
                            p_ccy = ts.currency or "SGD"
                        elif comp_name == "^JKSE":
                            p_ccy = ts.currency or "IDR"
                        fx_s = pd.Series([_clean_fx(p_ccy, d) for d in ec_dates], index=ec_dates)
                        idr_s = s * fx_s
                        base_v = float(idr_s.iloc[0])
                        if math.isfinite(base_v) and base_v > 0.0:
                            comp_curves[comp_name] = (idr_s / base_v).tolist()
                        else:
                            comp_curves[comp_name] = [1.0] * len(ec_dates)
                    else:
                        comp_curves[comp_name] = [1.0] * len(ec_dates)

            # Daily weighted return chain (rebalanced daily to target weights)
            total_w = sum(_safe_float(w) for w in comps.values()) or 1.0
            norm_w = {k: _safe_float(w) / total_w for k, w in comps.items()}
            bm_vals = [100.0]
            for i in range(1, len(ec_dates)):
                r_day = 0.0
                for cname, w in norm_w.items():
                    prev_v = comp_curves[cname][i - 1]
                    curr_v = comp_curves[cname][i]
                    if prev_v > 0:
                        r_day += w * (curr_v / prev_v - 1.0)
                bm_vals.append(bm_vals[-1] * (1.0 + r_day))
            return bm_vals
        return [100.0] * len(ec_dates)

    benchmarks_cfg = settings.get("benchmarks") or [
        {"id": "BM_IDR_RF", "type": "constant_rate", "rate_annual": rf_idr},
        {"id": "BM_USD_CASH", "type": "fx_plus_rate", "fx_ccy": "USD", "rate_annual": rf_usd},
        {"id": "BM_TARGET_BASKET", "type": "weighted_proxies", "components": {}},
    ]
    benchmarks_curves: dict[str, list[float]] = {}
    benchmark_returns: dict[str, float] = {}
    for bm in benchmarks_cfg:
        bid = bm["id"]
        curve = _compute_benchmark_curve(bm)
        benchmarks_curves[bid] = curve
        benchmark_returns[bid] = curve[-1] / 100.0 - 1.0 if curve else 0.0

    # XIRR & Modified Dietz (IDR & USD)
    cfs_idr: list[tuple[dt.date, float]] = []
    cfs_usd: list[tuple[dt.date, float]] = []
    dietz_idr: list[tuple[dt.date, float]] = []
    dietz_usd: list[tuple[dt.date, float]] = []
    for t, c_idr in zip(txns, tx_clean_idr):
        d_dt = dt.date.fromisoformat(str(t["date"]))
        ttype = str(t.get("type", "")).strip().lower()
        usdidr_d = _clean_fx("USD", str(t["date"]))
        c_usd = c_idr / usdidr_d if usdidr_d > 0 else 0.0
        if ttype in {"opening", "buy", "fee"}:
            cfs_idr.append((d_dt, -abs(c_idr)))
            cfs_usd.append((d_dt, -abs(c_usd)))
            dietz_idr.append((d_dt, abs(c_idr)))
            dietz_usd.append((d_dt, abs(c_usd)))
        elif ttype in {"sell", "dividend", "interest"}:
            cfs_idr.append((d_dt, abs(c_idr)))
            cfs_usd.append((d_dt, abs(c_usd)))
            dietz_idr.append((d_dt, -abs(c_idr)))
            dietz_usd.append((d_dt, -abs(c_usd)))

    cfs_idr.append((as_of_wib, rebuilt_total_idr))
    usdidr_T = _clean_fx("USD", as_of_str)
    rebuilt_total_usd = rebuilt_total_idr / usdidr_T if usdidr_T > 0 else 0.0
    cfs_usd.append((as_of_wib, rebuilt_total_usd))

    xirr_idr = _solve_xirr(cfs_idr)
    xirr_usd = _solve_xirr(cfs_usd)
    mod_dietz_idr = _modified_dietz(dietz_idr, as_of_wib, rebuilt_total_idr)
    mod_dietz_usd = _modified_dietz(dietz_usd, as_of_wib, rebuilt_total_usd)

    days_since_first = (as_of_wib - first_tx_date).days
    days_since_inc = (as_of_wib - inception_date).days
    short_history_caveat = (
        "[<90d sample: annualized XIRR volatile]"
        if min(days_since_first, days_since_inc) < 90 or days_since_inc < 90
        else None
    )

    # Realized Sharpe/Sortino on business days within [inception_date, as_of_wib]
    b_ec_rets = [
        r for d, r in zip(ec_dates[1:], ec_twr_rets[1:]) if dt.date.fromisoformat(d).weekday() < 5
    ]
    sharpe_realized, sortino_realized = _compute_sharpe_sortino(np.array(b_ec_rets, dtype="float64"), rf_idr)
    max_drawdown = float(min(ec_dd)) if ec_dd else 0.0
    current_drawdown = float(ec_dd[-1]) if ec_dd else 0.0

    # 6. F6: Look-Through Risk Model, Euler RC, VaR/CVaR, Stress Tests
    tickers_active = [rh["ticker"] for rh in active_holdings]
    weights_active = np.array([rh["weight_rebuilt"] for rh in active_holdings], dtype="float64")
    if weights_active.sum() > 0:
        weights_active = weights_active / weights_active.sum()

    R_df = pd.DataFrame({tk: holding_ret_idr_b[tk] for tk in tickers_active}, index=b_index).fillna(0.0)
    R_mat = np.nan_to_num(R_df.to_numpy(dtype="float64"), nan=0.0, posinf=0.0, neginf=0.0)
    r_p_full = R_mat @ weights_active if len(tickers_active) > 0 else np.zeros(len(b_index), dtype="float64")

    r_p_252 = r_p_full[-252:] if len(r_p_full) >= 252 else r_p_full
    sharpe_lt_252, sortino_lt_252 = _compute_sharpe_sortino(r_p_252, rf_idr)

    def _psd_cov_ann(mat: np.ndarray) -> np.ndarray:
        mat = np.nan_to_num(mat, nan=0.0, posinf=0.0, neginf=0.0)
        n_assets = mat.shape[1]
        if mat.shape[0] < 2 or n_assets == 0:
            return np.zeros((n_assets, n_assets), dtype="float64")
        if n_assets == 1:
            v = float(np.var(mat[:, 0], ddof=1)) * 252.0
            return np.array([[max(v, 0.0)]], dtype="float64")
        cov = np.atleast_2d(np.cov(mat, rowvar=False, ddof=1)) * 252.0
        cov = np.nan_to_num(cov, nan=0.0, posinf=0.0, neginf=0.0)
        cov = 0.5 * (cov + cov.T)
        eigvals, eigvecs = np.linalg.eigh(cov)
        if np.min(eigvals) < 0.0:
            eigvals = np.maximum(eigvals, 1e-10)
            cov = eigvecs @ np.diag(eigvals) @ eigvecs.T
            cov = 0.5 * (cov + cov.T)
        return cov

    risk_windows: dict[str, dict[str, Any]] = {}
    cov_by_win: dict[int, np.ndarray] = {}
    for w_days in (20, 60, 252):
        sub_r = R_mat[-w_days:] if R_mat.shape[0] >= w_days else R_mat
        cov_w = _psd_cov_ann(sub_r)
        cov_by_win[w_days] = cov_w
        var_p = float(weights_active @ cov_w @ weights_active) if len(weights_active) > 0 else 0.0
        vol_p = math.sqrt(max(var_p, 0.0))
        rp_w = r_p_full[-w_days:] if len(r_p_full) >= w_days else r_p_full
        var_95_hist = float(-np.quantile(rp_w, 0.05)) if len(rp_w) > 0 else 0.0
        risk_windows[f"{w_days}d"] = {
            "vol_ann_idr": vol_p,
            "portfolio_var_1d_95_hist": var_95_hist,
            "sample_days": int(sub_r.shape[0]),
        }

    # Euler Weight vs Risk Contribution (252d primary)
    cov_252 = cov_by_win[252]
    sigma_p_252 = risk_windows["252d"]["vol_ann_idr"]
    euler_rc: list[dict[str, Any]] = []
    if len(tickers_active) > 0:
        if sigma_p_252 > 1e-12:
            mrc_vec = (cov_252 @ weights_active) / sigma_p_252
            rc_vec = weights_active * mrc_vec
            pct_rc_vec = rc_vec / sigma_p_252
            # Normalize tiny rounding drift
            s_pct = float(np.sum(pct_rc_vec))
            if s_pct > 0:
                pct_rc_vec = pct_rc_vec / s_pct
        else:
            mrc_vec = np.zeros_like(weights_active)
            rc_vec = np.zeros_like(weights_active)
            pct_rc_vec = weights_active.copy()

        for i, tk in enumerate(tickers_active):
            euler_rc.append(
                {
                    "ticker": tk,
                    "weight": float(weights_active[i]),
                    "mrc": float(mrc_vec[i]),
                    "rc": float(rc_vec[i]),
                    "pct_rc": float(pct_rc_vec[i]),
                    "is_proxy": bool(inst_meta[tk].get("is_proxy", False)),
                }
            )
        euler_rc.sort(key=lambda x: x["pct_rc"], reverse=True)

    # VaR & CVaR (1D & 1M = 21d, 95% & 99%, Hist & Param)
    # Use 2Y (~500d) rolling 21d compounded returns for 1M historical tail stability
    r_p_1d_sample = r_p_full[-252:] if len(r_p_full) >= 252 else r_p_full
    r_p_2y = r_p_full[-504:] if len(r_p_full) >= 504 else r_p_full
    if len(r_p_2y) >= 21:
        gross = 1.0 + r_p_2y
        rolling_21d = np.array(
            [float(np.prod(gross[i - 20 : i + 1]) - 1.0) for i in range(20, len(gross))],
            dtype="float64",
        )
    else:
        rolling_21d = r_p_1d_sample

    sigma_d = sigma_p_252 / math.sqrt(252.0)

    def _calc_var_cvar(sample: np.ndarray, horizon_days: int, conf: float) -> dict[str, float]:
        alpha = 1.0 - conf
        if len(sample) > 0:
            q = float(np.quantile(sample, alpha))
            var_h = max(0.0, -q)
            tail = sample[sample <= q]
            cvar_h = max(var_h, float(-np.mean(tail))) if len(tail) > 0 else var_h
        else:
            var_h = 0.0
            cvar_h = 0.0

        z = float(stats.norm.ppf(conf))
        phi_z = float(stats.norm.pdf(z))
        scale = math.sqrt(float(horizon_days))
        var_p = z * scale * sigma_d
        cvar_p = scale * sigma_d * (phi_z / alpha)
        return {
            "var_hist_pct": var_h,
            "var_hist_idr": var_h * rebuilt_total_idr,
            "var_param_pct": var_p,
            "var_param_idr": var_p * rebuilt_total_idr,
            "cvar_hist_pct": cvar_h,
            "cvar_hist_idr": cvar_h * rebuilt_total_idr,
            "cvar_param_pct": cvar_p,
            "cvar_param_idr": cvar_p * rebuilt_total_idr,
        }

    var_cvar = {
        "1d_95": _calc_var_cvar(r_p_1d_sample, 1, 0.95),
        "1d_99": _calc_var_cvar(r_p_1d_sample, 1, 0.99),
        "1m_95": _calc_var_cvar(rolling_21d, 21, 0.95),
        "1m_99": _calc_var_cvar(rolling_21d, 21, 0.99),
    }

    # 5 Canonical Stress Tests
    r_usdidr_252 = fx_ret_b["USD"].iloc[-252:].to_numpy(dtype="float64")
    r_sgdidr_252 = fx_ret_b["SGD"].iloc[-252:].to_numpy(dtype="float64")
    r_chfidr_252 = fx_ret_b["CHF"].iloc[-252:].to_numpy(dtype="float64")
    beta_sgd_usd = _ols_beta(r_sgdidr_252, r_usdidr_252)
    beta_chf_usd = _ols_beta(r_chfidr_252, r_usdidr_252)

    r_spy_252 = _local_bday_returns("SPY").iloc[-252:].to_numpy(dtype="float64")
    r_qqq_252 = _local_bday_returns("QQQ").iloc[-252:].to_numpy(dtype="float64")
    r_jkse_252 = _local_bday_returns("^JKSE").iloc[-252:].to_numpy(dtype="float64")
    tnx_bp_252 = tnx_delta_bp_b.iloc[-252:].to_numpy(dtype="float64")

    stress_tests: list[dict[str, Any]] = []

    def _run_stress(sid: str, label: str, shock_fn: Any, notes: str) -> None:
        imp_pct = 0.0
        for i, tk in enumerate(tickers_active):
            imp_pct += float(weights_active[i]) * float(shock_fn(tk, inst_meta[tk]))
        stress_tests.append(
            {
                "id": sid,
                "label": label,
                "impact_pct": imp_pct,
                "impact_idr": imp_pct * rebuilt_total_idr,
                "notes": notes,
            }
        )

    _run_stress(
        "usdidr_minus_5_isolated",
        "USD/IDR -5% (Isolated, FX-Beta Spillover)",
        lambda tk, m: (
            -0.05
            if m.get("econ_ccy") == "USD"
            else (
                beta_sgd_usd * (-0.05)
                if m.get("econ_ccy") == "SGD"
                else (beta_chf_usd * (-0.05) if m.get("econ_ccy") == "CHF" else 0.0)
            )
        ),
        f"USD -5%, SGD via 252d beta ({beta_sgd_usd:.2f}), CHF via 252d beta ({beta_chf_usd:.2f})",
    )
    _run_stress(
        "usdidr_minus_5_broad",
        "Broad IDR Appreciation -5% (All FX)",
        lambda tk, m: -0.05 if m.get("econ_ccy") in {"USD", "SGD", "CHF"} else 0.0,
        "Simultaneous -5% IDR appreciation vs USD, SGD, and CHF",
    )

    def _eq_crash_shock(tk: str, m: dict[str, Any]) -> float:
        eclass = m.get("econ_class", "")
        if eclass not in {"equity_us", "equity_sg", "equity_id", "crypto"}:
            return 0.0
        y_loc = holding_ret_local_b[tk].iloc[-252:].to_numpy(dtype="float64")
        if tk in {"QQQ", "META"}:
            b = 1.0 if tk == "QQQ" else _ols_beta(y_loc, r_qqq_252)
            return b * (-0.25)
        b = 1.0 if tk == "SPY" else _ols_beta(y_loc, r_spy_252)
        return b * (-0.15)

    _run_stress(
        "equity_crash_spy15_qqq25",
        "Equity Crash (SPY -15% / QQQ -25%)",
        _eq_crash_shock,
        "252d local-return OLS betas to QQQ (-25% for QQQ/META) and SPY (-15% for other equities/crypto)",
    )

    def _rates_50bp_shock(tk: str, m: dict[str, Any]) -> float:
        eclass = m.get("econ_class", "")
        if eclass == "bond_id" or m.get("duration_years") is not None:
            dur = _safe_float(m.get("duration_years"), 5.5)
            conv = _safe_float(m.get("convexity"), 40.0)
            dy = 0.005  # +50 bps
            return -dur * dy + 0.5 * conv * (dy ** 2)
        if eclass in {"equity_us", "equity_sg", "equity_id"}:
            y_loc = holding_ret_local_b[tk].iloc[-252:].to_numpy(dtype="float64")
            b_bp = _ols_beta(y_loc, tnx_bp_252)
            return b_bp * 50.0
        return 0.0

    _run_stress(
        "rates_plus_50bps",
        "Yields +50 bps (US10Y / SBN10Y)",
        _rates_50bp_shock,
        "Duration+convexity shock on ABF-IBIF [proxy] plus 252d ^TNX bp-delta betas on equities",
    )
    _run_stress(
        "chf_minus_5",
        "CHF/IDR -5%",
        lambda tk, m: -0.05 if m.get("econ_ccy") == "CHF" else 0.0,
        "Direct -5% shock to CHF exposure",
    )

    # 7. F7: Automated Dividend Calendar, Carry & Idle-Cash Drag
    dividend_calendar: list[dict[str, Any]] = []
    div_yield_by_ticker: dict[str, float] = {}
    for rh in recon_holdings:
        tk = rh["ticker"]
        meta = inst_meta[tk]
        ys = meta.get("yahoo")
        if not ys or meta.get("risk_mode") != "market_total_return":
            continue
        ts = ticker_data.get(ys)
        if ts is None or not ts.dividends:
            continue
        divs = [d for d in ts.dividends if d["date"] <= as_of_str]
        if not divs:
            continue

        if len(divs) >= 2:
            gaps = [
                (
                    dt.date.fromisoformat(divs[i]["date"])
                    - dt.date.fromisoformat(divs[i - 1]["date"])
                ).days
                for i in range(1, len(divs))
            ]
            recent_gaps = gaps[-4:]
            med_gap = float(np.median(recent_gaps))
        else:
            med_gap = 365.0

        if med_gap <= 40.0:
            cadence_k = 12
        elif med_gap <= 120.0:
            cadence_k = 4
        elif med_gap <= 220.0:
            cadence_k = 2
        else:
            cadence_k = 1

        last_ex = divs[-1]["date"]
        last_ex_dt = dt.date.fromisoformat(last_ex)
        ttm_divs = [
            d
            for d in divs[-cadence_k:]
            if (last_ex_dt - dt.date.fromisoformat(d["date"])).days <= 350
        ]
        if not ttm_divs:
            ttm_divs = divs[-1:]
        ttm_div = sum(d["amount"] for d in ttm_divs)
        px_mkt_loc = float(holding_daily_px_local[tk].iloc[-1]) if tk in holding_daily_px_local else rh["price_mkt"]
        ttm_yield = ttm_div / px_mkt_loc if px_mkt_loc > 0 else 0.0
        div_yield_by_ticker[tk] = ttm_yield

        wht = _safe_float(meta.get("wht"), 0.0)
        last_payout = float(divs[-1]["amount"])
        step_days = max(round(med_gap), 1)
        next_ex_dt = last_ex_dt + dt.timedelta(days=step_days)
        while next_ex_dt < as_of_wib:
            next_ex_dt += dt.timedelta(days=step_days)
        next_ex = next_ex_dt.isoformat()
        q_ccy = (meta.get("quote_ccy") or rh["currency"]).upper()
        fx_q = _clean_fx(q_ccy, as_of_str)
        est_net_cash_idr = rh["units"] * last_payout * (1.0 - wht) * fx_q

        dividend_calendar.append(
            {
                "ticker": tk,
                "units": rh["units"],
                "cadence_k": cadence_k,
                "median_gap_days": med_gap,
                "ttm_div_native": ttm_div,
                "ttm_yield_pct": ttm_yield,
                "wht": wht,
                "last_ex_date": last_ex,
                "last_payout_native": last_payout,
                "next_ex_date": next_ex,
                "est_net_cash_idr": est_net_cash_idr,
            }
        )

    holdings_carry: list[dict[str, Any]] = []
    port_gross_carry = 0.0
    port_net_carry = 0.0
    port_cash_div_yield = 0.0
    idle_cash_total_idr = 0.0
    fx_breakeven: list[dict[str, Any]] = []

    usd_mmf_apr = sheet_apr_by_ticker.get(
        "SUCOR-USD", _safe_float((instruments_cfg.get("SUCOR-USD") or {}).get("carry_apr"), 0.045)
    )
    sgd_mmf_apr = sheet_apr_by_ticker.get(
        "LION-SGD", _safe_float((instruments_cfg.get("LION-SGD") or {}).get("carry_apr"), 0.028)
    )

    for rh in recon_holdings:
        tk = rh["ticker"]
        meta = inst_meta[tk]
        eclass = meta.get("econ_class", "")
        wht = _safe_float(meta.get("wht"), 0.0)

        if tk in sheet_apr_by_ticker:
            gross_y = sheet_apr_by_ticker[tk]
            src = "sheet_note"
        elif tk in div_yield_by_ticker:
            gross_y = div_yield_by_ticker[tk]
            src = "market_ttm"
        elif meta.get("carry_apr") is not None:
            gross_y = float(meta["carry_apr"])
            src = "instruments_yaml"
        elif meta.get("ytm_apr") is not None:
            gross_y = float(meta["ytm_apr"])
            src = "instruments_yaml"
        else:
            gross_y = 0.0
            src = "instruments_yaml"

        net_y = gross_y * (1.0 - wht)
        is_cash_dist = bool(
            (meta.get("risk_mode") == "market_total_return" and gross_y > 0)
            or eclass == "yielding_cash"
        )
        ann_carry_idr = rh["value_rebuilt_idr"] * net_y
        port_gross_carry += rh["weight_rebuilt"] * gross_y
        port_net_carry += rh["weight_rebuilt"] * net_y
        if is_cash_dist:
            port_cash_div_yield += rh["weight_rebuilt"] * net_y

        holdings_carry.append(
            {
                "ticker": tk,
                "value_idr": rh["value_rebuilt_idr"],
                "weight": rh["weight_rebuilt"],
                "gross_yield_pct": gross_y,
                "net_yield_pct": net_y,
                "wht": wht,
                "annual_carry_idr": ann_carry_idr,
                "source": src,
                "is_cash_distribution": is_cash_dist,
            }
        )

        if eclass == "zero_cash" and rh["value_rebuilt_idr"] > 0:
            idle_cash_total_idr += rh["value_rebuilt_idr"]
            ccy = (meta.get("econ_ccy") or rh["currency"]).upper()
            if ccy == "SGD":
                alt_bm, alt_y = "LION-SGD", sgd_mmf_apr
            else:
                alt_bm, alt_y = "SUCOR-USD", usd_mmf_apr
            drag_yr = rh["value_rebuilt_idr"] * max(0.0, alt_y - net_y)
            fx_be = (1.0 + alt_y) / (1.0 + net_y) - 1.0
            fx_breakeven.append(
                {
                    "currency": ccy,
                    "ticker": tk,
                    "value_idr": rh["value_rebuilt_idr"],
                    "alt_benchmark": alt_bm,
                    "alt_yield_pct": alt_y,
                    "current_yield_pct": net_y,
                    "drag_idr_yr": drag_yr,
                    "fx_breakeven_pct": fx_be,
                }
            )

    idle_cash_pct = idle_cash_total_idr / rebuilt_total_idr if rebuilt_total_idr > 0 else 0.0
    idle_cash_drag_idr_yr = sum(x["drag_idr_yr"] for x in fx_breakeven)

    carry_section = {
        "portfolio_gross_carry_pct": port_gross_carry,
        "portfolio_net_carry_pct": port_net_carry,
        "portfolio_cash_div_yield_pct": port_cash_div_yield,
        "idle_cash_total_idr": idle_cash_total_idr,
        "idle_cash_pct": idle_cash_pct,
        "idle_cash_drag_idr_yr": idle_cash_drag_idr_yr,
        "fx_breakeven": fx_breakeven,
        "holdings_carry": holdings_carry,
        "dividend_calendar": dividend_calendar,
    }

    # 8. F8: Economic Exposure, Correlation, PCA N_eff & Factor Betas
    nominal_currency: dict[str, float] = {}
    economic_currency: dict[str, float] = {}
    nominal_class: dict[str, float] = {}
    economic_class: dict[str, float] = {}
    reclassifications: list[dict[str, Any]] = []

    for rh in recon_holdings:
        tk = rh["ticker"]
        w = rh["weight_rebuilt"]
        h_raw = holding_by_ticker[tk]
        meta = inst_meta[tk]

        nom_ccy = (h_raw.get("currency") or "IDR").upper()
        eco_ccy = (meta.get("econ_ccy") or nom_ccy).upper()
        nom_cls = h_raw.get("asset_class") or "Other"
        eco_cls = meta.get("econ_class") or "other"

        nominal_currency[nom_ccy] = nominal_currency.get(nom_ccy, 0.0) + w
        economic_currency[eco_ccy] = economic_currency.get(eco_ccy, 0.0) + w
        nominal_class[nom_cls] = nominal_class.get(nom_cls, 0.0) + w
        economic_class[eco_cls] = economic_class.get(eco_cls, 0.0) + w

        if nom_ccy != eco_ccy or (
            nom_cls.lower() == "crypto" and eco_cls != "crypto"
        ):
            reclassifications.append(
                {
                    "ticker": tk,
                    "weight": w,
                    "value_idr": rh["value_rebuilt_idr"],
                    "nominal_currency": nom_ccy,
                    "economic_currency": eco_ccy,
                    "nominal_class": nom_cls,
                    "economic_class": eco_cls,
                }
            )

    def _safe_corr_matrix(mat: np.ndarray) -> np.ndarray:
        mat = np.nan_to_num(mat, nan=0.0, posinf=0.0, neginf=0.0)
        n_c = mat.shape[1]
        if n_c == 0:
            return np.zeros((0, 0), dtype="float64")
        if n_c == 1:
            return np.array([[1.0]], dtype="float64")
        if mat.shape[0] < 2:
            return np.eye(n_c, dtype="float64")
        stds = np.std(mat, axis=0, ddof=1)
        corr = np.eye(n_c, dtype="float64")
        nonzero = stds > 1e-12
        if np.sum(nonzero) >= 2:
            sub = mat[:, nonzero]
            sub_c = np.corrcoef(sub, rowvar=False)
            sub_c = np.nan_to_num(sub_c, nan=0.0)
            np.fill_diagonal(sub_c, 1.0)
            idx_nz = np.where(nonzero)[0]
            for a_i, ia in enumerate(idx_nz):
                for b_j, jb in enumerate(idx_nz):
                    corr[ia, jb] = float(sub_c[a_i, b_j])
        return corr

    r_252_mat = R_mat[-252:] if R_mat.shape[0] >= 252 else R_mat
    r_60_mat = R_mat[-60:] if R_mat.shape[0] >= 60 else R_mat
    corr_252 = _safe_corr_matrix(r_252_mat)
    corr_60 = _safe_corr_matrix(r_60_mat)

    # Meucci (2009) Principal Portfolios N_eff on Sigma_252
    n_hold = len(tickers_active)
    if n_hold <= 1 or sigma_p_252 <= 1e-12:
        n_eff_entropy = 1.0
        n_eff_pr = 1.0
        n_eff_corr_pr = 1.0
    else:
        eigvals_s, eigvecs_s = np.linalg.eigh(cov_252)
        eigvals_s = np.maximum(eigvals_s, 0.0)
        w_tilde = eigvecs_s.T @ weights_active
        var_shares = (w_tilde ** 2) * eigvals_s
        tot_var = float(np.sum(var_shares))
        if tot_var > 1e-16:
            p_k = var_shares / tot_var
            p_pos = p_k[p_k > 1e-15]
            n_eff_entropy = float(math.exp(-float(np.sum(p_pos * np.log(p_pos)))))
            n_eff_pr = float(1.0 / float(np.sum(p_k ** 2)))
        else:
            n_eff_entropy = 1.0
            n_eff_pr = 1.0

        eigvals_c = np.maximum(np.linalg.eigvalsh(corr_252), 0.0)
        s_c2 = float(np.sum(eigvals_c ** 2))
        n_eff_corr_pr = float((float(np.sum(eigvals_c)) ** 2) / s_c2) if s_c2 > 1e-16 else 1.0

        n_eff_entropy = min(max(n_eff_entropy, 1.0), float(n_hold))
        n_eff_pr = min(max(n_eff_pr, 1.0), float(n_hold))
        n_eff_corr_pr = min(max(n_eff_corr_pr, 1.0), float(n_hold))

    # Factor Betas (252d OLS)
    factors_252 = {
        "SPY": r_spy_252,
        "QQQ": r_qqq_252,
        "TNX_bp": tnx_bp_252,
        "USDIDR": r_usdidr_252,
        "JKSE": r_jkse_252,
    }
    n_f = len(r_p_252)
    port_betas = {
        fname: _ols_beta(r_p_252, fvec[-n_f:]) for fname, fvec in factors_252.items()
    }
    # Multi-factor R^2 using active (non-constant) factors
    active_f_cols = [
        fvec[-n_f:] for fvec in factors_252.values() if float(np.var(fvec[-n_f:], ddof=1)) > 1e-16
    ]
    if active_f_cols and n_f > len(active_f_cols) + 2 and float(np.var(r_p_252, ddof=1)) > 1e-16:
        X = np.column_stack([np.ones(n_f)] + active_f_cols)
        beta_hat, *_ = np.linalg.lstsq(X, r_p_252, rcond=None)
        resid = r_p_252 - X @ beta_hat
        ss_res = float(np.sum(resid ** 2))
        ss_tot = float(np.sum((r_p_252 - np.mean(r_p_252)) ** 2))
        multi_r2 = max(0.0, min(1.0, 1.0 - ss_res / ss_tot)) if ss_tot > 1e-16 else 0.0
    else:
        multi_r2 = 0.0

    by_holding_betas: dict[str, dict[str, float]] = {}
    for tk in tickers_active:
        y_h = holding_ret_idr_b[tk].iloc[-n_f:].to_numpy(dtype="float64")
        by_holding_betas[tk] = {
            fname: _ols_beta(y_h, fvec[-n_f:]) for fname, fvec in factors_252.items()
        }

    correlation_and_factors = {
        "tickers": tickers_active,
        "corr_252d": corr_252.tolist(),
        "corr_60d": corr_60.tolist(),
        "n_eff_meucci_entropy": n_eff_entropy,
        "n_eff_meucci_pr": n_eff_pr,
        "n_eff_corr_unweighted_pr": n_eff_corr_pr,
        "factor_betas": {
            "portfolio": port_betas,
            "multi_r2": multi_r2,
            "by_holding": by_holding_betas,
        },
    }

    # 9. F9: Z-Score Movers, Market/FX Regimes & 2027 Water-Filling Solver
    movers: list[dict[str, Any]] = []
    for rh in recon_holdings:
        tk = rh["ticker"]
        if tk not in holding_ret_local_b:
            continue
        r_loc = np.nan_to_num(
            holding_ret_local_b[tk].iloc[-60:].to_numpy(dtype="float64"),
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )
        r_idr = np.nan_to_num(
            holding_ret_idr_b[tk].iloc[-60:].to_numpy(dtype="float64"),
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )
        ret_1d_loc = float(r_loc[-1]) if len(r_loc) > 0 else 0.0
        ret_1d_idr = float(r_idr[-1]) if len(r_idr) > 0 else 0.0

        std_loc = float(np.std(r_loc, ddof=1)) if len(r_loc) >= 2 else 0.0
        std_idr = float(np.std(r_idr, ddof=1)) if len(r_idr) >= 2 else 0.0
        z_loc = (ret_1d_loc - float(np.mean(r_loc))) / std_loc if std_loc > 1e-12 else 0.0
        z_idr = (ret_1d_idr - float(np.mean(r_idr))) / std_idr if std_idr > 1e-12 else 0.0
        flagged = bool(abs(z_loc) > 1.5 or abs(z_idr) > 1.5)
        movers.append(
            {
                "ticker": tk,
                "ret_1d_local": ret_1d_loc,
                "ret_1d_idr": ret_1d_idr,
                "z_60d_local": z_loc,
                "z_60d_idr": z_idr,
                "flagged": flagged,
            }
        )

    regimes: list[dict[str, Any]] = []
    for rh in recon_holdings:
        tk = rh["ticker"]
        meta = inst_meta[tk]
        ys = meta.get("yahoo")
        if not ys or ys not in ticker_data or ticker_data[ys] is None:
            continue
        ts = ticker_data[ys]
        c_ser = ts.close.astype("float64").replace([np.inf, -np.inf], np.nan)
        c_ser = c_ser.where(c_ser > 0.0).dropna()
        if c_ser.empty:
            continue
        px = float(c_ser.iloc[-1])
        sma50 = float(c_ser.iloc[-50:].mean()) if len(c_ser) >= 50 else None
        sma200 = float(c_ser.iloc[-200:].mean()) if len(c_ser) >= 200 else None
        if sma50 is not None and sma200 is not None:
            if sma50 > sma200:
                cross = "golden"
            elif sma50 < sma200:
                cross = "death"
            else:
                cross = "neutral"
        else:
            cross = "neutral"
        pct_vs_sma200 = (px / sma200 - 1.0) if (sma200 is not None and sma200 > 0) else None
        rsi14 = _wilder_rsi(c_ser, 14)

        adj_clean = ts.adjclose.astype("float64").replace([np.inf, -np.inf], np.nan)
        adj_clean = adj_clean.where(adj_clean > 0.0).dropna()
        adj_ret = adj_clean.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
        ann_factor = math.sqrt(365.0) if meta.get("risk_mode") == "crypto_usd" else math.sqrt(252.0)
        vol_20d = float(adj_ret.iloc[-20:].std(ddof=1) * ann_factor) if len(adj_ret) >= 20 else None
        vol_252d = float(adj_ret.iloc[-252:].std(ddof=1) * ann_factor) if len(adj_ret) >= 252 else None
        vol_ratio = (
            vol_20d / vol_252d if (vol_20d is not None and vol_252d is not None and vol_252d > 1e-12) else None
        )
        roll_20 = (adj_ret.rolling(20).std(ddof=1) * ann_factor).dropna()
        roll_1y = roll_20.iloc[-252:]
        if not roll_1y.empty and vol_20d is not None:
            vol_pct_1y = float((roll_1y <= vol_20d).mean() * 100.0)
        else:
            vol_pct_1y = None
        vol_reg = _vol_regime_label(vol_pct_1y)

        regimes.append(
            {
                "ticker": tk,
                "price": px,
                "sma50": sma50,
                "sma200": sma200,
                "cross": cross,
                "pct_vs_sma200": pct_vs_sma200,
                "rsi14": rsi14,
                "vol_20d": vol_20d,
                "vol_252d": vol_252d,
                "vol_ratio": vol_ratio,
                "vol_regime": vol_reg,
            }
        )

    fx_regimes: list[dict[str, Any]] = []
    for pair in ("USDIDR", "SGDIDR", "CHFIDR"):
        ser = fx_bundle.rates[pair].astype("float64").replace([np.inf, -np.inf], np.nan)
        ser = ser.where(ser > 0.0).dropna()
        if ser.empty:
            fx_regimes.append(
                {
                    "pair": pair,
                    "spot": None,
                    "pct_rank_1y": None,
                    "pct_rank_3y": None,
                    "vol_20d": 0.0,
                    "vol_regime": _vol_regime_label(None),
                }
            )
            continue
        spot = float(ser.iloc[-1])
        s_1y = ser.iloc[-252:]
        s_3y = ser.iloc[-756:]
        pct_1y = float((s_1y <= spot).mean() * 100.0) if not s_1y.empty else 50.0
        pct_3y = float((s_3y <= spot).mean() * 100.0) if not s_3y.empty else 50.0
        fx_rets = ser.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
        vol_20 = float(fx_rets.iloc[-20:].std(ddof=1) * math.sqrt(252.0)) if len(fx_rets) >= 20 else 0.0
        roll_20_fx = (fx_rets.rolling(20).std(ddof=1) * math.sqrt(252.0)).dropna().iloc[-252:]
        vol_pct_fx = float((roll_20_fx <= vol_20).mean() * 100.0) if not roll_20_fx.empty else None
        fx_regimes.append(
            {
                "pair": pair,
                "spot": spot,
                "pct_rank_1y": pct_1y,
                "pct_rank_3y": pct_3y,
                "vol_20d": vol_20,
                "vol_regime": _vol_regime_label(vol_pct_fx),
            }
        )

    # 2027 Water-Filling Solver
    dash = portfolio.get("dashboard") or {}
    dash_no_buys = dash.get("no_new_buys_currencies")
    settings_no_buys = settings.get("no_new_buys_currencies")
    if isinstance(dash_no_buys, list):
        no_new_buys_list = list(dash_no_buys)
    elif isinstance(settings_no_buys, list):
        no_new_buys_list = list(settings_no_buys)
    else:
        no_new_buys_list = ["CHF"]
    no_new_buys_set = {c.upper() for c in no_new_buys_list}

    raw_targets = {}
    dash_ct = dash.get("currency_targets") or {}
    for ccy, entry in dash_ct.items():
        if isinstance(entry, dict) and entry.get("target") is not None:
            raw_targets[ccy.upper()] = float(entry["target"])
    if not raw_targets:
        raw_targets = {k.upper(): float(v) for k, v in (settings.get("target_currency_weights") or {}).items()}
    if not raw_targets:
        raw_targets = {"USD": 0.55, "SGD": 0.25, "CHF": 0.10, "IDR": 0.10}
    t_sum = sum(raw_targets.values()) or 1.0
    target_weights = {k: v / t_sum for k, v in raw_targets.items()}

    # Starting currency values by economic currency
    cur_ccy_vals: dict[str, float] = {c: 0.0 for c in target_weights}
    for rh in recon_holdings:
        ec = (rh.get("econ_ccy") or rh["currency"]).upper()
        cur_ccy_vals[ec] = cur_ccy_vals.get(ec, 0.0) + rh["value_rebuilt_idr"]

    monthly_rows = list(portfolio.get("monthly") or [])
    future_2027 = [
        m
        for m in monthly_rows
        if str(m.get("label", "")).startswith("2027-")
        and str(m.get("end_date", "")) > as_of_str
        and _safe_float(m.get("plan_new_idr"), 0.0) >= 0.0
    ]
    future_2027.sort(key=lambda m: str(m.get("start_date") or m.get("label") or ""))

    running_vals = dict(cur_ccy_vals)
    monthly_schedule: list[dict[str, Any]] = []
    total_planned_inflow = 0.0
    for m_row in future_2027:
        inflow = _safe_float(m_row.get("plan_new_idr"), 0.0)
        total_planned_inflow += inflow
        alloc = _waterfill_simplex(running_vals, inflow, target_weights, no_new_buys_set)
        for c in running_vals:
            running_vals[c] += alloc.get(c, 0.0)
        tot_end = sum(running_vals.values())
        end_w = {c: (running_vals[c] / tot_end if tot_end > 0 else 0.0) for c in running_vals}
        monthly_schedule.append(
            {
                "month": m_row.get("label") or str(m_row.get("start_date", ""))[:7],
                "inflow_idr": inflow,
                "allocations_idr": dict(alloc),
                "end_values_idr": dict(running_vals),
                "end_weights": end_w,
            }
        )

    tot_proj = sum(running_vals.values())
    projected_end_weights = {
        c: (running_vals[c] / tot_proj if tot_proj > 0 else 0.0) for c in running_vals
    }
    rebalance_2027 = {
        "disclaimer": DISCLAIMER_2027,
        "no_new_buys": sorted(no_new_buys_set),
        "target_weights": target_weights,
        "total_planned_inflow_idr": total_planned_inflow,
        "monthly_schedule": monthly_schedule,
        "projected_end_values_idr": running_vals,
        "projected_end_weights": projected_end_weights,
    }

    # 10. F10: Active Anomalies & Snapshot Diffing
    anomalies: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add_anomaly(aid: str, holding: str, code: str, fp: str) -> None:
        if aid in seen_ids:
            return
        seen_ids.add(aid)
        anomalies.append(
            {"id": aid, "holding": holding, "code": code, "fingerprint": fp}
        )

    for rh in recon_holdings:
        tk = rh["ticker"]
        meta = inst_meta[tk]
        if rh["price_sheet_raw"] is None:
            _add_anomaly(f"missing_price:{tk}", tk, "MISSING_PRICE", "price=blank")
        elif (
            meta.get("risk_mode") in {"market_total_return", "crypto_usd"}
            and rh["price_sheet"] > 0
            and abs(rh["price_mkt"] / rh["price_sheet"] - 1.0) > 0.01
        ):
            _add_anomaly(
                f"stale_price:{tk}",
                tk,
                "STALE_PRICE",
                f"sheet={rh['price_sheet']:.6g}|mkt={rh['price_mkt']:.6g}",
            )

    for t in txns:
        if t.get("fx_opt_missing"):
            tk = t["ticker"]
            base_id = f"fallback_fx:{tk}:{t['date']}"
            aid = base_id if base_id not in seen_ids else f"{base_id}:row{t['row']}"
            _add_anomaly(aid, tk, "MISSING_TX_FX", f"row{t['row']}")

    # Formula errors across Holdings, Transactions, Prices, Monthly, FX Rates
    for h in holdings_raw:
        if h.get("errors"):
            _add_anomaly(
                f"formula_error:holdings:{h['ticker']}:row{h.get('row')}",
                h["ticker"],
                "FORMULA_ERROR",
                "|".join(str(e) for e in h["errors"]),
            )
    for t in raw_txns:
        errs = list(t.get("errors") or [])
        if t.get("fx_opt_error") and f"fx_opt:{t['fx_opt_error']}" not in errs:
            errs.append(f"fx_opt:{t['fx_opt_error']}")
        if errs:
            _add_anomaly(
                f"formula_error:transactions:{t.get('ticker', '')}:row{t.get('row')}",
                str(t.get("ticker", "")),
                "FORMULA_ERROR",
                "|".join(str(e) for e in errs),
            )
    for p in portfolio.get("prices") or []:
        if p.get("errors"):
            _add_anomaly(
                f"formula_error:prices:{p['ticker']}:row{p.get('row')}",
                p["ticker"],
                "FORMULA_ERROR",
                "|".join(str(e) for e in p["errors"]),
            )
    for m_row in monthly_rows:
        if m_row.get("errors"):
            lbl = m_row.get("label") or str(m_row.get("row"))
            _add_anomaly(
                f"formula_error:monthly:{lbl}",
                lbl,
                "FORMULA_ERROR",
                "|".join(str(e) for e in m_row["errors"]),
            )
    for ccy, fx_info in (portfolio.get("fx_rates") or {}).items():
        if isinstance(fx_info, dict) and fx_info.get("errors"):
            _add_anomaly(
                f"formula_error:fx_rates:{ccy}",
                ccy,
                "FORMULA_ERROR",
                "|".join(str(e) for e in fx_info["errors"]),
            )

    for idx_w, w_msg in enumerate(portfolio.get("warnings") or []):
        _add_anomaly(f"sheet_warning:{idx_w}", "SHEET", "SHEET_WARNING", str(w_msg))

    # Diff vs prev_snapshot
    prev_anoms = (prev_snapshot or {}).get("active_anomalies") or []
    prev_by_id = {a["id"]: a for a in prev_anoms if isinstance(a, dict) and "id" in a}
    new_or_changed: list[dict[str, Any]] = []
    for a in anomalies:
        aid = a["id"]
        if aid not in prev_by_id:
            new_or_changed.append(a)
            continue
        prev_a = prev_by_id[aid]
        if a["code"] == "STALE_PRICE" and prev_a.get("code") == "STALE_PRICE":
            cs, cm = _parse_stale_fingerprint(a["fingerprint"])
            ps, pm = _parse_stale_fingerprint(str(prev_a.get("fingerprint", "")))
            if (
                cs is not None
                and cm is not None
                and ps is not None
                and pm is not None
                and ps > 0
                and pm > 0
            ):
                sheet_same = abs(cs / ps - 1.0) <= 0.01
                mkt_drift_small = abs(cm / pm - 1.0) <= 0.01
                if sheet_same and mkt_drift_small:
                    continue
            new_or_changed.append(a)
        elif a["fingerprint"] != prev_a.get("fingerprint"):
            new_or_changed.append(a)

    curr_ids = {a["id"] for a in anomalies}
    resolved_ids = [aid for aid in prev_by_id if aid not in curr_ids]

    quant_summary = sanitize_json(
        {
            "schema_version": 1,
            "meta": {
                "as_of_wib": as_of_str,
                "mode": mode,
                "inception_date": inc_str,
                "first_tx_date": first_tx_date.isoformat(),
                "data_sources": {
                    "market": "offline_cache" if offline_cache_dir else "yahoo_v8",
                    "fx_history": fx_bundle.source,
                    "fx_spot": fx_bundle.spot_source,
                    "sheet_source": portfolio.get("source"),
                },
                "warnings": warnings,
            },
            "reconciliation": reconciliation,
            "equity_curve": {
                "dates": ec_dates,
                "portfolio_idr": ec_port_idr,
                "net_invested_idr": ec_net_inv_idr,
                "twr_index": ec_twr_idx,
                "drawdown": ec_dd,
                "benchmarks": benchmarks_curves,
            },
            "performance": {
                "twr_since_inception": twr_since_inception,
                "twr_since_first_tx": twr_since_first_tx,
                "xirr_idr": xirr_idr,
                "xirr_usd": xirr_usd,
                "modified_dietz_idr": mod_dietz_idr,
                "modified_dietz_usd": mod_dietz_usd,
                "short_history_caveat": short_history_caveat,
                "sharpe_realized": sharpe_realized,
                "sortino_realized": sortino_realized,
                "sharpe_lookthrough_252d": sharpe_lt_252,
                "sortino_lookthrough_252d": sortino_lt_252,
                "max_drawdown": max_drawdown,
                "current_drawdown": current_drawdown,
                "benchmark_returns": benchmark_returns,
            },
            "risk": {
                "windows": risk_windows,
                "euler_rc": euler_rc,
                "var_cvar": var_cvar,
                "stress_tests": stress_tests,
            },
            "carry": carry_section,
            "exposure": {
                "nominal_currency": nominal_currency,
                "economic_currency": economic_currency,
                "nominal_class": nominal_class,
                "economic_class": economic_class,
                "reclassifications": reclassifications,
            },
            "correlation_and_factors": correlation_and_factors,
            "signals_and_regimes": {
                "movers": movers,
                "regimes": regimes,
                "fx_regimes": fx_regimes,
            },
            "rebalance_2027": rebalance_2027,
            "sheet_checks": {
                "all_anomalies": anomalies,
                "new_or_changed": new_or_changed,
                "resolved_ids": resolved_ids,
            },
        }
    )

    daily_snapshot = sanitize_json(
        {
            "schema_version": 1,
            "last_run_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "as_of_wib": as_of_str,
            "portfolio_value_rebuilt_idr": rebuilt_total_idr,
            "portfolio_value_sheet_idr": sheet_total_idr,
            "twr_index_inception": ec_twr_idx[-1] if ec_twr_idx else 100.0,
            "active_anomalies": anomalies,
        }
    )

    md_text = render_analytics_markdown(quant_summary)
    return quant_summary, daily_snapshot, md_text


def _fmt_pct(val: float | None, decimals: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        f = float(val)
    except (TypeError, ValueError):
        return "N/A"
    if not math.isfinite(f):
        return "N/A"
    return f"{f * 100:.{decimals}f}%"


def _fmt_idr(val: float | None) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        f = float(val)
    except (TypeError, ValueError):
        return "N/A"
    if not math.isfinite(f):
        return "N/A"
    sign = "-" if f < 0 else ""
    return f"{sign}Rp{abs(f):,.0f}"


def _fmt_num(val: Any, decimals: int = 2, comma: bool = False) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        f = float(val)
    except (TypeError, ValueError):
        return "N/A"
    if not math.isfinite(f):
        return "N/A"
    fmt_spec = f",.{decimals}f" if comma else f".{decimals}f"
    return format(f, fmt_spec)


def render_analytics_markdown(summary: dict[str, Any]) -> str:
    meta = summary["meta"]
    rec = summary["reconciliation"]
    perf = summary["performance"]
    risk = summary["risk"]
    carry = summary["carry"]
    exp = summary["exposure"]
    caf = summary["correlation_and_factors"]
    sig = summary["signals_and_regimes"]
    reb = summary["rebalance_2027"]
    chk = summary["sheet_checks"]

    lines = [
        f"# Quant Analytics Summary ({meta['as_of_wib']} WIB | mode={meta['mode']})",
        f"_Sources: market={meta['data_sources']['market']}, fx={meta['data_sources']['fx_history']}, spot={meta['data_sources']['fx_spot']}_",
        "",
        "## 1. Reconciliation & Valuation",
        f"- **Rebuilt Value:** {_fmt_idr(rec['rebuilt_total_idr'])} vs **Sheet:** {_fmt_idr(rec['sheet_total_idr'])} "
        f"(Delta: {_fmt_idr(rec['total_delta_idr'])} = Price {_fmt_idr(rec['price_delta_idr'])} + FX {_fmt_idr(rec['fx_delta_idr'])})",
        f"- **Tx Replay Max Error:** {_fmt_num(rec.get('tx_replay_unit_max_err'), 6)} units, {_fmt_num(rec.get('tx_replay_cost_max_err'), 4)} IDR",
    ]
    for h in rec["holdings"]:
        if abs(_safe_float(h.get("total_delta_idr"), 0.0)) >= 100.0 or h["is_proxy"]:
            proxy_tag = " [proxy]" if h["is_proxy"] else ""
            lines.append(
                f"  - `{h['ticker']}`{proxy_tag}: Rebuilt {_fmt_idr(h['value_rebuilt_idr'])} "
                f"(w={_fmt_pct(h['weight_rebuilt'], 1)}), Delta {_fmt_idr(h['total_delta_idr'])}"
            )

    lines.extend(
        [
            "",
            "## 2. Performance & Benchmarks",
            f"- **TWR (since {meta['inception_date']}):** {_fmt_pct(perf['twr_since_inception'])} | "
            f"**TWR (since {meta['first_tx_date']}):** {_fmt_pct(perf['twr_since_first_tx'])}",
            f"- **Modified Dietz (unannualized):** IDR {_fmt_pct(perf['modified_dietz_idr'])} | USD {_fmt_pct(perf['modified_dietz_usd'])}",
            f"- **XIRR (annualized):** IDR {_fmt_pct(perf['xirr_idr'])} | USD {_fmt_pct(perf['xirr_usd'])}"
            + (f" — {perf['short_history_caveat']}" if perf.get("short_history_caveat") else ""),
            f"- **Drawdown:** Current {_fmt_pct(perf['current_drawdown'])} | Max {_fmt_pct(perf['max_drawdown'])}",
            f"- **Look-Through 252d Ratios:** Sharpe {_fmt_num(perf.get('sharpe_lookthrough_252d'), 2)} | Sortino {_fmt_num(perf.get('sortino_lookthrough_252d'), 2)}"
            if perf.get("sharpe_lookthrough_252d") is not None or perf.get("sortino_lookthrough_252d") is not None
            else "- **Look-Through 252d Ratios:** N/A",
            "- **Benchmarks (since inception):** "
            + ", ".join(f"{k}: {_fmt_pct(v)}" for k, v in perf["benchmark_returns"].items()),
            "",
            "## 3. Look-Through Risk, Euler RC, VaR/CVaR & Stress",
            f"- **Annualized IDR Vol:** 20d {_fmt_pct(risk['windows']['20d']['vol_ann_idr'])} | "
            f"60d {_fmt_pct(risk['windows']['60d']['vol_ann_idr'])} | "
            f"252d {_fmt_pct(risk['windows']['252d']['vol_ann_idr'])}",
            f"- **1M (21d) 95% VaR / CVaR:** Hist {_fmt_pct(risk['var_cvar']['1m_95']['var_hist_pct'])} ({_fmt_idr(risk['var_cvar']['1m_95']['var_hist_idr'])}) / "
            f"{_fmt_pct(risk['var_cvar']['1m_95']['cvar_hist_pct'])} ({_fmt_idr(risk['var_cvar']['1m_95']['cvar_hist_idr'])}) | "
            f"Param {_fmt_pct(risk['var_cvar']['1m_95']['var_param_pct'])} / {_fmt_pct(risk['var_cvar']['1m_95']['cvar_param_pct'])}",
            "- **Top Euler Risk Contributors (252d):**",
        ]
    )
    for e in risk["euler_rc"][:6]:
        proxy_tag = " [proxy]" if e["is_proxy"] else ""
        lines.append(
            f"  - `{e['ticker']}`{proxy_tag}: Weight {_fmt_pct(e['weight'], 1)} vs RC {_fmt_pct(e['pct_rc'], 1)}"
        )
    lines.append("- **Stress Tests:**")
    for st in risk["stress_tests"]:
        lines.append(f"  - {st['label']}: {_fmt_pct(st['impact_pct'])} ({_fmt_idr(st['impact_idr'])})")

    lines.extend(
        [
            "",
            "## 4. Carry, Idle-Cash Drag & Dividend Calendar",
            f"- **Portfolio Carry:** Gross {_fmt_pct(carry['portfolio_gross_carry_pct'])} | "
            f"Net {_fmt_pct(carry['portfolio_net_carry_pct'])} | "
            f"Cash Distribution Yield {_fmt_pct(carry['portfolio_cash_div_yield_pct'])}",
            f"- **Zero-Yield Idle FX Cash:** {_fmt_idr(carry['idle_cash_total_idr'])} ({_fmt_pct(carry['idle_cash_pct'], 1)}), "
            f"est. annual drag {_fmt_idr(carry['idle_cash_drag_idr_yr'])}/yr",
        ]
    )
    for fb in carry["fx_breakeven"]:
        lines.append(
            f"  - `{fb['ticker']}` ({fb['currency']}): {_fmt_idr(fb['value_idr'])} vs {fb['alt_benchmark']} "
            f"({_fmt_pct(fb['alt_yield_pct'])}) -> drag {_fmt_idr(fb['drag_idr_yr'])}/yr, FX breakeven +{_fmt_pct(fb['fx_breakeven_pct'])}/yr"
        )
    if carry["dividend_calendar"]:
        lines.append("- **Dividend Calendar (split-adjusted, median-gap cadence):**")
        for dc in carry["dividend_calendar"]:
            lines.append(
                f"  - `{dc['ticker']}` (K={dc['cadence_k']}/yr): TTM {_fmt_pct(dc['ttm_yield_pct'])}, "
                f"next est. {dc['next_ex_date']} (~{_fmt_idr(dc['est_net_cash_idr'])} net)"
            )

    lines.extend(
        [
            "",
            "## 5. Economic Exposure, PCA N_eff & Factor Betas",
            "- **Economic Currency:** "
            + ", ".join(f"{k} {_fmt_pct(v, 1)}" for k, v in exp["economic_currency"].items()),
            f"- **Effective Number of Bets (252d):** Meucci Entropy N_eff = {_fmt_num(caf.get('n_eff_meucci_entropy'), 2)} "
            f"(PR={_fmt_num(caf.get('n_eff_meucci_pr'), 2)}, Unweighted Corr PR={_fmt_num(caf.get('n_eff_corr_unweighted_pr'), 2)})",
            "- **252d Factor Betas (Portfolio IDR):** "
            + ", ".join(f"{k}={_fmt_num(v, 3)}" for k, v in caf["factor_betas"]["portfolio"].items())
            + f" (Multi R²={_fmt_num(caf['factor_betas'].get('multi_r2'), 2)})",
            "",
            "## 6. Movers, Regimes & 2027 Allocation Math",
        ]
    )
    flagged_movers = [m for m in sig["movers"] if m["flagged"]]
    if flagged_movers:
        for mv in flagged_movers:
            lines.append(
                f"- **Mover `|{mv['ticker']}| > 1.5σ`:** 1D local {_fmt_pct(mv['ret_1d_local'])}, "
                f"IDR {_fmt_pct(mv['ret_1d_idr'])} (z_idr={_fmt_num(mv.get('z_60d_idr'), 2)})"
            )
    else:
        lines.append("- **Movers:** No holdings with `|z_60d| > 1.5` today.")

    for fxr in sig["fx_regimes"]:
        lines.append(
            f"- **FX `{fxr['pair']}`:** {_fmt_num(fxr.get('spot'), 2, comma=True)} "
            f"(1Y pct={_fmt_num(fxr.get('pct_rank_1y'), 0)}%, 3Y pct={_fmt_num(fxr.get('pct_rank_3y'), 0)}%, Vol={fxr['vol_regime']})"
        )

    lines.append(f"- **2027 Inflow Plan:** {reb['disclaimer']}")
    lines.append(
        f"  - Total Planned 2027 Inflows: {_fmt_idr(reb['total_planned_inflow_idr'])} "
        f"(Frozen: {', '.join(reb['no_new_buys']) or 'None'})"
    )
    lines.append(
        "  - Projected End-2027 Weights: "
        + ", ".join(f"{k} {_fmt_pct(v, 1)}" for k, v in reb["projected_end_weights"].items())
    )

    lines.extend(
        [
            "",
            "## 7. Sheet Checks (Delta-Filtered)",
            f"- **Active Anomalies:** {len(chk['all_anomalies'])} | "
            f"**New/Changed:** {len(chk['new_or_changed'])} | "
            f"**Resolved:** {len(chk['resolved_ids'])}",
        ]
    )
    for a in chk["new_or_changed"]:
        lines.append(f"  - [{a['code']}] `{a['holding']}`: {a['fingerprint']}")
    if meta["warnings"]:
        lines.append("")
        lines.append("## Warnings")
        for w in meta["warnings"]:
            lines.append(f"- {w}")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--portfolio", required=True, help="Path to work/portfolio.json")
    p.add_argument("--instruments", required=True, help="Path to instruments.yaml")
    p.add_argument("--out-json", required=True, help="Output path for work/quant_summary.json")
    p.add_argument("--out-md", required=True, help="Output path for work/analytics_summary.md")
    p.add_argument("--snapshot-out", required=True, help="Output path for work/daily_snapshot.json")
    p.add_argument("--prev-snapshot", default=None, help="Optional previous daily_snapshot.json")
    p.add_argument("--mode", choices=["auto", "daily", "weekly"], default="auto")
    p.add_argument("--as-of", default=None, help="Override as-of date (YYYY-MM-DD, WIB)")
    p.add_argument("--offline-cache", default=None, help="Directory of cached market/FX JSONs (zero network)")
    args = p.parse_args()

    portfolio = json.loads(Path(args.portfolio).read_text(encoding="utf-8"))
    instruments_raw = yaml.safe_load(Path(args.instruments).read_text(encoding="utf-8")) or {}

    if args.as_of:
        as_of_wib = dt.date.fromisoformat(args.as_of)
    else:
        as_of_wib = dt.datetime.now(WIB_TZ).date()

    extra_warnings: list[str] = []
    prev_snap = None
    if args.prev_snapshot and Path(args.prev_snapshot).exists():
        try:
            loaded_snap = json.loads(Path(args.prev_snapshot).read_text(encoding="utf-8"))
            if isinstance(loaded_snap, dict):
                prev_snap = loaded_snap
            else:
                extra_warnings.append(
                    f"Ignoring corrupt --prev-snapshot ({args.prev_snapshot}): expected JSON object, got {type(loaded_snap).__name__}"
                )
        except Exception as exc:
            extra_warnings.append(
                f"Failed to parse --prev-snapshot ({args.prev_snapshot}): {exc}"
            )
            prev_snap = None

    summary, snapshot, md_text = run_analytics(
        portfolio=portfolio,
        instruments_raw=instruments_raw,
        as_of_wib=as_of_wib,
        mode=args.mode,
        prev_snapshot=prev_snap,
        offline_cache_dir=args.offline_cache,
        extra_warnings=extra_warnings,
    )

    out_json = Path(args.out_json)
    out_md = Path(args.out_md)
    out_snap = Path(args.snapshot_out)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_snap.parent.mkdir(parents=True, exist_ok=True)

    out_json.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8"
    )
    out_snap.write_text(
        json.dumps(snapshot, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8"
    )
    out_md.write_text(md_text, encoding="utf-8")
    print(
        f"Wrote {out_json}, {out_md}, and {out_snap} "
        f"(as_of={summary['meta']['as_of_wib']}, mode={summary['meta']['mode']})"
    )


if __name__ == "__main__":
    main()
