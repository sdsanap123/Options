import yfinance as yf
import pandas as pd
import numpy as np
import logging
import requests
from typing import Dict, Optional, List, Tuple
from utils.indicators import (
    calculate_ema,
    calculate_vwap,
    calculate_supertrend,
    calculate_atr,
    add_compression_signals,
)
from utils import upstox_client

logger = logging.getLogger(__name__)

def fetch_intraday_data(symbol: str, interval: str = "5m", period: str = "5d") -> Optional[pd.DataFrame]:
    """
    Fetch historical intraday data for a given symbol.
    Uses Upstox API v2 when UPSTOX_ACCESS_TOKEN is set, with yfinance fallback.
    """
    if upstox_client.is_configured():
        df_upstox = upstox_client.fetch_intraday_upstox(symbol, interval=interval, period=period)
        if df_upstox is not None and not df_upstox.empty:
            return df_upstox

    ticker_symbol = symbol
    if not ticker_symbol.endswith('.NS') and '.' not in ticker_symbol:
        ticker_symbol += '.NS'

    try:
        ticker = yf.Ticker(ticker_symbol)
        df = ticker.history(period=period, interval=interval)

        if df.empty:
            logger.error(f"Empty dataframe returned for {ticker_symbol}. It may be delisted, have no data for the requested period, or yfinance is rate-limited.")
            return None
            
        if len(df) < 30:
            logger.warning(f"Insufficient data returned for {ticker_symbol} (Rows: {len(df)}). Needed at least 30 for indicators.")
            return None

        # Clean columns if multi-level index is returned
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        # Convert index to Asia/Kolkata timezone
        if df.index.tz is None:
            df.index = df.index.tz_localize('UTC').tz_convert('Asia/Kolkata')
        else:
            df.index = df.index.tz_convert('Asia/Kolkata')

        # Filter out Saturday and Sunday
        df = df[df.index.dayofweek < 5]

        # Filter for market hours (09:15 to 15:30)
        start_time = pd.Timestamp("09:15").time()
        end_time = pd.Timestamp("15:30").time()
        df = df[(df.index.time >= start_time) & (df.index.time <= end_time)]

        if len(df) < 30:
            logger.warning(f"Insufficient data returned for {ticker_symbol} (Rows: {len(df)}). Needed at least 30 for indicators.")
            return None

        return df

    except Exception as e:
        logger.error(f"Exception encountered while fetching data for {ticker_symbol}: {e}", exc_info=True)
        return None


