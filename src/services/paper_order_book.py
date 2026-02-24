from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import structlog

from src.inventory.inventory_manager import InventoryManager
from src.services.paper_trading_tracker import PaperTradingTracker

logger = structlog.get_logger(__name__)


@dataclass
class PaperOrder:
    order_id: str
    order: dict[str, Any]
    outcome: str


class PaperOrderBook:
    def __init__(self, tracker: PaperTradingTracker, inventory_manager: InventoryManager):
        self.tracker = tracker
        self.inventory_manager = inventory_manager
        self._orders: dict[str, PaperOrder] = {}

    def add_order(self, order_id: str, order: dict[str, Any], outcome: str):
        self._orders[order_id] = PaperOrder(
            order_id=order_id,
            order=order,
            outcome=outcome,
        )

    def remove_order(self, order_id: str):
        self._orders.pop(order_id, None)

    def remove_all(self, market_id: str):
        to_remove = [oid for oid, po in self._orders.items() if po.order.get("market") == market_id]
        for oid in to_remove:
            del self._orders[oid]

    def check_fills(self, orderbook: dict[str, Any]) -> list[str]:
        """Check which paper orders would fill against the real orderbook.

        Fill logic:
          YES BUY  at price p -> fills if best_ask <= p
          NO  BUY  at price p -> fills if (1 - best_bid) <= p
          YES SELL at price p -> fills if best_bid >= p
          NO  SELL at price p -> fills if (1 - best_ask) >= p
        """
        best_bid = float(orderbook.get("best_bid", 0))
        best_ask = float(orderbook.get("best_ask", 1))

        if best_bid <= 0 or best_ask <= 0:
            return []

        filled_ids: list[str] = []
        orders_snapshot = list(self._orders.items())

        for order_id, paper_order in orders_snapshot:
            order_price = float(paper_order.order.get("price", 0))
            order_size = float(paper_order.order.get("size", 0))
            order_side = paper_order.order.get("side", "BUY")
            outcome = paper_order.outcome

            should_fill = False
            fill_price = order_price

            if order_side == "BUY":
                if outcome == "YES":
                    # YES BUY: fills if someone sells YES at our price or better
                    if best_ask <= order_price:
                        should_fill = True
                        fill_price = best_ask
                elif outcome == "NO":
                    # NO BUY: fills if the NO ask (= 1 - best_bid) is at our price or better
                    no_ask = 1.0 - best_bid
                    if no_ask <= order_price:
                        should_fill = True
                        fill_price = no_ask
            elif order_side == "SELL":
                if outcome == "YES":
                    # YES SELL: fills if someone buys YES at our price or better
                    if best_bid >= order_price:
                        should_fill = True
                        fill_price = best_bid
                elif outcome == "NO":
                    # NO SELL: fills if the NO bid (= 1 - best_ask) >= our price
                    no_bid = 1.0 - best_ask
                    if no_bid >= order_price:
                        should_fill = True
                        fill_price = no_bid

            if should_fill:
                self.tracker.mark_filled(order_id, fill_price)

                # Update inventory: BUY adds, SELL subtracts
                if order_side == "BUY":
                    if outcome == "YES":
                        self.inventory_manager.update_inventory(order_size, 0.0, fill_price)
                    else:
                        self.inventory_manager.update_inventory(0.0, order_size, fill_price)
                else:  # SELL
                    if outcome == "YES":
                        self.inventory_manager.update_inventory(-order_size, 0.0, fill_price)
                    else:
                        self.inventory_manager.update_inventory(0.0, -order_size, fill_price)

                self._orders.pop(order_id, None)
                filled_ids.append(order_id)
                logger.info(
                    "paper_fill_simulated",
                    order_id=order_id,
                    outcome=outcome,
                    side=order_side,
                    fill_price=fill_price,
                    size=order_size,
                )

        return filled_ids

    def close(self):
        self._orders.clear()
