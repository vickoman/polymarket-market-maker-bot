# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Memory First

Before starting any task, always search the MCP memory (project: `polymarket-bot`) as the primary source of context. Use `memory_search` or `memory_context` to retrieve prior decisions, architecture notes, and project knowledge before exploring the codebase directly.

## Project Overview

Polymarket CLOB market-making bot. Provides automated two-sided quoting (YES/NO) on Polymarket prediction markets with inventory management, spread farming, and risk controls. Runs on Polygon network.

## Commands

```bash
# Install dependencies
pip install -r requirements.txt
pip install -e ".[dev]"    # includes black, ruff, pytest, pytest-asyncio

# Run the bot
python -m src.main

# Lint & format
ruff check src/
black --check src/
black src/                 # auto-format

# Run tests
pytest
pytest tests/test_foo.py   # single file
pytest -k "test_name"      # single test

# Docker
docker compose up --build -d
docker compose logs -f market-maker-bot
```

## Architecture

The bot is a single async Python process orchestrated by `MarketMakerBot` in `src/main.py`. It runs three concurrent `asyncio` tasks:

1. **Cancel/replace cycle** — refreshes quotes at `QUOTE_REFRESH_RATE_MS`, cancels stale orders past `ORDER_LIFETIME_MS`, and places new YES/NO quotes
2. **Auto-redeem loop** — polls every 5 minutes to redeem settled positions above threshold
3. **WebSocket listener** — streams real-time L2 orderbook updates

### Data Flow

```
PolymarketRestClient (REST) ──► MarketMakerBot.current_orderbook
PolymarketWebSocketClient (WS) ──► _handle_orderbook_update ──► current_orderbook
                                                                      │
QuoteEngine.generate_quotes(best_bid, best_ask) ◄─────────────────────┘
      │  uses InventoryManager to size & gate quotes
      ▼
RiskManager.validate_order(side, size_usd)
      │  checks exposure limits, position size, inventory skew
      ▼
OrderExecutor.place_order(order)
      │  signs via OrderSigner, POSTs to CLOB API
      ▼
Polymarket CLOB
```

### Key Components

- **`src/config.py`** — `Settings` (pydantic-settings, loads from `.env`). All bot parameters are env vars. Singleton via `get_settings()`.
- **`src/polymarket/rest_client.py`** — Async httpx client for REST (markets, orderbook, balances, open orders).
- **`src/polymarket/websocket_client.py`** — WebSocket client with handler registration pattern (`register_handler(type, callback)`). Auto-reconnects on disconnect.
- **`src/polymarket/order_signer.py`** — Ethereum signing with `eth-account`. Signs orders by hashing `market:side:size:price:time:salt`.
- **`src/market_maker/quote_engine.py`** — Generates `Quote` dataclass pairs (YES bid, NO bid). Calculates mid price, applies spread, delegates sizing to `InventoryManager`.
- **`src/inventory/inventory_manager.py`** — Tracks `Inventory` dataclass (yes/no positions, net exposure, skew). Gates quoting via `can_quote_yes/no`, adjusts sizes toward `target_balance`.
- **`src/risk/risk_manager.py`** — Pre-trade validation: exposure limits, position size caps, inventory skew checks. `validate_order()` returns `(bool, reason)`.
- **`src/execution/order_executor.py`** — Places/cancels orders via REST. Supports batch cancellations. Manages `pending_cancellations` set to avoid duplicates.
- **`src/services/auto_redeem.py`** — Polls for redeemable positions, redeems above USD threshold.
- **`src/services/metrics.py`** — Prometheus counters/gauges/histograms. Server exposed on port 9305.

### Important Patterns

- All modules use `structlog` with JSON output — use `structlog.get_logger(__name__)` for new loggers.
- All HTTP clients are `httpx.AsyncClient` — must call `.aclose()` in cleanup.
- Bot shutdown: `MarketMakerBot.cleanup()` cancels all open orders, then closes all clients. Signal handlers (SIGINT/SIGTERM) set `running=False`.
- NO quote (buy on NO side) is priced as `1.0 - ask_price` since YES + NO = 1.0 on Polymarket.
- The bot only places maker (passive) orders — never crosses the spread.

## Configuration

All configuration via environment variables or `.env` file (pydantic-settings). Required vars: `PRIVATE_KEY`, `PUBLIC_ADDRESS`, `MARKET_ID`. See `src/config.py` for full list with defaults.

## Code Style

- Python 3.11+, `from __future__ import annotations` in every file
- Black formatter, line length 100
- Ruff linter with rules: E (pycodestyle errors), F (pyflakes), I (isort)
- Type hints throughout, `dict[str, Any]` style (not `Dict`)
