"""
NUTS Algo — Data fetcher.

Loads price history from S3 CSVs via data_manager instead of downloading
120+ days of data from yfinance on every Lambda invocation.

Historical CSVs are populated once by bootstrap_historical.py and kept
up-to-date by the daily EventBridge cron (action='update_prices') which
calls data_manager.update_daily() for each ticker.

During market hours (9:30 AM – 4:00 PM ET, Mon–Fri), download_ticker()
also appends the current intraday snapshot price so that signal
calculations always reflect today's live price, not yesterday's close.
"""

import json
import os
import urllib.request
import numpy as np
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time as dtime
from typing import Optional
import pytz

# API keys are read from the environment (set FINNHUB_KEY / POLYGON_KEY on the Lambda
# and locally). The previously hard-coded keys were leaked in git history and must be
# rotated. A missing key degrades gracefully (the fetch raises and is caught below).
FINNHUB_KEY = os.environ.get("FINNHUB_KEY", "")
POLYGON_KEY = os.environ.get("POLYGON_KEY", "")


# ─────────────────────────────────────────────────────────────────────────────
# Canonical ticker list (22 tickers)
# ─────────────────────────────────────────────────────────────────────────────

ALL_TICKERS = [
    "BIL", "BND", "IEF", "QQQ", "SH", "SOXX", "SOXL",
    "SPY", "SPXL", "SQQQ", "TECL", "TLT", "TMF", "TQQQ",
    "UPRO", "UVXY", "VIXY", "VOX", "VTV", "XLF", "XLK", "XLP",
]

MIN_ROWS = 60
SERIES = {}   # ticker -> last dated S3 series loaded (tape.py replays official closes from it)

_ET = pytz.timezone("America/New_York")
_MARKET_OPEN        = dtime(9, 30)
_PRICE_INJECT_UNTIL = dtime(20, 0)   # inject until 8 PM ET — covers confirmed close before S3 cron updates


def _should_inject_live_price() -> bool:
    """Return True on weekdays from market open (9:30 ET) through 8 PM ET.

    Finnhub's 'c' field returns the official closing price after 4 PM,
    so this window ensures EOD prices are always correct before the S3 cron runs.
    """
    now_et = datetime.now(_ET)
    if now_et.weekday() >= 5:  # Saturday=5, Sunday=6
        return False
    return _MARKET_OPEN <= now_et.time() < _PRICE_INJECT_UNTIL


def _fetch_live_price(ticker: str) -> Optional[float]:
    """Fetch live price with 3-layer redundancy: Finnhub -> Polygon -> Yahoo.

    yfinance is intentionally skipped here — it is not thread-safe and
    produces corrupt/shared results when called concurrently from the
    ThreadPoolExecutor in download_all_tickers.
    """
    # 1. Finnhub (thread-safe REST call)
    try:
        if not FINNHUB_KEY:
            raise ValueError("no FINNHUB_KEY set")
        url = f"https://finnhub.io/api/v1/quote?symbol={ticker}&token={FINNHUB_KEY}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))
            if data.get("c") is not None and data["c"] > 0:
                return float(data["c"])
    except Exception as e:
        print(f"[data_fetcher] Finnhub failed for {ticker}: {e}")

    # 2. Polygon fallback
    try:
        if not POLYGON_KEY:
            raise ValueError("no POLYGON_KEY set")
        url = f"https://api.polygon.io/v2/last/trade/{ticker}?apiKey={POLYGON_KEY}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))
            if "results" in data and "p" in data["results"]:
                print(f"[data_fetcher] Used Polygon fallback for {ticker}")
                return float(data["results"]["p"])
    except Exception as e:
        print(f"[data_fetcher] Polygon failed for {ticker}: {e}")

    # 3. Yahoo (no key). The Lambda ran with no Finnhub/Polygon key from Jun to 19 Nov
    #    2026, so every intraday run silently used yesterday's close. Only a price
    #    traded today counts: on a market holiday Yahoo still returns the last close.
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=1d&interval=1d"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as response:
            meta = json.loads(response.read().decode("utf-8"))["chart"]["result"][0]["meta"]
        traded = datetime.fromtimestamp(meta["regularMarketTime"], _ET).date()
        if traded == datetime.now(_ET).date() and meta["regularMarketPrice"] > 0:
            return float(meta["regularMarketPrice"])
        print(f"[data_fetcher] Yahoo has no trade today for {ticker} (last {traded})")
    except Exception as e:
        print(f"[data_fetcher] Yahoo failed for {ticker}: {e}")

    return None


SPLIT_SUSPECT_MOVE = 0.20   # a one-day move this big triggers a split lookup


