"""Deterministic offline unit & integration tests for market_data.py."""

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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from market_data import MarketDataClient, safe_symbol


def _epoch(d_str: str, hour: int = 14, minute: int = 30) -> int:
    d = dt.date.fromisoformat(d_str)
    return int(dt.datetime(d.year, d.month, d.day, hour, minute, tzinfo=dt.timezone.utc).timestamp())


def _make_yahoo_chart(
    symbol: str,
    dates: list[str],
    closes: list[float | None],
    adjcloses: list[float | None] | None = None,
    currency: str = "USD",
    tz_name: str = "America/New_York",
    reg_px: float | None = None,
    reg_date: str | None = None,
    dividends: list[tuple[str, float]] | None = None,
    splits: list[tuple[str, float, float, str]] | None = None,
) -> dict:
    ts = [_epoch(d) for d in dates]
    adj = adjcloses if adjcloses is not None else list(closes)
    meta = {
        "symbol": symbol,
        "currency": currency,
        "exchangeTimezoneName": tz_name,
    }
    if reg_px is not None:
        meta["regularMarketPrice"] = reg_px
    if reg_date is not None:
        meta["regularMarketTime"] = _epoch(reg_date, 21, 0)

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

    return {
        "chart": {
            "result": [
                {
                    "meta": meta,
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


def _write_cache(cache_dir: Path, rel: str, obj: dict | str) -> None:
    p = cache_dir / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(obj, str):
        p.write_text(obj, encoding="utf-8")
    else:
        p.write_text(json.dumps(obj), encoding="utf-8")


def test_offline_zero_network_and_safe_symbol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_net(*args, **kwargs):
        raise AssertionError("Outbound HTTP call attempted in offline mode!")

    monkeypatch.setattr(urllib.request, "urlopen", _no_net)
    monkeypatch.setattr(requests.Session, "get", _no_net)

    assert safe_symbol("^TNX") == "^TNX"
    assert safe_symbol("BRK/B") == "BRK_B"

    dates = ["2026-12-18", "2026-12-21", "2026-12-22"]
    _write_cache(
        tmp_path,
        "yahoo/FUSD.L_1d.json",
        _make_yahoo_chart(
            "FUSD.L",
            dates,
            [12.75, None, None],
            [12.75, None, None],
            currency="USD",
            tz_name="Europe/London",
            reg_px=12.9775,
            reg_date="2026-12-22",
        ),
    )
    _write_cache(
        tmp_path,
        "yahoo/FUSD.L_1h.json",
        _make_yahoo_chart(
            "FUSD.L",
            ["2026-12-21", "2026-12-22"],
            [13.0275, 12.95],
            tz_name="Europe/London",
        ),
    )

    client = MarketDataClient(offline_cache_dir=tmp_path)
    ts = client.get_ticker_series("FUSD.L", as_of=dt.date(2026, 12, 22))
    assert ts is not None
    assert ts.currency == "USD"
    # 2026-12-21 patched from 1h bar, 2026-12-22 patched with regularMarketPrice
    assert pytest.approx(ts.close.loc["2026-12-21"], rel=1e-6) == 13.0275
    assert pytest.approx(ts.close.loc["2026-12-22"], rel=1e-6) == 12.9775
    assert pytest.approx(ts.adjclose.loc["2026-12-22"], rel=1e-6) == 12.9775


def test_split_adjusted_dividends_both_yahoo_and_unadjusted(tmp_path: Path) -> None:
    dates = ["2026-03-17", "2026-04-28", "2026-04-29", "2026-06-15", "2026-07-15"]
    # Case A: Real Yahoo v8 style (close and dividends ALREADY split-adjusted)
    _write_cache(
        tmp_path,
        "yahoo/HDV_1d.json",
        _make_yahoo_chart(
            "HDV",
            dates,
            [26.5, 26.9, 27.0, 28.0, 29.0],
            dividends=[("2026-03-17", 0.1686), ("2026-06-15", 0.185), ("2026-07-15", 0.087)],
            splits=[("2026-04-29", 5.0, 1.0, "5:1")],
        ),
    )
    # Case B: Unadjusted close & unadjusted pre-split dividend
    _write_cache(
        tmp_path,
        "yahoo/UNADJ_1d.json",
        _make_yahoo_chart(
            "UNADJ",
            dates,
            [132.5, 134.5, 27.0, 28.0, 29.0],
            dividends=[("2026-03-17", 0.843), ("2026-06-15", 0.185)],
            splits=[("2026-04-29", 5.0, 1.0, "5:1")],
        ),
    )

    client = MarketDataClient(offline_cache_dir=tmp_path)
    hdv = client.get_ticker_series("HDV", as_of=dt.date(2026, 7, 15))
    assert hdv is not None
    # Must NOT double-divide already adjusted 0.1686
    assert pytest.approx(hdv.dividends[0]["amount"], rel=1e-6) == 0.1686

    unadj = client.get_ticker_series("UNADJ", as_of=dt.date(2026, 7, 15))
    assert unadj is not None
    # Must divide unadjusted pre-split 0.843 by 5.0 -> 0.1686
    assert pytest.approx(unadj.dividends[0]["amount"], rel=1e-6) == 0.1686


def test_frankfurter_primary_and_spot_overlay_er_api_fallback(tmp_path: Path) -> None:
    bdates = pd.bdate_range("2026-11-02", "2026-12-22").strftime("%Y-%m-%d").tolist()
    fk_rates = {}
    for i, d in enumerate(bdates[:-1]):  # up to 2026-12-21
        # Leave out one mid-week holiday to verify ffill
        if d == "2026-12-16":
            continue
        fk_rates[d] = {"IDR": 18400.0 + i, "SGD": 1.30, "CHF": 0.865}

    _write_cache(
        tmp_path,
        "frankfurter_fx.json",
        {"amount": 1.0, "base": "USD", "start_date": bdates[0], "end_date": bdates[-2], "rates": fk_rates},
    )
    # Yahoo spot has a bogus 4% spike on 2026-12-22 -> must reject and use er_api_latest.json
    _write_cache(
        tmp_path,
        "yahoo/USDIDR=X_1d.json",
        _make_yahoo_chart("USDIDR=X", bdates[:-1], [18400.0] * (len(bdates) - 1), currency="IDR", tz_name="UTC", reg_px=17600.0, reg_date="2026-12-22"),
    )
    _write_cache(
        tmp_path,
        "yahoo/SGDIDR=X_1d.json",
        _make_yahoo_chart("SGDIDR=X", bdates[:-1], [14153.8] * (len(bdates) - 1), currency="IDR", tz_name="UTC", reg_px=14155.0, reg_date="2026-12-22"),
    )
    _write_cache(
        tmp_path,
        "yahoo/CHFIDR=X_1d.json",
        _make_yahoo_chart("CHFIDR=X", bdates[:-1], [21271.6] * (len(bdates) - 1), currency="IDR", tz_name="UTC", reg_px=21280.0, reg_date="2026-12-22"),
    )
    _write_cache(
        tmp_path,
        "yahoo/USDSGD=X_1d.json",
        _make_yahoo_chart("USDSGD=X", bdates[:-1], [1.30] * (len(bdates) - 1), currency="SGD", tz_name="UTC", reg_px=1.301, reg_date="2026-12-22"),
    )
    _write_cache(
        tmp_path,
        "yahoo/USDCHF=X_1d.json",
        _make_yahoo_chart("USDCHF=X", bdates[:-1], [0.865] * (len(bdates) - 1), currency="CHF", tz_name="UTC", reg_px=0.866, reg_date="2026-12-22"),
    )
    _write_cache(
        tmp_path,
        "er_api_latest.json",
        {"result": "success", "base_code": "USD", "rates": {"IDR": 18440.0, "SGD": 1.3018, "CHF": 0.8660}},
    )

    client = MarketDataClient(offline_cache_dir=tmp_path)
    bundle = client.get_fx_bundle(as_of=dt.date(2026, 12, 22), lookback_days=60)
    assert bundle.source == "frankfurter_ecb"
    assert bundle.spot_source == "open_er_api"
    # Holiday 2026-12-16 forward-filled cleanly
    assert "2026-12-16" in bundle.rates.index
    assert pytest.approx(bundle.rates.loc["2026-12-22", "USDIDR"], rel=1e-6) == 18440.0
    assert pytest.approx(bundle.rates.loc["2026-12-22", "SGDIDR"], rel=1e-6) == 18440.0 / 1.3018
    assert pytest.approx(bundle.rates.loc["2026-12-22", "CHFIDR"], rel=1e-6) == 18440.0 / 0.8660


def test_yahoo_fx_fallback_mad_and_cross_rate_sanitizer(tmp_path: Path) -> None:
    # No frankfurter_fx.json -> forces Yahoo fallback + MAD cleaner
    bdates = pd.bdate_range("2026-10-01", "2026-12-22").strftime("%Y-%m-%d").tolist()
    n = len(bdates)
    usdidr = [18400.0 + i * 0.5 for i in range(n)]
    usdsgd = [1.30] * n
    usdchf = [0.865] * n
    sgdidr = [u / s for u, s in zip(usdidr, usdsgd)]
    chfidr = [u / c for u, c in zip(usdidr, usdchf)]

    # Inject -4.2% spikes in USDIDR (single and 2-day) + bogus SGDIDR + 4% jump in USDCHF
    spike_idx1 = 15
    spike_idx2 = 30
    usdidr_spiked = list(usdidr)
    usdidr_spiked[spike_idx1] = usdidr[spike_idx1] * 0.958
    usdidr_spiked[spike_idx2] = usdidr[spike_idx2] * 0.960
    usdidr_spiked[spike_idx2 + 1] = usdidr[spike_idx2 + 1] * 0.962
    sgdidr[spike_idx1] = sgdidr[spike_idx1] * 0.95
    usdchf[20] = usdchf[20] * 0.955

    _write_cache(tmp_path, "yahoo/USDIDR=X_1d.json", _make_yahoo_chart("USDIDR=X", bdates, usdidr_spiked, currency="IDR", tz_name="UTC"))
    _write_cache(tmp_path, "yahoo/SGDIDR=X_1d.json", _make_yahoo_chart("SGDIDR=X", bdates, sgdidr, currency="IDR", tz_name="UTC"))
    _write_cache(tmp_path, "yahoo/CHFIDR=X_1d.json", _make_yahoo_chart("CHFIDR=X", bdates, chfidr, currency="IDR", tz_name="UTC"))
    _write_cache(tmp_path, "yahoo/USDSGD=X_1d.json", _make_yahoo_chart("USDSGD=X", bdates, usdsgd, currency="SGD", tz_name="UTC"))
    _write_cache(tmp_path, "yahoo/USDCHF=X_1d.json", _make_yahoo_chart("USDCHF=X", bdates, usdchf, currency="CHF", tz_name="UTC"))

    client = MarketDataClient(offline_cache_dir=tmp_path)
    bundle = client.get_fx_bundle(as_of=dt.date(2026, 12, 22), lookback_days=90)
    assert bundle.source == "yahoo_mad_cleaned"

    # Cleaned series must have zero jumps > 1.5%
    pct_jumps = bundle.rates["USDIDR"].pct_change().dropna().abs()
    assert float(pct_jumps.max()) < 0.015
    # Reconstructed cross rates must match clean ratios
    assert pytest.approx(bundle.rates.loc[bdates[20], "CHFIDR"], rel=1e-3) == (
        bundle.rates.loc[bdates[20], "USDIDR"] / 0.865
    )


def test_corrupt_cache_and_stooq_timeout_fail_soft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_cache(tmp_path, "yahoo/BAD_1d.json", "{not valid json")
    _write_cache(tmp_path, "frankfurter_fx.json", "{bad")

    client = MarketDataClient(offline_cache_dir=tmp_path)
    assert client.get_ticker_series("BAD") is None
    assert len(client.warnings) >= 1

    # Live mode Stooq timeout <= 4s fails softly (returns None, does not crash)
    def _timeout(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", _timeout)
    monkeypatch.setattr(requests.Session, "get", _timeout)
    live_client = MarketDataClient(offline_cache_dir=None, timeout=2.0, stooq_timeout=10.0)
    assert live_client.stooq_timeout == 4.0
    assert live_client.get_ticker_series("SPY") is None
    assert any("Stooq fallback failed" in w for w in live_client.warnings)


def test_fx_sanitizer_trailing_3d_4d_clusters_permanent_shift_and_mid_spikes() -> None:
    bdates = pd.bdate_range("2026-08-03", periods=100).strftime("%Y-%m-%d").tolist()
    base = pd.Series([18400.0 + i * 0.2 for i in range(100)], index=bdates, dtype="float64")

    # (a) Trailing 3d and 4d +4% spike clusters ending at as_of -> residual < 1%
    for cluster_len in (3, 4):
        spiked = base.copy()
        spiked.iloc[-cluster_len:] = spiked.iloc[-cluster_len:] * 1.04
        cleaned_idr = MarketDataClient.sanitize_yahoo_usdidr(spiked)
        max_resid_idr = float((cleaned_idr / base - 1.0).abs().max())
        assert max_resid_idr < 0.01

        sgd_base = pd.Series([1.30] * 100, index=bdates, dtype="float64")
        sgd_spiked = sgd_base.copy()
        sgd_spiked.iloc[-cluster_len:] = sgd_spiked.iloc[-cluster_len:] * 1.04
        cleaned_sgd = MarketDataClient.sanitize_single_jumps(sgd_spiked)
        max_resid_sgd = float((cleaned_sgd / sgd_base - 1.0).abs().max())
        assert max_resid_sgd < 0.01

    # (b) Mid-series non-reverting +1.5% permanent macro FX step shift preserved
    shifted = base.copy()
    shifted.iloc[50:] = shifted.iloc[50:] * 1.015
    cleaned_shift = MarketDataClient.sanitize_yahoo_usdidr(shifted)
    assert float((cleaned_shift / shifted - 1.0).abs().max()) < 1e-4

    # (c) Mid-series 1d and 4d +4% spikes still cleaned (< 1% residual)
    mid_1d = base.copy()
    mid_1d.iloc[40] = mid_1d.iloc[40] * 1.04
    cleaned_mid_1d = MarketDataClient.sanitize_yahoo_usdidr(mid_1d)
    assert float((cleaned_mid_1d / base - 1.0).abs().max()) < 0.01

    mid_4d = base.copy()
    mid_4d.iloc[40:44] = mid_4d.iloc[40:44] * 1.04
    cleaned_mid_4d = MarketDataClient.sanitize_yahoo_usdidr(mid_4d)
    assert float((cleaned_mid_4d / base - 1.0).abs().max()) < 0.01


def test_parse_yahoo_bars_does_not_overwrite_valid_with_none(tmp_path: Path) -> None:
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {"symbol": "FUSD.L", "currency": "USD", "exchangeTimezoneName": "Europe/London"},
                    "timestamp": [_epoch("2026-12-22", 10, 0), _epoch("2026-12-22", 16, 0)],
                    "indicators": {
                        "quote": [{"close": [13.02, None]}],
                        "adjclose": [{"adjclose": [13.02, None]}],
                    },
                    "events": {},
                }
            ],
            "error": None,
        }
    }
    client = MarketDataClient(offline_cache_dir=tmp_path)
    _, close_ser, adj_ser, _, _ = client._parse_yahoo_bars(payload)
    assert pytest.approx(close_ser.loc["2026-12-22"], rel=1e-9) == 13.02
    assert pytest.approx(adj_ser.loc["2026-12-22"], rel=1e-9) == 13.02


def test_parse_yahoo_bars_rejects_non_positive_and_backfills_1h(tmp_path: Path) -> None:
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {"symbol": "TEST", "currency": "USD", "exchangeTimezoneName": "America/New_York"},
                    "timestamp": [
                        _epoch("2026-12-16"),
                        _epoch("2026-12-17"),
                        _epoch("2026-12-18"),
                        _epoch("2026-12-21"),
                    ],
                    "indicators": {
                        "quote": [{"close": [100.0, 0.0, -5.0, float("nan")]}],
                        "adjclose": [{"adjclose": [0.0, 0.0, -5.0, float("nan")]}],
                    },
                    "events": {},
                }
            ],
            "error": None,
        }
    }
    client = MarketDataClient(offline_cache_dir=tmp_path)
    _, close_ser, adj_ser, _, _ = client._parse_yahoo_bars(payload)
    assert pytest.approx(close_ser.loc["2026-12-16"], rel=1e-9) == 100.0
    # Valid close=100.0 with adjclose=0.0 falls back to 100.0
    assert pytest.approx(adj_ser.loc["2026-12-16"], rel=1e-9) == 100.0
    assert pd.isna(close_ser.loc["2026-12-17"])
    assert pd.isna(close_ser.loc["2026-12-18"])
    assert pd.isna(close_ser.loc["2026-12-21"])

    # Full get_ticker_series: mid-series 0.0 dropped, trailing 0.0 patched by 1h, and remaining 0.0 patched by regularMarketPrice
    dates_1d = ["2026-12-15", "2026-12-16", "2026-12-17", "2026-12-21", "2026-12-22"]
    _write_cache(
        tmp_path,
        "yahoo/TEST_1d.json",
        _make_yahoo_chart(
            "TEST",
            dates_1d,
            [99.0, 0.0, 101.0, 0.0, 0.0],
            [99.0, 0.0, 101.0, 0.0, 0.0],
            reg_px=103.5,
            reg_date="2026-12-22",
        ),
    )
    _write_cache(
        tmp_path,
        "yahoo/TEST_1h.json",
        _make_yahoo_chart(
            "TEST",
            ["2026-12-21", "2026-12-22"],
            [102.25, 0.0],
            [102.25, 0.0],
        ),
    )
    ts = client.get_ticker_series("TEST", as_of=dt.date(2026, 12, 22))
    assert ts is not None
    assert "2026-12-16" not in ts.close.index
    assert (ts.close > 0.0).all()
    assert (ts.adjclose > 0.0).all()
    assert pytest.approx(ts.close.loc["2026-12-21"], rel=1e-9) == 102.25
    assert pytest.approx(ts.close.loc["2026-12-22"], rel=1e-9) == 103.5


