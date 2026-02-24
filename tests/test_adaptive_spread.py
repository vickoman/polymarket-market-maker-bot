from __future__ import annotations

import time

from src.config import Settings
from src.market_maker.adaptive_spread import AdaptiveSpreadEngine


def _make_settings(**overrides) -> Settings:
    defaults = {
        "market_id": "test-market",
        "min_spread_bps": 100,
        "adaptive_spread_enabled": True,
        "target_fill_rate_min": 0.15,
        "target_fill_rate_max": 0.35,
        "min_spread_floor_bps": 50,
        "max_spread_ceiling_bps": 300,
        "spread_adjust_step_bps": 5,
    }
    defaults.update(overrides)
    return Settings(**defaults)


class TestAdaptiveSpreadDisabled:
    def test_returns_fixed_spread_when_disabled(self):
        settings = _make_settings(adaptive_spread_enabled=False, min_spread_bps=150)
        engine = AdaptiveSpreadEngine(settings)

        # Even with fills/quotes recorded, should always return min_spread_bps
        for _ in range(20):
            engine.record_quote()
        engine.record_fill()

        assert engine.get_current_spread() == 150


class TestAdaptiveSpreadAdjustments:
    def test_spread_tightens_when_fill_rate_below_min(self):
        settings = _make_settings(min_spread_bps=100)
        engine = AdaptiveSpreadEngine(settings)

        # Record many quotes but no fills → fill_rate = 0 < 0.15
        for _ in range(10):
            engine.record_quote()

        spread = engine.get_current_spread()
        assert spread == 95  # 100 - 5 (step)

    def test_spread_widens_when_fill_rate_above_max(self):
        settings = _make_settings(min_spread_bps=100)
        engine = AdaptiveSpreadEngine(settings)

        # Record 10 quotes and 5 fills → fill_rate = 0.5 > 0.35
        for _ in range(10):
            engine.record_quote()
        for _ in range(5):
            engine.record_fill()

        spread = engine.get_current_spread()
        assert spread == 105  # 100 + 5 (step)

    def test_spread_unchanged_when_fill_rate_in_range(self):
        settings = _make_settings(min_spread_bps=100)
        engine = AdaptiveSpreadEngine(settings)

        # Record 10 quotes and 2 fills → fill_rate = 0.2, in [0.15, 0.35]
        for _ in range(10):
            engine.record_quote()
        for _ in range(2):
            engine.record_fill()

        spread = engine.get_current_spread()
        assert spread == 100  # unchanged

    def test_adjustment_is_gradual_one_step_per_cycle(self):
        settings = _make_settings(min_spread_bps=100, spread_adjust_step_bps=5)
        engine = AdaptiveSpreadEngine(settings)

        # Low fill rate: should decrease by exactly one step per call
        for _ in range(10):
            engine.record_quote()

        spread1 = engine.get_current_spread()
        assert spread1 == 95

        spread2 = engine.get_current_spread()
        assert spread2 == 90  # another step down

        spread3 = engine.get_current_spread()
        assert spread3 == 85  # another step down


class TestAdaptiveSpreadClamps:
    def test_spread_never_below_floor(self):
        settings = _make_settings(
            min_spread_bps=55, min_spread_floor_bps=50, spread_adjust_step_bps=10
        )
        engine = AdaptiveSpreadEngine(settings)

        # Low fill rate → tries to decrease from 55 by 10 = 45, but floor is 50
        for _ in range(10):
            engine.record_quote()

        spread = engine.get_current_spread()
        assert spread == 50  # clamped to floor

        # Another call should stay at floor
        spread2 = engine.get_current_spread()
        assert spread2 == 50

    def test_spread_never_above_ceiling(self):
        settings = _make_settings(
            min_spread_bps=295, max_spread_ceiling_bps=300, spread_adjust_step_bps=10
        )
        engine = AdaptiveSpreadEngine(settings)

        # High fill rate → tries to increase from 295 by 10 = 305, but ceiling is 300
        for _ in range(10):
            engine.record_quote()
        for _ in range(5):
            engine.record_fill()

        spread = engine.get_current_spread()
        assert spread == 300  # clamped to ceiling

        # Another call should stay at ceiling
        spread2 = engine.get_current_spread()
        assert spread2 == 300


class TestAdaptiveSpreadWindowPruning:
    def test_old_events_pruned(self):
        settings = _make_settings(min_spread_bps=100)
        engine = AdaptiveSpreadEngine(settings)
        engine._window_seconds = 2.0  # short window for testing

        # Record old quotes with high fill rate (would widen spread)
        now = time.monotonic()
        for _ in range(10):
            engine._quote_times.append(now - 5)  # 5s ago, outside window
        for _ in range(5):
            engine._fill_times.append(now - 5)

        # Record recent quotes with zero fills (would tighten spread)
        for _ in range(10):
            engine.record_quote()

        spread = engine.get_current_spread()
        # Old events pruned, only recent 10 quotes with 0 fills → tighten
        assert spread == 95


class TestAdaptiveSpreadMinQuotes:
    def test_no_adjustment_with_few_quotes(self):
        settings = _make_settings(min_spread_bps=100)
        engine = AdaptiveSpreadEngine(settings)

        # Only 3 quotes, below minimum threshold of 5
        for _ in range(3):
            engine.record_quote()

        spread = engine.get_current_spread()
        assert spread == 100  # unchanged, not enough data
