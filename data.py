"""
data.py
~~~~~~~
All interaction with the Dhaka Stock Exchange (DSE) data source lives here.

The rest of the server (``server.py``) never imports ``bdshare`` directly — it
only calls the typed, normalised functions exposed below. That keeps the data
source swappable: if ``bdshare`` breaks or a better feed appears, only this file
changes.

Design notes / quirks handled here (discovered by inspecting bdshare 1.2.x):

* ``bdshare``'s internal ``_safe_num`` strips ``-`` characters, so the scraped
  ``change`` column loses its sign (a -0.8 move is reported as +0.8). We never
  trust that column — we recompute ``change = last_price - previous_close`` and
  the percentage ourselves, which matches DSE's own definition.
* ``bdshare.get_top_gainers_losers`` hits ``top_gainers.php`` which currently
  returns HTTP 404. We instead derive gainers/losers from the full live trade
  table, which is robust and internally consistent.
* All numeric fields are normalised to clean Python ``float`` (or ``None`` when
  genuinely missing) — never NaN, numpy scalars, or raw scraped strings.
* A small thread-safe in-memory TTL cache (30s for live data) prevents repeated
  tool calls from hammering the DSE site.
"""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta, timezone, date
from typing import Any, Callable, Optional

import bdshare
from bdshare.util.helper import BDShareError

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Time-to-live for cached fetches, in seconds.
LIVE_TTL = 30           # live trade table (prices, movers, all-prices)
MARKET_INFO_TTL = 30    # market summary / DSEX index
HISTORICAL_TTL = 3600   # day-end archive — does not change intraday

# DSE trades Sunday–Thursday, 10:00–14:30 Bangladesh Standard Time.
# Python's date.weekday(): Mon=0 .. Sun=6  ->  trading days are {Sun,Mon,Tue,Wed,Thu}.
_TRADING_WEEKDAYS = {6, 0, 1, 2, 3}
_OPEN_TIME = (10, 0)     # 10:00
_CLOSE_TIME = (14, 30)   # 14:30
_TIMEZONE_NAME = "Asia/Dhaka"

# DSE public holidays are lunar/announced yearly and cannot be hard-coded
# reliably. Populate this set with 'YYYY-MM-DD' strings to mark known closures;
# they are treated as non-trading days by :func:`market_open_now`. Left empty by
# default, so the open/closed result is based purely on weekday + time-of-day.
MARKET_HOLIDAYS: set[str] = set()


class DSEDataError(Exception):
    """Raised for any expected, user-facing data failure (bad code, source down).

    ``server.py`` catches this and turns it into a clear message for the model,
    instead of letting the server crash.
    """


# ---------------------------------------------------------------------------
# Timezone helper (Asia/Dhaka is UTC+6, no DST)
# ---------------------------------------------------------------------------

def _dhaka_tz():
    """Return the Asia/Dhaka tzinfo, falling back to a fixed +06:00 offset.

    On minimal installs without the IANA tz database we degrade to a fixed
    offset, which is correct for Bangladesh (no daylight-saving time).
    """
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(_TIMEZONE_NAME)
    except Exception:  # ZoneInfoNotFoundError or zoneinfo unavailable
        return timezone(timedelta(hours=6), name="BST")


# ---------------------------------------------------------------------------
# Numeric normalisation
# ---------------------------------------------------------------------------

def _num(x: Any) -> Optional[float]:
    """Coerce a scraped/raw value to a clean Python float, or ``None``.

    Returns ``None`` for missing values, NaN, infinities, and anything that
    cannot be parsed — so callers never see numpy scalars, NaN, or junk.
    """
    if x is None or isinstance(x, bool):
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _round(x: Optional[float], ndigits: int) -> Optional[float]:
    """Round, preserving ``None``."""
    return None if x is None else round(x, ndigits)


