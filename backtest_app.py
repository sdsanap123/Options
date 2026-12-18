import json
import os
import re
import sqlite3
from datetime import datetime, timedelta

import pandas as pd
import plotly.express as px
import streamlit as st

from utils.upstox_client import _get_session, fetch_intraday_upstox, get_instrument_key, is_configured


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


# --- 3. Backtest Engine ---
def backtest_signals(df: pd.DataFrame, interval: str = "5m", lookahead_days: int = 1, check_next_day_10am: bool = False) -> pd.DataFrame:
    results = []
    progress = st.progress(0)
    total = len(df)
    days_span = max(10, (datetime.now() - pd.to_datetime(df["timestamp"]).min().tz_localize(None)).days + lookahead_days + 2)
    for idx, (_, row) in enumerate(df.iterrows()):
        progress.progress((idx + 1) / total)
        ts = pd.to_datetime(row["timestamp"]).tz_localize(None)
        ohlc = fetch_ohlc(row["symbol"], interval=interval, period=f"{days_span}d")

        outcome, exit_price, pnl_pct, r_mult = "NO_DATA", None, 0.0, 0.0
        if not ohlc.empty:
            ohlc.index = pd.to_datetime(ohlc.index).tz_localize(None)
            end_ts = ts + timedelta(days=lookahead_days)
            if ts.hour < 14 or (ts.hour == 14 and ts.minute < 30):
                end_ts = ts.replace(hour=15, minute=30, second=0)
            elif check_next_day_10am:
                end_ts = (ts + timedelta(days=1)).replace(hour=10, minute=0, second=0)
            bars = ohlc[(ohlc.index >= ts) & (ohlc.index <= end_ts)]
            if bars.empty:
                bars = ohlc[ohlc.index >= ts]
            if not bars.empty:
                entry, sl, target = row["entry"], row["sl"], row["target"]
                risk = abs(entry - sl) or (entry * 0.005)
                outcome = "OPEN"
                for _, bar in bars.iterrows():
                    hi, lo = float(bar["High"]), float(bar["Low"])
                    if row["direction"] == "LONG":
                        if lo <= sl:
                            outcome, exit_price = "LOSS", sl
                            break
                        if hi >= target:
                            outcome, exit_price = "WIN", target
                            break
                    else:
                        if hi >= sl:
                            outcome, exit_price = "LOSS", sl
                            break
                        if lo <= target:
                            outcome, exit_price = "WIN", target
                            break
                if outcome == "OPEN":
                    exit_price = float(bars.iloc[-1]["Close"])
                sign = 1 if row["direction"] == "LONG" else -1
                pnl_pct = round(sign * (exit_price - entry) / entry * 100, 2)
                r_mult = round(sign * (exit_price - entry) / risk, 2)

        results.append({**row.to_dict(), "outcome": outcome, "exit_price": exit_price, "pnl_pct": pnl_pct, "r_mult": r_mult})
    progress.empty()
    return pd.DataFrame(results)


# --- 4. UI ---
def main():
    st.markdown("### :blue[:material/analytics:] Options Signal Backtester")
    c_src, c_cfg = st.columns(2)
    with c_src:
        source = st.radio("Signal Source", ["Google Sheets (Saved DB)", "Upload CSV / JSON"], horizontal=True)
        raw_df = pd.DataFrame()
        if source == "Google Sheets (Saved DB)":
            from utils.database import get_recommendations
            recs = get_recommendations(validity_days=30)
            if recs:
                raw_df = pd.DataFrame(recs).rename(columns={
                    "timestamp_ist": "timestamp",
                    "current_price": "entry",
                    "stop_loss": "sl",
                    "volume_ratio": "vol_ratio",
                })
                for col in ("entry", "sl", "target", "vol_ratio", "ai_score"):
                    if col in raw_df.columns:
                        raw_df[col] = pd.to_numeric(raw_df[col], errors="coerce").fillna(0.0)
                if "ai_score" not in raw_df.columns:
                    raw_df["ai_score"] = 0.0
                if "vol_ratio" not in raw_df.columns:
                    raw_df["vol_ratio"] = 0.0
        else:
            uploaded = st.file_uploader("Upload telegram_chat.csv or signals.json", type=["csv", "json"])
            if uploaded:
                if uploaded.name.endswith(".csv"):
                    raw_df = load_from_csv(uploaded)
                    if raw_df.empty:
                        uploaded.seek(0)
                        _csv_df = pd.read_csv(uploaded)
                        _csv_df = _csv_df.rename(columns={
                            "timestamp_ist": "timestamp",
                            "current_price": "entry",
                            "stop_loss": "sl",
                            "volume_ratio": "vol_ratio",
                        })
                        if {"symbol", "direction", "entry", "sl", "target"}.issubset(_csv_df.columns):
                            for col in ("entry", "sl", "target", "vol_ratio", "ai_score"):
                                if col in _csv_df.columns:
                                    _csv_df[col] = pd.to_numeric(_csv_df[col], errors="coerce").fillna(0.0)
                            if "ai_score" not in _csv_df.columns:
                                _csv_df["ai_score"] = 0.0
                            if "vol_ratio" not in _csv_df.columns:
                                _csv_df["vol_ratio"] = 0.0
                            raw_df = _csv_df
                else:
                    raw_df = load_from_json(uploaded)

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

    raw_df = raw_df.dropna(subset=["symbol", "entry", "sl", "target"]).copy()
    if dedup:
        raw_df["timestamp"] = pd.to_datetime(raw_df["timestamp"], format="mixed", errors="coerce")
        raw_df = raw_df.dropna(subset=["timestamp"]).copy()
        raw_df["date_only"] = raw_df["timestamp"].dt.date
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

    filtered = raw_df[raw_df["direction"].isin(dirs)].copy()
    if skip_pre_open:
        filtered = filtered[pd.to_datetime(filtered["timestamp"]).dt.time >= pd.to_datetime("09:15").time()]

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

    if st.button("Run Backtest", type="primary", icon=":material/play_arrow:"):
        res = backtest_signals(filtered.head(200), interval=interval, lookahead_days=lookahead, check_next_day_10am=check_next_day_10am)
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
