"""Comprehensive synthetic offline unit & integration tests for analytics.py."""

from __future__ import annotations

import datetime as dt
import json
import math
import sys
import urllib.request
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analytics import run_analytics

REPO_ROOT = Path(__file__).resolve().parent.parent


def _epoch(d_str: str, hour: int = 14, minute: int = 30) -> int:
    d = dt.date.fromisoformat(d_str)
    return int(dt.datetime(d.year, d.month, d.day, hour, minute, tzinfo=dt.timezone.utc).timestamp())


def _write_yahoo(
    cache_dir: Path,
    symbol: str,
    dates: list[str],
    closes: list[float],
    adjcloses: list[float] | None = None,
    currency: str = "USD",
    tz_name: str = "America/New_York",
    dividends: list[tuple[str, float]] | None = None,
    splits: list[tuple[str, float, float, str]] | None = None,
) -> None:
    ts = [_epoch(d) for d in dates]
    adj = adjcloses if adjcloses is not None else list(closes)
    events: dict = {}
    if dividends:
        events["dividends"] = {
            str(_epoch(d)): {"date": _epoch(d), "amount": amt} for d, amt in dividends
        }
    if splits:
        events["splits"] = {
            str(_epoch(d)): {
                "date": _epoch(d),
                "numerator": num,
                "denominator": den,
                "splitRatio": lbl,
            }
            for d, num, den, lbl in splits
        }
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {
                        "symbol": symbol,
                        "currency": currency,
                        "exchangeTimezoneName": tz_name,
                        "regularMarketPrice": closes[-1],
                        "regularMarketTime": ts[-1],
                    },
                    "timestamp": ts,
                    "indicators": {
                        "quote": [{"close": closes}],
                        "adjclose": [{"adjclose": adj}],
                    },
                    "events": events,
                }
            ],
            "error": None,
        }
    }
    p = cache_dir / "yahoo" / f"{symbol.replace('/', '_')}_1d.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload), encoding="utf-8")