def _undo_unadjusted_splits(ticker: str, dates: list, prices: np.ndarray) -> np.ndarray:
    """Rescale stored rows that predate a split the S3 CSV hasn't absorbed yet.

    On a split day the live price is post-split while S3 is pre-split until the
    nightly update_prices reload — SOXX 3:1 on 5 Nov 2026 read as a 70% crash and
    fired Frontrunners -> SOXL. A >20% day in the last 10 bars asks Yahoo for the
    ticker's splits; a split only rescales when the raw jump at its date matches
    its ratio (so an already-adjusted history, or a real crash, is left alone).
    `dates` covers the stored rows; a trailing extra price is today's live one.
    """
    tail = prices[-11:]
    if not (np.abs(tail[1:] / tail[:-1] - 1) > SPLIT_SUSPECT_MOVE).any():
        return prices
    try:
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
               f"?range=3mo&interval=1d&events=split")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as response:
            res = json.loads(response.read().decode("utf-8"))["chart"]["result"][0]
        splits = (res.get("events") or {}).get("splits") or {}
    except Exception as e:
        print(f"[data_fetcher] {ticker}: split lookup failed after a big move: {e}")
        return prices
    prices = prices.copy()
    for s in splits.values():
        ratio = float(s["numerator"]) / float(s["denominator"])
        day = datetime.fromtimestamp(s["date"], _ET).strftime("%Y-%m-%d")
        k = sum(1 for d in dates if d < day)   # first post-split bar (live bar if not stored yet)
        if 0 < k < len(prices) and abs(prices[k - 1] / prices[k] / ratio - 1) < 0.35:
            prices[:k] = prices[:k] / ratio
            print(f"[data_fetcher] {ticker}: undid unadjusted {ratio:g}:1 split on {day}")
    return prices


# ─────────────────────────────────────────────────────────────────────────────
# Per-ticker loader
# ─────────────────────────────────────────────────────────────────────────────

def download_ticker(ticker: str) -> tuple:
    """
    Load closing prices for *ticker* from the S3 historical CSV.

    Returns:
        prices: np.ndarray of closing prices (float64, NaN stripped, oldest first)
        meta:   dict with rows, last_date, last_close

    Raises:
        FileNotFoundError: if the CSV hasn't been bootstrapped yet.
        ValueError:        if there are fewer than MIN_ROWS data points.
    """
    from data_manager import load_historical
    series = load_historical(ticker)   # raises FileNotFoundError if missing
    SERIES[ticker] = series

    prices = np.array(series.values, dtype=float)
    prices = prices[~np.isnan(prices)]
    last_date = series.index[-1]

    # During market hours, always inject the live intraday price.
    if _should_inject_live_price():
        live = _fetch_live_price(ticker)
        if live is not None:
            today_str = datetime.now(_ET).strftime("%Y-%m-%d")
            if series.index[-1] == today_str:
                # Bootstrap already wrote today's row — overwrite it with the current price.
                prices[-1] = live
                print(f"[data_fetcher] {ticker}: overwrote today's S3 price with live {live:.4f}")
            else:
                # Last S3 row is from a previous day — append today's live price.
                prices = np.append(prices, live)
                last_date = today_str
                print(f"[data_fetcher] {ticker}: appended live intraday price {live:.4f}")

    prices = _undo_unadjusted_splits(ticker, list(series.dropna().index), prices)

    if len(prices) < MIN_ROWS:
        raise ValueError(
            f"Insufficient data for {ticker}: {len(prices)} rows "
            f"(minimum {MIN_ROWS} required)"
        )

    last_close = round(float(prices[-1]), 4)

    meta = {
        "rows":       int(len(prices)),
        "last_date":  last_date,
        "last_close": last_close,
    }
    return prices, meta


# ─────────────────────────────────────────────────────────────────────────────
# Bulk loader
# ─────────────────────────────────────────────────────────────────────────────

def download_all_tickers() -> tuple:
    """
    Load all tickers in ALL_TICKERS from S3 in parallel.

    Returns:
        prices_dict:  {ticker: np.ndarray}
        data_quality: {ticker: {rows, last_date, last_close}}
        errors:       list of {ticker, error} for any failures
    """
    prices_dict  = {}
    data_quality = {}
    errors       = []

    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = {executor.submit(download_ticker, t): t for t in ALL_TICKERS}
        for future in as_completed(futures):
            ticker = futures[future]
            try:
                prices, meta = future.result()
                prices_dict[ticker]  = prices
                data_quality[ticker] = meta
            except Exception as exc:
                errors.append({"ticker": ticker, "error": str(exc)})

    return prices_dict, data_quality, errors
