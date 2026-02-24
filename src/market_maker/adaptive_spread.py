from __future__ import annotations

import time
from collections import deque

import structlog

from src.config import Settings

logger = structlog.get_logger(__name__)


class AdaptiveSpreadEngine:
    """Adjusts spread dynamically based on rolling fill rate.

    Tracks quotes and fills in a sliding window. If fill rate drops below
    target_min the spread is tightened (more aggressive); if it rises above
    target_max the spread is widened (capture more margin). The spread is
    always clamped between floor and ceiling.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.current_spread_bps: int = settings.min_spread_bps

        self._window_seconds: float = 60.0
        self._quote_times: deque[float] = deque()
        self._fill_times: deque[float] = deque()

    def record_quote(self) -> None:
        self._quote_times.append(time.monotonic())

    def record_fill(self) -> None:
        self._fill_times.append(time.monotonic())

    def _prune_window(self, now: float) -> None:
        cutoff = now - self._window_seconds
        while self._quote_times and self._quote_times[0] < cutoff:
            self._quote_times.popleft()
        while self._fill_times and self._fill_times[0] < cutoff:
            self._fill_times.popleft()

    def get_current_spread(self) -> int:
        if not self.settings.adaptive_spread_enabled:
            return self.settings.min_spread_bps

        now = time.monotonic()
        self._prune_window(now)

        quote_count = len(self._quote_times)
        fill_count = len(self._fill_times)

        # Need a minimum number of quotes before adjusting
        if quote_count < 5:
            return self.current_spread_bps

        fill_rate = fill_count / quote_count

        step = self.settings.spread_adjust_step_bps
        floor = self.settings.min_spread_floor_bps
        ceiling = self.settings.max_spread_ceiling_bps

        old_spread = self.current_spread_bps

        if fill_rate < self.settings.target_fill_rate_min:
            self.current_spread_bps -= step
        elif fill_rate > self.settings.target_fill_rate_max:
            self.current_spread_bps += step

        # Clamp
        self.current_spread_bps = max(floor, min(ceiling, self.current_spread_bps))

        if self.current_spread_bps != old_spread:
            direction = "tighter" if self.current_spread_bps < old_spread else "wider"
            logger.info(
                "spread_adjusted",
                direction=direction,
                old_spread=old_spread,
                new_spread=self.current_spread_bps,
                fill_rate=round(fill_rate, 3),
                quotes=quote_count,
                fills=fill_count,
            )

        return self.current_spread_bps
