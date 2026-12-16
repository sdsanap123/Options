"""Google Sheets (Apps Script Web App) backend for saving & reading signals."""

import os
import threading
import time
from datetime import datetime, timedelta

import pytz
import requests

_IST = pytz.timezone("Asia/Kolkata")
_SESSION = requests.Session()
_LOCK = threading.Lock()
_ROWS_CACHE: dict = {"ts": 0.0, "data": None}
_INFLIGHT_KEYS: dict[tuple[str, str], float] = {}
_CACHE_TTL_SEC = 15.0
_COOLDOWN_SEC = 3600.0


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
    with _LOCK:
        _ROWS_CACHE["ts"] = 0.0
        _ROWS_CACHE["data"] = None


def _fetch_all_rows() -> list[dict]:
    now = time.monotonic()
    with _LOCK:
        if _ROWS_CACHE["data"] is not None and (now - _ROWS_CACHE["ts"]) < _CACHE_TTL_SEC:
            return list(_ROWS_CACHE["data"])

    url = _get_webhook_url()
    if not url:
        return []
    try:
        r = _SESSION.get(url, timeout=10)
        if r.status_code == 200:
            data = r.json()
            rows = [dict(item) for item in data if isinstance(item, dict)] if isinstance(data, list) else []
            with _LOCK:
                _ROWS_CACHE["ts"] = time.monotonic()
                _ROWS_CACHE["data"] = rows
            return list(rows)
    except Exception:
        pass

    with _LOCK:
        return list(_ROWS_CACHE["data"]) if _ROWS_CACHE["data"] is not None else []


def init_db():
    pass


