# DSE Stock MCP Server

A [Model Context Protocol](https://modelcontextprotocol.io) server that exposes
**live Dhaka Stock Exchange (DSE)** data to Claude Desktop (or any MCP client)
as a set of tools. Ask Claude about Bangladeshi stocks in plain English and it
will call these tools to fetch real prices, market movers, and history.

Built with the official **MCP Python SDK (FastMCP)** and the
[`bdshare`](https://pypi.org/project/bdshare/) library for DSE data. All data
access is isolated in `data.py`, so the source can be swapped without touching
the server.

---

## What it does

Five tools are exposed to the model:

| Tool | What it returns |
|------|-----------------|
| `get_price(trading_code)` | Last traded price, day high/low, closing price, change amount, change %, and volume for one stock. |
| `get_market_movers()` | Today's top 10 gainers and top 10 losers (trading code + % change). |
| `get_all_prices()` | The latest price for every listed stock. |
| `get_historical(trading_code, start, end)` | Daily OHLCV series between two `YYYY-MM-DD` dates. |
| `get_market_status()` | Whether the DSE is currently open, plus the latest DSEX index value. |

Notes on the data:

- **Money is in Bangladeshi Taka (BDT).** `value_mn` is turnover in millions of Taka.
- **All numeric fields are clean floats** (or `null` when genuinely missing) — never NaN or raw scraped text.
- **`change` is signed and computed locally** as `last price − previous close`. (The upstream feed strips the minus sign, so we recompute it; a falling stock correctly shows a negative change.)
- **When the market is closed**, prices reflect the most recent trading session — DSE serves the last session's snapshot.
- A small **30-second in-memory cache** for live data means repeated questions don't hammer the DSE site.
- **Errors are returned, not raised**: an unknown trading code, a network failure, or a closed market yields a clear `{"error": "..."}` message instead of crashing the server.

---

## Setup

Requires **Python 3.11+**. Installing the package puts a `dse-mcp` command on
your path (and pulls in all dependencies).

```bash
# Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# Install straight from GitHub …
pip install "git+https://github.com/meheduz/DSE-MCP.git"

# … or clone and install locally (use -e for an editable/dev install)
git clone https://github.com/meheduz/DSE-MCP.git
cd DSE-MCP && pip install -e .
```

Once published to PyPI it's simply `pip install dse-mcp` (or, with no install at
all, `uvx dse-mcp` / `pipx install dse-mcp`).

Verify it works:

```bash
dse-mcp            # starts the stdio server (Ctrl-C to stop) — Claude launches this for you
python check.py    # optional: prints a live price + movers, or the fallback message
```

The server speaks MCP over **stdio**, so you normally don't run it by hand —
Claude Desktop launches the `dse-mcp` command for you using the config below.

---

## Register it with Claude Desktop

Add this to your **`claude_desktop_config.json`**:

Because the package installs a `dse-mcp` command, the config is just one line —
point `command` at the `dse-mcp` inside your venv:

```json
{
  "mcpServers": {
    "dse-stock": {
      "command": "/absolute/path/to/.venv/bin/dse-mcp"
    }
  }
}
```

Replace `/absolute/path/to/.venv` with your venv (run `which dse-mcp` with it
activated to get the exact path). On **Windows** it's
`...\.venv\Scripts\dse-mcp.exe` (escape backslashes in JSON). If you installed it
globally with **pipx**, `"command": "dse-mcp"` alone works; once it's on PyPI,
`"command": "uvx", "args": ["dse-mcp"]` runs it with no install at all.

**Where `claude_desktop_config.json` lives:**

| OS | Path |
|----|------|
| **macOS** | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| **Windows** | `%APPDATA%\Claude\claude_desktop_config.json` |
| **Linux** | `~/.config/Claude/claude_desktop_config.json` |

If the file doesn't exist yet, create it with exactly the content above. If it
already has other servers, add the `"dse-stock"` entry inside the existing
`"mcpServers"` object. **Fully quit and reopen Claude Desktop** after saving —
the `dse-stock` tools then appear under the 🔌 / tools menu.

---

## Example questions to ask Claude

Once connected, try:

1. **"What are today's top gainers and losers on the DSE?"**
2. **"What's the latest price and day range for Grameenphone (GP)?"**
3. **"Is the Dhaka Stock Exchange open right now, and what's the DSEX index?"**

Other things it can answer: *"Show me GP's daily closing prices from 2025-01-01
to 2025-03-31"* or *"List the 5 most actively traded stocks today."*

> Note: the DSE day-end archive only goes back to roughly mid-2024, so very old
> historical date ranges may return "no trading days in that range" rather than
> data — that's a source limitation, not an error.

---

## Project layout

```text
dse_mcp/
  __init__.py                # package version
  __main__.py                # enables `python -m dse_mcp`
  server.py                  # FastMCP server: the 5 tools + error handling (stdio)
  data.py                    # all bdshare interaction, TTL cache, normalisation
check.py                     # standalone smoke test (no MCP client needed)
tests/                       # offline pytest suite (no network)
pyproject.toml               # packaging + the `dse-mcp` console-script entry point
requirements.txt             # exact pinned versions for reproducible dev installs
claude_desktop_config.json   # ready-to-copy registration snippet
LICENSE
README.md
```

To swap the data source later, reimplement the functions in `dse_mcp/data.py`
(`get_price`, `get_all_prices`, `get_market_movers`, `get_historical`,
`get_market_status`) — `server.py` never imports `bdshare` directly.

### Running the tests

The test suite stubs the DSE fetch, so it runs offline:

```bash
pip install -e ".[dev]"
pytest
```

`check.py` is the live smoke test; it needs the DSE site to be reachable.

### Optional: marking holidays

The open/closed check in `get_market_status()` uses weekday + time only. DSE
public holidays shift yearly, so they aren't hard-coded; add known closure dates
to `MARKET_HOLIDAYS` (a set of `"YYYY-MM-DD"` strings) in `data.py` to have them
treated as closed.

---

## Troubleshooting

- **Tools don't show up in Claude Desktop** — confirm the `command` path points
  at the venv's Python and that `pip install -r requirements.txt` ran inside
  that venv; then fully restart Claude Desktop.
- **Everything returns an `error` about reaching DSE** — the exchange site may be
  down or unreachable from your network. The DSE source publishes only on
  business days; outside trading you'll still get the last session's prices.
- **`ZoneInfoNotFoundError`** — install `tzdata` (it's in `requirements.txt`);
  the code falls back to a fixed UTC+6 offset if the tz database is missing.

---

## Disclaimer & License

This project fetches public Dhaka Stock Exchange data by scraping `dsebd.org`
through the `bdshare` library. It is provided **for educational and personal use**;
it is not affiliated with or endorsed by the DSE, and the data is not guaranteed
to be accurate, complete, or real-time. Do not rely on it for trading decisions.
Please use it responsibly and avoid hammering the source.

Released under the **MIT License** — see [LICENSE](LICENSE).