def _compute_change(
    last: Optional[float], prev: Optional[float]
) -> tuple[Optional[float], Optional[float]]:
    """Signed price change and percentage change from *prev* to *last*.

    Returns ``(None, None)`` whenever the move is undefined — either price
    missing, or a zero/None previous close (which would otherwise yield a
    meaningless jump-from-zero). This keeps every record self-consistent: a row
    never carries an absolute change without a matching percentage.
    """
    if last is None or prev is None or prev == 0:
        return None, None
    change = round(last - prev, 2)
    change_percent = round((last - prev) / prev * 100.0, 2)
    return change, change_percent


def _clean_symbol(value: Any) -> str:
    """Normalise a scraped symbol cell to a clean string ('' if junk/missing).

    Guards the one field not run through :func:`_num`: a ``None`` or NaN symbol
    must not become the literal string ``'None'``/``'nan'`` and leak a phantom
    ticker into the results.
    """
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none"} else text


def _to_iso_date(value: Any) -> Optional[str]:
    """Normalise a source date string to ISO ``YYYY-MM-DD`` (best-effort).

    DSE renders the market-summary date as ``DD-MM-YYYY``; we reformat it so
    every date this module emits uses the same ISO convention. Unrecognised
    formats are returned stripped-but-unchanged rather than dropped.
    """
    text = ("" if value is None else str(value)).strip()
    if not text:
        return None
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return text


# ---------------------------------------------------------------------------
# Thread-safe TTL cache
# ---------------------------------------------------------------------------

class _TTLCache:
    """Minimal thread-safe key -> (value, expiry) cache; lazy eviction on read.

    Also vends a per-key lock so callers can serialise the produce-and-store
    step on a cold key, preventing a thundering herd of identical fetches.
    """

    def __init__(self) -> None:
        self._store: dict[str, tuple[Any, float]] = {}
        self._lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if time.monotonic() > expires_at:
                del self._store[key]
                return None
            return value

    def set(self, key: str, value: Any, ttl: float) -> None:
        with self._lock:
            self._store[key] = (value, time.monotonic() + ttl)

    def key_lock(self, key: str) -> threading.Lock:
        """Return a stable per-key lock, creating it on first use."""
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_cache = _TTLCache()


def _cached(key: str, ttl: float, producer: Callable[[], Any]) -> Any:
    """Return a cached value for *key* or call *producer* and cache its result.

    On a cold key, a per-key lock ensures exactly one thread runs the (network)
    producer while others wait and then read the freshly cached value — so
    concurrent tool calls never hammer the DSE source in parallel.
    """
    hit = _cache.get(key)
    if hit is not None:
        return hit
    with _cache.key_lock(key):
        # Re-check: another thread may have populated the key while we waited.
        hit = _cache.get(key)
        if hit is not None:
            return hit
        value = producer()
        _cache.set(key, value, ttl)
        return value


def clear_cache() -> None:
    """Drop all cached entries (used by tests)."""
    _cache.clear()


# ---------------------------------------------------------------------------
# Low-level bdshare wrappers (each returns clean Python data, never DataFrames)
# ---------------------------------------------------------------------------

def _normalise_trade_row(row: dict[str, Any]) -> dict[str, Any]:
    """Turn one raw bdshare trade row into a clean, typed price record.

    ``change`` and ``change_percent`` are recomputed from last/previous price
    because bdshare's scraped ``change`` column has its sign stripped.

    Stocks that have **not traded** in the current/most-recent session come back
    from DSE with ``ltp = high = low = 0``, ``volume = 0`` and a *blank* change.
    We surface that honestly: ``traded = False``, today's fields are ``None``,
    and ``closing_price`` carries the last known price — rather than fabricating a
    misleading -100% move from a zero last-traded-price.
    """
    last = _num(row.get("ltp"))
    prev = _num(row.get("ycp"))
    close = _num(row.get("close"))
    traded = last is not None and last > 0

    if traded:
        change, change_percent = _compute_change(last, prev)
        day_high = _num(row.get("high"))
        day_low = _num(row.get("low"))
    else:
        # No trade this session: no last price / range / change to report.
        last = None
        change = None
        change_percent = None
        day_high = None
        day_low = None

    return {
        "trading_code": _clean_symbol(row.get("symbol")),
        "traded": traded,
        "last_traded_price": last,
        "day_high": day_high,
        "day_low": day_low,
        "closing_price": close,        # carried-forward last price when not traded
        "previous_close": prev,
        "change": change,
        "change_percent": change_percent,
        "trades": _num(row.get("trade")),
        "value_mn": _num(row.get("value")),
        "volume": _num(row.get("volume")),
    }


