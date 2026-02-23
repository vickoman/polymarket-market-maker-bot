from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import structlog

from src.config import Settings
from src.polymarket.order_signer import OrderSigner

logger = structlog.get_logger(__name__)


class OrderExecutor:
    def __init__(
        self,
        settings: Settings,
        order_signer: OrderSigner | None = None,
        paper_tracker: Any | None = None,
        paper_book: Any | None = None,
    ):
        self.settings = settings
        self.order_signer = order_signer
        self.paper_tracker = paper_tracker
        self.paper_book = paper_book
        self.client = httpx.AsyncClient(timeout=30.0)
        self.pending_cancellations: set[str] = set()

    async def place_order(self, order: dict[str, Any], outcome: str = "") -> dict[str, Any]:
        if self.paper_tracker is not None:
            order_id = self.paper_tracker.record_order(order, outcome)
            if self.paper_book is not None:
                self.paper_book.add_order(order_id, order, outcome)
            return {"id": order_id, "status": "OPEN", "paper": True}

        try:
            timestamp = int(time.time() * 1000)
            order["time"] = timestamp
            order["salt"] = str(int(time.time()))
            
            signature = self.order_signer.sign_order(order)
            order["signature"] = signature
            order["maker"] = self.order_signer.get_address()
            
            response = await self.client.post(
                f"{self.settings.polymarket_api_url}/order",
                json=order,
                headers={"Content-Type": "application/json"},
            )
            response.raise_for_status()
            
            result = response.json()
            logger.info("order_placed", order_id=result.get("id"), side=order.get("side"), price=order.get("price"))
            return result
        except Exception as e:
            logger.error("order_placement_failed", error=str(e), order=order)
            raise

    async def cancel_order(self, order_id: str) -> bool:
        if self.paper_tracker is not None:
            self.paper_tracker.mark_cancelled(order_id)
            if self.paper_book is not None:
                self.paper_book.remove_order(order_id)
            return True

        try:
            if self.settings.batch_cancellations and order_id in self.pending_cancellations:
                return True
            
            self.pending_cancellations.add(order_id)
            
            response = await self.client.delete(
                f"{self.settings.polymarket_api_url}/order/{order_id}",
            )
            response.raise_for_status()
            
            logger.info("order_cancelled", order_id=order_id)
            return True
        except Exception as e:
            logger.error("order_cancellation_failed", order_id=order_id, error=str(e))
            return False

    async def cancel_all_orders(self, market_id: str) -> int:
        if self.paper_tracker is not None:
            cancelled = self.paper_tracker.cancel_all(market_id)
            if self.paper_book is not None:
                self.paper_book.remove_all(market_id)
            return cancelled

        try:
            response = await self.client.delete(
                f"{self.settings.polymarket_api_url}/orders",
                params={"market": market_id},
            )
            response.raise_for_status()
            
            cancelled = response.json().get("cancelled", 0)
            logger.info("orders_cancelled", market_id=market_id, count=cancelled)
            self.pending_cancellations.clear()
            return cancelled
        except Exception as e:
            logger.error("cancel_all_orders_failed", market_id=market_id, error=str(e))
            return 0

    async def batch_cancel_orders(self, order_ids: list[str]) -> int:
        if self.paper_tracker is not None:
            for order_id in order_ids:
                self.paper_tracker.mark_cancelled(order_id)
                if self.paper_book is not None:
                    self.paper_book.remove_order(order_id)
            return len(order_ids)

        if not self.settings.batch_cancellations:
            cancelled = 0
            for order_id in order_ids:
                if await self.cancel_order(order_id):
                    cancelled += 1
            return cancelled
        
        try:
            response = await self.client.post(
                f"{self.settings.polymarket_api_url}/orders/cancel",
                json={"orderIds": order_ids},
            )
            response.raise_for_status()
            
            cancelled = len([oid for oid in order_ids if oid not in self.pending_cancellations])
            self.pending_cancellations.clear()
            logger.info("batch_orders_cancelled", count=cancelled)
            return cancelled
        except Exception as e:
            logger.error("batch_cancel_failed", error=str(e))
            return 0

    async def close(self):
        await self.client.aclose()