def _parse_ts_ist(ts_str: str) -> datetime | None:
    raw = str(ts_str or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            dt = datetime.fromisoformat(raw[:-1] + "+00:00")
            return dt.astimezone(_IST)
        if "T" in raw:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is not None:
                return dt.astimezone(_IST)
            return _IST.localize(dt)
        dt = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
        return _IST.localize(dt)
    except Exception:
        return None


def _get_recent_keys(now_dt: datetime) -> set[tuple[str, str]]:
    now_ist = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    existing = _fetch_all_rows()
    recent_keys: set[tuple[str, str]] = set()

    for row in existing:
        sym = str(row.get("symbol", "")).strip().upper()
        d = str(row.get("direction", "")).strip().upper()
        if not sym or not d:
            continue
        ts_str = str(row.get("timestamp_ist", "")).strip()
        ts_dt = _parse_ts_ist(ts_str)
        if ts_dt is not None:
            if (now_dt - ts_dt).total_seconds() < _COOLDOWN_SEC:
                recent_keys.add((sym, d))
        elif ts_str[:16] == now_ist[:16]:
            recent_keys.add((sym, d))

    now_mono = time.monotonic()
    with _LOCK:
        expired = [k for k, exp in _INFLIGHT_KEYS.items() if exp <= now_mono]
        for k in expired:
            _INFLIGHT_KEYS.pop(k, None)
        for k, exp in _INFLIGHT_KEYS.items():
            if exp > now_mono:
                recent_keys.add(k)

    return recent_keys


def filter_new_signals(signals: list[dict]) -> list[dict]:
    """Return only signals whose (symbol, direction) was not recommended in the last 1 hour."""
    if not signals:
        return []
    now_dt = datetime.now(_IST)
    recent_keys = _get_recent_keys(now_dt)
    filtered = []
    now_mono = time.monotonic()

    with _LOCK:
        for s in signals:
            key = (
                str(s.get("symbol", "")).strip().upper(),
                str(s.get("direction", "")).strip().upper(),
            )
            if not key[0] or not key[1] or key in recent_keys:
                continue
            recent_keys.add(key)
            _INFLIGHT_KEYS[key] = now_mono + _COOLDOWN_SEC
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
    reserved_keys = []
    now_mono = time.monotonic()

    for s in signals:
        key = (
            str(s.get("symbol", "")).strip().upper(),
            str(s.get("direction", "")).strip().upper(),
        )
        if not key[0] or not key[1] or key in recent_keys:
            continue
        recent_keys.add(key)
        reserved_keys.append(key)
        ai = s.get("ai_score") if isinstance(s.get("ai_score"), dict) else {}
        price_val = _to_float(s.get("current_price"), 0.0)
        sl_val = _to_float(s.get("stop_loss"), 0.0)
        risk_val = _to_float(s.get("risk"), round(abs(price_val - sl_val), 4) if price_val and sl_val else 0.0)

        payload.append({
            "timestamp_ist": s.get("timestamp_ist") or now_ist,
            "symbol": s.get("symbol", ""),
            "direction": s.get("direction", ""),
            "current_price": s.get("current_price", ""),
            "stop_loss": s.get("stop_loss", ""),
            "target": s.get("target_custom") or s.get("target_2_0") or s.get("target", ""),
            "risk": risk_val,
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

    with _LOCK:
        for k in reserved_keys:
            _INFLIGHT_KEYS[k] = now_mono + _COOLDOWN_SEC

    try:
        r = _SESSION.post(url, json=payload, timeout=10)
        if r.status_code == 200:
            _invalidate_cache()
            return len(payload)
    except Exception:
        pass

    with _LOCK:
        for k in reserved_keys:
            _INFLIGHT_KEYS.pop(k, None)
    return 0


def _to_float(val, default: float = 0.0) -> float:
    try:
        if val is None or str(val).strip() in ("", "None", "nan", "N/A"):
            return default
        return float(str(val).replace("₹", "").replace("x", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def get_recommendations(
    date_filter: str = None,
    symbol_filter: str = None,
    validity_days: int = 7,
    start_date: str = None,
    end_date: str = None,
    symbol: str = None,
    direction: str = None,
    min_ai_score: float = 0.0,
    **kwargs,
) -> list[dict]:
    rows = _fetch_all_rows()
    now_dt = datetime.now(_IST)
    cutoff_date = (now_dt - timedelta(days=validity_days)).strftime("%Y-%m-%d")

    normalized: list[dict] = []
    for i, raw in enumerate(rows):
        r = dict(raw)
        ts_str = str(r.get("timestamp_ist", "")).strip()
        created_date = str(r.get("created_date") or ts_str[:10]).strip()
        if created_date and created_date < cutoff_date:
            continue

        r.setdefault("id", i + 1)
        r["created_date"] = created_date
        ts_dt = _parse_ts_ist(ts_str)
        if ts_dt is not None:
            elapsed_days = max(0, (ts_dt.date() - (now_dt.date() - timedelta(days=validity_days))).days)
            r["days_remaining"] = max(0, min(validity_days, elapsed_days))
        else:
            r.setdefault("days_remaining", validity_days)

        for k in ("current_price", "stop_loss", "target", "volume_ratio", "vwap", "ema_9", "supertrend", "risk"):
            r[k] = _to_float(r.get(k), 0.0)
        if r["risk"] == 0.0 and r["current_price"] > 0 and r["stop_loss"] > 0:
            r["risk"] = round(abs(r["current_price"] - r["stop_loss"]), 4)

        for k in ("candle_type", "sl_source", "ai_reasoning", "ai_trade_advice", "news_sentiment", "news_summary"):
            if not r.get(k):
                r[k] = "N/A"

        normalized.append(r)

    if date_filter and date_filter != "All":
        normalized = [r for r in normalized if str(r.get("timestamp_ist", "")).startswith(str(date_filter))]
    if start_date:
        normalized = [r for r in normalized if str(r.get("created_date", "")) >= str(start_date)]
    if end_date:
        normalized = [r for r in normalized if str(r.get("created_date", "")) <= str(end_date)]

    sym_query = (symbol or symbol_filter or "").strip().upper()
    if sym_query and sym_query != "ALL":
        normalized = [r for r in normalized if sym_query in str(r.get("symbol", "")).upper()]

    dir_query = (direction or "").strip().upper()
    if dir_query and dir_query != "ALL":
        normalized = [r for r in normalized if str(r.get("direction", "")).strip().upper() == dir_query]

    min_score_val = _to_float(min_ai_score, 0.0)
    if min_score_val > 0:
        normalized = [r for r in normalized if _to_float(r.get("ai_score"), 0.0) >= min_score_val]

    return normalized


def get_recommendations_by_date(date_str: str, validity_days: int = 7) -> list[dict]:
    return get_recommendations(date_filter=date_str, validity_days=validity_days)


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
        return {
            "backend": "Google Sheets (Not Configured)",
            "total": 0,
            "long_count": 0,
            "short_count": 0,
            "avg_ai_score": 0,
            "distinct_dates_count": 0,
        }
    rows = get_recommendations(validity_days=validity_days)
    dates = {str(r.get("created_date", "")) for r in rows if len(str(r.get("created_date", ""))) >= 10}
    longs = sum(1 for r in rows if str(r.get("direction", "")).upper() == "LONG")
    shorts = sum(1 for r in rows if str(r.get("direction", "")).upper() == "SHORT")
    scores = [_to_float(r.get("ai_score"), -1.0) for r in rows]
    valid_scores = [sc for sc in scores if sc >= 0]
    avg_ai = round(sum(valid_scores) / len(valid_scores), 1) if valid_scores else 0
    return {
        "backend": "Google Sheets",
        "total": len(rows),
        "long_count": longs,
        "short_count": shorts,
        "avg_ai_score": avg_ai,
        "distinct_dates_count": len(dates),
    }


def auto_cleanup_old_recommendations(days: int = 7, **kwargs) -> int:
    return 0


def delete_recommendation(rec_id: int):
    pass


def clear_all_recommendations():
    pass