def _fetch_all_trades() -> list[dict[str, Any]]:
    """Fetch and normalise the full live trade table for every listed stock.

    Cached for ``LIVE_TTL`` seconds. This single fetch backs ``get_price``,
    ``get_all_prices`` and ``get_market_movers`` so they share one network call.

    :raises DSEDataError: if the DSE source is unreachable or returns nothing.
    """

    def producer() -> list[dict[str, Any]]:
        try:
            df = bdshare.get_current_trade_data()
        except BDShareError as exc:
            raise DSEDataError(
                "Could not reach the DSE data source for live prices. "
                "The exchange site may be down or unreachable. "
                f"(source error: {exc})"
            ) from exc
        records = df.to_dict("records")
        rows = [_normalise_trade_row(r) for r in records]
        rows = [r for r in rows if r["trading_code"]]
        if not rows:
            raise DSEDataError("DSE returned an empty price list.")
        return rows

    return _cached("all_trades", LIVE_TTL, producer)


def _fetch_market_info() -> list[dict[str, Any]]:
    """Fetch the recent market-summary rows (indices, volume, market cap).

    Most recent session first. Cached for ``MARKET_INFO_TTL`` seconds.

    :raises DSEDataError: if the source is unreachable or empty.
    """

    def producer() -> list[dict[str, Any]]:
        try:
            df = bdshare.get_market_info()
        except BDShareError as exc:
            raise DSEDataError(
                "Could not reach the DSE market-summary source. "
                f"(source error: {exc})"
            ) from exc
        records = df.to_dict("records")
        if not records:
            raise DSEDataError("DSE returned an empty market summary.")
        return records

    return _cached("market_info", MARKET_INFO_TTL, producer)


# ---------------------------------------------------------------------------
# Public, tool-facing data functions
# ---------------------------------------------------------------------------

def get_price(trading_code: str) -> dict[str, Any]:
    """Latest price record for a single stock.

    :param trading_code: DSE trading code, e.g. ``"GP"`` (case-insensitive).
    :returns: normalised price dict (see :func:`_normalise_trade_row`).
    :raises DSEDataError: on bad code or unreachable source.
    """
    code = (trading_code or "").strip()
    if not code:
        raise DSEDataError("No trading code provided. Example: 'GP', 'ACI', 'BEXIMCO'.")

    rows = _fetch_all_trades()
    target = code.upper()
    for row in rows:
        if row["trading_code"].upper() == target:
            return dict(row)  # copy: never hand out the cached object
    raise DSEDataError(
        f"Trading code {code!r} not found on DSE. "
        "Check the spelling — codes are short symbols like 'GP', 'ACI', or 'WALTONHIL'."
    )


def get_all_prices() -> list[dict[str, Any]]:
    """Latest price record for every listed stock.

    :returns: list of normalised price dicts (one per trading code).
    :raises DSEDataError: if the source is unreachable or empty.
    """
    # Copy each record so callers can't mutate the cached objects.
    return [dict(r) for r in _fetch_all_trades()]


