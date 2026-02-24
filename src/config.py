from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    environment: str = "development"
    log_level: str = "INFO"

    # Polymarket API
    polymarket_api_url: str = Field(
        default="https://clob.polymarket.com", description="Polymarket CLOB API base URL"
    )
    polymarket_ws_url: str = Field(
        default="wss://ws-subscriptions-clob.polymarket.com/ws/market",
        description="Polymarket WebSocket URL",
    )

    # Authentication (optional in paper trading mode)
    private_key: str = Field(
        default="0x" + "0" * 64,
        description="Ethereum private key for signing orders",
    )
    public_address: str = Field(
        default="0x" + "0" * 40,
        description="Ethereum public address",
    )

    # Market configuration
    market_id: str = Field(description="Polymarket market ID to trade")
    conditional_token_address: str | None = None

    # Market discovery
    market_discovery_enabled: bool = Field(default=True, description="Enable market discovery")
    discovery_window_minutes: int = Field(
        default=15, description="Market discovery window (15m or 60m)"
    )

    # Quoting parameters
    default_size: float = Field(default=20.0, description="Default order size in USD")
    min_spread_bps: int = Field(default=200, description="Minimum spread in basis points")
    quote_step_bps: int = Field(default=5, description="Quote stepping in basis points")
    oversize_threshold: float = Field(default=1.5, description="Oversize multiplier threshold")

    # Inventory management
    max_exposure_usd: float = Field(default=500.0, description="Maximum net exposure in USD")
    min_exposure_usd: float = Field(default=-500.0, description="Minimum net exposure in USD")
    target_inventory_balance: float = Field(default=0.0, description="Target inventory balance")
    inventory_skew_limit: float = Field(default=0.20, description="Maximum inventory skew (0-1)")
    max_yes_position: float = Field(default=2000.0, description="Maximum YES token position")
    max_no_position: float = Field(default=2000.0, description="Maximum NO token position")

    # Unwind (skew reduction via SELL orders)
    unwind_skew_threshold: float = Field(
        default=0.25, description="Skew threshold to activate unwind"
    )
    unwind_size_multiplier: float = Field(
        default=0.5, description="SELL size as fraction of default_size"
    )
    unwind_price_discount_bps: int = Field(
        default=50, description="Price discount in bps for SELL orders"
    )

    # Cancel/replace logic
    cancel_replace_interval_ms: int = Field(
        default=500, description="Cancel/replace cycle interval (ms)"
    )
    taker_delay_ms: int = Field(default=500, description="Taker delay in milliseconds")
    batch_cancellations: bool = Field(default=True, description="Batch cancellation requests")

    # Risk management
    max_position_size_usd: float = Field(default=200.0, description="Maximum single position size")
    stop_loss_pct: float = Field(default=5.0, description="Stop loss percentage")

    # Auto-redeem
    auto_redeem_enabled: bool = Field(default=True, description="Enable auto-redeem")
    redeem_threshold_usd: float = Field(default=1.0, description="Minimum redeem amount in USD")

    # Gas optimization
    gas_batching_enabled: bool = Field(default=True, description="Enable gas batching")
    gas_price_gwei: float = Field(default=20.0, description="Gas price in Gwei")

    # Auto-close
    auto_close_enabled: bool = Field(default=False, description="Enable auto-close logic")
    close_spread_threshold_bps: int = Field(
        default=50, description="Minimum spread to close position (bps)"
    )

    # Paper trading
    paper_trading: bool = Field(
        default=False, description="Enable paper trading mode (no real orders)"
    )
    paper_trading_db_path: str = Field(
        default="paper_trades.db", description="SQLite database path"
    )

    # Adaptive spread
    adaptive_spread_enabled: bool = Field(
        default=False, description="Enable adaptive spread based on fill rate"
    )
    target_fill_rate_min: float = Field(
        default=0.15, description="Fill rate below this → tighten spread"
    )
    target_fill_rate_max: float = Field(
        default=0.35, description="Fill rate above this → widen spread"
    )
    min_spread_floor_bps: int = Field(
        default=50, description="Absolute minimum spread in basis points"
    )
    max_spread_ceiling_bps: int = Field(
        default=300, description="Absolute maximum spread in basis points"
    )
    spread_adjust_step_bps: int = Field(
        default=5, description="Spread adjustment step per cycle in basis points"
    )

    # Performance tuning
    quote_refresh_rate_ms: int = Field(
        default=2000, description="Quote refresh rate in milliseconds"
    )
    order_lifetime_ms: int = Field(default=5000, description="Order lifetime before refresh (ms)")

    # Metrics and logging
    metrics_host: str = "0.0.0.0"
    metrics_port: int = 9305

    # RPC endpoint for on-chain operations
    rpc_url: str = Field(default="https://polygon-rpc.com", description="Polygon RPC endpoint")


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings
