"""Google Sheets (Apps Script Web App) backend for saving & reading signals."""

import os
import time
from datetime import datetime, timedelta

import pytz
import requests

_IST = pytz.timezone("Asia/Kolkata")
_SESSION = requests.Session()
_ROWS_CACHE: dict = {"ts": 0.0, "data": None}
_CACHE_TTL_SEC = 15.0


def get_ist_now() -> datetime:
    return datetime.now(_IST)


def _get_webhook_url() -> str:
    url = os.getenv("GSHEET_WEBHOOK_URL", "").strip()
    if not url:
        try:
            import streamlit as st
            url = str(st.secrets.get("GSHEET_WEBHOOK_URL", "")).strip()
        except Exception:
            pass
    return url


def _invalidate_cache():
    _ROWS_CACHE["ts"] = 0.0
    _ROWS_CACHE["data"] = None


def _fetch_all_rows() -> list[dict]:
    now = time.monotonic()
    if _ROWS_CACHE["data"] is not None and (now - _ROWS_CACHE["ts"]) < _CACHE_TTL_SEC:
        return _ROWS_CACHE["data"]
    url = _get_webhook_url()
    if not url:
        return []
    try:
        r = _SESSION.get(url, timeout=10)
        if r.status_code == 200:
            data = r.json()
            rows = data if isinstance(data, list) else []
            _ROWS_CACHE["ts"] = now
            _ROWS_CACHE["data"] = rows
            return rows
    except Exception:
        pass
    return _ROWS_CACHE["data"] if _ROWS_CACHE["data"] is not None else []


def init_db():
    pass


def _get_recent_keys(now_dt: datetime) -> set[tuple[str, str]]:
    now_ist = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    existing = _fetch_all_rows()
    recent_keys = set()
    for row in existing:
        sym = str(row.get("symbol", "")).strip()
        d = str(row.get("direction", "")).strip()
        ts_str = str(row.get("timestamp_ist", "")).strip()
        try:
            ts_dt = _IST.localize(datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S"))
            if (now_dt - ts_dt).total_seconds() < 3600:
                recent_keys.add((sym, d))
        except Exception:
            if ts_str[:16] == now_ist[:16]:
                recent_keys.add((sym, d))
    return recent_keys


def filter_new_signals(signals: list[dict]) -> list[dict]:
    """Return only signals whose (symbol, direction) was not recommended in the last 1 hour."""
    if not signals:
        return []
    recent_keys = _get_recent_keys(datetime.now(_IST))
    filtered = []
    for s in signals:
        key = (str(s.get("symbol", "")).strip(), str(s.get("direction", "")).strip())
        if key in recent_keys:
            continue
        recent_keys.add(key)
        filtered.append(s)
    return filtered


def save_recommendations_batch(signals, validity_days: int = 7) -> int:
    url = _get_webhook_url()
    if not url or not signals:
        return 0
    now_dt = datetime.now(_IST)
    now_ist = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    recent_keys = _get_recent_keys(now_dt)

    payload = []
    for s in signals:
        key = (str(s.get("symbol", "")).strip(), str(s.get("direction", "")).strip())
        if key in recent_keys:
            continue
        recent_keys.add(key)
        ai = s.get("ai_score") if isinstance(s.get("ai_score"), dict) else {}
        payload.append({
            "timestamp_ist": s.get("timestamp_ist") or now_ist,
            "symbol": s.get("symbol", ""),
            "direction": s.get("direction", ""),
            "current_price": s.get("current_price", ""),
            "stop_loss": s.get("stop_loss", ""),
            "target": s.get("target_custom") or s.get("target", ""),
            "volume_ratio": s.get("volume_ratio", ""),
            "candle_type": s.get("candle_type", ""),
            "ai_score": ai.get("score", s.get("ai_score", "")),
            "ai_grade": ai.get("grade", s.get("ai_grade", "")),
            "pcr": s.get("pcr", ""),
            "max_ce_oi": s.get("max_ce_oi", ""),
            "max_pe_oi": s.get("max_pe_oi", ""),
        })
    if not payload:
        return 0
    try:
        r = _SESSION.post(url, json=payload, timeout=10)
        if r.status_code == 200:
            _invalidate_cache()
            return len(payload)
    except Exception:
        pass
    return 0


def get_recommendations(date_filter: str = None, symbol_filter: str = None, validity_days: int = 7, **kwargs) -> list[dict]:
    rows = _fetch_all_rows()
    for i, r in enumerate(rows):
        r.setdefault("id", i + 1)
        r.setdefault("created_date", str(r.get("timestamp_ist", ""))[:10])
        r.setdefault("days_remaining", validity_days)
        for k in ("current_price", "stop_loss", "target", "volume_ratio", "vwap", "ema_9", "supertrend", "risk"):
            try:
                r[k] = float(r.get(k) or 0.0)
            except (TypeError, ValueError):
                r[k] = 0.0
        for k in ("candle_type", "sl_source", "ai_reasoning", "ai_trade_advice", "news_sentiment", "news_summary"):
            r.setdefault(k, "N/A")
    if date_filter and date_filter != "All":
        rows = [r for r in rows if str(r.get("timestamp_ist", "")).startswith(date_filter)]
    if symbol_filter and symbol_filter != "All":
        rows = [r for r in rows if str(r.get("symbol", "")).upper() == symbol_filter.upper()]
    seen, deduped = set(), []
    for r in reversed(rows):
        key = (str(r.get("symbol", "")).upper(), str(r.get("direction", "")).upper(), r["created_date"])
        if key not in seen:
            seen.add(key)
            deduped.append(r)
    return list(reversed(deduped))


def get_recommendations_by_date(date_str: str, validity_days: int = 7) -> list[dict]:
    rows = _fetch_all_rows()
    return [r for r in rows if str(r.get("timestamp_ist", "")).startswith(date_str)]


def get_available_dates(validity_days: int = 7) -> list[str]:
    cutoff = (datetime.now(_IST) - timedelta(days=validity_days)).strftime("%Y-%m-%d")
    dates = sorted(
        {str(r.get("timestamp_ist", ""))[:10] for r in _fetch_all_rows() if len(str(r.get("timestamp_ist", ""))) >= 10},
        reverse=True,
    )
    return [d for d in dates if d >= cutoff]


def get_db_stats(validity_days: int = 7) -> dict:
    url = _get_webhook_url()
    if not url:
        return {"backend": "Google Sheets (Not Configured)", "total": 0, "long_count": 0, "short_count": 0, "avg_ai_score": 0, "distinct_dates_count": 0}
    rows = _fetch_all_rows()
    dates = {str(r.get("timestamp_ist", ""))[:10] for r in rows if len(str(r.get("timestamp_ist", ""))) >= 10}
    longs = sum(1 for r in rows if str(r.get("direction", "")).upper() == "LONG")
    shorts = sum(1 for r in rows if str(r.get("direction", "")).upper() == "SHORT")
    scores = [float(r["ai_score"]) for r in rows if str(r.get("ai_score", "")).replace(".", "", 1).isdigit()]
    avg_ai = round(sum(scores) / len(scores), 1) if scores else 0
    return {"backend": "Google Sheets", "total": len(rows), "long_count": longs, "short_count": shorts, "avg_ai_score": avg_ai, "distinct_dates_count": len(dates)}


def auto_cleanup_old_recommendations(days: int = 7, **kwargs) -> int:
    return 0


def delete_recommendation(rec_id: int):
    pass


def clear_all_recommendations():
    pass
