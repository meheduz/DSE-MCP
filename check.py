"""
check.py
~~~~~~~~
Standalone smoke test for the DSE data layer — no MCP client required.

Exercises the data functions that back the MCP tools and prints either real
DSE data or the graceful fallback message (e.g. when the market is closed or the
source is unreachable). Run it after installing requirements:

    python check.py
"""

from __future__ import annotations

import json

from dse_mcp import data


def show(title: str, value) -> None:
    print(f"\n{'=' * 64}\n{title}\n{'=' * 64}")
    print(json.dumps(value, indent=2, ensure_ascii=False))


def main() -> None:
    # 1. Market status is computed locally and should always work.
    try:
        show("get_market_status()", data.get_market_status())
    except Exception as exc:  # pragma: no cover - defensive
        show("get_market_status() FAILED", {"error": str(exc)})

    # 2. A single price. GP (Grameenphone) is a large, always-listed stock.
    try:
        show("get_price('GP')", data.get_price("GP"))
    except data.DSEDataError as exc:
        show("get_price('GP') fallback", {"error": str(exc)})

    # 3. Market movers (top gainers / losers).
    try:
        movers = data.get_market_movers()
        show(
            "get_market_movers() — counts + first of each",
            {
                "gainers": len(movers["top_gainers"]),
                "losers": len(movers["top_losers"]),
                "top_gainer": movers["top_gainers"][0] if movers["top_gainers"] else None,
                "top_loser": movers["top_losers"][0] if movers["top_losers"] else None,
            },
        )
    except data.DSEDataError as exc:
        show("get_market_movers() fallback", {"error": str(exc)})

    # 4. Bad trading code -> clear, non-crashing error.
    try:
        data.get_price("NOTAREALCODE")
        print("\n[!] expected an error for a bad code but got none")
    except data.DSEDataError as exc:
        show("get_price('NOTAREALCODE') -> handled error", {"error": str(exc)})


if __name__ == "__main__":
    main()
