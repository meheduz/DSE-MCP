"""Offline tests for dse_mcp.data. No network: the DSE fetch is stubbed."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

from dse_mcp import data
from dse_mcp.data import DSEDataError


@pytest.fixture(autouse=True)
def fresh_cache():
    data.clear_cache()
    yield
    data.clear_cache()


def row(symbol, ltp, ycp, close=None, high=None, low=None, volume=1000):
    return {
        "symbol": symbol, "ltp": ltp, "ycp": ycp, "close": close if close is not None else ltp,
        "high": high if high is not None else ltp, "low": low if low is not None else ltp,
        "trade": 10, "value": 1.5, "volume": volume,
    }


@pytest.fixture
def trades(monkeypatch):
    rows = [
        data._normalise_trade_row(r)
        for r in [
            row("GP", 300.0, 290.0),
            row("ACI", 200.0, 210.0),
            row("BEXIMCO", 100.0, 100.0),
            row("IDLE", 0, 50.0, close=50.0),
        ]
    ]
    monkeypatch.setattr(data, "_fetch_all_trades", lambda: rows)
    return rows


# --- number cleanup ---------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    (1, 1.0), ("2.5", 2.5), (None, None), (True, None),
    ("abc", None), (float("nan"), None), (float("inf"), None),
])
def test_num(raw, expected):
    assert data._num(raw) == expected


def test_compute_change_signed():
    assert data._compute_change(95.0, 100.0) == (-5.0, -5.0)
    assert data._compute_change(110.0, 100.0) == (10.0, 10.0)


@pytest.mark.parametrize("last, prev", [(None, 100.0), (100.0, None), (100.0, 0)])
def test_compute_change_undefined(last, prev):
    assert data._compute_change(last, prev) == (None, None)


@pytest.mark.parametrize("raw", [None, float("nan"), "nan", "None", "  "])
def test_clean_symbol_junk(raw):
    assert data._clean_symbol(raw) == ""


def test_to_iso_date():
    assert data._to_iso_date("14-12-2026") == "2026-12-14"
    assert data._to_iso_date("2026-12-14") == "2026-12-14"
    assert data._to_iso_date("") is None
    assert data._to_iso_date("Dec 14") == "Dec 14"


# --- trade rows -------------------------------------------------------------

def test_traded_row_recomputes_change():
    r = data._normalise_trade_row(row("GP", 300.0, 290.0))
    assert r["traded"] is True
    assert r["change"] == 10.0
    assert r["change_percent"] == round(10 / 290 * 100, 2)


def test_untraded_row_has_no_fake_move():
    r = data._normalise_trade_row(row("IDLE", 0, 50.0, close=50.0))
    assert r["traded"] is False
    assert r["last_traded_price"] is None
    assert r["change"] is None and r["change_percent"] is None
    assert r["closing_price"] == 50.0


# --- tool-facing functions --------------------------------------------------

def test_get_price_case_insensitive(trades):
    assert data.get_price("  gp ")["trading_code"] == "GP"


def test_get_price_returns_copy(trades):
    data.get_price("GP")["last_traded_price"] = -1
    assert data.get_price("GP")["last_traded_price"] == 300.0


@pytest.mark.parametrize("code", ["", "   ", None, "NOTREAL"])
def test_get_price_bad_code(trades, code):
    with pytest.raises(DSEDataError):
        data.get_price(code)


def test_market_movers(trades):
    movers = data.get_market_movers()
    assert [m["trading_code"] for m in movers["top_gainers"]] == ["GP"]
    assert [m["trading_code"] for m in movers["top_losers"]] == ["ACI"]


def test_get_all_prices(trades):
    assert len(data.get_all_prices()) == 4


@pytest.mark.parametrize("start, end", [("2026-13-01", "2026-12-31"), ("bad", "2026-01-01"),
                                        ("2026-02-01", "2026-01-01")])
def test_get_historical_bad_dates(start, end):
    with pytest.raises(DSEDataError):
        data.get_historical("GP", start, end)


# --- market hours (Sun-Thu 10:00-14:30 Asia/Dhaka) --------------------------

@pytest.mark.parametrize("when, is_open", [
    (datetime(2026, 12, 13, 11, 0), True),    # Sunday, mid-session
    (datetime(2026, 12, 17, 14, 30), True),   # Thursday, at the close
    (datetime(2026, 12, 14, 9, 59), False),   # before open
    (datetime(2026, 12, 14, 14, 31), False),  # after close
    (datetime(2026, 12, 18, 11, 0), False),   # Friday
    (datetime(2026, 12, 19, 11, 0), False),   # Saturday
])
def test_market_open_now(when, is_open):
    assert data.market_open_now(when)["is_open"] is is_open


def test_market_open_converts_aware_time():
    utc = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)  # 11:00 in Dhaka
    assert data.market_open_now(utc)["is_open"] is True


def test_market_holiday(monkeypatch):
    monkeypatch.setattr(data, "MARKET_HOLIDAYS", {"2026-12-16"})
    result = data.market_open_now(datetime(2026, 12, 16, 11, 0))
    assert result["is_open"] is False and "holiday" in result["reason"].lower()


def test_market_status_survives_index_failure(monkeypatch):
    def boom():
        raise DSEDataError("down")
    monkeypatch.setattr(data, "_fetch_market_info", boom)
    status = data.get_market_status()
    assert "is_open" in status and status["latest_dsex_index"] is None
    assert "index_note" in status


# --- cache ------------------------------------------------------------------

def test_cache_calls_producer_once():
    calls = []
    producer = lambda: calls.append(1) or "value"
    assert data._cached("k", 60, producer) == "value"
    assert data._cached("k", 60, producer) == "value"
    assert len(calls) == 1
