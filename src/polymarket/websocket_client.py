from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

import structlog
import websockets

from src.config import Settings

logger = structlog.get_logger(__name__)


class PolymarketWebSocketClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.ws_url = settings.polymarket_ws_url
        self.websocket: websockets.WebSocketServerProtocol | None = None
        self.message_handlers: dict[str, Callable] = {}
        self.running = False

    def register_handler(self, message_type: str, handler: Callable):
        self.message_handlers[message_type] = handler

    async def connect(self):
        try:
            self.websocket = await websockets.connect(self.ws_url)
            logger.info("websocket_connected", url=self.ws_url)
            self.running = True
        except Exception as e:
            logger.error("websocket_connection_failed", error=str(e))
            raise

    async def subscribe_orderbook(self, market_id: str, assets_ids: list[str] | None = None):
        if not self.websocket:
            await self.connect()

        if assets_ids:
            message = {
                "assets_ids": assets_ids,
                "type": "market",
            }
        else:
            message = {
                "assets_ids": [market_id],
                "type": "market",
            }
        await self.websocket.send(json.dumps(message))
        logger.info("orderbook_subscribed", market_id=market_id)

    async def subscribe_trades(self, market_id: str):
        if not self.websocket:
            await self.connect()

        message = {
            "type": "subscribe",
            "channel": "trades",
            "market": market_id,
        }
        await self.websocket.send(json.dumps(message))
        logger.info("trades_subscribed", market_id=market_id)

    async def listen(self):
        if not self.websocket:
            await self.connect()

        while self.running:
            try:
                message = await self.websocket.recv()
                data = json.loads(message)

                # First message can be an array (initial snapshot)
                if isinstance(data, list):
                    for item in data:
                        self._dispatch(item)
                else:
                    self._dispatch(data)

            except websockets.exceptions.ConnectionClosed:
                logger.warning("websocket_connection_closed")
                await asyncio.sleep(5)
                await self.connect()
            except Exception as e:
                logger.error("websocket_listen_error", error=str(e))
                await asyncio.sleep(1)

    def _dispatch(self, data: dict):
        """Route message to registered handlers."""
        # Try explicit type field first
        message_type = data.get("type")
        if message_type and message_type in self.message_handlers:
            self.message_handlers[message_type](data)
            return

        # Infer type from content
        if "price_changes" in data:
            handler = self.message_handlers.get("price_change")
            if handler:
                handler(data)
        elif "bids" in data or "asks" in data:
            handler = self.message_handlers.get("book_snapshot")
            if handler:
                handler(data)

    async def close(self):
        self.running = False
        if self.websocket:
            await self.websocket.close()

