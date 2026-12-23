"""Market & FX data ingestion for quant-agent v2.

Supports two execution modes:
- Live mode: Yahoo Finance v8 Chart API (1d + 1h + regularMarketPrice backfill,
  events=div,split), Frankfurter ECB primary 3Y+ FX, open.er-api.com live spot
  fallback, MAD + cross-rate Yahoo FX sanitizer, and optional Stooq fallback
  (<=4s timeout).
- Offline cache mode (`offline_cache_dir`): zero outbound HTTP calls; reads
  standardized upstream-format JSONs from `<dir>`.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_CHART_URL_FALLBACK = "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}"
FRANKFURTER_URL = "https://api.frankfurter.dev/v1/{start}..{end}?base=USD&symbols=IDR,SGD,CHF"
ER_API_URL = "https://open.er-api.com/v6/latest/USD"
STOOQ_URL = "https://stooq.com/q/d/l/?s={symbol}&i=d"

WIB_TZ = ZoneInfo("Asia/Jakarta")

STOOQ_MAP = {
    "VYM": "vym.us",
    "HDV": "hdv.us",
    "SPY": "spy.us",
    "QQQ": "qqq.us",
    "META": "meta.us",
    "FUSD.L": "fusd.uk",
    "ES3.SI": "es3.si",
    "EMLC": "emlc.us",
    "USDIDR=X": "usdidr",
    "USDSGD=X": "usdsgd",
    "USDCHF=X": "usdchf",
}


def safe_symbol(symbol: str) -> str:
    return symbol.replace("/", "_")


def _ts_to_exchange_date(ts: int | float, tz_name: str | None) -> str:
    utc_dt = dt.datetime.fromtimestamp(float(ts), tz=dt.timezone.utc)
    if tz_name:
        try:
            return utc_dt.astimezone(ZoneInfo(tz_name)).date().isoformat()
        except Exception:
            pass
    return utc_dt.date().isoformat()


def _is_valid_pos(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        f = float(val)
        return math.isfinite(f) and f > 0.0
    except (TypeError, ValueError):
        return False


def _is_finite_num(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


@dataclass
class TickerSeries:
    symbol: str
    currency: str | None
    close: pd.Series
    adjclose: pd.Series
    dividends: list[dict[str, Any]] = field(default_factory=list)
    splits: list[dict[str, Any]] = field(default_factory=list)
    regular_market_price: float | None = None
    regular_market_date: str | None = None
    source: str = "yahoo_v8"


@dataclass
class FXBundle:
    rates: pd.DataFrame  # columns: USDIDR, SGDIDR, CHFIDR indexed by ISO date str (business days)
    raw_usdidr_clean: pd.Series  # clean observation dates before ffill
    source: str
    spot_source: str
    warnings: list[str] = field(default_factory=list)


class MarketDataClient:
    """Unified Yahoo v8 + Frankfurter ECB + open.er-api + optional Stooq client."""

    def __init__(
        self,
        offline_cache_dir: str | Path | None = None,
        timeout: float = 12.0,
        stooq_timeout: float = 4.0,
    ) -> None:
        self.offline_cache_dir = Path(offline_cache_dir) if offline_cache_dir else None
        self.timeout = float(timeout)
        self.stooq_timeout = min(float(stooq_timeout), 4.0)
        self.warnings: list[str] = []
        self._json_cache: dict[str, Any] = {}
        self._ticker_cache: dict[str, TickerSeries | None] = {}
        self._session: requests.Session | None = None
        self._cffi_session: Any | None = None
        self._prefer_cffi: bool = False
        self._last_yahoo_ts: float = 0.0

    def _get_session(self) -> requests.Session:
        if self._session is None:
            s = requests.Session()
            s.headers.update(
                {
                    "User-Agent": BROWSER_UA,
                    "Accept": "application/json,text/csv,*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                }
            )
            self._session = s
        return self._session

    def _get_cffi_session(self) -> Any | None:
        if self._cffi_session is None:
            try:
                from curl_cffi import requests as cffi_requests

                self._cffi_session = cffi_requests.Session(impersonate="chrome")
            except Exception:
                self._cffi_session = False
        return None if self._cffi_session is False else self._cffi_session

    def _http_get_text(self, url: str, timeout: float | None = None, use_cffi: bool = False) -> str:
        if self.offline_cache_dir is not None:
            raise RuntimeError(f"Outbound HTTP blocked in offline-cache mode: {url}")
        t_out = self.timeout if timeout is None else timeout
        if use_cffi:
            cffi_sess = self._get_cffi_session()
            if cffi_sess is not None:
                resp = cffi_sess.get(url, timeout=t_out)
                resp.raise_for_status()
                return resp.text
        sess = self._get_session()
        resp = sess.get(url, timeout=t_out)
        if getattr(resp, "status_code", 200) == 429:
            cffi_sess = self._get_cffi_session()
            if cffi_sess is not None:
                self._prefer_cffi = True
                resp2 = cffi_sess.get(url, timeout=t_out)
                resp2.raise_for_status()
                return resp2.text
        resp.raise_for_status()
        return resp.text

    def _http_get_json(self, url: str, timeout: float | None = None, use_cffi: bool = False) -> dict[str, Any]:
        text = self._http_get_text(url, timeout=timeout, use_cffi=use_cffi)
        return json.loads(text)

    def _read_offline_json(self, rel_path: str) -> dict[str, Any] | None:
        if self.offline_cache_dir is None:
            return None
        path = self.offline_cache_dir / rel_path
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                self.warnings.append(f"Corrupt cache JSON (not object): {rel_path}")
                return None
            return data
        except Exception as exc:
            self.warnings.append(f"Failed reading cache JSON {rel_path}: {exc}")
            return None

    def _fetch_yahoo_raw(
        self, symbol: str, range_str: str = "3y", interval: str = "1d", events: str = "div,split"
    ) -> dict[str, Any] | None:
        cache_key = f"yahoo:{symbol}:{range_str}:{interval}:{events}"
        if cache_key in self._json_cache:
            return self._json_cache[cache_key]

        if self.offline_cache_dir is not None:
            rel = f"yahoo/{safe_symbol(symbol)}_{interval}.json"
            payload = self._read_offline_json(rel)
            self._json_cache[cache_key] = payload
            return payload

        encoded = urllib.parse.quote(symbol, safe="")
        suffix = f"?range={range_str}&interval={interval}"
        if events:
            suffix += f"&events={events}"

        elapsed = time.monotonic() - self._last_yahoo_ts
        if self._last_yahoo_ts > 0 and elapsed < 0.15:
            time.sleep(0.15 - elapsed)

        last_exc: Exception | None = None
        for attempt, base in enumerate((YAHOO_CHART_URL, YAHOO_CHART_URL_FALLBACK)):
            url = base.format(symbol=encoded) + suffix
            try:
                self._last_yahoo_ts = time.monotonic()
                payload = self._http_get_json(url, use_cffi=self._prefer_cffi)
                self._json_cache[cache_key] = payload
                return payload
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.5)
        self.warnings.append(f"Yahoo v8 fetch failed for {symbol} ({interval}): {last_exc}")
        self._json_cache[cache_key] = None
        return None

    def _parse_yahoo_bars(
        self, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], pd.Series, pd.Series, list[dict[str, Any]], list[dict[str, Any]]]:
        chart = payload.get("chart") or {}
        if chart.get("error"):
            raise ValueError(f"Yahoo chart error: {chart['error']}")
        results = chart.get("result") or []
        if not results:
            raise ValueError("Yahoo chart returned empty result")
        res = results[0]
        meta = res.get("meta") or {}
        tz_name = meta.get("exchangeTimezoneName")
        timestamps = res.get("timestamp") or []
        indicators = res.get("indicators") or {}
        quote_list = indicators.get("quote") or [{}]
        closes_raw = (quote_list[0] or {}).get("close") or []
        adj_list = indicators.get("adjclose") or []
        adj_raw = (adj_list[0] or {}).get("adjclose") if adj_list else None

        close_map: dict[str, float | None] = {}
        adj_map: dict[str, float | None] = {}
        for idx, ts in enumerate(timestamps):
            if not _is_finite_num(ts):
                continue
            d_str = _ts_to_exchange_date(ts, tz_name)
            c_val = closes_raw[idx] if idx < len(closes_raw) else None
            a_val = adj_raw[idx] if (adj_raw is not None and idx < len(adj_raw)) else c_val
            close_val = float(c_val) if _is_valid_pos(c_val) else None
            adj_val = float(a_val) if _is_valid_pos(a_val) else close_val
            # Keep last valid observation if duplicate date occurs; never overwrite valid with None
            if close_val is not None or d_str not in close_map:
                close_map[d_str] = close_val
            if adj_val is not None or d_str not in adj_map:
                adj_map[d_str] = adj_val

        close_ser = pd.Series(close_map, dtype="float64").sort_index()
        adj_ser = pd.Series(adj_map, dtype="float64").sort_index()

        events = res.get("events") or {}
        divs_raw = events.get("dividends") or {}
        dividends: list[dict[str, Any]] = []
        for _, item in sorted(divs_raw.items(), key=lambda kv: float(kv[1].get("date", 0))):
            if not isinstance(item, dict):
                continue
            amt = item.get("amount")
            d_ts = item.get("date")
            if _is_valid_pos(amt) and d_ts is not None:
                dividends.append(
                    {
                        "date": _ts_to_exchange_date(d_ts, tz_name),
                        "timestamp": float(d_ts),
                        "amount": float(amt),
                    }
                )

        splits_raw = events.get("splits") or {}
        splits: list[dict[str, Any]] = []
        for _, item in sorted(splits_raw.items(), key=lambda kv: float(kv[1].get("date", 0))):
            if not isinstance(item, dict):
                continue
            num = item.get("numerator")
            den = item.get("denominator")
            d_ts = item.get("date")
            if _is_valid_pos(num) and _is_valid_pos(den) and d_ts is not None:
                splits.append(
                    {
                        "date": _ts_to_exchange_date(d_ts, tz_name),
                        "timestamp": float(d_ts),
                        "numerator": float(num),
                        "denominator": float(den),
                        "ratio": float(num) / float(den),
                        "splitRatio": item.get("splitRatio"),
                    }
                )

        return meta, close_ser, adj_ser, dividends, splits

    def _adjust_dividends_for_splits(
        self,
        close_ser: pd.Series,
        dividends: list[dict[str, Any]],
        splits: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Ensure historical dividends are consistently split-adjusted.

        Yahoo v8 Chart usually returns split-adjusted `close` and split-adjusted
        `events.dividends`, while some fixtures or endpoints may emit unadjusted
        pre-split payouts. Detect unadjusted feeds without double-adjusting live
        Yahoo v8 payouts (such as HDV's 2026-04-29 5:1 split).
        """
        if not dividends or not splits:
            return dividends

        adjusted = [dict(d) for d in dividends]
        valid_close = close_ser.astype("float64").replace([np.inf, -np.inf], np.nan).dropna()
        valid_close = valid_close[valid_close > 0.0]

        for sp in splits:
            ratio = float(sp.get("ratio", 1.0))
            if abs(ratio - 1.0) < 1e-6 or ratio <= 0.0:
                continue
            sp_date = sp["date"]

            # Check whether `close` itself had an unadjusted jump across `sp_date`
            close_unadjusted = False
            if not valid_close.empty:
                pre_c = valid_close.loc[valid_close.index < sp_date]
                post_c = valid_close.loc[valid_close.index >= sp_date]
                if not pre_c.empty and not post_c.empty:
                    jump = float(pre_c.iloc[-1]) / float(post_c.iloc[0])
                    if ratio > 1.0 and jump >= 0.6 * ratio:
                        close_unadjusted = True
                    elif ratio < 1.0 and jump <= 1.6 * ratio:
                        close_unadjusted = True

            # Check dividend yield jump across split date if close was already adjusted
            div_unadjusted = False
            if not close_unadjusted and not valid_close.empty:
                pre_divs = [d for d in adjusted if d["date"] < sp_date]
                post_divs = [d for d in adjusted if d["date"] >= sp_date]
                if pre_divs and post_divs:
                    # Compare annualized or per-event payout normalized by price at event date
                    def _norm_yield(d_list: list[dict[str, Any]]) -> float:
                        vals = []
                        for item in d_list[-4:]:
                            sub = valid_close.loc[valid_close.index <= item["date"]]
                            px = float(sub.iloc[-1]) if not sub.empty else float(valid_close.iloc[0])
                            if px > 0:
                                vals.append(item["amount"] / px)
                        return float(np.median(vals)) if vals else 0.0

                    pre_y = _norm_yield(pre_divs)
                    post_y = _norm_yield(post_divs)
                    # Estimate pre/post cadence ratio so a 4->12 cadence shift isn't misread as split
                    pre_med_gap = (
                        float(
                            np.median(
                                [
                                    (
                                        dt.date.fromisoformat(pre_divs[i]["date"])
                                        - dt.date.fromisoformat(pre_divs[i - 1]["date"])
                                    ).days
                                    for i in range(1, len(pre_divs))
                                ]
                            )
                        )
                        if len(pre_divs) >= 2
                        else 90.0
                    )
                    post_med_gap = (
                        float(
                            np.median(
                                [
                                    (
                                        dt.date.fromisoformat(post_divs[i]["date"])
                                        - dt.date.fromisoformat(post_divs[i - 1]["date"])
                                    ).days
                                    for i in range(1, len(post_divs))
                                ]
                            )
                        )
                        if len(post_divs) >= 2
                        else 90.0
                    )
                    pre_ann_y = pre_y * (365.0 / max(pre_med_gap, 14.0))
                    post_ann_y = post_y * (365.0 / max(post_med_gap, 14.0))
                    if post_ann_y > 0 and ratio > 1.0 and (pre_ann_y / post_ann_y) >= 0.6 * ratio:
                        div_unadjusted = True
                    elif post_ann_y > 0 and ratio < 1.0 and (pre_ann_y / post_ann_y) <= 1.6 * ratio:
                        div_unadjusted = True

            if close_unadjusted or div_unadjusted:
                for d in adjusted:
                    if d["date"] < sp_date:
                        d["amount"] = d["amount"] / ratio

        return adjusted

    def _fetch_stooq_series(self, symbol: str) -> TickerSeries | None:
        if self.offline_cache_dir is not None:
            return None
        stooq_sym = STOOQ_MAP.get(symbol)
        if not stooq_sym:
            return None
        url = STOOQ_URL.format(symbol=urllib.parse.quote(stooq_sym, safe=""))
        try:
            csv_text = self._http_get_text(url, timeout=self.stooq_timeout)
            lines = [ln.strip() for ln in csv_text.splitlines() if ln.strip()]
            if len(lines) < 2 or not lines[0].lower().startswith("date,"):
                return None
            hdr = [h.strip().lower() for h in lines[0].split(",")]
            if "date" not in hdr or "close" not in hdr:
                return None
            idx_d = hdr.index("date")
            idx_c = hdr.index("close")
            vals: dict[str, float] = {}
            for ln in lines[1:]:
                parts = ln.split(",")
                if len(parts) <= max(idx_d, idx_c):
                    continue
                d_str = parts[idx_d].strip()
                c_str = parts[idx_c].strip()
                try:
                    dt.date.fromisoformat(d_str)
                    c_val = float(c_str)
                    if math.isfinite(c_val) and c_val > 0:
                        vals[d_str] = c_val
                except ValueError:
                    continue
            if not vals:
                return None
            ser = pd.Series(vals, dtype="float64").sort_index()
            return TickerSeries(
                symbol=symbol,
                currency=None,
                close=ser.copy(),
                adjclose=ser.copy(),
                source="stooq_fallback",
            )
        except Exception as exc:
            self.warnings.append(f"Stooq fallback failed for {symbol} (<= {self.stooq_timeout}s): {exc}")
            return None

    def get_ticker_series(
        self, symbol: str, as_of: dt.date | None = None
    ) -> TickerSeries | None:
        cache_key = f"{symbol}|{as_of.isoformat() if as_of else 'all'}"
        if cache_key in self._ticker_cache:
            return self._ticker_cache[cache_key]

        payload_1d = self._fetch_yahoo_raw(symbol, range_str="3y", interval="1d", events="div,split")
        if payload_1d is None:
            stooq = self._fetch_stooq_series(symbol)
            if stooq is not None and as_of is not None:
                cutoff = as_of.isoformat()
                stooq.close = stooq.close.loc[stooq.close.index <= cutoff]
                stooq.adjclose = stooq.adjclose.loc[stooq.adjclose.index <= cutoff]
            self._ticker_cache[cache_key] = stooq
            return stooq

        try:
            meta, close_ser, adj_ser, dividends, splits = self._parse_yahoo_bars(payload_1d)
        except Exception as exc:
            self.warnings.append(f"Failed parsing Yahoo 1d payload for {symbol}: {exc}")
            stooq = self._fetch_stooq_series(symbol)
            self._ticker_cache[cache_key] = stooq
            return stooq

        tz_name = meta.get("exchangeTimezoneName")
        reg_px_raw = meta.get("regularMarketPrice")
        reg_ts_raw = meta.get("regularMarketTime")
        reg_px = float(reg_px_raw) if _is_valid_pos(reg_px_raw) else None
        reg_date = _ts_to_exchange_date(reg_ts_raw, tz_name) if reg_ts_raw is not None else None

        cutoff = as_of.isoformat() if as_of is not None else None
        # Check if trailing bars have None/NaN or lag regularMarketTime
        tail_has_na = bool(close_ser.tail(5).isna().any()) if len(close_ser) > 0 else True
        valid_dates = close_ser.dropna().index
        last_valid_date = str(valid_dates[-1]) if len(valid_dates) > 0 else None
        lags_reg_mkt = (
            reg_date is not None
            and (cutoff is None or reg_date <= cutoff)
            and (last_valid_date is None or reg_date > last_valid_date)
        )

        if tail_has_na or lags_reg_mkt:
            payload_1h = self._fetch_yahoo_raw(symbol, range_str="10d", interval="1h", events="")
            if payload_1h is not None:
                try:
                    _, c_1h, _, _, _ = self._parse_yahoo_bars(payload_1h)
                    c_1h_valid = c_1h.dropna()
                    for d_str, px in c_1h_valid.items():
                        if cutoff is not None and str(d_str) > cutoff:
                            continue
                        if str(d_str) not in close_ser.index or pd.isna(close_ser.loc[d_str]):
                            close_ser.loc[str(d_str)] = float(px)
                            adj_ser.loc[str(d_str)] = float(px)
                    close_ser = close_ser.sort_index()
                    adj_ser = adj_ser.sort_index()
                except Exception as exc:
                    self.warnings.append(f"Failed parsing Yahoo 1h backfill for {symbol}: {exc}")

        # Apply regularMarketPrice if newer than last valid bar or filling missing reg_date
        if reg_px is not None and reg_date is not None:
            if cutoff is None or reg_date <= cutoff:
                valid_after_1h = close_ser.dropna().index
                last_1h_date = str(valid_after_1h[-1]) if len(valid_after_1h) > 0 else None
                if (
                    reg_date not in close_ser.index
                    or pd.isna(close_ser.loc[reg_date])
                    or (last_1h_date is not None and reg_date >= last_1h_date)
                ):
                    close_ser.loc[reg_date] = reg_px
                    adj_ser.loc[reg_date] = reg_px
                    close_ser = close_ser.sort_index()
                    adj_ser = adj_ser.sort_index()

        # Drop remaining None/NaN entries and clip to as_of
        close_ser = close_ser.dropna()
        adj_ser = adj_ser.reindex(close_ser.index).fillna(close_ser)
        if cutoff is not None:
            close_ser = close_ser.loc[close_ser.index <= cutoff]
            adj_ser = adj_ser.loc[adj_ser.index <= cutoff]
            dividends = [d for d in dividends if d["date"] <= cutoff]
            splits = [s for s in splits if s["date"] <= cutoff]

        dividends = self._adjust_dividends_for_splits(close_ser, dividends, splits)

        series = TickerSeries(
            symbol=symbol,
            currency=meta.get("currency"),
            close=close_ser,
            adjclose=adj_ser,
            dividends=dividends,
            splits=splits,
            regular_market_price=reg_px,
            regular_market_date=reg_date,
            source="yahoo_v8",
        )
        self._ticker_cache[cache_key] = series
        return series

    @staticmethod
    def sanitize_yahoo_usdidr(raw_ser: pd.Series) -> pd.Series:
        """Remove bogus FX spikes using 11-day centered log-return MAD & level median."""
        ser = raw_ser.astype("float64").replace([np.inf, -np.inf], np.nan).dropna().sort_index()
        ser = ser[ser > 0.0]
        if len(ser) < 5:
            return ser

        log_ret = np.log(ser / ser.shift(1))
        med_ret = log_ret.rolling(11, center=True, min_periods=3).median()
        mad = (log_ret - med_ret).abs().rolling(11, center=True, min_periods=3).median()
        mad = mad.clip(lower=0.0015).fillna(0.0015)

        med_lvl = ser.rolling(11, center=True, min_periods=3).median()

        flagged = pd.Series(False, index=ser.index)
        # Flag level deviations > 2% from 11-day centered median (catches 1-3 day spikes cleanly)
        level_dev = (ser / med_lvl - 1.0).abs() > 0.02
        flagged = flagged | level_dev.fillna(False)

        # Also check log-return MAD anomalies while avoiding flagging recovery bar after a spike
        mad_anom = (log_ret - med_ret).abs() > (4.0 * 1.4826 * mad)
        vals = ser.to_numpy(copy=True)
        flags_arr = flagged.to_numpy(copy=True)
        mad_arr = mad_anom.fillna(False).to_numpy()
        tail_start = max(1, len(vals) - 6)
        tail_pre_med: float | None = None
        for i in range(1, len(vals)):
            if flags_arr[i]:
                if i >= tail_start and tail_pre_med is None:
                    j = i - 1
                    while j >= 0 and flags_arr[j]:
                        j -= 1
                    if j >= 0:
                        tail_pre_med = float(np.median(vals[max(0, j - 10) : j + 1]))
                continue
            if i >= tail_start and flags_arr[i - 1] and tail_pre_med is not None:
                if abs(vals[i] / tail_pre_med - 1.0) > 0.02:
                    flags_arr[i] = True
                    continue
                tail_pre_med = None
            if mad_arr[i]:
                # If previous bar was flagged, check jump against last clean bar
                j = i - 1
                while j >= 0 and flags_arr[j]:
                    j -= 1
                if j >= 0:
                    ret_vs_clean = abs(math.log(vals[i] / vals[j]))
                    m_i = float(med_ret.iloc[i]) if pd.notna(med_ret.iloc[i]) else 0.0
                    mad_i = float(mad.iloc[i])
                    if abs(ret_vs_clean - m_i) <= 4.0 * 1.4826 * mad_i:
                        continue
                # If subsequent bars within 1-4 days revert toward pre-jump level, i is a spike
                ref_prev = vals[j] if j >= 0 else vals[i - 1]
                reverts = any(
                    abs(vals[k] - ref_prev) < 0.5 * abs(vals[i] - ref_prev)
                    for k in range(i + 1, min(len(vals), i + 5))
                )
                if reverts or bool(level_dev.iloc[i]):
                    flags_arr[i] = True
                elif i >= tail_start:
                    # Trailing-edge jump: check against clean pre-jump median so plateau isn't masked
                    pre_med = (
                        float(np.median(vals[max(0, j - 10) : j + 1]))
                        if j >= 0
                        else float(vals[i - 1])
                    )
                    if abs(vals[i] / pre_med - 1.0) > 0.02:
                        flags_arr[i] = True
                        tail_pre_med = pre_med

        cleaned = ser.copy()
        cleaned.iloc[flags_arr] = np.nan
        if cleaned.notna().sum() >= 2:
            cleaned = cleaned.interpolate(method="linear").ffill().bfill()
        else:
            cleaned = ser.copy()
        return cleaned

    @staticmethod
    def sanitize_single_jumps(raw_ser: pd.Series, max_jump: float = 0.025) -> pd.Series:
        """Sanitize single/short-window FX jumps > max_jump (e.g., 2.5%) for USDSGD/USDCHF."""
        ser = raw_ser.astype("float64").replace([np.inf, -np.inf], np.nan).dropna().sort_index()
        ser = ser[ser > 0.0]
        if len(ser) < 5:
            return ser
        med_lvl = ser.rolling(11, center=True, min_periods=3).median()
        pct_chg = (ser / ser.shift(1) - 1.0).abs()
        dev_med = (ser / med_lvl - 1.0).abs()
        flagged = (dev_med > max_jump).fillna(False)

        vals = ser.to_numpy()
        flags_arr = flagged.to_numpy(copy=True)
        tail_start = max(1, len(vals) - 6)
        tail_pre_med: float | None = None
        for i in range(1, len(vals)):
            if flags_arr[i]:
                if i >= tail_start and tail_pre_med is None:
                    j = i - 1
                    while j >= 0 and flags_arr[j]:
                        j -= 1
                    if j >= 0:
                        tail_pre_med = float(np.median(vals[max(0, j - 10) : j + 1]))
                continue
            if i >= tail_start and flags_arr[i - 1] and tail_pre_med is not None:
                if abs(vals[i] / tail_pre_med - 1.0) > max_jump:
                    flags_arr[i] = True
                    continue
                tail_pre_med = None
            if pct_chg.iloc[i] > max_jump:
                j = i - 1
                while j >= 0 and flags_arr[j]:
                    j -= 1
                ref_prev = vals[j] if j >= 0 else vals[i - 1]
                reverts = any(
                    abs(vals[k] - ref_prev) < 0.5 * abs(vals[i] - ref_prev)
                    for k in range(i + 1, min(len(vals), i + 5))
                )
                if reverts:
                    flags_arr[i] = True
                elif i >= tail_start:
                    pre_med = (
                        float(np.median(vals[max(0, j - 10) : j + 1]))
                        if j >= 0
                        else float(vals[i - 1])
                    )
                    if abs(vals[i] / pre_med - 1.0) > max_jump:
                        flags_arr[i] = True
                        tail_pre_med = pre_med

        cleaned = ser.copy()
        cleaned.iloc[flags_arr] = np.nan
        if cleaned.notna().sum() >= 2:
            cleaned = cleaned.interpolate(method="linear").ffill().bfill()
        else:
            cleaned = ser.copy()
        return cleaned

    def _fetch_frankfurter_fx(
        self, start_date: dt.date, end_date: dt.date
    ) -> pd.DataFrame | None:
        payload: dict[str, Any] | None = None
        if self.offline_cache_dir is not None:
            payload = self._read_offline_json("frankfurter_fx.json")
            if payload is None:
                return None
        else:
            url = FRANKFURTER_URL.format(start=start_date.isoformat(), end=end_date.isoformat())
            try:
                payload = self._http_get_json(url)
            except Exception as exc:
                self.warnings.append(f"Frankfurter ECB FX unavailable ({exc}); falling back to Yahoo FX")
                return None

        rates_raw = payload.get("rates")
        if not isinstance(rates_raw, dict) or not rates_raw:
            self.warnings.append("Frankfurter FX payload missing/empty 'rates'")
            return None

        cutoff = end_date.isoformat()
        rows: dict[str, dict[str, float]] = {}
        for d_str, r_dict in rates_raw.items():
            if not isinstance(r_dict, dict) or str(d_str) > cutoff:
                continue
            idr = r_dict.get("IDR")
            sgd = r_dict.get("SGD")
            chf = r_dict.get("CHF")
            if _is_valid_pos(idr) and _is_valid_pos(sgd) and _is_valid_pos(chf):
                idr_f, sgd_f, chf_f = float(idr), float(sgd), float(chf)
                rows[str(d_str)] = {
                    "USDIDR": idr_f,
                    "SGDIDR": idr_f / sgd_f,
                    "CHFIDR": idr_f / chf_f,
                }
        if not rows:
            self.warnings.append("Frankfurter FX payload had no valid IDR/SGD/CHF rows")
            return None

        df = pd.DataFrame.from_dict(rows, orient="index").sort_index()
        return df

    def _fetch_er_api_spot(self) -> dict[str, float] | None:
        payload: dict[str, Any] | None = None
        if self.offline_cache_dir is not None:
            payload = self._read_offline_json("er_api_latest.json")
            if payload is None:
                return None
        else:
            try:
                payload = self._http_get_json(ER_API_URL)
            except Exception as exc:
                self.warnings.append(f"open.er-api.com spot fetch failed: {exc}")
                return None

        rates = payload.get("rates")
        if not isinstance(rates, dict):
            return None
        idr, sgd, chf = rates.get("IDR"), rates.get("SGD"), rates.get("CHF")
        if _is_valid_pos(idr) and _is_valid_pos(sgd) and _is_valid_pos(chf):
            idr_f, sgd_f, chf_f = float(idr), float(sgd), float(chf)
            return {
                "USDIDR": idr_f,
                "SGDIDR": idr_f / sgd_f,
                "CHFIDR": idr_f / chf_f,
            }
        return None

    def get_fx_bundle(self, as_of: dt.date, lookback_days: int = 1120) -> FXBundle:
        """Build clean 3Y+ business-day FX rates (USDIDR, SGDIDR, CHFIDR)."""
        start_date = as_of - dt.timedelta(days=lookback_days)
        b_idx = pd.bdate_range(start=start_date, end=as_of).strftime("%Y-%m-%d")

        fk_df = self._fetch_frankfurter_fx(start_date=start_date, end_date=as_of)

        # Fetch Yahoo FX series (needed either for spot overlay or full fallback)
        y_usdidr = self.get_ticker_series("USDIDR=X", as_of=as_of)
        y_sgdidr = self.get_ticker_series("SGDIDR=X", as_of=as_of)
        y_chfidr = self.get_ticker_series("CHFIDR=X", as_of=as_of)
        y_usdsgd = self.get_ticker_series("USDSGD=X", as_of=as_of)
        y_usdchf = self.get_ticker_series("USDCHF=X", as_of=as_of)

        if fk_df is not None and not fk_df.empty:
            fx_source = "frankfurter_ecb"
            raw_clean = fk_df["USDIDR"].copy()
            last_hist_date = str(fk_df.index[-1])
            # Reindex onto unified business-day calendar and forward-fill ECB holidays
            all_idx = sorted(set(b_idx) | set(fk_df.index))
            df = fk_df.reindex(all_idx).ffill().bfill()
            df = df.reindex(b_idx).ffill().bfill()
        else:
            fx_source = "yahoo_mad_cleaned"
            self.warnings.append("Using Yahoo FX fallback with MAD & cross-rate sanitizer")
            if y_usdidr is None or y_usdidr.close.empty:
                raise RuntimeError("Neither Frankfurter ECB nor Yahoo USDIDR=X FX data is available")

            usdidr_clean = self.sanitize_yahoo_usdidr(y_usdidr.close)
            raw_clean = usdidr_clean.copy()
            last_hist_date = str(usdidr_clean.index[-1])

            usdsgd_clean = (
                self.sanitize_single_jumps(y_usdsgd.close, max_jump=0.025)
                if (y_usdsgd is not None and not y_usdsgd.close.empty)
                else None
            )
            usdchf_clean = (
                self.sanitize_single_jumps(y_usdchf.close, max_jump=0.025)
                if (y_usdchf is not None and not y_usdchf.close.empty)
                else None
            )

            all_idx = sorted(set(b_idx) | set(usdidr_clean.index))
            usdidr_b = usdidr_clean.reindex(all_idx).ffill().bfill().reindex(b_idx).ffill().bfill()

            if usdsgd_clean is not None and not usdsgd_clean.empty:
                usdsgd_b = usdsgd_clean.reindex(all_idx).ffill().bfill().reindex(b_idx).ffill().bfill()
                sgdidr_b = usdidr_b / usdsgd_b
            elif y_sgdidr is not None and not y_sgdidr.close.empty:
                sgdidr_clean = self.sanitize_yahoo_usdidr(y_sgdidr.close)
                sgdidr_b = sgdidr_clean.reindex(all_idx).ffill().bfill().reindex(b_idx).ffill().bfill()
            else:
                raise RuntimeError("No SGD FX data available in Yahoo fallback")

            if usdchf_clean is not None and not usdchf_clean.empty:
                usdchf_b = usdchf_clean.reindex(all_idx).ffill().bfill().reindex(b_idx).ffill().bfill()
                chfidr_b = usdidr_b / usdchf_b
            elif y_chfidr is not None and not y_chfidr.close.empty:
                chfidr_clean = self.sanitize_yahoo_usdidr(y_chfidr.close)
                chfidr_b = chfidr_clean.reindex(all_idx).ffill().bfill().reindex(b_idx).ffill().bfill()
            else:
                raise RuntimeError("No CHF FX data available in Yahoo fallback")

            df = pd.DataFrame(
                {"USDIDR": usdidr_b, "SGDIDR": sgdidr_b, "CHFIDR": chfidr_b},
                index=b_idx,
            )

        # Live Intraday Spot Overlay (only when spot_date <= as_of and >= last_hist_date)
        spot_source = fx_source
        as_of_str = as_of.isoformat()
        target_spot_date = df.index[-1]
        y_spot_date = y_usdidr.regular_market_date if y_usdidr is not None else None

        should_overlay = (
            y_usdidr is not None
            and y_usdidr.regular_market_price is not None
            and (
                y_spot_date is None
                or (y_spot_date <= as_of_str and y_spot_date >= last_hist_date)
            )
        )

        if should_overlay:
            spot_usd = y_usdidr.regular_market_price
            spot_sgd = (
                y_sgdidr.regular_market_price
                if (y_sgdidr is not None and y_sgdidr.regular_market_price is not None)
                else None
            )
            spot_chf = (
                y_chfidr.regular_market_price
                if (y_chfidr is not None and y_chfidr.regular_market_price is not None)
                else None
            )
            spot_usdsgd = (
                y_usdsgd.regular_market_price
                if (y_usdsgd is not None and y_usdsgd.regular_market_price is not None)
                else None
            )
            spot_usdchf = (
                y_usdchf.regular_market_price
                if (y_usdchf is not None and y_usdchf.regular_market_price is not None)
                else None
            )

            ref_date = y_spot_date or target_spot_date
            prior = df.loc[df.index < ref_date, "USDIDR"]
            prev_usdidr = float(prior.iloc[-1]) if not prior.empty else float(df["USDIDR"].iloc[-1])

            jump_ok = abs(spot_usd / prev_usdidr - 1.0) <= 0.025
            cross_sgd_ok = (
                spot_sgd is not None
                and spot_usdsgd is not None
                and spot_usdsgd > 0
                and abs(spot_sgd / (spot_usd / spot_usdsgd) - 1.0) <= 0.005
            )
            cross_chf_ok = (
                spot_chf is not None
                and spot_usdchf is not None
                and spot_usdchf > 0
                and abs(spot_chf / (spot_usd / spot_usdchf) - 1.0) <= 0.005
            )

            fill_dates = [d for d in df.index if d >= ref_date] or [target_spot_date]

            if jump_ok and cross_sgd_ok:
                for fd in fill_dates:
                    df.loc[fd, "USDIDR"] = spot_usd
                    df.loc[fd, "SGDIDR"] = spot_sgd
                    if cross_chf_ok and spot_chf is not None:
                        df.loc[fd, "CHFIDR"] = spot_chf
                    elif spot_usdchf is not None and spot_usdchf > 0:
                        df.loc[fd, "CHFIDR"] = spot_usd / spot_usdchf
                raw_clean.loc[ref_date] = spot_usd
                spot_source = "yahoo_regularMarketPrice"
            else:
                er_spot = self._fetch_er_api_spot()
                if er_spot is not None and abs(er_spot["USDIDR"] / prev_usdidr - 1.0) <= 0.05:
                    for fd in fill_dates:
                        df.loc[fd, "USDIDR"] = er_spot["USDIDR"]
                        df.loc[fd, "SGDIDR"] = er_spot["SGDIDR"]
                        df.loc[fd, "CHFIDR"] = er_spot["CHFIDR"]
                    raw_clean.loc[ref_date] = er_spot["USDIDR"]
                    spot_source = "open_er_api"
                    self.warnings.append(
                        "Yahoo FX spot failed cross-rate/jump check; used open.er-api.com spot"
                    )
                else:
                    spot_source = f"{fx_source}_close"
                    self.warnings.append(
                        "Yahoo FX spot failed cross-rate/jump check and open.er-api unavailable; kept historical close"
                    )

        return FXBundle(
            rates=df.sort_index(),
            raw_usdidr_clean=raw_clean.sort_index(),
            source=fx_source,
            spot_source=spot_source,
            warnings=list(self.warnings),
        )
