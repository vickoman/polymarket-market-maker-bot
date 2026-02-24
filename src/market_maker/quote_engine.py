from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import structlog

from src.config import Settings
from src.inventory.inventory_manager import InventoryManager
from src.market_maker.adaptive_spread import AdaptiveSpreadEngine

logger = structlog.get_logger(__name__)


@dataclass
class Quote:
    side: str
    price: float
    size: float
    market: str
    token_id: str


class QuoteEngine:
    def __init__(
        self,
        settings: Settings,
        inventory_manager: InventoryManager,
        adaptive_spread: AdaptiveSpreadEngine | None = None,
    ):
        self.settings = settings
        self.inventory_manager = inventory_manager
        self.adaptive_spread = adaptive_spread

    def calculate_bid_price(self, mid_price: float, spread_bps: int) -> float:
        return mid_price * (1 - spread_bps / 10000)

    def calculate_ask_price(self, mid_price: float, spread_bps: int) -> float:
        return mid_price * (1 + spread_bps / 10000)

    def calculate_mid_price(self, best_bid: float, best_ask: float) -> float:
        if best_bid <= 0 or best_ask <= 0:
            return 0.0
        return (best_bid + best_ask) / 2.0

    def generate_quotes(
        self, market_id: str, best_bid: float, best_ask: float, yes_token_id: str, no_token_id: str
    ) -> tuple[Quote | None, Quote | None]:
        mid_price = self.calculate_mid_price(best_bid, best_ask)

        if mid_price == 0:
            return (None, None)

        if self.adaptive_spread:
            spread_bps = self.adaptive_spread.get_current_spread()
            self.adaptive_spread.record_quote()
        else:
            spread_bps = self.settings.min_spread_bps

        bid_price = self.calculate_bid_price(mid_price, spread_bps)
        ask_price = self.calculate_ask_price(mid_price, spread_bps)

        # Shift prices to attract fills on the underweight side
        price_skew = self._get_price_skew_adjustment(mid_price)
        bid_price += price_skew  # positive skew = improve YES bid (attract YES fills)
        ask_price += price_skew  # negative skew = lower ask (improve NO price)

        base_size = self.settings.default_size

        yes_size = self.inventory_manager.get_quote_size_yes(base_size, mid_price)
        no_size = self.inventory_manager.get_quote_size_no(base_size, mid_price)

        yes_size = self.adjust_for_inventory_skew(yes_size, mid_price, "BUY")
        no_size = self.adjust_for_inventory_skew(no_size, 1.0 - mid_price, "SELL")

        yes_quote = None
        no_quote = None

        if yes_size > 0 and self.inventory_manager.can_quote_yes(yes_size):
            yes_quote = Quote(
                side="BUY",
                price=bid_price,
                size=yes_size,
                market=market_id,
                token_id=yes_token_id,
            )

        if no_size > 0 and self.inventory_manager.can_quote_no(no_size):
            no_quote = Quote(
                side="BUY",
                price=1.0 - ask_price,
                size=no_size,
                market=market_id,
                token_id=no_token_id,
            )

        return (yes_quote, no_quote)

    def _get_price_skew_adjustment(self, mid_price: float) -> float:
        """Shift prices to attract fills on the underweight side.

        When net_exposure > 0 (too much YES): returns negative adjustment
        to lower the YES bid and improve the NO price, attracting more NO fills.
        When net_exposure < 0 (too much NO): returns positive adjustment
        to raise the YES bid, attracting more YES fills.
        """
        skew = self.inventory_manager.inventory.get_skew()
        skew_limit = self.settings.inventory_skew_limit

        if skew <= skew_limit * 0.5:
            return 0.0

        # Scale adjustment: 0 at 50% of limit, up to 0.5 cents at limit
        intensity = min(1.0, (skew - skew_limit * 0.5) / (skew_limit * 0.5))
        max_shift = 0.005 * mid_price  # max 0.5% of mid price

        net_exp = self.inventory_manager.inventory.net_exposure_usd
        if net_exp > 0:
            # Too much YES → lower prices to attract NO fills
            return -max_shift * intensity
        elif net_exp < 0:
            # Too much NO → raise prices to attract YES fills
            return max_shift * intensity

        return 0.0

    def adjust_for_inventory_skew(self, base_size: float, price: float, side: str) -> float:
        skew = self.inventory_manager.inventory.get_skew()
        skew_limit = self.settings.inventory_skew_limit
        net_exp = self.inventory_manager.inventory.net_exposure_usd
        is_overweight = (side == "BUY" and net_exp > 0) or (side == "SELL" and net_exp < 0)
        is_underweight = (side == "BUY" and net_exp < 0) or (side == "SELL" and net_exp > 0)

        if skew > skew_limit:
            if is_overweight:
                return 0.0
            if is_underweight:
                return base_size * 1.5  # boost underweight to rebalance faster

        if skew > skew_limit * 0.5:
            if is_overweight:
                return base_size * 0.25
            if is_underweight:
                return base_size * 1.25  # mild boost

        return base_size

    def generate_unwind_quotes(
        self,
        market_id: str,
        best_bid: float,
        best_ask: float,
        yes_token_id: str,
        no_token_id: str,
    ) -> list[Quote]:
        """Generate SELL quotes to reduce inventory skew.

        When skew exceeds the unwind threshold:
        - net_exp > 0 (too much YES): SELL YES slightly below best_ask (passive)
        - net_exp < 0 (too much NO): SELL NO slightly below NO best_ask (passive)
        """
        inv = self.inventory_manager.inventory
        skew = inv.get_skew()

        if skew < self.settings.unwind_skew_threshold:
            return []

        net_exp = inv.net_exposure_usd
        discount_bps = self.settings.unwind_price_discount_bps
        base_size = self.settings.default_size * self.settings.unwind_size_multiplier
        quotes: list[Quote] = []

        if net_exp > 0 and inv.yes_position > 0:
            # SELL YES: price slightly below best_ask to stay passive
            sell_price = best_ask * (1 - discount_bps / 10000)
            # Don't cross the spread: price must be > best_bid
            if sell_price <= best_bid:
                sell_price = best_bid + 0.001
            # Don't sell more than we have
            size = min(base_size, inv.yes_position)
            if size > 0:
                quotes.append(
                    Quote(
                        side="SELL",
                        price=sell_price,
                        size=size,
                        market=market_id,
                        token_id=yes_token_id,
                    )
                )
                logger.info(
                    "unwind_sell_yes",
                    price=sell_price,
                    size=size,
                    skew=skew,
                    yes_position=inv.yes_position,
                )

        elif net_exp < 0 and inv.no_position > 0:
            # SELL NO: price slightly below the NO best_ask
            # NO best_ask = 1 - best_bid, so our sell price in NO terms:
            no_best_ask = 1.0 - best_bid
            sell_price = no_best_ask * (1 - discount_bps / 10000)
            # Don't cross the NO spread: price must be > NO best_bid (= 1 - best_ask)
            no_best_bid = 1.0 - best_ask
            if sell_price <= no_best_bid:
                sell_price = no_best_bid + 0.001
            size = min(base_size, inv.no_position)
            if size > 0:
                quotes.append(
                    Quote(
                        side="SELL",
                        price=sell_price,
                        size=size,
                        market=market_id,
                        token_id=no_token_id,
                    )
                )
                logger.info(
                    "unwind_sell_no",
                    price=sell_price,
                    size=size,
                    skew=skew,
                    no_position=inv.no_position,
                )

        return quotes

    def should_trim_quotes(self, time_to_close_hours: float) -> bool:
        if time_to_close_hours < 1.0:
            return True
        return False
