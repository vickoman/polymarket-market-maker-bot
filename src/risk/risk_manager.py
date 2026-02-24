from __future__ import annotations

from typing import Any

import structlog

from src.config import Settings
from src.inventory.inventory_manager import InventoryManager

logger = structlog.get_logger(__name__)


class RiskManager:
    def __init__(self, settings: Settings, inventory_manager: InventoryManager):
        self.settings = settings
        self.inventory_manager = inventory_manager

    def check_exposure_limits(self, proposed_size_usd: float, side: str) -> bool:
        current_exposure = self.inventory_manager.inventory.net_exposure_usd

        if side == "BUY":
            new_exposure = current_exposure + proposed_size_usd
            if new_exposure > self.settings.max_exposure_usd:
                logger.warning(
                    "exposure_limit_exceeded",
                    current=current_exposure,
                    proposed=new_exposure,
                    limit=self.settings.max_exposure_usd,
                )
                return False

        elif side == "SELL":
            new_exposure = current_exposure - proposed_size_usd
            if new_exposure < self.settings.min_exposure_usd:
                logger.warning(
                    "exposure_limit_exceeded",
                    current=current_exposure,
                    proposed=new_exposure,
                    limit=self.settings.min_exposure_usd,
                )
                return False

        return True

    def check_position_size(self, size_usd: float) -> bool:
        if size_usd > self.settings.max_position_size_usd:
            logger.warning(
                "position_size_exceeded",
                size=size_usd,
                max=self.settings.max_position_size_usd,
            )
            return False
        return True

    def check_position_limits(self, side: str, size: float, outcome: str) -> bool:
        """Block BUY orders that would exceed per-side position limits. Always allow SELL."""
        if side == "SELL":
            return True

        inv = self.inventory_manager.inventory
        if outcome == "YES":
            new_position = inv.yes_position + size
            limit = self.settings.max_yes_position
            if new_position > limit:
                logger.warning(
                    "position_limit_exceeded",
                    outcome=outcome,
                    current=inv.yes_position,
                    proposed=new_position,
                    limit=limit,
                )
                return False
        elif outcome == "NO":
            new_position = inv.no_position + size
            limit = self.settings.max_no_position
            if new_position > limit:
                logger.warning(
                    "position_limit_exceeded",
                    outcome=outcome,
                    current=inv.no_position,
                    proposed=new_position,
                    limit=limit,
                )
                return False

        return True

    def check_inventory_skew(self, side: str) -> bool:
        skew = self.inventory_manager.inventory.get_skew()
        if skew <= self.settings.inventory_skew_limit:
            return True

        net_exp = self.inventory_manager.inventory.net_exposure_usd

        # Allow orders that REDUCE the skew (rebalancing)
        if net_exp > 0 and side == "SELL":
            logger.info(
                "skew_high_allowing_rebalance", skew=skew, side=side, direction="reducing_yes"
            )
            return True
        if net_exp < 0 and side == "BUY":
            logger.info(
                "skew_high_allowing_rebalance", skew=skew, side=side, direction="reducing_no"
            )
            return True

        # Block orders that would increase the skew
        logger.warning(
            "inventory_skew_exceeded",
            skew=skew,
            limit=self.settings.inventory_skew_limit,
            side=side,
        )
        return False

    def validate_order(
        self, side: str, size_usd: float, outcome: str = "", size_tokens: float = 0.0
    ) -> tuple[bool, str]:
        if not self.check_position_size(size_usd):
            return (False, "Position size exceeds limit")

        if not self.check_exposure_limits(size_usd, side):
            return (False, "Exposure limit exceeded")

        if outcome and not self.check_position_limits(side, size_tokens, outcome):
            return (False, "Position limit exceeded")

        if not self.check_inventory_skew(side):
            return (False, "Inventory skew too high")

        return (True, "OK")

    def should_stop_trading(self) -> bool:
        exposure = abs(self.inventory_manager.inventory.net_exposure_usd)
        max_exposure = abs(self.settings.max_exposure_usd)

        if exposure > max_exposure * 0.9:
            logger.warning("near_exposure_limit", exposure=exposure, max=max_exposure)
            return True

        return False
