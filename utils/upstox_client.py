import gzip
import io
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import pandas as pd
import requests

logger = logging.getLogger(__name__)

_INSTRUMENT_MAP: Dict[str, str] = {}
_SESSION: Optional[requests.Session] = None
_BASE_URL = "https://api.upstox.com/v2"
_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"


def _get_session() -> requests.Session:
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
    return _SESSION


def is_configured() -> bool:
    """Return True if UPSTOX_ACCESS_TOKEN is set in the environment."""
    return bool(os.getenv("UPSTOX_ACCESS_TOKEN", "").strip())


def _load_instrument_map() -> Dict[str, str]:
    """Download and cache NSE Equity symbol -> instrument_key mapping."""
    global _INSTRUMENT_MAP
    if _INSTRUMENT_MAP:
        return _INSTRUMENT_MAP

    try:
        resp = requests.get(_INSTRUMENTS_URL, timeout=15)
        resp.raise_for_status()
        with gzip.GzipFile(fileobj=io.BytesIO(resp.content)) as gz:
            instruments = json.load(gz)
        _INSTRUMENT_MAP = {
            item["trading_symbol"]: item["instrument_key"]
            for item in instruments
            if item.get("segment") == "NSE_EQ" and item.get("instrument_type") == "EQ"
        }
        logger.info(f"Loaded {len(_INSTRUMENT_MAP)} NSE_EQ instruments from Upstox.")
    except Exception as e:
        logger.error(f"Failed to load Upstox NSE instruments: {e}")
    return _INSTRUMENT_MAP


_INDEX_KEYS = {"^NSEI": "NSE_INDEX|Nifty 50"}


def get_instrument_key(symbol: str) -> Optional[str]:
    """Resolve a ticker like 'RELIANCE.NS', 'RELIANCE', or '^NSEI' to an Upstox instrument_key."""
    upper = symbol.strip().upper()
    if upper in _INDEX_KEYS:
        return _INDEX_KEYS[upper]
    clean = upper.replace(".NS", "").replace(".BO", "")
    return _load_instrument_map().get(clean)


def _candles_to_df(candles: list) -> pd.DataFrame:
    """Convert Upstox candle array [[ts, o, h, l, c, v, oi], ...] to OHLCV DataFrame."""
    if not candles:
        return pd.DataFrame()
    df = pd.DataFrame(candles, columns=["Timestamp", "Open", "High", "Low", "Close", "Volume", "OI"])
    df["Timestamp"] = pd.to_datetime(df["Timestamp"])
    df = df.set_index("Timestamp").sort_index()
    if df.index.tz is None:
        df.index = df.index.tz_localize("Asia/Kolkata")
    else:
        df.index = df.index.tz_convert("Asia/Kolkata")
    return df[["Open", "High", "Low", "Close", "Volume"]].astype(float)


def fetch_intraday_upstox(symbol: str, interval: str = "5m", period: str = "5d") -> Optional[pd.DataFrame]:
    """
    Fetch historical + live intraday candles from Upstox v2 API.
    Supports intervals: 1m, 5m, 15m, 30m (resamples 1minute for 5m/15m).
    """
    token = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
    if not token:
        return None

    instrument_key = get_instrument_key(symbol)
    if not instrument_key:
        logger.warning(f"Upstox instrument_key not found for {symbol}")
        return None

    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    api_interval = "30minute" if interval == "30m" else "1minute"
    days = int(period.replace("d", "")) if period.endswith("d") and period[:-1].isdigit() else 5

    to_date = datetime.now().strftime("%Y-%m-%d")
    from_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

    frames = []
    session = _get_session()
    try:
        # 1. Historical candles (previous days)
        hist_url = f"{_BASE_URL}/historical-candle/{instrument_key}/{api_interval}/{to_date}/{from_date}"
        r_hist = session.get(hist_url, headers=headers, timeout=10)
        if r_hist.status_code == 200:
            candles = r_hist.json().get("data", {}).get("candles", [])
            if candles:
                frames.append(_candles_to_df(candles))

        # 2. Today's live intraday candles
        intra_url = f"{_BASE_URL}/historical-candle/intraday/{instrument_key}/{api_interval}"
        r_intra = session.get(intra_url, headers=headers, timeout=10)
        if r_intra.status_code == 200:
            candles = r_intra.json().get("data", {}).get("candles", [])
            if candles:
                frames.append(_candles_to_df(candles))

        if not frames:
            return None

        df = pd.concat(frames)
        df = df[~df.index.duplicated(keep="last")].sort_index()

        # Resample if 5m or 15m requested
        if interval in ("5m", "15m"):
            rule = "5min" if interval == "5m" else "15min"
            df = df.resample(rule, origin="start_day", offset="15min").agg({
                "Open": "first",
                "High": "max",
                "Low": "min",
                "Close": "last",
                "Volume": "sum",
            }).dropna()

        return df if len(df) >= 30 else None

    except Exception as e:
        logger.error(f"Upstox fetch failed for {symbol}: {e}")
        return None


def fetch_batch_upstox(
    symbols: List[str],
    interval: str = "5m",
    period: str = "5d",
    max_workers: int = 8,
) -> Dict[str, pd.DataFrame]:
    """Concurrently fetch Upstox intraday data for a list of symbols."""
    if not is_configured() or not symbols:
        return {}

    # Pre-load instrument map once before fanning out threads
    _load_instrument_map()

    results: Dict[str, pd.DataFrame] = {}
    valid_symbols = [s for s in symbols if not s.startswith("^") or s.strip().upper() in _INDEX_KEYS]

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_sym = {
            executor.submit(fetch_intraday_upstox, sym, interval, period): sym
            for sym in valid_symbols
        }
        for future in as_completed(future_to_sym):
            sym = future_to_sym[future]
            try:
                df = future.result()
                if df is not None and not df.empty:
                    results[sym] = df
            except Exception as e:
                logger.error(f"Batch Upstox fetch error for {sym}: {e}")

    return results


def get_login_url(api_key: str, redirect_uri: str) -> str:
    """Build the Upstox v2 OAuth authorization URL."""
    from urllib.parse import urlencode
    params = urlencode({
        "response_type": "code",
        "client_id": api_key,
        "redirect_uri": redirect_uri,
    })
    return f"{_BASE_URL}/login/authorization/dialog?{params}"


def exchange_code_for_token(
    code: str,
    api_key: str,
    api_secret: str,
    redirect_uri: str,
) -> Optional[str]:
    """Exchange an Upstox OAuth authorization code for an access_token."""
    try:
        resp = requests.post(
            f"{_BASE_URL}/login/authorization/token",
            headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
            data={
                "code": code.strip(),
                "client_id": api_key.strip(),
                "client_secret": api_secret.strip(),
                "redirect_uri": redirect_uri.strip(),
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json().get("access_token")
    except Exception as e:
        logger.error(f"Upstox token exchange failed: {e}")
        return None