def _build_synthetic_fixture(cache_dir: Path, as_of: str = "2026-12-22") -> tuple[dict, dict]:
    instruments = yaml.safe_load((REPO_ROOT / "instruments.yaml").read_text(encoding="utf-8"))

    bdates = pd.bdate_range("2024-01-02", as_of).strftime("%Y-%m-%d").tolist()
    cal_dates = pd.date_range("2024-01-01", as_of, freq="D").strftime("%Y-%m-%d").tolist()
    n_b = len(bdates)
    rng = np.random.default_rng(42)

    # Deterministic correlated market factors
    spy_ret = rng.normal(0.0004, 0.009, n_b)
    qqq_ret = 1.2 * spy_ret + rng.normal(0.0002, 0.005, n_b)
    usdidr_ret = rng.normal(0.0001, 0.003, n_b)
    usdsgd_ret = rng.normal(0.0, 0.0015, n_b)
    usdchf_ret = rng.normal(0.0, 0.002, n_b)
    jkse_ret = 0.3 * spy_ret + rng.normal(0.0002, 0.007, n_b)
    tnx_bp = rng.normal(0.0, 4.0, n_b)  # daily bp change

    def _cum_px(start: float, rets: np.ndarray) -> list[float]:
        arr = [start]
        for r in rets[1:]:
            arr.append(arr[-1] * (1.0 + float(r)))
        return arr

    usdidr = _cum_px(15500.0, usdidr_ret)
    usdsgd = _cum_px(1.30, usdsgd_ret)
    usdchf = _cum_px(0.86, usdchf_ret)
    # Fix exact spot on as_of for clean assertions
    usdidr[-1] = 16000.0
    usdsgd[-1] = 16000.0 / 12000.0
    usdchf[-1] = 16000.0 / 19000.0

    fk_rates = {
        d: {"IDR": u, "SGD": s, "CHF": c}
        for d, u, s, c in zip(bdates, usdidr, usdsgd, usdchf)
    }
    (cache_dir / "frankfurter_fx.json").write_text(
        json.dumps({"amount": 1.0, "base": "USD", "start_date": bdates[0], "end_date": bdates[-1], "rates": fk_rates}),
        encoding="utf-8",
    )

    _write_yahoo(cache_dir, "USDIDR=X", bdates, usdidr, currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "SGDIDR=X", bdates, [u / s for u, s in zip(usdidr, usdsgd)], currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "CHFIDR=X", bdates, [u / c for u, c in zip(usdidr, usdchf)], currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "USDSGD=X", bdates, usdsgd, currency="SGD", tz_name="UTC")
    _write_yahoo(cache_dir, "USDCHF=X", bdates, usdchf, currency="CHF", tz_name="UTC")

    spy_px = _cum_px(550.0, spy_ret)
    spy_px[-1] = 600.0
    qqq_px = _cum_px(480.0, qqq_ret)
    qqq_px[-1] = 500.0
    vym_px = _cum_px(120.0, 0.85 * spy_ret + rng.normal(0.0, 0.003, n_b))
    vym_px[-1] = 150.0
    hdv_px = _cum_px(22.0, 0.75 * spy_ret + rng.normal(0.0, 0.003, n_b))
    hdv_px[-1] = 30.0
    meta_px = _cum_px(500.0, 1.3 * qqq_ret + rng.normal(0.0, 0.01, n_b))
    meta_px[-1] = 700.0
    fusd_px = _cum_px(10.0, 0.9 * spy_ret + rng.normal(0.0, 0.004, n_b))
    fusd_px[-1] = 12.50
    es3_px = _cum_px(3.8, 0.5 * spy_ret + rng.normal(0.0, 0.005, n_b))
    es3_px[-1] = 4.50  # Stale sheet = 4.80 -> >1% drift!
    jkse_px = _cum_px(5000.0, jkse_ret)
    emlc_px = _cum_px(24.0, rng.normal(0.0001, 0.004, n_b))

    tnx_px = [4.5]
    for dbp in tnx_bp[1:]:
        tnx_px.append(max(1.0, tnx_px[-1] + float(dbp) / 100.0))

    # 24/7 crypto SOL-USD on calendar dates
    sol_ret_cal = rng.normal(0.0005, 0.03, len(cal_dates))
    sol_px = _cum_px(80.0, sol_ret_cal)
    sol_px[-1] = 100.0

    # VYM: year-end ex-date shift (only 3 dates inside last 365d, 4th was 2025-12-19!)
    vym_divs = [
        ("2025-09-18", 0.85),
        ("2025-12-19", 0.94),
        ("2026-03-20", 0.86),
        ("2026-06-19", 0.98),
        ("2026-09-18", 0.88),
    ]
    # HDV: 5:1 split on 2026-04-29 + switch from quarterly to monthly in Jul 2026
    hdv_divs = [
        ("2025-12-16", 0.25),
        ("2026-03-17", 0.17),
        ("2026-06-15", 0.18),
        ("2026-07-15", 0.08),
        ("2026-08-19", 0.10),
        ("2026-09-16", 0.06),
        ("2026-10-21", 0.10),
        ("2026-11-18", 0.07),
        ("2026-12-15", 0.13),
    ]

    _write_yahoo(cache_dir, "SPY", bdates, spy_px, dividends=[("2026-03-20", 1.8), ("2026-06-19", 1.9), ("2026-09-18", 2.0), ("2026-12-18", 2.3)])
    _write_yahoo(cache_dir, "QQQ", bdates, qqq_px, dividends=[("2026-03-20", 0.9), ("2026-06-19", 1.0), ("2026-09-18", 1.1), ("2026-12-21", 1.18)])
    _write_yahoo(cache_dir, "VYM", bdates, vym_px, dividends=vym_divs)
    _write_yahoo(cache_dir, "HDV", bdates, hdv_px, dividends=hdv_divs, splits=[("2026-04-29", 5.0, 1.0, "5:1")])
    _write_yahoo(cache_dir, "META", bdates, meta_px, dividends=[("2026-03-16", 0.50), ("2026-06-15", 0.50), ("2026-09-14", 0.525), ("2026-12-14", 0.525)])
    _write_yahoo(cache_dir, "FUSD.L", bdates, fusd_px, currency="USD", tz_name="Europe/London", dividends=[("2026-02-20", 0.046), ("2026-05-21", 0.049), ("2026-08-20", 0.049), ("2026-11-19", 0.048)])
    _write_yahoo(cache_dir, "ES3.SI", bdates, es3_px, currency="SGD", tz_name="Asia/Singapore", dividends=[("2026-02-11", 0.085), ("2026-08-13", 0.093)])
    _write_yahoo(cache_dir, "^JKSE", bdates, jkse_px, currency="IDR", tz_name="Asia/Jakarta")
    _write_yahoo(cache_dir, "EMLC", bdates, emlc_px, currency="USD")
    _write_yahoo(cache_dir, "^TNX", bdates, tnx_px, currency="USD")
    _write_yahoo(cache_dir, "SOL-USD", cal_dates, sol_px, currency="USD", tz_name="UTC")

    # Build synthetic portfolio.json with realistic structure
    holdings = [
        {"row": 5, "ticker": "VYM", "asset_class": "Foreign ETF", "currency": "USD", "units": 10.0, "net_invested_idr": 23200000.0, "price_native": 150.0, "fx": 16000.0, "value_idr": 10.0 * 150.0 * 16000.0, "errors": []},
        {"row": 6, "ticker": "HDV", "asset_class": "Foreign ETF", "currency": "USD", "units": 20.0, "net_invested_idr": 8800000.0, "price_native": 30.0, "fx": 16000.0, "value_idr": 20.0 * 30.0 * 16000.0, "errors": []},
        {"row": 7, "ticker": "SPY", "asset_class": "Foreign ETF", "currency": "USD", "units": 1.0, "net_invested_idr": 9280000.0, "price_native": 600.0, "fx": 16000.0, "value_idr": 1.0 * 600.0 * 16000.0, "errors": []},
        {"row": 8, "ticker": "QQQ", "asset_class": "Foreign ETF", "currency": "USD", "units": 1.0, "net_invested_idr": 7680000.0, "price_native": 500.0, "fx": 16000.0, "value_idr": 1.0 * 500.0 * 16000.0, "errors": []},
        {"row": 9, "ticker": "META", "asset_class": "Foreign stock", "currency": "USD", "units": 0.1, "net_invested_idr": 1040000.0, "price_native": 700.0, "fx": 16000.0, "value_idr": 0.1 * 700.0 * 16000.0, "errors": []},
        {"row": 10, "ticker": "SGD", "asset_class": "FX cash", "currency": "SGD", "units": 500.0, "net_invested_idr": 5900000.0, "price_native": 1.0, "fx": 12000.0, "value_idr": 500.0 * 12000.0, "errors": []},
        {"row": 11, "ticker": "CHF", "asset_class": "FX cash", "currency": "CHF", "units": 1000.0, "net_invested_idr": 18500000.0, "price_native": 1.0, "fx": 19000.0, "value_idr": 1000.0 * 19000.0, "errors": []},
        {"row": 12, "ticker": "SOL", "asset_class": "Crypto", "currency": "IDR", "units": 1.0, "net_invested_idr": 1500000.0, "price_native": 100.0 * 16000.0, "fx": 1.0, "value_idr": 1.0 * 100.0 * 16000.0, "errors": []},
        {"row": 13, "ticker": "SUCOR-EQ", "asset_class": "Mutual fund (reksa dana)", "currency": "IDR", "units": 500.0, "net_invested_idr": 1250000.0, "price_native": 2000.0, "fx": 1.0, "value_idr": 500.0 * 2000.0, "errors": []},
        {"row": 14, "ticker": "ABF-IBIF", "asset_class": "Mutual fund (reksa dana)", "currency": "IDR", "units": 100.0, "net_invested_idr": 5200000.0, "price_native": 50000.0, "fx": 1.0, "value_idr": 100.0 * 50000.0, "errors": []},
        {"row": 15, "ticker": "ES3", "asset_class": "Foreign ETF", "currency": "SGD", "units": 50.0, "net_invested_idr": 2850000.0, "price_native": 4.80, "fx": 12000.0, "value_idr": 50.0 * 4.80 * 12000.0, "errors": []},
        {"row": 16, "ticker": "LION-SGD", "asset_class": "Money market", "currency": "SGD", "units": 500.0, "net_invested_idr": 9240000.0, "price_native": 1.50, "fx": 12000.0, "value_idr": 500.0 * 1.50 * 12000.0, "errors": []},
        {"row": 17, "ticker": "SUCOR-USD", "asset_class": "Money market", "currency": "USD", "units": 2000.0, "net_invested_idr": 33600000.0, "price_native": 1.10, "fx": 16000.0, "value_idr": 2000.0 * 1.10 * 16000.0, "errors": []},
        {"row": 18, "ticker": "FUSD", "asset_class": "Foreign ETF", "currency": "USD", "units": 10.0, "net_invested_idr": 2080000.0, "price_native": 12.50, "fx": 16000.0, "value_idr": 10.0 * 12.50 * 16000.0, "errors": []},
        {"row": 19, "ticker": "USDC", "asset_class": "Crypto", "currency": "USD", "units": 250.0, "net_invested_idr": 4000000.0, "price_native": 1.0, "fx": 16000.0, "value_idr": 250.0 * 16000.0, "errors": []},
        {"row": 29, "ticker": "USD-IBKR", "asset_class": "FX cash", "currency": "USD", "units": 5.0, "net_invested_idr": 80000.0, "price_native": None, "fx": 16000.0, "value_idr": 80000.0, "errors": []},
    ]
    sheet_tot = sum(h["value_idr"] for h in holdings)

    txns = [
        {"row": 15, "date": "2026-08-11", "ticker": "ES3", "type": "Buy", "units": 30.0, "price_native": 4.60, "currency": "SGD", "amount_used": 138.0, "fx_opt_missing": False, "fx_used": 12000.0, "amount_idr": 1656000.0, "net_invested_idr": 1656000.0, "units_change": 30.0, "errors": []},
        {"row": 16, "date": "2026-08-26", "ticker": "LION-SGD", "type": "Buy", "units": 20.0, "price_native": None, "currency": "SGD", "amount_used": 30.0, "fx_opt_missing": True, "fx_used": None, "amount_idr": None, "net_invested_idr": 360000.0, "units_change": 20.0, "errors": []},
        {"row": 5, "date": "2026-10-31", "ticker": "VYM", "type": "Opening", "units": 10.0, "price_native": None, "currency": "USD", "amount_used": 1450.0, "fx_opt_missing": False, "fx_used": 16000.0, "amount_idr": 23200000.0, "net_invested_idr": 23200000.0, "units_change": 10.0, "errors": []},
        {"row": 6, "date": "2026-10-31", "ticker": "HDV", "type": "Opening", "units": 20.0, "price_native": None, "currency": "USD", "amount_used": 550.0, "fx_opt_missing": False, "fx_used": 16000.0, "amount_idr": 8800000.0, "net_invested_idr": 8800000.0, "units_change": 20.0, "errors": []},
        {"row": 7, "date": "2026-10-31", "ticker": "SPY", "type": "Opening", "units": 1.0, "price_native": None, "currency": "USD", "amount_used": 580.0, "fx_opt_missing": False, "fx_used": 16000.0, "amount_idr": 9280000.0, "net_invested_idr": 9280000.0, "units_change": 1.0, "errors": []},
        {"row": 8, "date": "2026-10-31", "ticker": "QQQ", "type": "Opening", "units": 1.0, "price_native": None, "currency": "USD", "amount_used": 480.0, "fx_opt_missing": False, "fx_used": 16000.0, "amount_idr": 7680000.0, "net_invested_idr": 7680000.0, "units_change": 1.0, "errors": []},
        {"row": 9, "date": "2026-10-31", "ticker": "META", "type": "Opening", "units": 0.1, "price_native": None, "currency": "USD", "amount_used": 65.0, "fx_opt_missing": False, "fx_used": 16000.0, "amount_idr": 1040000.0, "net_invested_idr": 1040000.0, "units_change": 0.1, "errors": []},
        {"row": 10, "date": "2026-10-31", "ticker": "SGD", "type": "Opening", "units": 500.0, "price_native": 1.0, "currency": "SGD", "amount_used": 500.0, "fx_opt_missing": False, "fx_used": 11800.0, "amount_idr": 5900000.0, "net_invested_idr": 5900000.0, "units_change": 500.0, "errors": []},
        {"row": 11, "date": "2026-10-31", "ticker": "CHF", "type": "Opening", "units": 1000.0, "price_native": 1.0, "currency": "CHF", "amount_used": 1000.0, "fx_opt_missing": False, "fx_used": 18500.0, "amount_idr": 18500000.0, "net_invested_idr": 18500000.0, "units_change": 1000.0, "errors": []},
        {"row": 12, "date": "2026-10-31", "ticker": "SOL", "type": "Opening", "units": 1.0, "price_native": None, "currency": "IDR", "amount_used": 1500000.0, "fx_opt_missing": False, "fx_used": 1.0, "amount_idr": 1500000.0, "net_invested_idr": 1500000.0, "units_change": 1.0, "errors": []},
        {"row": 13, "date": "2026-10-31", "ticker": "SUCOR-EQ", "type": "Opening", "units": 500.0, "price_native": 2500.0, "currency": "IDR", "amount_used": 1250000.0, "fx_opt_missing": False, "fx_used": 1.0, "amount_idr": 1250000.0, "net_invested_idr": 1250000.0, "units_change": 500.0, "errors": []},
        {"row": 14, "date": "2026-10-31", "ticker": "ABF-IBIF", "type": "Opening", "units": 100.0, "price_native": 52000.0, "currency": "IDR", "amount_used": 5200000.0, "fx_opt_missing": False, "fx_used": 1.0, "amount_idr": 5200000.0, "net_invested_idr": 5200000.0, "units_change": 100.0, "errors": []},
        {"row": 19, "date": "2026-11-05", "ticker": "SUCOR-USD", "type": "Buy", "units": 2000.0, "price_native": 1.05, "currency": "USD", "amount_used": 2100.0, "fx_opt_missing": False, "fx_used": 16000.0, "amount_idr": 33600000.0, "net_invested_idr": 33600000.0, "units_change": 2000.0, "errors": []},
        {"row": 22, "date": "2026-11-13", "ticker": "FUSD", "type": "Buy", "units": 10.0, "price_native": 13.0, "currency": "USD", "amount_used": 130.0, "fx_opt_missing": False, "fx_used": 16000.0, "amount_idr": 2080000.0, "net_invested_idr": 2080000.0, "units_change": 10.0, "errors": []},
        {"row": 23, "date": "2026-11-13", "ticker": "USD-IBKR", "type": "Buy", "units": 5.0, "price_native": 1.0, "currency": "USD", "amount_used": 5.0, "fx_opt_missing": False, "fx_used": 16000.0, "amount_idr": 80000.0, "net_invested_idr": 80000.0, "units_change": 5.0, "errors": []},
        {"row": 24, "date": "2026-11-23", "ticker": "HDV", "type": "Dividend", "units": None, "price_native": None, "currency": "USD", "amount_used": 2.50, "fx_opt_missing": True, "fx_used": None, "amount_idr": None, "net_invested_idr": 0.0, "units_change": 0.0, "errors": []},
        {"row": 25, "date": "2026-12-10", "ticker": "USDC", "type": "Buy", "units": 250.0, "price_native": 1.0, "currency": "USD", "amount_used": 250.0, "fx_opt_missing": False, "fx_used": 16000.0, "amount_idr": 4000000.0, "net_invested_idr": 4000000.0, "units_change": 250.0, "errors": []},
        {"row": 26, "date": "2026-12-10", "ticker": "LION-SGD", "type": "Buy", "units": 480.0, "price_native": None, "currency": "SGD", "amount_used": 740.0, "fx_opt_missing": False, "fx_used": 12000.0, "amount_idr": 8880000.0, "net_invested_idr": 8880000.0, "units_change": 480.0, "errors": []},
        {"row": 27, "date": "2026-12-10", "ticker": "ES3", "type": "Buy", "units": 20.0, "price_native": 4.80, "currency": "SGD", "amount_used": 96.0, "fx_opt_missing": False, "fx_used": 12437.5, "amount_idr": 1194000.0, "net_invested_idr": 1194000.0, "units_change": 20.0, "errors": []},
    ]

    monthly = [
        {"row": 9, "start_date": "2027-03-01", "end_date": "2027-03-31", "label": "2027-03", "plan_new_idr": 10000000.0},
        {"row": 10, "start_date": "2027-04-01", "end_date": "2027-04-30", "label": "2027-04", "plan_new_idr": 5000000.0},
        {"row": 15, "start_date": "2027-09-01", "end_date": "2027-09-30", "label": "2027-09", "plan_new_idr": 50000000.0},
        {"row": 18, "start_date": "2027-12-01", "end_date": "2027-12-31", "label": "2027-12", "plan_new_idr": 40000000.0},
    ]

    portfolio = {
        "schema_version": 1,
        "source": "local_xlsx",
        "as_of": as_of,
        "warnings": [],
        "dashboard": {
            "currency_targets": {
                "IDR": {"target": 0.10},
                "USD": {"target": 0.55},
                "SGD": {"target": 0.25},
                "CHF": {"target": 0.10},
            },
            "no_new_buys_currencies": ["CHF"],
        },
        "holdings": holdings,
        "holdings_total": {"value_idr": sheet_tot},
        "transactions": txns,
        "prices": [
            {"row": 19, "ticker": "USDC", "parsed_apr": 0.0525, "errors": []},
        ],
        "fx_rates": {"USD": {"used": 16000.0}, "SGD": {"used": 12000.0}, "CHF": {"used": 19000.0}},
        "monthly": monthly,
        "pnl_history": [],
    }
    return portfolio, instruments