def fetch_batch_intraday_data(tickers: List[str], interval: str = "5m", period: str = "5d") -> Tuple[Dict[str, pd.DataFrame], Optional[str]]:
    """
    Fetch historical intraday data for a batch of tickers using yf.download.
    Returns a tuple of (dictionary mapping ticker symbol to DataFrame, error_message).
    """
    if not tickers:
        return {}, "No tickers specified."

    if upstox_client.is_configured():
        results = upstox_client.fetch_batch_upstox(tickers, interval=interval, period=period)
        if results:
            return results, None

    # Standardize tickers to have .NS suffix if needed
    standardized_tickers = []
    ticker_map = {}  # Maps standardized back to original input symbol
    for t in tickers:
        std_t = t
        if not std_t.startswith('^') and not std_t.endswith('.NS') and '.' not in std_t:
            std_t += '.NS'
        standardized_tickers.append(std_t)
        ticker_map[std_t] = t

    try:
        logger.info(f"Downloading batch intraday data for {len(standardized_tickers)} tickers...")
        # Use yf.download to get all tickers in one request
        combined_df = yf.download(
            tickers=standardized_tickers,
            period=period,
            interval=interval,
            group_by='ticker',
            threads=True,
            progress=False
        )

        result_dfs = {}

        if combined_df.empty:
            logger.error("Empty batch dataframe returned from yf.download. Checking connectivity...")
            # Try to hit a basic Yahoo Finance endpoint to diagnose the exact issue
            try:
                test_url = "https://query2.finance.yahoo.com/v8/finance/chart/RELIANCE.NS?period1=1&period2=2&interval=1d"
                headers = {"User-Agent": "Mozilla/5.0"}
                r = requests.get(test_url, headers=headers, timeout=5)
                if r.status_code == 429:
                    return {}, "Rate Limited (HTTP 429) by Yahoo Finance. Please wait before scanning again."
                elif r.status_code == 403:
                    return {}, "IP Blocked/Forbidden (HTTP 403) by Yahoo Finance."
                elif r.status_code != 200:
                    return {}, f"Yahoo Finance API returned HTTP error: {r.status_code}."
            except Exception as net_err:
                return {}, f"Network Connectivity Issue: Could not reach Yahoo Finance ({str(net_err)})"
            return {}, "Yahoo Finance returned no data (Possible tickers error or closed market)."

        is_multi = isinstance(combined_df.columns, pd.MultiIndex)

        # Process each ticker's data
        for std_t in standardized_tickers:
            if is_multi:
                if std_t not in combined_df.columns.levels[0]:
                    logger.warning(f"No data returned for ticker {std_t} in batch download.")
                    continue
                df = combined_df[std_t].dropna(how='all')
            else:
                # Fallback if single ticker download returned flat columns
                df = combined_df.dropna(how='all')

            if df.empty:
                continue

            # Convert index to Asia/Kolkata timezone
            if df.index.tz is None:
                df.index = df.index.tz_localize('UTC').tz_convert('Asia/Kolkata')
            else:
                df.index = df.index.tz_convert('Asia/Kolkata')

            # Filter out Saturday and Sunday
            df = df[df.index.dayofweek < 5]

            # Filter for market hours (09:15 to 15:30)
            start_time = pd.Timestamp("09:15").time()
            end_time = pd.Timestamp("15:30").time()
            df = df[(df.index.time >= start_time) & (df.index.time <= end_time)]

            if len(df) < 30:
                logger.warning(f"Insufficient data returned for {std_t} in batch (Rows: {len(df)}). Needed at least 30.")
                continue

            orig_t = ticker_map[std_t]
            result_dfs[orig_t] = df

        logger.info(f"Successfully processed {len(result_dfs)} out of {len(tickers)} tickers in batch download.")

        if not result_dfs:
            return {}, "No tickers had sufficient data (Need at least 30 candles within market hours)."

        return result_dfs, None

    except Exception as e:
        error_str = str(e)
        logger.error(f"Exception during batch fetch: {error_str}", exc_info=True)

        # Check for common network error signatures
        if any(term in error_str for term in ["Connection", "Max retries", "NameResolutionError", "getaddrinfo"]):
            return {}, "Network Connectivity Issue: Could not connect to Yahoo Finance. Check your internet connection."
        elif "429" in error_str:
            return {}, "Rate Limited (HTTP 429) by Yahoo Finance. Please wait before scanning again."
        elif "403" in error_str:
            return {}, "IP Blocked/Forbidden (HTTP 403) by Yahoo Finance."
        else:
            return {}, f"Download Failed: {error_str}"


def analyze_ticker(
    symbol: str, 
    interval: str = "5m", 
    period: str = "5d", 
    st_lookback: int = 0, 
    ignore_volume: bool = False, 
    pre_fetched_df: Optional[pd.DataFrame] = None,
    st_period: int = 10,
    st_multiplier: float = 1.2,
    min_vol_ratio: float = 1.5
) -> Optional[Dict]:
    """
    Anticipation + Early Trigger Evaluation Engine:
    1. Background Trend State: Supertrend (10, 1.2) direction (1 for Long, -1 for Short).
    2. Proximity to Value: Price above VWAP (Long) or below VWAP (Short) and within 0.1% distance of VWAP or 9 EMA.
    3. Micro-Breakout: Live Close > prev candle High (Long) or Live Close < prev candle Low (Short).
    4. Time-Weighted Projected Volume on Live Candle: Projected Vol > 1.5x Volume SMA 20.
    """
    if pre_fetched_df is not None:
        df = pre_fetched_df.copy()
    else:
        df = fetch_intraday_data(symbol, interval=interval, period=period)

    if df is None or len(df) < 25:
        return None
        
    try:
        # Calculate Indicators
        df['EMA_9'] = calculate_ema(df, period=9)
        df['VWAP'] = calculate_vwap(df)
        df['ATR_14'] = calculate_atr(df, period=14)
        df['VWAP_Slope'] = (df['VWAP'] - df['VWAP'].shift(3)) / df['ATR_14'].replace(0, pd.NA)
        df = add_compression_signals(df)
        
        st_df = calculate_supertrend(df, period=st_period, multiplier=st_multiplier)
        df = pd.concat([df, st_df], axis=1)
        
        # Volume SMA 20
        df['Vol_SMA20'] = df['Volume'].rolling(window=20).mean()
        
        # Determine timeframe interval in seconds for time-weighted live volume projection
        tf_minutes = int(interval.replace('m', '')) if 'm' in interval else 5
        tf_seconds = tf_minutes * 60.0

        # Regime + Setup evaluated on closed candle (-2); Trigger evaluated on live candle (-1)
        if len(df) >= 2:
            setup_row = df.iloc[-2]
            live_row = df.iloc[-1]

            s_close = float(setup_row['Close'])
            s_high = float(setup_row['High'])
            s_low = float(setup_row['Low'])
            s_vwap = float(setup_row['VWAP'])
            s_ema9 = float(setup_row['EMA_9'])
            s_atr = float(setup_row['ATR_14']) if pd.notna(setup_row['ATR_14']) else s_close * 0.002
            s_vwap_slope = float(setup_row['VWAP_Slope']) if pd.notna(setup_row['VWAP_Slope']) else 0.0
            s_st_dir = int(setup_row['ST_Direction'])
            s_compressed = bool(setup_row.get('inside_bar', False) or setup_row.get('NR7', False))

            # 1. Regime filter (direction only)
            bullish_regime = (s_st_dir == 1) and (s_vwap_slope > 0)
            bearish_regime = (s_st_dir == -1) and (s_vwap_slope < 0)

            if st_lookback > 0:
                start_idx = max(0, len(df) - 2 - st_lookback)
                end_idx = len(df) - 1
                trigger_window = df.iloc[start_idx:end_idx]
                bullish_regime = bullish_regime and trigger_window['ST_Buy_Trigger'].any()
                bearish_regime = bearish_regime and trigger_window['ST_Sell_Trigger'].any()

            # 2. Setup (closed candle): ATR-based pullback to value OR compression, and not extended
            dist_long = min(abs(s_low - s_vwap), abs(s_low - s_ema9))
            dist_short = min(abs(s_high - s_vwap), abs(s_high - s_ema9))
            near_value_long = dist_long <= 0.45 * s_atr
            near_value_short = dist_short <= 0.45 * s_atr

            not_extended_long = (s_close - s_vwap) < 1.5 * s_atr
            not_extended_short = (s_vwap - s_close) < 1.5 * s_atr

            long_armed = bullish_regime and (near_value_long or s_compressed) and not_extended_long
            short_armed = bearish_regime and (near_value_short or s_compressed) and not_extended_short

            # 3. Trigger (live candle): break of setup_high/low + buffer
            live_close = float(live_row['Close'])
            live_high = float(live_row['High'])
            live_low = float(live_row['Low'])
            live_volume = float(live_row['Volume'])
            vol_sma = float(live_row['Vol_SMA20']) if 'Vol_SMA20' in live_row and pd.notna(live_row['Vol_SMA20']) and live_row['Vol_SMA20'] > 0 else 0.0

            elapsed_sec = tf_seconds
            raw_elapsed = tf_seconds
            if vol_sma > 0:
                try:
                    candle_ts = df.index[-1]
                    now_ts = pd.Timestamp.now(tz=candle_ts.tz) if candle_ts.tz is not None else pd.Timestamp.now()
                    raw_elapsed = max(0.0, (now_ts - candle_ts).total_seconds())
                    min_floor = max(15.0, tf_seconds * 0.15)
                    elapsed_sec = max(min_floor, min(tf_seconds, raw_elapsed))
                    effective_vol_ratio = min(20.0, ((live_volume / elapsed_sec) * tf_seconds) / vol_sma)
                except Exception:
                    effective_vol_ratio = live_volume / vol_sma
            else:
                effective_vol_ratio = 0.0

            vol_condition = ignore_volume or (effective_vol_ratio > min_vol_ratio)
            # Guard against sub-20% bar noise when live timestamp is within the current candle
            bar_mature = (raw_elapsed >= tf_seconds * 0.20) or (raw_elapsed > tf_seconds)

            entry_long = s_high + 0.05 * s_atr
            entry_short = s_low - 0.05 * s_atr

            long_price_break = (live_high >= entry_long) and (live_close >= s_high)
            short_price_break = (live_low <= entry_short) and (live_close <= s_low)

            long_triggered = long_armed and long_price_break and vol_condition and bar_mature
            short_triggered = short_armed and short_price_break and vol_condition and bar_mature

            if long_triggered or short_triggered:
                direction = "LONG" if long_triggered else "SHORT"
                entry_price = entry_long if direction == "LONG" else entry_short

                if direction == "LONG":
                    swing_low = float(df["Low"].iloc[-5:-1].min()) if len(df) >= 5 else s_low
                    sl_anchor = min(s_low, swing_low) - (0.15 * s_atr)
                    raw_risk = max(abs(entry_price - sl_anchor), entry_price * 0.001)
                    min_risk = max(0.35 * s_atr, entry_price * 0.0015)
                    risk = max(raw_risk, min_risk)
                    stop_loss = entry_price - risk
                    target_1_5 = entry_price + (1.5 * risk)
                    target_2_0 = entry_price + (2.0 * risk)
                    sl_source = "Swing/Setup Low - ATR"
                else:
                    swing_high = float(df["High"].iloc[-5:-1].max()) if len(df) >= 5 else s_high
                    sl_anchor = max(s_high, swing_high) + (0.15 * s_atr)
                    raw_risk = max(abs(sl_anchor - entry_price), entry_price * 0.001)
                    min_risk = max(0.35 * s_atr, entry_price * 0.0015)
                    risk = max(raw_risk, min_risk)
                    stop_loss = entry_price + risk
                    target_1_5 = entry_price - (1.5 * risk)
                    target_2_0 = entry_price - (2.0 * risk)
                    sl_source = "Swing/Setup High + ATR"

                setup_tag = "Compression" if s_compressed else "Pullback"
                # 0-4 lightweight setup quality score
                _dist = dist_long if direction == "LONG" else dist_short
                _ext = (s_close - s_vwap) if direction == "LONG" else (s_vwap - s_close)
                setup_score = (
                    int(abs(s_vwap_slope) > 0.15)
                    + int(_dist <= 0.3 * s_atr or s_compressed)
                    + int(effective_vol_ratio >= min_vol_ratio * 1.5)
                    + int(_ext < 1.0 * s_atr)
                )
                return {
                    'symbol': symbol,
                    'timestamp': df.index[-1].strftime('%H:%M:%S') if hasattr(df.index[-1], 'strftime') else str(df.index[-1]),
                    'direction': direction,
                    'current_price': live_close,
                    'entry_stop': entry_price,
                    'vwap': float(live_row['VWAP']),
                    'ema_9': float(live_row['EMA_9']),
                    'supertrend': float(live_row['ST_Line']),
                    'volume': live_volume,
                    'vol_sma20': vol_sma,
                    'volume_ratio': effective_vol_ratio,
                    'stop_loss': stop_loss,
                    'sl_source': sl_source,
                    'target_1_5': target_1_5,
                    'target_2_0': target_2_0,
                    'risk': risk,
                    'setup_score': setup_score,
                    'df': df.tail(50),
                    'candle_type': f'Trigger ({setup_tag})',
                    'setup_triggered': True
                }
                
        # If no setup triggered, return default metrics from the latest candle (offset -1)
        row = df.iloc[-1]
        close = float(row['Close'])
        volume = float(row['Volume'])
        vol_sma = float(row['Vol_SMA20']) if 'Vol_SMA20' in row and row['Vol_SMA20'] > 0 else 0
        vwap = float(row['VWAP']) if 'VWAP' in row else close
        ema_9 = float(row['EMA_9']) if 'EMA_9' in row else close
        st_line = float(row['ST_Line']) if 'ST_Line' in row else close
        
        if not (bullish_regime or bearish_regime):
            reject_reason = "regime_mismatch"
        elif not (long_armed or short_armed):
            reject_reason = "no_pullback_or_extended"
        elif not (long_price_break or short_price_break):
            reject_reason = "no_price_hold"
        elif not bar_mature:
            reject_reason = "early_bar"
        elif not vol_condition:
            reject_reason = "low_vol_ratio"
        else:
            reject_reason = "unclassified"

        return {
            'symbol': symbol,
            'timestamp': df.index[-1].strftime('%H:%M:%S') if hasattr(df.index[-1], 'strftime') else str(df.index[-1]),
            'direction': 'N/A',
            'current_price': close,
            'vwap': vwap,
            'ema_9': ema_9,
            'supertrend': st_line,
            'volume': volume,
            'vol_sma20': vol_sma,
            'volume_ratio': volume / vol_sma if vol_sma > 0 else 0,
            'stop_loss': close,
            'sl_source': 'N/A',
            'target_1_5': close,
            'target_2_0': close,
            'risk': 0.0,
            'df': df.tail(50),
            'candle_type': 'Live/Incomplete',
            'setup_triggered': False,
            'reject_reason': reject_reason,
        }
        
    except Exception as e:
        logger.error(f"Error analyzing {symbol}: {str(e)}")
        return None


def analyze_orb_vwap_index(
    symbol: str,
    interval: str = "5m",
    period: str = "5d",
    pre_fetched_df: Optional[pd.DataFrame] = None,
) -> Optional[Dict]:
    """
    VWAP + Opening Range Breakout (ORB) 5-min strategy for NIFTY (^NSEI) & SENSEX (^BSESN) ATM options:
    - Marks Previous Day High/Low (PDH/PDL) and First 15-min High/Low (9:15-9:30 AM ORB).
    - Enters ATM options only when price breaks and retests one of these levels in alignment with 5-min VWAP.
    """
    df = pre_fetched_df.copy() if pre_fetched_df is not None else fetch_intraday_data(symbol, interval=interval, period=period)
    if df is None or len(df) < 10:
        return None

    try:
        df = df.copy()
        if df.index.tz is not None:
            df.index = df.index.tz_convert('Asia/Kolkata')
        else:
            df.index = df.index.tz_localize('Asia/Kolkata')

        df['EMA_9'] = calculate_ema(df, period=9)
        if df['Volume'].sum() > 0:
            df['VWAP'] = calculate_vwap(df)
        else:
            # Index tickers on yfinance often report 0 volume; use intraday cumulative typical price mean
            tp = (df['High'] + df['Low'] + df['Close']) / 3.0
            df['VWAP'] = tp.groupby(df.index.date).expanding().mean().reset_index(level=0, drop=True)

        st_df = calculate_supertrend(df, period=10, multiplier=1.2)
        df = pd.concat([df, st_df], axis=1)
        df['ATR_14'] = calculate_atr(df, period=14)
        df['Vol_SMA20'] = df['Volume'].rolling(window=20).mean()

        dates = sorted(set(df.index.date))
        if len(dates) < 2:
            return None

        today_date = dates[-1]
        prev_date = dates[-2]

        prev_df = df[df.index.date == prev_date]
        today_df = df[df.index.date == today_date]
        if prev_df.empty or today_df.empty:
            return None

        pdh = float(prev_df['High'].max())
        pdl = float(prev_df['Low'].min())

        orb_df = today_df[(today_df.index.hour == 9) & (today_df.index.minute >= 15) & (today_df.index.minute < 30)]
        orb_high = float(orb_df['High'].max()) if not orb_df.empty else float(today_df.iloc[0]['High'])
        orb_low = float(orb_df['Low'].min()) if not orb_df.empty else float(today_df.iloc[0]['Low'])

        post_orb = today_df[(today_df.index.hour > 9) | ((today_df.index.hour == 9) & (today_df.index.minute >= 30))]

        row = today_df.iloc[-1]
        close = float(row['Close'])
        vwap = float(row['VWAP']) if not pd.isna(row['VWAP']) else close
        ema_9 = float(row['EMA_9']) if not pd.isna(row['EMA_9']) else close
        st_line = float(row['ST_Line']) if 'ST_Line' in row and not pd.isna(row['ST_Line']) else close
        volume = float(row['Volume'])
        vol_sma = float(row['Vol_SMA20']) if 'Vol_SMA20' in row and not pd.isna(row['Vol_SMA20']) and row['Vol_SMA20'] > 0 else 0.0

        step = 50 if "NSEI" in symbol.upper() else 100
        atm_strike = int(round(close / step) * step)
        index_name = "NIFTY" if "NSEI" in symbol.upper() else "SENSEX"

        direction = 'N/A'
        setup_triggered = False
        retested_level = None
        sl_source = 'N/A'
        stop_loss = close

        idx_atr = float(row['ATR_14']) if 'ATR_14' in row and pd.notna(row['ATR_14']) else close * 0.0015
        retest_tol = max(close * 0.001, 0.25 * idx_atr)
        mid_bar = (float(row['Low']) + float(row['High'])) / 2.0
        setup_score = 0

        if len(post_orb) >= 2:
            prior = post_orb.iloc[:-1]
            # Check LONG (above VWAP, break & retest of PDH or ORB High)
            if close > vwap:
                for lvl_name, lvl_val in [("PDH", pdh), ("ORB High", orb_high)]:
                    # Avoid breaking ORB High directly into a nearby PDH wall
                    if lvl_name == "ORB High" and pdh > lvl_val and (pdh - close) < 0.35 * idx_atr:
                        continue
                    broke = (prior['Close'] > lvl_val).any()
                    retested = float(row['Low']) <= (lvl_val + retest_tol) and close > lvl_val
                    rejected = (close > float(row['Open'])) or (close >= mid_bar)
                    if broke and retested and rejected:
                        direction = 'LONG'
                        setup_triggered = True
                        retested_level = lvl_name
                        stop_loss = min(float(row['Low']) - 0.1 * idx_atr, lvl_val - 0.1 * idx_atr)
                        sl_source = f"{lvl_name} Retest ({lvl_val:.2f})"
                        setup_score = (
                            1
                            + int(close > float(row['Open']))
                            + int(lvl_name == "PDH" or (pdh - close) >= idx_atr)
                            + int(float(row['ST_Direction']) == 1 if 'ST_Direction' in row else 0)
                        )
                        break

            # Check SHORT (below VWAP, break & retest of PDL or ORB Low)
            if not setup_triggered and close < vwap:
                for lvl_name, lvl_val in [("PDL", pdl), ("ORB Low", orb_low)]:
                    # Avoid breaking ORB Low directly into a nearby PDL floor
                    if lvl_name == "ORB Low" and pdl < lvl_val and (close - pdl) < 0.35 * idx_atr:
                        continue
                    broke = (prior['Close'] < lvl_val).any()
                    retested = float(row['High']) >= (lvl_val - retest_tol) and close < lvl_val
                    rejected = (close < float(row['Open'])) or (close <= mid_bar)
                    if broke and retested and rejected:
                        direction = 'SHORT'
                        setup_triggered = True
                        retested_level = lvl_name
                        stop_loss = max(float(row['High']) + 0.1 * idx_atr, lvl_val + 0.1 * idx_atr)
                        sl_source = f"{lvl_name} Retest ({lvl_val:.2f})"
                        setup_score = (
                            1
                            + int(close < float(row['Open']))
                            + int(lvl_name == "PDL" or (close - pdl) >= idx_atr)
                            + int(float(row['ST_Direction']) == -1 if 'ST_Direction' in row else 0)
                        )
                        break

        if setup_triggered:
            if direction == "LONG":
                stop_loss = min(float(row["Low"]) - 0.20 * idx_atr, lvl_val - 0.20 * idx_atr)
                risk = max(abs(close - stop_loss), 0.35 * idx_atr, close * 0.001)
                stop_loss = close - risk
            else:
                stop_loss = max(float(row["High"]) + 0.20 * idx_atr, lvl_val + 0.20 * idx_atr)
                risk = max(abs(stop_loss - close), 0.35 * idx_atr, close * 0.001)
                stop_loss = close + risk
        else:
            risk = 0.0

        target_1_5 = (close + 1.5 * risk) if direction == 'LONG' else (close - 1.5 * risk) if direction == 'SHORT' else close
        target_2_0 = (close + 2.0 * risk) if direction == 'LONG' else (close - 2.0 * risk) if direction == 'SHORT' else close
        opt_type = "CE" if direction == 'LONG' else "PE" if direction == 'SHORT' else "ATM"
        atm_option = f"{index_name} {atm_strike} {opt_type}"

        return {
            'symbol': symbol,
            'index_name': index_name,
            'timestamp': df.index[-1].strftime('%H:%M:%S') if hasattr(df.index[-1], 'strftime') else str(df.index[-1]),
            'direction': direction,
            'current_price': close,
            'vwap': vwap,
            'ema_9': ema_9,
            'supertrend': st_line,
            'volume': volume,
            'vol_sma20': vol_sma,
            'volume_ratio': volume / vol_sma if vol_sma > 0 else 0.0,
            'stop_loss': stop_loss,
            'sl_source': sl_source,
            'target_1_5': target_1_5,
            'target_2_0': target_2_0,
            'risk': risk,
            'setup_score': setup_score,
            'df': df.tail(50),
            'candle_type': '5m ORB+VWAP',
            'setup_triggered': setup_triggered,
            'strategy': 'VWAP + ORB (5m)',
            'pdh': pdh,
            'pdl': pdl,
            'orb_high': orb_high,
            'orb_low': orb_low,
            'atm_option': atm_option,
            'retested_level': retested_level,
        }
    except Exception as e:
        logger.error(f"Error in ORB+VWAP analysis for {symbol}: {str(e)}")
        return None
