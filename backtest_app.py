import json
import os
import re
import sqlite3
from datetime import datetime, timedelta

import pandas as pd
import plotly.express as px
import streamlit as st

from utils.upstox_client import _candles_to_df, _get_session, fetch_intraday_upstox, get_instrument_key, is_configured


def _to_ist_naive(values):
    """Parse datetimes and normalize any tz-aware values to IST (Asia/Kolkata), returning tz-naive."""
    dt = pd.to_datetime(values, errors="coerce")
    if isinstance(dt, pd.DatetimeIndex):
        return dt.tz_convert("Asia/Kolkata").tz_localize(None) if dt.tz is not None else dt
    if isinstance(dt, pd.Series):
        return dt.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None) if dt.dt.tz is not None else dt
    if pd.notna(dt) and getattr(dt, "tzinfo", None) is not None:
        return dt.tz_convert("Asia/Kolkata").tz_localize(None)
    return dt


# --- 1. Signal Loaders ---
def parse_telegram_text(text: str, msg_date: str) -> list[dict]:
    """Extract LONG/SHORT signals from a Telegram alert message."""
    signals = []
    blocks = re.split(r"(?=🟢|🔴)", text or "")
    for block in blocks:
        m_sym = re.search(r"(🟢|🔴)\s*([A-Z0-9&-]+)\s*\((LONG|SHORT)\)", block)
        m_price = re.search(r"Price:\s*₹?([\d,.]+)\s*\|\s*SL:\s*₹?([\d,.]+)\s*\|\s*Target:\s*₹?([\d,.]+)", block)
        if not (m_sym and m_price):
            continue
        m_vol = re.search(r"Vol Ratio:\s*[^\d]*([\d.]+)x", block)
        m_ai = re.search(r"AI:\s*(\d+)/100", block)
        signals.append({
            "timestamp": pd.to_datetime(msg_date),
            "symbol": m_sym.group(2).strip(),
            "direction": m_sym.group(3).strip(),
            "entry": float(m_price.group(1).replace(",", "")),
            "sl": float(m_price.group(2).replace(",", "")),
            "target": float(m_price.group(3).replace(",", "")),
            "vol_ratio": float(m_vol.group(1)) if m_vol else None,
            "ai_score": int(m_ai.group(1)) if m_ai else None,
        })
    return signals


def load_from_csv(file) -> pd.DataFrame:
    df = pd.read_csv(file)
    if "symbol" in df.columns and "direction" in df.columns:
        ts_col = next((c for c in ("timestamp", "timestamp_ist", "date", "created_at") if c in df.columns), None)
        entry_col = next((c for c in ("entry", "current_price") if c in df.columns), None)
        sl_col = next((c for c in ("sl", "stop_loss") if c in df.columns), None)
        vol_col = next((c for c in ("vol_ratio", "volume_ratio") if c in df.columns), None)
        return pd.DataFrame({
            "timestamp": pd.to_datetime(df[ts_col]) if ts_col else pd.NaT,
            "symbol": df["symbol"],
            "direction": df["direction"],
            "entry": pd.to_numeric(df[entry_col], errors="coerce") if entry_col else 0.0,
            "sl": pd.to_numeric(df[sl_col], errors="coerce") if sl_col else 0.0,
            "target": pd.to_numeric(df["target"], errors="coerce") if "target" in df.columns else 0.0,
            "vol_ratio": pd.to_numeric(df[vol_col], errors="coerce") if vol_col else None,
            "ai_score": pd.to_numeric(df["ai_score"], errors="coerce") if "ai_score" in df.columns else None,
        })
    rows = []
    for _, r in df.iterrows():
        rows.extend(parse_telegram_text(str(r.get("message", "")), str(r.get("date", ""))))
    return pd.DataFrame(rows)


def load_from_json(file) -> pd.DataFrame:
    data = json.load(file)
    messages = data.get("messages", data) if isinstance(data, dict) else data
    rows = []
    for m in messages:
        if isinstance(m, dict):
            if "symbol" in m and "direction" in m:
                rows.append({
                    "timestamp": pd.to_datetime(m.get("timestamp") or m.get("date") or m.get("created_at")),
                    "symbol": m["symbol"],
                    "direction": m["direction"],
                    "entry": float(m.get("entry") or m.get("current_price") or 0),
                    "sl": float(m.get("sl") or m.get("stop_loss") or 0),
                    "target": float(m.get("target") or 0),
                    "vol_ratio": m.get("vol_ratio"),
                    "ai_score": m.get("ai_score"),
                })
            else:
                text = m.get("text", "")
                if isinstance(text, list):
                    text = "".join(t.get("text", "") if isinstance(t, dict) else str(t) for t in text)
                rows.extend(parse_telegram_text(text, str(m.get("date", ""))))
    return pd.DataFrame(rows)


def load_from_db(db_path: str = "options_recommendations.db") -> pd.DataFrame:
    conn = sqlite3.connect(db_path)
    df = pd.read_sql_query(
        """SELECT created_at AS timestamp, symbol, direction, current_price AS entry,
                  stop_loss AS sl, target, volume_ratio AS vol_ratio, ai_score
           FROM recommendations ORDER BY id DESC""",
        conn,
    )
    conn.close()
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df


# --- 2. Price & Options OI Fetchers (Upstox) ---
@st.cache_data(ttl=3600, show_spinner=False)
def fetch_ohlc(symbol: str, interval: str = "5m", period: str = "10d") -> pd.DataFrame:
    df = fetch_intraday_upstox(symbol, interval=interval, period=period)
    return df if df is not None else pd.DataFrame()


def fetch_upstox_oi(symbol: str) -> dict:
    """Fetch Upstox Option Chain OI summary (PCR, Max Call OI, Max Put OI)."""
    cache = st.session_state.setdefault("_oi_cache", {})
    now = datetime.now().timestamp()
    if symbol in cache and (now - cache[symbol]["ts"]) < 600 and cache[symbol]["data"]:
        return cache[symbol]["data"]
    ikey = get_instrument_key(symbol)
    if not ikey:
        return {}
    try:
        token = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
        if not token:
            return {}
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        s = _get_session()
        c_resp = s.get("https://api.upstox.com/v2/option/contract", params={"instrument_key": ikey}, headers=headers, timeout=8)
        contracts = c_resp.json().get("data", []) if c_resp.status_code == 200 else []
        expiries = sorted({c.get("expiry") for c in contracts if c.get("expiry")})
        if not expiries:
            return {}
        oc_resp = s.get(
            "https://api.upstox.com/v2/option/chain",
            params={"instrument_key": ikey, "expiry_date": expiries[0]},
            headers=headers,
            timeout=8,
        )
        if oc_resp.status_code != 200:
            return {}
        ce_oi, pe_oi = {}, {}
        for rec in oc_resp.json().get("data", []):
            strike = rec.get("strike_price")
            ce = (rec.get("call_options") or {}).get("market_data") or {}
            pe = (rec.get("put_options") or {}).get("market_data") or {}
            if ce.get("oi"):
                ce_oi[strike] = ce_oi.get(strike, 0) + ce["oi"]
            if pe.get("oi"):
                pe_oi[strike] = pe_oi.get(strike, 0) + pe["oi"]
        tot_ce, tot_pe = sum(ce_oi.values()), sum(pe_oi.values())
        data = {
            "pcr": round(tot_pe / tot_ce, 2) if tot_ce else None,
            "max_ce_strike": max(ce_oi, key=ce_oi.get) if ce_oi else None,
            "max_pe_strike": max(pe_oi, key=pe_oi.get) if pe_oi else None,
        }
        if data["pcr"] is not None:
            cache[symbol] = {"ts": now, "data": data}
        return data
    except Exception:
        return {}