def test_full_analytics_invariants_and_zero_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_net(*args, **kwargs):
        raise AssertionError("Network call attempted with offline_cache_dir!")

    monkeypatch.setattr(urllib.request, "urlopen", _no_net)
    monkeypatch.setattr(requests.Session, "get", _no_net)

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    portfolio, instruments = _build_synthetic_fixture(cache_dir)

    summary, snapshot, md_text = run_analytics(
        portfolio=portfolio,
        instruments_raw=instruments,
        as_of_wib=dt.date(2026, 12, 22),
        mode="weekly",
        offline_cache_dir=cache_dir,
    )

    # Strict JSON valid (no NaN/Inf)
    dumped = json.dumps(summary, allow_nan=False)
    assert len(dumped) > 1000

    # F4: Reconciliation & replay invariants
    rec = summary["reconciliation"]
    assert rec["tx_replay_unit_max_err"] < 1e-4
    assert rec["tx_replay_cost_max_err"] < 1.0
    assert abs(rec["total_delta_idr"] - (rec["price_delta_idr"] + rec["fx_delta_idr"])) < 1.0
    for rh in rec["holdings"]:
        assert abs(rh["total_delta_idr"] - (rh["price_delta_idr"] + rh["fx_delta_idr"])) < 1e-4
    assert abs(sum(rh["weight_rebuilt"] for rh in rec["holdings"]) - 1.0) < 1e-6

    es3_rec = next(h for h in rec["holdings"] if h["ticker"] == "ES3")
    assert es3_rec["price_delta_idr"] < -100000.0  # 50 * (4.50 - 4.80) * 12000.0 = -180.0k

    # F5: Performance & benchmarks
    perf = summary["performance"]
    assert perf["short_history_caveat"] is not None
    assert perf["modified_dietz_idr"] is not None
    assert set(perf["benchmark_returns"].keys()) == {"BM_IDR_RF", "BM_USD_CASH", "BM_TARGET_BASKET"}

    # F6: Risk, Euler RC, VaR/CVaR, Stress tests
    risk = summary["risk"]
    assert abs(sum(e["pct_rc"] for e in risk["euler_rc"]) - 1.0) < 1e-6
    for k in ("1d_95", "1d_99", "1m_95", "1m_99"):
        vc = risk["var_cvar"][k]
        assert vc["cvar_param_pct"] >= vc["var_param_pct"] > 0.0
        assert vc["cvar_hist_pct"] >= vc["var_hist_pct"] >= 0.0
        assert pytest.approx(vc["var_param_idr"], rel=1e-6) == vc["var_param_pct"] * rec["rebuilt_total_idr"]

    stress_map = {s["id"]: s for s in risk["stress_tests"]}
    assert set(stress_map.keys()) == {
        "usdidr_minus_5_isolated",
        "usdidr_minus_5_broad",
        "equity_crash_spy15_qqq25",
        "rates_plus_50bps",
        "chf_minus_5",
    }
    # Broad -5% IDR appreciation hurts all FX holdings (~94.5%)
    assert stress_map["usdidr_minus_5_broad"]["impact_pct"] < -0.04
    # CHF -5% hurts only CHF (~13.8%) -> ~ -0.69%
    chf_w = next(h["weight_rebuilt"] for h in rec["holdings"] if h["ticker"] == "CHF")
    assert pytest.approx(stress_map["chf_minus_5"]["impact_pct"], rel=1e-6) == -0.05 * chf_w

    # F7: Carry & Dividend calendar (HDV K=12 monthly, VYM K=4 year-end guard)
    carry = summary["carry"]
    usdc_c = next(c for c in carry["holdings_carry"] if c["ticker"] == "USDC")
    assert usdc_c["source"] == "sheet_note"
    assert usdc_c["is_cash_distribution"] is True
    assert pytest.approx(usdc_c["net_yield_pct"], rel=1e-6) == 0.0525

    chf_be = next(b for b in carry["fx_breakeven"] if b["currency"] == "CHF")
    assert pytest.approx(chf_be["fx_breakeven_pct"], rel=1e-6) == (1.0 + 0.045) / 1.0 - 1.0

    div_map = {d["ticker"]: d for d in carry["dividend_calendar"]}
    assert div_map["HDV"]["cadence_k"] == 12
    assert div_map["VYM"]["cadence_k"] == 4
    # VYM sum of last 4 payouts (even though 2025-12-19 is >365d before 2026-12-22)
    assert pytest.approx(div_map["VYM"]["ttm_div_native"], rel=1e-6) == (0.94 + 0.86 + 0.98 + 0.88)

    # F8: Exposure & Meucci N_eff
    exp = summary["exposure"]
    assert len(exp["reclassifications"]) >= 2
    caf = summary["correlation_and_factors"]
    n_hold = len(caf["tickers"])
    assert 1.0 <= caf["n_eff_meucci_entropy"] <= n_hold
    assert 1.0 <= caf["n_eff_meucci_pr"] <= n_hold

    # F9: 2027 Water-filling solver
    reb = summary["rebalance_2027"]
    assert "not investment advice" in reb["disclaimer"].lower()
    for m in reb["monthly_schedule"]:
        assert m["allocations_idr"]["CHF"] == 0.0
        assert all(v >= -1e-9 for v in m["allocations_idr"].values())
        assert abs(sum(m["allocations_idr"].values()) - m["inflow_idr"]) < 1e-3

    # Markdown includes [proxy] tags
    assert "[proxy]" in md_text
    assert snapshot["as_of_wib"] == "2026-12-22"


