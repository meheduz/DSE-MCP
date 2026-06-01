"""
server.py
~~~~~~~~~
A Model Context Protocol (MCP) server exposing live Dhaka Stock Exchange (DSE)
data as tools, for use inside Claude Desktop (or any MCP client).

Run it over stdio:

    python server.py

All DSE interaction is isolated in ``data.py``; this file only defines the MCP
tool surface and handles errors so a bad code, a network failure, or a
market-closed state returns a clear message instead of crashing the server.

Tools:
    get_price(trading_code)            -> one stock's latest price snapshot
    get_market_movers()               -> today's top 10 gainers and losers
    get_all_prices()                  -> latest price for every listed stock
    get_historical(code, start, end)  -> daily OHLCV series between two dates
    get_market_status()               -> open/closed + latest DSEX index
"""

from __future__ import annotations

from typing import Any

import anyio
from mcp.server.fastmcp import FastMCP

from . import data
from .data import DSEDataError

mcp = FastMCP(
    "dse-stock",
    instructions=(
        "Live Dhaka Stock Exchange (DSE) data. Trading codes are short symbols "
        "such as 'GP', 'ACI', 'BEXIMCO', or 'WALTONHIL'. Money values are in "
        "Bangladeshi Taka (BDT); 'value_mn' is turnover in millions of Taka. "
        "When the market is closed, prices reflect the most recent trading "
        "session. A 'change' field is the move versus the previous close."
    ),
)


async def _run(fn, *args) -> Any:
    """Run a blocking ``data.py`` call in a worker thread and normalise errors.

    Returns the function's result, or ``{"error": <clear message>}`` so the
    model receives an explanation instead of the server raising/crashing.
    """
    try:
        return await anyio.to_thread.run_sync(fn, *args)
    except DSEDataError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # last-resort guard: never crash the server
        return {"error": f"Unexpected error fetching DSE data: {exc}"}


@mcp.tool()
async def get_price(trading_code: str) -> dict[str, Any]:
    """Get the latest price snapshot for one DSE-listed stock.

    Args:
        trading_code: The stock's DSE trading code, e.g. "GP", "ACI", "BEXIMCO"
            (case-insensitive).

    Returns:
        A dict with last traded price, day high/low, closing price, previous
        close, change amount, change percent, volume, number of trades, and
        turnover in millions of Taka. On an unknown code or a source failure it
        returns ``{"error": "<message>"}``. Missing numeric fields are ``null``.
    """
    return await _run(data.get_price, trading_code)


@mcp.tool()
async def get_market_movers() -> dict[str, Any]:
    """Get today's top 10 gainers and top 10 losers on the DSE.

    Ranked by percentage change versus the previous close. If the market is
    closed, this reflects the most recent trading session.

    Returns:
        ``{"top_gainers": [...], "top_losers": [...]}`` where each entry has
        ``trading_code``, ``last_price``, ``change`` and ``change_percent``.
        On a source failure, returns ``{"error": "<message>"}``.
    """
    return await _run(data.get_market_movers)


@mcp.tool()
async def get_all_prices() -> dict[str, Any]:
    """Get the latest price for every stock currently listed on the DSE.

    Returns:
        ``{"count": <int>, "prices": [...]}`` where each price entry matches the
        shape returned by ``get_price``. On a source failure, returns
        ``{"error": "<message>"}``. This list is large (hundreds of stocks).
    """
    result = await _run(data.get_all_prices)
    if isinstance(result, dict):  # an error envelope
        return result
    return {"count": len(result), "prices": result}


@mcp.tool()
async def get_historical(trading_code: str, start: str, end: str) -> dict[str, Any]:
    """Get the daily historical price series for a stock between two dates.

    Args:
        trading_code: The stock's DSE trading code, e.g. "GP" (case-insensitive).
        start: Start date in YYYY-MM-DD format (inclusive).
        end: End date in YYYY-MM-DD format (inclusive).

    Returns:
        ``{"trading_code", "start", "end", "count", "series": [...]}`` with
        ``series`` sorted oldest→newest; each row has date, open, high, low,
        close, last traded price, previous close, change, change percent, volume,
        trades, and turnover (value_mn). On bad input or a source failure,
        returns ``{"error": "<message>"}``.
    """
    result = await _run(data.get_historical, trading_code, start, end)
    if isinstance(result, dict):  # an error envelope
        return result
    return {
        "trading_code": trading_code.strip().upper(),
        "start": start,
        "end": end,
        "count": len(result),
        "series": result,
    }


@mcp.tool()
async def get_market_status() -> dict[str, Any]:
    """Check whether the DSE is open right now and get the latest DSEX index.

    The open/closed decision is based on Bangladesh time (DSE trades Sunday–
    Thursday, 10:00–14:30 Asia/Dhaka); public holidays are not accounted for.
    The DSEX index is the value from the most recent market summary.

    Returns:
        A dict with ``is_open`` (bool), ``status``, ``reason``, ``local_time``,
        ``timezone``, ``trading_hours``, ``latest_dsex_index`` and ``dsex_as_of``.
        The open/closed fields are always present even if the index lookup fails.
    """
    return await _run(data.get_market_status)


def main() -> None:
    """Console-script entry point: serve the MCP tools over stdio.

    Registered as ``dse-mcp`` in pyproject.toml, and used by ``python -m dse_mcp``.
    """
    # Communicate with the MCP client (e.g. Claude Desktop) over stdio.
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