def get_market_movers(top_n: int = 10) -> dict[str, list[dict[str, Any]]]:
    """Today's top gainers and losers by percentage change.

    Derived from the full live trade table (the dedicated DSE gainers endpoint
    is defunct), so the ranking is internally consistent with ``get_price``.

    :param top_n: how many of each to return (default 10).
    :returns: ``{"top_gainers": [...], "top_losers": [...]}`` where each entry is
              ``{trading_code, last_price, change, change_percent}``.
    :raises DSEDataError: if the source is unreachable or empty.
    """
    rows = _fetch_all_trades()
    ranked = [r for r in rows if r["change_percent"] is not None]

    gainers = sorted(ranked, key=lambda r: r["change_percent"], reverse=True)
    losers = sorted(ranked, key=lambda r: r["change_percent"])

    def shape(r: dict[str, Any]) -> dict[str, Any]:
        return {
            "trading_code": r["trading_code"],
            "last_price": r["last_traded_price"],
            "change": r["change"],
            "change_percent": r["change_percent"],
        }

    top_gainers = [shape(r) for r in gainers if r["change_percent"] > 0][:top_n]
    top_losers = [shape(r) for r in losers if r["change_percent"] < 0][:top_n]
    return {"top_gainers": top_gainers, "top_losers": top_losers}