def test_rates_plus_50bps_exact_bond_duration_convexity(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    instruments = yaml.safe_load((REPO_ROOT / "instruments.yaml").read_text(encoding="utf-8"))
    bdates = pd.bdate_range("2025-01-01", "2026-12-22").strftime("%Y-%m-%d").tolist()
    n_b = len(bdates)
    fk_rates = {d: {"IDR": 18000.0, "SGD": 1.30, "CHF": 0.86} for d in bdates}
    (cache_dir / "frankfurter_fx.json").write_text(json.dumps({"rates": fk_rates}), encoding="utf-8")
    _write_yahoo(cache_dir, "USDIDR=X", bdates, [18000.0] * n_b, currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "SGDIDR=X", bdates, [18000.0 / 1.3] * n_b, currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "CHFIDR=X", bdates, [18000.0 / 0.86] * n_b, currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "USDSGD=X", bdates, [1.3] * n_b, currency="SGD", tz_name="UTC")
    _write_yahoo(cache_dir, "USDCHF=X", bdates, [0.86] * n_b, currency="CHF", tz_name="UTC")
    for s in ("SPY", "QQQ", "^JKSE", "EMLC", "ES3.SI", "^TNX"):
        _write_yahoo(cache_dir, s, bdates, [100.0 + i * 0.01 for i in range(n_b)])

    portfolio = {
        "as_of": "2026-12-22",
        "holdings": [
            {"row": 14, "ticker": "ABF-IBIF", "asset_class": "Mutual fund (reksa dana)", "currency": "IDR", "units": 100.0, "net_invested_idr": 5000000.0, "price_native": 50000.0, "fx": 1.0, "value_idr": 5000000.0, "errors": []}
        ],
        "holdings_total": {"value_idr": 5000000.0},
        "transactions": [
            {"row": 5, "date": "2026-10-31", "ticker": "ABF-IBIF", "type": "Opening", "units": 100.0, "price_native": 50000.0, "currency": "IDR", "amount_used": 5000000.0, "fx_opt_missing": False, "fx_used": 1.0, "amount_idr": 5000000.0, "net_invested_idr": 5000000.0, "units_change": 100.0, "errors": []}
        ],
        "prices": [],
        "monthly": [],
    }
    summary, _, _ = run_analytics(portfolio, instruments, dt.date(2026, 12, 22), mode="weekly", offline_cache_dir=cache_dir)
    rates_st = next(s for s in summary["risk"]["stress_tests"] if s["id"] == "rates_plus_50bps")
    # D=5.5, C=40.0, dy=0.005 -> -5.5*0.005 + 0.5*40*(0.005^2) = -0.0270
    assert pytest.approx(rates_st["impact_pct"], rel=1e-9) == -0.0270


def test_snapshot_diffing_three_day_lifecycle(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    portfolio, instruments = _build_synthetic_fixture(cache_dir, as_of="2026-12-22")

    # Day 1: no prev_snapshot -> all anomalies in new_or_changed
    s1, snap1, _ = run_analytics(portfolio, instruments, dt.date(2026, 12, 22), prev_snapshot=None, offline_cache_dir=cache_dir)
    assert len(s1["sheet_checks"]["new_or_changed"]) == len(s1["sheet_checks"]["all_anomalies"])
    assert any(a["id"] == "stale_price:ES3" for a in s1["sheet_checks"]["new_or_changed"])

    # Day 2: ES3 market price drifts < 1% (4.50 -> 4.52 = +0.44%) -> suppressed!
    es3_p = cache_dir / "yahoo" / "ES3.SI_1d.json"
    es3_json = json.loads(es3_p.read_text(encoding="utf-8"))
    es3_json["chart"]["result"][0]["indicators"]["quote"][0]["close"][-1] = 4.52
    es3_json["chart"]["result"][0]["meta"]["regularMarketPrice"] = 4.52
    es3_p.write_text(json.dumps(es3_json), encoding="utf-8")

    s2, snap2, _ = run_analytics(portfolio, instruments, dt.date(2026, 12, 22), prev_snapshot=snap1, offline_cache_dir=cache_dir)
    assert s2["sheet_checks"]["new_or_changed"] == []
    assert s2["sheet_checks"]["resolved_ids"] == []

    # Day 3: ES3 drops > 1% vs Day 1/2 (4.52 -> 4.30 = -4.87%), AND USD-IBKR price is filled (resolved!)
    es3_json["chart"]["result"][0]["indicators"]["quote"][0]["close"][-1] = 4.30
    es3_json["chart"]["result"][0]["meta"]["regularMarketPrice"] = 4.30
    es3_p.write_text(json.dumps(es3_json), encoding="utf-8")
    for h in portfolio["holdings"]:
        if h["ticker"] == "USD-IBKR":
            h["price_native"] = 1.0

    s3, _, _ = run_analytics(portfolio, instruments, dt.date(2026, 12, 22), prev_snapshot=snap2, offline_cache_dir=cache_dir)
    new_ids = {a["id"] for a in s3["sheet_checks"]["new_or_changed"]}
    assert "stale_price:ES3" in new_ids
    assert "missing_price:USD-IBKR" in s3["sheet_checks"]["resolved_ids"]


def test_edge_cases_100pct_idr_cash_and_formula_errors(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    instruments = yaml.safe_load((REPO_ROOT / "instruments.yaml").read_text(encoding="utf-8"))
    bdates = pd.bdate_range("2026-01-01", "2026-12-22").strftime("%Y-%m-%d").tolist()
    n_b = len(bdates)
    fk_rates = {d: {"IDR": 18000.0, "SGD": 1.30, "CHF": 0.86} for d in bdates}
    (cache_dir / "frankfurter_fx.json").write_text(json.dumps({"rates": fk_rates}), encoding="utf-8")
    _write_yahoo(cache_dir, "USDIDR=X", bdates, [18000.0] * n_b, currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "SGDIDR=X", bdates, [18000.0 / 1.3] * n_b, currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "CHFIDR=X", bdates, [18000.0 / 0.86] * n_b, currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "USDSGD=X", bdates, [1.3] * n_b, currency="SGD", tz_name="UTC")
    _write_yahoo(cache_dir, "USDCHF=X", bdates, [0.86] * n_b, currency="CHF", tz_name="UTC")
    for s in ("SPY", "QQQ", "^JKSE", "EMLC", "ES3.SI", "^TNX"):
        _write_yahoo(cache_dir, s, bdates, [100.0] * n_b)

    # Custom 100% IDR zero-vol cash holding + formula error + empty monthly
    instruments["instruments"]["IDR-CASH"] = {
        "yahoo": None, "quote_ccy": "IDR", "econ_ccy": "IDR", "econ_class": "zero_cash", "risk_mode": "fx_only", "carry_apr": 0.0
    }
    portfolio = {
        "as_of": "2026-12-22",
        "holdings": [
            {"row": 5, "ticker": "IDR-CASH", "asset_class": "FX cash", "currency": "IDR", "units": 10000000.0, "net_invested_idr": 10000000.0, "price_native": 1.0, "fx": 1.0, "value_idr": 10000000.0, "errors": ["price_native:#N/A"]}
        ],
        "holdings_total": {"value_idr": 10000000.0},
        "transactions": [
            {"row": 5, "date": "2026-11-01", "ticker": "IDR-CASH", "type": "Buy", "units": 10000000.0, "price_native": 1.0, "currency": "IDR", "amount_used": 10000000.0, "fx_opt_missing": False, "fx_used": 1.0, "amount_idr": 10000000.0, "net_invested_idr": 10000000.0, "units_change": 10000000.0, "errors": []}
        ],
        "prices": [],
        "monthly": [],
    }
    summary, _, _ = run_analytics(portfolio, instruments, dt.date(2026, 12, 22), offline_cache_dir=cache_dir)
    json.dumps(summary, allow_nan=False)  # zero NaNs/Infs
    assert summary["performance"]["sharpe_lookthrough_252d"] is None
    assert pytest.approx(sum(e["pct_rc"] for e in summary["risk"]["euler_rc"]), rel=1e-9) == 1.0
    assert summary["correlation_and_factors"]["n_eff_meucci_entropy"] == 1.0
    assert summary["rebalance_2027"]["monthly_schedule"] == []
    assert any(a["code"] == "FORMULA_ERROR" for a in summary["sheet_checks"]["all_anomalies"])


def test_hdv_2y_quarterly_to_monthly_cadence_switch_and_vym_shift(tmp_path: Path) -> None:
    """Full 2Y quarterly->monthly cadence switch must not reach back 21 months; K=4 shift keeps 4 qtrs."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    portfolio, instruments = _build_synthetic_fixture(cache_dir, as_of="2026-12-23")
    bdates = pd.bdate_range("2024-01-02", "2026-12-23").strftime("%Y-%m-%d").tolist()
    n_b = len(bdates)

    # Steady $1.00/yr payout rate: $0.25/qtr across 2024-2026H1, then $0.0833/mo Jul-Dec 2026
    hdv_2y_divs = [
        ("2024-03-21", 0.25),
        ("2024-06-11", 0.25),
        ("2024-09-25", 0.25),
        ("2024-12-17", 0.25),
        ("2025-03-18", 0.25),
        ("2025-06-16", 0.25),
        ("2025-09-16", 0.25),
        ("2025-12-16", 0.25),
        ("2026-03-17", 0.25),
        ("2026-06-15", 0.25),
        ("2026-07-15", 0.0833),
        ("2026-08-19", 0.0833),
        ("2026-09-16", 0.0833),
        ("2026-10-21", 0.0833),
        ("2026-11-18", 0.0833),
        ("2026-12-15", 0.0833),
    ]
    _write_yahoo(
        cache_dir,
        "HDV",
        bdates,
        [29.97] * n_b,
        dividends=hdv_2y_divs,
        splits=[("2026-04-29", 5.0, 1.0, "5:1")],
    )

    summary, _, _ = run_analytics(
        portfolio, instruments, dt.date(2026, 12, 23), mode="weekly", offline_cache_dir=cache_dir
    )
    div_map = {d["ticker"]: d for d in summary["carry"]["dividend_calendar"]}
    hdv = div_map["HDV"]
    assert hdv["cadence_k"] == 12
    # Trailing <=350d from 2026-12-15 excludes 2025-12-16 (364d) and earlier -> 2*0.25 + 6*0.0833 = 0.9998
    assert pytest.approx(hdv["ttm_div_native"], abs=1e-4) == 0.9998
    assert pytest.approx(hdv["ttm_yield_pct"], abs=1e-4) == 0.9998 / 29.97

    # VYM year-end shift (last_ex=2026-09-18, 4th-back 2025-12-19 is 273d <= 350d) keeps all 4 quarters
    vym = div_map["VYM"]
    assert vym["cadence_k"] == 4
    assert pytest.approx(vym["ttm_div_native"], rel=1e-6) == (0.94 + 0.86 + 0.98 + 0.88)
    assert vym["next_ex_date"] >= "2026-12-23"


def test_rebalance_empty_no_new_buys_and_zero_inflow_months(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    portfolio, instruments = _build_synthetic_fixture(cache_dir)

    # 1) Explicit empty list in instruments.yaml when dashboard omits no_new_buys_currencies
    portfolio_no_dash_freeze = json.loads(json.dumps(portfolio))
    portfolio_no_dash_freeze["dashboard"].pop("no_new_buys_currencies", None)
    portfolio_no_dash_freeze["dashboard"]["currency_targets"]["CHF"]["target"] = 0.30
    portfolio_no_dash_freeze["dashboard"]["currency_targets"]["USD"]["target"] = 0.40
    portfolio_no_dash_freeze["dashboard"]["currency_targets"]["SGD"]["target"] = 0.20
    portfolio_no_dash_freeze["monthly"] = [
        {"row": 7, "start_date": "2027-01-01", "end_date": "2027-01-31", "label": "2027-01", "plan_new_idr": 0.0},
        {"row": 8, "start_date": "2027-02-01", "end_date": "2027-02-28", "label": "2027-02", "plan_new_idr": 0.0},
    ] + portfolio_no_dash_freeze["monthly"]

    inst_unlocked = yaml.safe_load(yaml.dump(instruments))
    inst_unlocked["settings"]["no_new_buys_currencies"] = []
    summary1, _, _ = run_analytics(
        portfolio_no_dash_freeze, inst_unlocked, dt.date(2026, 12, 22), offline_cache_dir=cache_dir
    )
    reb1 = summary1["rebalance_2027"]
    assert reb1["no_new_buys"] == []
    assert sum(m["allocations_idr"]["CHF"] for m in reb1["monthly_schedule"]) > 1_000_000.0
    zero_months = [m for m in reb1["monthly_schedule"] if m["inflow_idr"] == 0.0]
    assert [m["month"] for m in zero_months] == ["2027-01", "2027-02"]
    for zm in zero_months:
        assert all(v == 0.0 for v in zm["allocations_idr"].values())

    # 2) Explicit empty list in Dashboard honors [] even when instruments.yaml has ["CHF"]
    portfolio_dash_empty = json.loads(json.dumps(portfolio_no_dash_freeze))
    portfolio_dash_empty["dashboard"]["no_new_buys_currencies"] = []
    summary2, _, _ = run_analytics(
        portfolio_dash_empty, instruments, dt.date(2026, 12, 22), offline_cache_dir=cache_dir
    )
    assert summary2["rebalance_2027"]["no_new_buys"] == []
    assert sum(m["allocations_idr"]["CHF"] for m in summary2["rebalance_2027"]["monthly_schedule"]) > 1_000_000.0


def test_corrupt_prev_snapshot_cli_surfaces_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import analytics as analytics_mod

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    portfolio, instruments = _build_synthetic_fixture(cache_dir)

    p_path = tmp_path / "portfolio.json"
    i_path = tmp_path / "instruments.yaml"
    bad_snap = tmp_path / "prev_snapshot.json"
    out_json = tmp_path / "quant_summary.json"
    out_md = tmp_path / "analytics_summary.md"
    out_snap = tmp_path / "daily_snapshot.json"

    p_path.write_text(json.dumps(portfolio), encoding="utf-8")
    i_path.write_text(yaml.dump(instruments), encoding="utf-8")
    bad_snap.write_text("{corrupt json", encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "analytics.py",
            "--portfolio", str(p_path),
            "--instruments", str(i_path),
            "--out-json", str(out_json),
            "--out-md", str(out_md),
            "--snapshot-out", str(out_snap),
            "--prev-snapshot", str(bad_snap),
            "--as-of", "2026-12-22",
            "--offline-cache", str(cache_dir),
        ],
    )
    analytics_mod.main()

    summary = json.loads(out_json.read_text(encoding="utf-8"))
    md_text = out_md.read_text(encoding="utf-8")
    assert any("--prev-snapshot" in w for w in summary["meta"]["warnings"])
    assert "## Warnings" in md_text
    assert "--prev-snapshot" in md_text


def test_twr_normalizes_negative_sell_and_handles_fee(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    instruments = yaml.safe_load((REPO_ROOT / "instruments.yaml").read_text(encoding="utf-8"))
    bdates = pd.bdate_range("2026-10-01", "2026-11-10").strftime("%Y-%m-%d").tolist()
    n_b = len(bdates)
    fk_rates = {d: {"IDR": 18000.0, "SGD": 1.30, "CHF": 0.86} for d in bdates}
    (cache_dir / "frankfurter_fx.json").write_text(json.dumps({"rates": fk_rates}), encoding="utf-8")
    _write_yahoo(cache_dir, "USDIDR=X", bdates, [18000.0] * n_b, currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "SGDIDR=X", bdates, [18000.0 / 1.3] * n_b, currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "CHFIDR=X", bdates, [18000.0 / 0.86] * n_b, currency="IDR", tz_name="UTC")
    _write_yahoo(cache_dir, "USDSGD=X", bdates, [1.3] * n_b, currency="SGD", tz_name="UTC")
    _write_yahoo(cache_dir, "USDCHF=X", bdates, [0.86] * n_b, currency="CHF", tz_name="UTC")
    for s in ("SPY", "QQQ", "^JKSE", "EMLC", "ES3.SI", "^TNX"):
        _write_yahoo(cache_dir, s, bdates, [100.0] * n_b)

    instruments["instruments"]["IDR-CASH"] = {
        "yahoo": None, "quote_ccy": "IDR", "econ_ccy": "IDR", "econ_class": "zero_cash", "risk_mode": "fx_only", "carry_apr": 0.0
    }
    portfolio = {
        "as_of": "2026-11-10",
        "holdings": [
            {"row": 5, "ticker": "IDR-CASH", "asset_class": "FX cash", "currency": "IDR", "units": 500000.0, "net_invested_idr": 550000.0, "price_native": 1.0, "fx": 1.0, "value_idr": 500000.0, "errors": []}
        ],
        "holdings_total": {"value_idr": 500000.0},
        "transactions": [
            {"row": 5, "date": "2026-10-30", "ticker": "IDR-CASH", "type": "Opening", "units": 1000000.0, "price_native": 1.0, "currency": "IDR", "amount_used": 1000000.0, "fx_opt_missing": False, "fx_used": 1.0, "amount_idr": 1000000.0, "net_invested_idr": 1000000.0, "units_change": 1000000.0, "errors": []},
            # Negative amount_idr on Sell must still subtract from cf_day via abs(c_idr)
            {"row": 6, "date": "2026-11-02", "ticker": "IDR-CASH", "type": "Sell", "units": -500000.0, "price_native": 1.0, "currency": "IDR", "amount_used": -500000.0, "fx_opt_missing": False, "fx_used": 1.0, "amount_idr": -500000.0, "net_invested_idr": -500000.0, "units_change": -500000.0, "errors": []},
            # Fee of 50,000 IDR creates a -10% drag on remaining 500,000 IDR
            {"row": 7, "date": "2026-11-05", "ticker": "IDR-CASH", "type": "Fee", "units": 0.0, "price_native": None, "currency": "IDR", "amount_used": 50000.0, "fx_opt_missing": False, "fx_used": 1.0, "amount_idr": 50000.0, "net_invested_idr": 50000.0, "units_change": 0.0, "errors": []},
        ],
        "prices": [],
        "monthly": [],
    }
    summary, _, _ = run_analytics(portfolio, instruments, dt.date(2026, 11, 10), offline_cache_dir=cache_dir)
    # 2026-11-02 Sell should be 0% return (not -100%); 2026-11-05 Fee should be -10% return
    assert pytest.approx(summary["performance"]["twr_since_inception"], abs=1e-6) == -0.10


def test_non_positive_yahoo_bars_and_none_markdown_formatting(tmp_path: Path) -> None:
    from analytics import render_analytics_markdown

    # 1) Multi-asset run with close=0.0, adjclose=0.0 at index -50 in SPY_1d.json + "5.25% APR" tx note fallback
    cache_dir = tmp_path / "cache_multi"
    cache_dir.mkdir()
    portfolio, instruments = _build_synthetic_fixture(cache_dir, as_of="2026-12-22")

    spy_p = cache_dir / "yahoo" / "SPY_1d.json"
    spy_json = json.loads(spy_p.read_text(encoding="utf-8"))
    spy_json["chart"]["result"][0]["indicators"]["quote"][0]["close"][-50] = 0.0
    spy_json["chart"]["result"][0]["indicators"]["adjclose"][0]["adjclose"][-50] = 0.0
    spy_p.write_text(json.dumps(spy_json), encoding="utf-8")

    # Subset portfolio to SPY, SGD, SUCOR-EQ, USDC (with Prices lacking parsed_apr and tx note "Yield Earn 5.25% APR")
    sub_tickers = {"SPY", "SGD", "SUCOR-EQ", "USDC"}
    multi_portfolio = json.loads(json.dumps(portfolio))
    multi_portfolio["holdings"] = [h for h in multi_portfolio["holdings"] if h["ticker"] in sub_tickers]
    multi_portfolio["holdings_total"] = {"value_idr": sum(h["value_idr"] for h in multi_portfolio["holdings"])}
    multi_portfolio["transactions"] = [t for t in multi_portfolio["transactions"] if t["ticker"] in sub_tickers]
    for t in multi_portfolio["transactions"]:
        if t["ticker"] == "USDC":
            t["note"] = "Yield Earn 5.25% APR"
    multi_portfolio["prices"] = []

    summary_m, _, md_m = run_analytics(
        multi_portfolio, instruments, dt.date(2026, 12, 22), mode="weekly", offline_cache_dir=cache_dir
    )
    json.dumps(summary_m, allow_nan=False)
    for w_key in ("20d", "60d", "252d"):
        assert math.isfinite(summary_m["risk"]["windows"][w_key]["vol_ann_idr"])
    for mv in summary_m["signals_and_regimes"]["movers"]:
        assert math.isfinite(mv["z_60d_idr"])
    for b_val in summary_m["correlation_and_factors"]["factor_betas"]["portfolio"].values():
        assert math.isfinite(b_val)
    assert math.isfinite(summary_m["correlation_and_factors"]["n_eff_meucci_entropy"])
    assert math.isfinite(summary_m["correlation_and_factors"]["n_eff_meucci_pr"])
    assert math.isfinite(summary_m["correlation_and_factors"]["n_eff_corr_unweighted_pr"])

    usdc_carry = next(c for c in summary_m["carry"]["holdings_carry"] if c["ticker"] == "USDC")
    assert usdc_carry["source"] == "sheet_note"
    assert pytest.approx(usdc_carry["net_yield_pct"], rel=1e-6) == 0.0525
    assert "Quant Analytics Summary" in md_m

    # 2) Single-asset (SPY-only) run with close=0.0, adjclose=0.0 at index -50
    single_portfolio = json.loads(json.dumps(portfolio))
    single_portfolio["holdings"] = [h for h in single_portfolio["holdings"] if h["ticker"] == "SPY"]
    single_portfolio["holdings_total"] = {"value_idr": single_portfolio["holdings"][0]["value_idr"]}
    single_portfolio["transactions"] = [t for t in single_portfolio["transactions"] if t["ticker"] == "SPY"]
    single_portfolio["prices"] = []

    summary_s, _, _ = run_analytics(
        single_portfolio, instruments, dt.date(2026, 12, 22), mode="weekly", offline_cache_dir=cache_dir
    )
    json.dumps(summary_s, allow_nan=False)
    assert math.isfinite(summary_s["risk"]["windows"]["252d"]["vol_ann_idr"])
    assert math.isfinite(summary_s["correlation_and_factors"]["n_eff_meucci_entropy"])

    # 3) Direct render_analytics_markdown(summary) with None injected across all guarded format sites
    none_summary = json.loads(json.dumps(summary_m))
    none_summary["reconciliation"]["tx_replay_unit_max_err"] = None
    none_summary["reconciliation"]["tx_replay_cost_max_err"] = None
    none_summary["reconciliation"]["holdings"][0]["total_delta_idr"] = None
    none_summary["performance"]["sharpe_lookthrough_252d"] = None
    none_summary["performance"]["sortino_lookthrough_252d"] = 1.25
    none_summary["correlation_and_factors"]["n_eff_meucci_entropy"] = None
    none_summary["correlation_and_factors"]["n_eff_meucci_pr"] = None
    none_summary["correlation_and_factors"]["n_eff_corr_unweighted_pr"] = None
    none_summary["correlation_and_factors"]["factor_betas"]["portfolio"]["SPY"] = None
    none_summary["correlation_and_factors"]["factor_betas"]["multi_r2"] = None
    none_summary["signals_and_regimes"]["movers"][0]["flagged"] = True
    none_summary["signals_and_regimes"]["movers"][0]["z_60d_idr"] = None
    none_summary["signals_and_regimes"]["fx_regimes"][0]["spot"] = None
    none_summary["signals_and_regimes"]["fx_regimes"][0]["pct_rank_1y"] = None
    none_summary["signals_and_regimes"]["fx_regimes"][0]["pct_rank_3y"] = None

    rendered = render_analytics_markdown(none_summary)
    assert "N/A units, N/A IDR" in rendered
    assert "Sharpe N/A | Sortino 1.25" in rendered
    assert "Meucci Entropy N_eff = N/A (PR=N/A, Unweighted Corr PR=N/A)" in rendered
    assert "SPY=N/A" in rendered
    assert "Multi R²=N/A" in rendered
    assert "z_idr=N/A" in rendered
    assert "N/A (1Y pct=N/A%, 3Y pct=N/A%" in rendered


