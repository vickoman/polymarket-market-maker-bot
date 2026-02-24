from __future__ import annotations

import asyncio
import signal
import time
from typing import Any

import structlog
from dotenv import load_dotenv

from src.config import Settings, get_settings
from src.execution.order_executor import OrderExecutor
from src.inventory.inventory_manager import InventoryManager
from src.logging_config import configure_logging
from src.market_maker.adaptive_spread import AdaptiveSpreadEngine
from src.market_maker.quote_engine import QuoteEngine
from src.polymarket.order_signer import OrderSigner
from src.polymarket.rest_client import PolymarketRestClient
from src.polymarket.websocket_client import PolymarketWebSocketClient
from src.risk.risk_manager import RiskManager
from src.services import AutoRedeem, start_metrics_server
from src.services.paper_order_book import PaperOrderBook
from src.services.paper_trading_tracker import PaperTradingTracker

logger = structlog.get_logger(__name__)


class MarketMakerBot:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.running = False
        self.rest_client = PolymarketRestClient(settings)
        self.ws_client = PolymarketWebSocketClient(settings)
        self.order_signer: OrderSigner | None = None
        if not settings.paper_trading:
            self.order_signer = OrderSigner(settings.private_key)

        self.inventory_manager = InventoryManager(
            settings.max_exposure_usd,
            settings.min_exposure_usd,
            settings.target_inventory_balance,
        )
        self.risk_manager = RiskManager(settings, self.inventory_manager)
        self.adaptive_spread = AdaptiveSpreadEngine(settings)
        self.quote_engine = QuoteEngine(settings, self.inventory_manager, self.adaptive_spread)

        # Paper trading setup
        self.paper_tracker: PaperTradingTracker | None = None
        self.paper_book: PaperOrderBook | None = None
        if settings.paper_trading:
            self.paper_tracker = PaperTradingTracker(settings)
            self.paper_book = PaperOrderBook(self.paper_tracker, self.inventory_manager)
            logger.info("paper_trading_mode_enabled", db_path=settings.paper_trading_db_path)

        self.order_executor = OrderExecutor(
            settings, self.order_signer, self.paper_tracker, self.paper_book
        )

        self.auto_redeem = AutoRedeem(settings)

        self.current_orderbook: dict[str, Any] = {}
        self.market_info: dict[str, Any] = {}
        self.open_orders: dict[str, dict[str, Any]] = {}
        self.last_quote_time = 0.0
        self._orderbook_refresh_counter = 0
        self._asset_ids: set[str] = set()

    def _extract_token_ids(self, market: dict[str, Any]) -> dict[str, Any]:
        """Ensure market dict has yes_token_id and no_token_id fields."""
        if "yes_token_id" not in market:
            for token in market.get("tokens", []):
                outcome = token.get("outcome", "").lower()
                if outcome == "yes":
                    market["yes_token_id"] = token["token_id"]
                elif outcome == "no":
                    market["no_token_id"] = token["token_id"]
        return market

    async def discover_market(self) -> dict[str, Any] | None:
        if not self.settings.market_discovery_enabled:
            market = await self.rest_client.get_market_info(self.settings.market_id)
            return self._extract_token_ids(market)

        try:
            markets = await self.rest_client.get_markets(active=True, closed=False)

            for market in markets:
                if market.get("condition_id") == self.settings.market_id:
                    market = self._extract_token_ids(market)
                    logger.info(
                        "market_discovered",
                        market_id=market.get("condition_id"),
                        question=market.get("question"),
                    )
                    return market

            logger.info("market_not_in_list_fetching_directly", market_id=self.settings.market_id)
            market = await self.rest_client.get_market_info(self.settings.market_id)
            return self._extract_token_ids(market)
        except Exception as e:
            logger.error("market_discovery_failed", error=str(e))
            return None

    def _parse_orderbook(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Extract best_bid/best_ask from raw orderbook bids/asks arrays."""
        bids = raw.get("bids", [])
        asks = raw.get("asks", [])
        best_bid = max((float(b["price"]) for b in bids), default=0.0)
        best_ask = min((float(a["price"]) for a in asks), default=1.0)
        raw["best_bid"] = best_bid
        raw["best_ask"] = best_ask
        return raw

    async def update_orderbook(self):
        try:
            yes_token_id = self.market_info.get("yes_token_id", "")
            if not yes_token_id:
                logger.warning("no_yes_token_id_for_orderbook")
                return
            orderbook = await self.rest_client.get_orderbook(yes_token_id)
            self.current_orderbook = self._parse_orderbook(orderbook)
        except Exception as e:
            logger.error("orderbook_update_failed", error=str(e))

    def _handle_orderbook_update(self, data: dict[str, Any]):
        # WS messages use asset_id (token_id) in the "market" field, not condition_id
        msg_market = data.get("market", "")
        if msg_market in self._asset_ids or msg_market == self.settings.market_id:
            old_bid = self.current_orderbook.get("best_bid")
            old_ask = self.current_orderbook.get("best_ask")

            # price_change events include best_bid/best_ask directly
            price_changes = data.get("price_changes", [])
            if price_changes:
                change = price_changes[0]
                best_bid = change.get("best_bid")
                best_ask = change.get("best_ask")
                if best_bid is not None and best_ask is not None:
                    self.current_orderbook["best_bid"] = float(best_bid)
                    self.current_orderbook["best_ask"] = float(best_ask)
            elif data.get("bids") or data.get("asks"):
                self.current_orderbook = self._parse_orderbook(data)

            new_bid = self.current_orderbook.get("best_bid")
            new_ask = self.current_orderbook.get("best_ask")
            if new_bid != old_bid or new_ask != old_ask:
                logger.info(
                    "orderbook_updated_ws",
                    best_bid=new_bid,
                    best_ask=new_ask,
                    asset_id=msg_market,
                )

    async def refresh_quotes(self, market_info: dict[str, Any]):
        current_time = time.time() * 1000
        elapsed = current_time - self.last_quote_time

        if elapsed < self.settings.quote_refresh_rate_ms:
            return

        self.last_quote_time = current_time

        # Periodic REST orderbook refresh every 30 cycles as fallback
        self._orderbook_refresh_counter += 1
        if not self.current_orderbook or self._orderbook_refresh_counter >= 30:
            await self.update_orderbook()
            self._orderbook_refresh_counter = 0

        orderbook = self.current_orderbook

        best_bid = float(orderbook.get("best_bid", 0))
        best_ask = float(orderbook.get("best_ask", 1))

        if best_bid <= 0 or best_ask >= 1:
            logger.warning("invalid_orderbook", best_bid=best_bid, best_ask=best_ask)
            return

        yes_token_id = market_info.get("yes_token_id", "")
        no_token_id = market_info.get("no_token_id", "")

        yes_quote, no_quote = self.quote_engine.generate_quotes(
            self.settings.market_id, best_bid, best_ask, yes_token_id, no_token_id
        )

        await self._cancel_stale_orders()

        if yes_quote:
            await self._place_quote(yes_quote, "YES")

        if no_quote:
            await self._place_quote(no_quote, "NO")

        # Generate unwind SELL quotes to reduce inventory skew
        unwind_quotes = self.quote_engine.generate_unwind_quotes(
            self.settings.market_id, best_bid, best_ask, yes_token_id, no_token_id
        )
        for uq in unwind_quotes:
            outcome = "YES" if uq.token_id == yes_token_id else "NO"
            await self._place_quote(uq, outcome)

    async def _cancel_stale_orders(self):
        if self.settings.paper_trading:
            # Cancel stale paper orders to prevent unbounded accumulation
            if self.paper_book and self.paper_tracker:
                stale_ids = []
                current_time = time.time() * 1000
                for order_id, paper_order in list(self.paper_book._orders.items()):
                    created = paper_order.order.get("_created_ms", 0)
                    if created > 0 and (current_time - created) > self.settings.order_lifetime_ms:
                        stale_ids.append(order_id)
                if stale_ids:
                    for oid in stale_ids:
                        self.paper_tracker.mark_cancelled(oid)
                        self.paper_book.remove_order(oid)
            return

        if self.order_signer is None:
            return

        try:
            open_orders = await self.rest_client.get_open_orders(
                self.order_signer.get_address(), self.settings.market_id
            )

            current_time = time.time() * 1000
            order_ids_to_cancel = []

            for order in open_orders:
                order_time = order.get("timestamp", 0)
                age = current_time - order_time

                if age > self.settings.order_lifetime_ms:
                    order_ids_to_cancel.append(order.get("id"))

            if order_ids_to_cancel:
                await self.order_executor.batch_cancel_orders(order_ids_to_cancel)
        except Exception as e:
            logger.error("stale_order_cancellation_failed", error=str(e))

    async def _place_quote(self, quote: Any, outcome: str):
        is_valid, reason = self.risk_manager.validate_order(
            quote.side, quote.size * quote.price, outcome=outcome, size_tokens=quote.size
        )

        if not is_valid:
            logger.warning("quote_rejected", reason=reason, outcome=outcome)
            return

        try:
            order = {
                "market": quote.market,
                "side": quote.side,
                "size": str(quote.size),
                "price": str(quote.price),
                "token_id": quote.token_id,
                "_created_ms": time.time() * 1000,
            }

            result = await self.order_executor.place_order(order, outcome=outcome)
            logger.info(
                "quote_placed",
                outcome=outcome,
                side=quote.side,
                price=quote.price,
                size=quote.size,
                order_id=result.get("id"),
            )
        except Exception as e:
            logger.error("quote_placement_failed", outcome=outcome, error=str(e))

    async def run_cancel_replace_cycle(self, market_info: dict[str, Any]):
        while self.running:
            try:
                await self.refresh_quotes(market_info)
                await asyncio.sleep(self.settings.cancel_replace_interval_ms / 1000.0)
            except Exception as e:
                logger.error("cancel_replace_cycle_error", error=str(e))
                await asyncio.sleep(1)

    async def run_fill_simulation_loop(self):
        fill_log_counter = 0
        while self.running:
            try:
                if self.paper_book and self.current_orderbook:
                    filled = self.paper_book.check_fills(self.current_orderbook)
                    if filled:
                        for _ in filled:
                            self.adaptive_spread.record_fill()
                    fill_log_counter += 1
                    # Log diagnostics every ~30 seconds
                    if fill_log_counter >= 30:
                        fill_log_counter = 0
                        open_count = len(self.paper_book._orders)
                        logger.info(
                            "paper_fill_check_status",
                            open_orders=open_count,
                            best_bid=self.current_orderbook.get("best_bid"),
                            best_ask=self.current_orderbook.get("best_ask"),
                            fills_this_check=len(filled) if filled else 0,
                        )
                await asyncio.sleep(self.settings.cancel_replace_interval_ms / 1000.0)
            except Exception as e:
                logger.error("fill_simulation_error", error=str(e))
                await asyncio.sleep(1)

    async def run_paper_redemption_loop(self):
        """Periodically redeem matched YES/NO pairs in paper trading mode.

        In production, auto-redeem converts YES+NO pairs into $1 each.
        This loop simulates that behavior so position limits don't
        permanently block new orders.
        """
        while self.running:
            try:
                inv = self.inventory_manager.inventory
                pairs = min(inv.yes_position, inv.no_position)
                min_redeem = self.settings.default_size

                if pairs >= min_redeem and self.current_orderbook:
                    price = float(self.current_orderbook.get("best_bid", 0))
                    if price > 0:
                        redeemed = self.inventory_manager.redeem_pairs(price)
                        if redeemed > 0 and self.paper_tracker:
                            self.paper_tracker.record_redemption(
                                redeemed,
                                self.settings.market_id,
                                self.market_info.get("yes_token_id", ""),
                                self.market_info.get("no_token_id", ""),
                            )
                await asyncio.sleep(60)
            except Exception as e:
                logger.error("paper_redemption_error", error=str(e))
                await asyncio.sleep(60)

    async def run_auto_redeem(self):
        while self.running:
            try:
                if self.settings.auto_redeem_enabled and self.order_signer is not None:
                    await self.auto_redeem.auto_redeem_all(self.order_signer.get_address())
                await asyncio.sleep(300)
            except Exception as e:
                logger.error("auto_redeem_error", error=str(e))
                await asyncio.sleep(60)

    async def run(self):
        self.running = True

        logger.info("market_maker_starting", market_id=self.settings.market_id)

        market_info = await self.discover_market()
        if not market_info:
            logger.error("market_not_available")
            return

        self.market_info = market_info
        # Store token_ids for WS message matching
        self._asset_ids = {
            tid
            for tid in [
                market_info.get("yes_token_id"),
                market_info.get("no_token_id"),
            ]
            if tid
        }
        await self.update_orderbook()

        logger.info(
            "orderbook_initial",
            best_bid=self.current_orderbook.get("best_bid"),
            best_ask=self.current_orderbook.get("best_ask"),
            asset_ids=list(self._asset_ids),
        )

        if self.settings.market_discovery_enabled:
            await self.ws_client.connect()
            await self.ws_client.subscribe_orderbook(
                self.settings.market_id, assets_ids=list(self._asset_ids)
            )
            # Register WS handlers after connect
            self.ws_client.register_handler("price_change", self._handle_orderbook_update)
            self.ws_client.register_handler("book_snapshot", self._handle_orderbook_update)

        self._tasks = [
            asyncio.create_task(self.run_cancel_replace_cycle(market_info)),
            asyncio.create_task(self.run_auto_redeem()),
        ]

        if self.settings.paper_trading:
            self._tasks.append(asyncio.create_task(self.run_fill_simulation_loop()))
            self._tasks.append(asyncio.create_task(self.run_paper_redemption_loop()))

        if self.ws_client.running:
            self._tasks.append(asyncio.create_task(self.ws_client.listen()))

        try:
            await asyncio.gather(*self._tasks)
        except asyncio.CancelledError:
            logger.info("tasks_cancelled")
        finally:
            await self.cleanup()

    def cancel_tasks(self):
        for task in getattr(self, "_tasks", []):
            task.cancel()

    async def cleanup(self):
        self.running = False
        await self.order_executor.cancel_all_orders(self.settings.market_id)
        if self.paper_tracker:
            current_yes_price = float(self.current_orderbook.get("best_bid", 0))
            self.paper_tracker.print_report("session", current_yes_price=current_yes_price)
            self.paper_tracker.log_report("session", current_yes_price=current_yes_price)
            self.paper_tracker.close()
        if self.paper_book:
            self.paper_book.close()
        await self.rest_client.close()
        await self.ws_client.close()
        await self.order_executor.close()
        await self.auto_redeem.close()
        logger.info("market_maker_shutdown_complete")


async def bootstrap(settings: Settings):
    load_dotenv()
    configure_logging(settings.log_level)
    start_metrics_server(settings.metrics_host, settings.metrics_port)

    bot = MarketMakerBot(settings)

    loop = asyncio.get_event_loop()

    def _handle_signal():
        logger.info("shutdown_signal_received")
        bot.running = False
        bot.cancel_tasks()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_signal)
        except NotImplementedError:
            pass

    try:
        await bot.run()
    except asyncio.CancelledError:
        pass
    finally:
        logger.info("bot_shutdown_complete")


def main():
    settings = get_settings()
    asyncio.run(bootstrap(settings))


if __name__ == "__main__":
    main()