def _valid_date(s: str) -> date:
    try:
        return datetime.strptime(s.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        raise DSEDataError(f"Invalid date {s!r}. Use the format YYYY-MM-DD, e.g. 2024-01-31.")


def get_historical(trading_code: str, start: str, end: str) -> list[dict[str, Any]]:
    """Historical daily OHLCV series for a stock between two dates (inclusive).

    :param trading_code: DSE trading code, e.g. ``"GP"`` (case-insensitive).
    :param start: start date ``YYYY-MM-DD``.
    :param end: end date ``YYYY-MM-DD``.
    :returns: list of daily records sorted oldest→newest, each
              ``{date, open, high, low, close, last_traded_price,
              previous_close, change, change_percent, volume, trades, value_mn}``.
    :raises DSEDataError: on bad code, bad dates, or unreachable source.
    """
    code = (trading_code or "").strip()
    if not code:
        raise DSEDataError("No trading code provided. Example: 'GP', 'ACI'.")

    start_d = _valid_date(start)
    end_d = _valid_date(end)
    if start_d > end_d:
        raise DSEDataError(f"Start date {start} is after end date {end}.")

    cache_key = f"hist:{code.upper()}:{start_d}:{end_d}"

    def producer() -> list[dict[str, Any]]:
        try:
            df = bdshare.get_historical_data(
                start=str(start_d), end=str(end_d), code=code.upper()
            )
        except BDShareError as exc:
            # bdshare raises BDShareError when the archive table is empty, too.
            raise DSEDataError(
                f"No historical data for {code!r} between {start} and {end}. "
                "The code may be wrong, or there were no trading days in that range. "
                f"(source note: {exc})"
            ) from exc

        out: list[dict[str, Any]] = []
        for raw_date, row in df.iterrows():
            last = _num(row.get("ltp"))
            prev = _num(row.get("ycp"))
            change, change_percent = _compute_change(last, prev)
            out.append(
                {
                    "date": str(raw_date).strip(),
                    "open": _num(row.get("open")),
                    "high": _num(row.get("high")),
                    "low": _num(row.get("low")),
                    "close": _num(row.get("close")),
                    "last_traded_price": last,
                    "previous_close": prev,
                    "change": change,
                    "change_percent": change_percent,
                    "volume": _num(row.get("volume")),
                    "trades": _num(row.get("trade")),
                    "value_mn": _num(row.get("value")),
                }
            )
        if not out:
            raise DSEDataError(
                f"No historical data for {code!r} between {start} and {end}."
            )
        # Present oldest→newest. Sort by the parsed date so ordering stays correct
        # even if the source ever changes its date string format (rows that fail
        # to parse sort last, preserving their relative order).
        out.sort(key=_hist_sort_key)
        return out

    return [dict(r) for r in _cached(cache_key, HISTORICAL_TTL, producer)]


def _hist_sort_key(record: dict[str, Any]) -> tuple[int, Any]:
    """Sort key for historical rows: parsed date when possible, else raw string."""
    raw = record.get("date", "")
    try:
        return (0, datetime.strptime(raw, "%Y-%m-%d").date())
    except (ValueError, TypeError):
        return (1, raw)


def market_open_now(now: Optional[datetime] = None) -> dict[str, Any]:
    """Determine whether the DSE is currently open, purely from clock + calendar.

    Trading window: Sunday–Thursday, 10:00–14:30 Asia/Dhaka. Public holidays are
    only considered if listed in :data:`MARKET_HOLIDAYS`.

    :param now: optional datetime (for testing); defaults to the current time.
        An aware datetime is converted to Dhaka time; a naive one is *assumed* to
        already be Dhaka local time rather than reinterpreted in the host's zone.
    :returns: dict with ``is_open``, ``status``, ``reason``, ``local_time``,
              ``timezone``, ``weekday``, ``trading_hours``.
    """
    tz = _dhaka_tz()
    if now is None:
        now = datetime.now(tz)
    elif now.tzinfo is None or now.utcoffset() is None:
        # Naive input: treat it as Dhaka-local, not the host machine's timezone.
        now = now.replace(tzinfo=tz)
    else:
        now = now.astimezone(tz)

    weekday = now.weekday()
    open_dt = now.replace(hour=_OPEN_TIME[0], minute=_OPEN_TIME[1], second=0, microsecond=0)
    close_dt = now.replace(hour=_CLOSE_TIME[0], minute=_CLOSE_TIME[1], second=0, microsecond=0)
    is_holiday = now.strftime("%Y-%m-%d") in MARKET_HOLIDAYS

    if is_holiday:
        is_open, reason = False, "DSE public holiday"
    elif weekday not in _TRADING_WEEKDAYS:
        is_open, reason = False, "Weekend — DSE is closed Friday and Saturday"
    elif now < open_dt:
        is_open, reason = False, "Before the 10:00 open"
    elif now > close_dt:
        is_open, reason = False, "After the 14:30 close"
    else:
        is_open, reason = True, "Within trading hours"

    return {
        "is_open": is_open,
        "status": "open" if is_open else "closed",
        "reason": reason,
        "local_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": _TIMEZONE_NAME,
        "weekday": now.strftime("%A"),
        "trading_hours": "Sunday–Thursday 10:00–14:30 (Asia/Dhaka)",
    }


def get_market_status() -> dict[str, Any]:
    """Whether the market is open right now, plus the latest DSEX index value.

    The open/closed decision is computed locally (no network needed). The DSEX
    index is a best-effort lookup of the most recent market-summary row; if that
    fetch fails, the open/closed status is still returned with the index marked
    unavailable.

    :returns: status dict including ``is_open`` and ``latest_dsex_index``.
    """
    status = market_open_now()

    latest_dsex_index: Optional[float] = None
    dsex_as_of: Optional[str] = None
    index_note: Optional[str] = None
    try:
        rows = _fetch_market_info()
        latest = rows[0]  # most recent session first
        latest_dsex_index = _round(_num(latest.get("DSEX Index")), 2)
        # Normalise the source's DD-MM-YYYY date to ISO, matching the rest of the API.
        dsex_as_of = _to_iso_date(latest.get("Date"))
    except DSEDataError as exc:
        index_note = f"DSEX index unavailable: {exc}"

    result = dict(status)
    result.update(
        {
            "latest_dsex_index": latest_dsex_index,
            "dsex_as_of": dsex_as_of,
            "note": (
                "Open/closed reflects weekday and time only; DSE public holidays "
                "are not accounted for unless configured in MARKET_HOLIDAYS."
            ),
        }
    )
    if index_note:
        result["index_note"] = index_note
    return result