def find_option_contract(symbol: str, signal_date, entry_price: float, direction: str, moneyness: str = "ATM") -> dict:
    """Pick nearest unexpired CE/PE contract (expiry >= signal_date) at ATM or 1-step ITM."""
    token = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
    ikey = get_instrument_key(symbol)
    if not token or not ikey:
        return {}
    try:
        cache = st.session_state.setdefault("_opt_contracts_cache", {})
        if ikey not in cache:
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            r = _get_session().get("https://api.upstox.com/v2/option/contract", params={"instrument_key": ikey}, headers=headers, timeout=8)
            cache[ikey] = r.json().get("data", []) if r.status_code == 200 else []
        contracts = cache[ikey]
        opt_type = "CE" if direction == "LONG" else "PE"
        sig_str = pd.to_datetime(signal_date).strftime("%Y-%m-%d")
        expiries = sorted({c.get("expiry") for c in contracts if c.get("expiry") and c["expiry"] >= sig_str})
        if not expiries:
            return {}
        expiry = expiries[0]
        cands = [c for c in contracts if c.get("expiry") == expiry and c.get("instrument_type") == opt_type and c.get("strike_price") is not None]
        if not cands:
            return {}
        if moneyness == "ITM":
            pool = [c for c in cands if (c["strike_price"] <= entry_price if opt_type == "CE" else c["strike_price"] >= entry_price)]
            chosen = max(pool, key=lambda c: c["strike_price"]) if (pool and opt_type == "CE") else (min(pool, key=lambda c: c["strike_price"]) if pool else min(cands, key=lambda c: abs(c["strike_price"] - entry_price)))
        else:
            chosen = min(cands, key=lambda c: abs(c["strike_price"] - entry_price))
        return {
            "instrument_key": chosen.get("instrument_key"),
            "trading_symbol": chosen.get("trading_symbol"),
            "strike": chosen.get("strike_price"),
            "expiry": expiry,
        }
    except Exception:
        return {}


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_option_ohlc(instrument_key: str, interval: str = "5m", period: str = "10d") -> pd.DataFrame:
    """Fetch intraday OHLC for an active Upstox option instrument_key."""
    token = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
    if not token or not instrument_key:
        return pd.DataFrame()
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    api_interval = "30minute" if interval == "30m" else "1minute"
    days = int(period.replace("d", "")) if period.endswith("d") and period[:-1].isdigit() else 10
    to_date = datetime.now().strftime("%Y-%m-%d")
    from_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    frames = []
    session = _get_session()
    try:
        r_hist = session.get(f"https://api.upstox.com/v2/historical-candle/{instrument_key}/{api_interval}/{to_date}/{from_date}", headers=headers, timeout=10)
        if r_hist.status_code == 200:
            c = r_hist.json().get("data", {}).get("candles", [])
            if c:
                frames.append(_candles_to_df(c))
        r_intra = session.get(f"https://api.upstox.com/v2/historical-candle/intraday/{instrument_key}/{api_interval}", headers=headers, timeout=10)
        if r_intra.status_code == 200:
            c = r_intra.json().get("data", {}).get("candles", [])
            if c:
                frames.append(_candles_to_df(c))
        if not frames:
            return pd.DataFrame()
        df = pd.concat(frames)
        df = df[~df.index.duplicated(keep="last")].sort_index()
        rule = {"5m": "5min", "15m": "15min", "1h": "1h", "1d": "1D"}.get(interval)
        if rule:
            df = df.resample(rule).agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna()
        return df
    except Exception:
        return pd.DataFrame()


# --- 3. Backtest Engine ---
def backtest_signals(
    df: pd.DataFrame,
    interval: str = "5m",
    lookahead_days: int = 1,
    check_next_day_10am: bool = False,
    run_options: bool = False,
    opt_moneyness: str = "ATM",
) -> pd.DataFrame:
    results = []
    progress = st.progress(0)
    total = len(df)
    days_span = max(10, (datetime.now() - _to_ist_naive(df["timestamp"]).min()).days + lookahead_days + 2)
    for idx, (_, row) in enumerate(df.iterrows()):
        progress.progress((idx + 1) / total)
        ts = _to_ist_naive(row["timestamp"])
        ohlc = fetch_ohlc(row["symbol"], interval=interval, period=f"{days_span}d")

        outcome, exit_price, pnl_pct, r_mult = "NO_DATA", None, 0.0, 0.0
        sl_ts, end_ts = None, ts + timedelta(days=lookahead_days)
        if not ohlc.empty:
            ohlc.index = _to_ist_naive(ohlc.index)
            if check_next_day_10am and ts.hour >= 14 and (ts.hour > 14 or ts.minute >= 30):
                end_ts = (ts + timedelta(days=1)).replace(hour=10, minute=0, second=0)
            bars = ohlc[(ohlc.index >= ts) & (ohlc.index <= end_ts)]
            if bars.empty:
                bars = ohlc[ohlc.index >= ts]
            entry, sl, target = row["entry"], row["sl"], row["target"]
            risk = abs(entry - sl) or (entry * 0.005)
            if bars.empty:
                outcome = "NO_DATA"
            else:
                is_long = row["direction"] == "LONG"
                sign = 1 if is_long else -1
                outcome = "OPEN"
                for bar_ts, bar in bars.iterrows():
                    hi, lo = float(bar["High"]), float(bar["Low"])
                    if is_long:
                        if lo <= sl:
                            outcome, exit_price, sl_ts = "LOSS", sl, bar_ts
                            break
                        if hi >= target:
                            outcome = "WIN"
                            break
                    else:
                        if hi >= sl:
                            outcome, exit_price, sl_ts = "LOSS", sl, bar_ts
                            break
                        if lo <= target:
                            outcome = "WIN"
                            break
                if outcome != "LOSS":
                    exit_price = float(bars["High"].max()) if is_long else float(bars["Low"].min())
                    if outcome == "OPEN":
                        outcome = "WIN" if sign * (exit_price - entry) > 0 else "LOSS"
                pnl_pct = round(sign * (exit_price - entry) / entry * 100, 2)
                r_mult = round(sign * (exit_price - entry) / risk, 2)

        rec = {**row.to_dict(), "outcome": outcome, "exit_price": exit_price, "pnl_pct": pnl_pct, "r_mult": r_mult}
        if run_options:
            opt_sym = opt_strike = opt_expiry = opt_entry = opt_exit = opt_pnl_pct = None
            if outcome != "NO_DATA":
                c = find_option_contract(row["symbol"], ts, row["entry"], row["direction"], opt_moneyness)
                if c.get("instrument_key"):
                    opt_sym, opt_strike, opt_expiry = c["trading_symbol"], c["strike"], c["expiry"]
                    opt_df = fetch_option_ohlc(c["instrument_key"], interval=interval, period=f"{days_span}d")
                    if not opt_df.empty:
                        opt_df.index = _to_ist_naive(opt_df.index)
                        ob = opt_df[(opt_df.index >= ts) & (opt_df.index <= end_ts)]
                        if not ob.empty:
                            opt_entry = float(ob.iloc[0]["Open"]) or float(ob.iloc[0]["Close"])
                            if outcome == "LOSS" and sl_ts is not None:
                                at_sl = ob[ob.index >= sl_ts]
                                opt_exit = float(at_sl.iloc[0]["Close"]) if not at_sl.empty else float(ob.iloc[-1]["Close"])
                            else:
                                opt_exit = float(ob["High"].max())
                            if opt_entry > 0:
                                opt_pnl_pct = round((opt_exit - opt_entry) / opt_entry * 100, 2)
            rec.update({
                "opt_symbol": opt_sym,
                "opt_strike": opt_strike,
                "opt_expiry": opt_expiry,
                "opt_entry": opt_entry,
                "opt_exit": opt_exit,
                "opt_pnl_pct": opt_pnl_pct,
            })
        results.append(rec)
    progress.empty()
    return pd.DataFrame(results)


# --- 4. UI ---
def main():
    st.subheader("📊 Options Signal Backtester")
    c_src, c_cfg = st.columns(2)
    with c_src:
        raw_df = pd.DataFrame()
        uploaded = st.file_uploader("Upload telegram_chat.csv or signals.json", type=["csv", "json"])
        if uploaded:
            raw_df = load_from_csv(uploaded) if uploaded.name.endswith(".csv") else load_from_json(uploaded)

    with c_cfg:
        c_i, c_l = st.columns(2)
        interval = c_i.selectbox("Candle Interval", ["5m", "15m", "1h", "1d"], index=0)
        lookahead = c_l.slider("Lookahead Days", 1, 5, 1)
        dedup = st.checkbox("Deduplicate same symbol/day", value=True)
        fetch_oi = st.checkbox("Fetch Live Upstox Options OI (slower)", value=False)
        if not is_configured():
            st.warning("Upstox token not configured. Connect via Upstox Data Feed in the sidebar.")

    if raw_df.empty:
        st.info("Upload a `telegram_chat.csv` / JSON file or switch to Local SQLite DB to begin.")
        return

    raw_df = raw_df.dropna(subset=["symbol", "entry", "sl"]).copy()
    missing_target = raw_df["target"].isna()
    if missing_target.any():
        risk = (raw_df["entry"] - raw_df["sl"]).abs()
        sign = (raw_df["direction"] == "LONG").map({True: 1, False: -1})
        raw_df.loc[missing_target, "target"] = raw_df.loc[missing_target, "entry"] + (risk[missing_target] * 1.5 * sign[missing_target])
    raw_df["timestamp"] = _to_ist_naive(raw_df["timestamp"])
    if dedup:
        raw_df["date_only"] = pd.to_datetime(raw_df["timestamp"]).dt.date
        raw_df = raw_df.drop_duplicates(subset=["symbol", "direction", "date_only"]).drop(columns=["date_only"])

    f1, f2, f3, f4 = st.columns(4)
    dirs = f1.multiselect("Direction", ["LONG", "SHORT"], default=["LONG", "SHORT"])
    min_vol = f2.number_input("Min Vol Ratio", min_value=0.0, value=3.0, step=0.5)
    min_ai = f3.number_input("Min AI Score", min_value=0, max_value=100, value=0, step=5)
    min_rr = f4.number_input("Min R:R", min_value=0.0, value=1.5, step=0.25)

    q1, q2, q3 = st.columns(3)
    skip_pre_open = q1.checkbox("Filter out pre-09:15 signals", value=True)
    require_short_oi = q2.checkbox("Require bearish OI (PCR <= 1.0) for SHORTs (uses Live OI)", value=False)
    check_next_day_10am = q3.checkbox("Check late entries (>=14:30) through next day 10:00 AM", value=True)

    o1, o2 = st.columns(2)
    run_options = o1.checkbox("🎯 Option Testing (nearest unexpired monthly contract)", value=False)
    opt_moneyness = o2.selectbox("Option Strike", ["ATM", "ITM"], index=0, disabled=not run_options)

    filtered = raw_df[raw_df["direction"].isin(dirs)].copy()
    if skip_pre_open:
        ts = pd.to_datetime(filtered["timestamp"], errors="coerce")
        filtered = filtered[(ts.dt.hour * 60 + ts.dt.minute) >= 9 * 60 + 15]

    # Enforce valid SL/Target direction and minimum R:R
    is_long = filtered["direction"] == "LONG"
    valid_long = is_long & (filtered["sl"] < filtered["entry"]) & (filtered["entry"] < filtered["target"])
    valid_short = (~is_long) & (filtered["target"] < filtered["entry"]) & (filtered["entry"] < filtered["sl"])
    filtered = filtered[valid_long | valid_short].copy()
    if min_rr > 0:
        risk = (filtered["entry"] - filtered["sl"]).abs()
        reward = (filtered["target"] - filtered["entry"]).abs()
        filtered = filtered[(risk > 0) & ((reward / risk) >= min_rr)]

    if min_vol > 0:
        filtered = filtered[filtered["vol_ratio"].fillna(0) >= min_vol]
    if min_ai > 0:
        filtered = filtered[filtered["ai_score"].fillna(0) >= min_ai]

    st.write(f"Loaded **{len(filtered)}** signals (after filters).")

    if st.button("🚀 Run Backtest", type="primary"):
        res = backtest_signals(
            filtered.head(200),
            interval=interval,
            lookahead_days=lookahead,
            check_next_day_10am=check_next_day_10am,
            run_options=run_options,
            opt_moneyness=opt_moneyness,
        )
        if fetch_oi or require_short_oi:
            oi_map = {sym: fetch_upstox_oi(sym) for sym in res["symbol"].unique()}
            res["pcr"] = res["symbol"].map(lambda s: oi_map.get(s, {}).get("pcr"))
            res["max_ce_oi"] = res["symbol"].map(lambda s: oi_map.get(s, {}).get("max_ce_strike"))
            res["max_pe_oi"] = res["symbol"].map(lambda s: oi_map.get(s, {}).get("max_pe_strike"))
            if require_short_oi:
                res = res[(res["direction"] != "SHORT") | (res["pcr"].fillna(999) <= 1.0)]

        valid = res[res["outcome"].isin(["WIN", "LOSS", "OPEN"])]
        wins = (valid["outcome"] == "WIN").sum()
        losses = (valid["outcome"] == "LOSS").sum()
        win_rate = round(wins / (wins + losses) * 100, 1) if (wins + losses) else 0.0

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Trades Evaluated", len(valid))
        c2.metric("Win Rate", f"{win_rate}%", f"{wins}W / {losses}L")
        c3.metric("Total R-Multiple", f"{valid['r_mult'].sum():.2f}R")
        c4.metric("Avg Return %", f"{valid['pnl_pct'].mean():.2f}%")

        if run_options and "opt_pnl_pct" in res.columns:
            opt_valid = res.dropna(subset=["opt_pnl_pct"])
            oc1, oc2, oc3 = st.columns(3)
            oc1.metric("Options Evaluated", len(opt_valid))
            oc2.metric("Avg Option Return %", f"{opt_valid['opt_pnl_pct'].mean():.2f}%" if not opt_valid.empty else "N/A")
            oc3.metric("Option Wins / Losses", f"{(opt_valid['opt_pnl_pct'] > 0).sum()}W / {(opt_valid['opt_pnl_pct'] <= 0).sum()}L")

        if not valid.empty:
            valid_sorted = valid.sort_values("timestamp")
            valid_sorted["cum_r"] = valid_sorted["r_mult"].cumsum()
            st.plotly_chart(px.line(valid_sorted, x="timestamp", y="cum_r", title="Cumulative R-Multiple"), use_container_width=True)

        st.dataframe(res, use_container_width=True)
        st.download_button(
            "⬇️ Export Backtest CSV",
            data=res.to_csv(index=False).encode("utf-8"),
            file_name=f"backtest_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
            mime="text/csv",
        )


if __name__ == "__main__":
    main()
