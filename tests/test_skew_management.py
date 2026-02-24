from __future__ import annotations

import pytest

from src.config import Settings
from src.inventory.inventory_manager import InventoryManager
from src.market_maker.quote_engine import QuoteEngine
from src.risk.risk_manager import RiskManager
from src.services.paper_order_book import PaperOrderBook
from src.services.paper_trading_tracker import PaperTradingTracker


# ============================================================
# Fixtures
# ============================================================


@pytest.fixture
def tmp_db(tmp_path):
    return str(tmp_path / "test_skew.db")


@pytest.fixture
def settings(tmp_db):
    return Settings(
        private_key="0x" + "a" * 64,
        public_address="0x" + "b" * 40,
        market_id="test-market-123",
        paper_trading=True,
        paper_trading_db_path=tmp_db,
        max_yes_position=500.0,
        max_no_position=500.0,
        max_exposure_usd=10000.0,
        min_exposure_usd=-10000.0,
        inventory_skew_limit=0.20,
        unwind_skew_threshold=0.25,
        unwind_size_multiplier=0.5,
        unwind_price_discount_bps=50,
        default_size=20.0,
        min_spread_bps=200,
    )


@pytest.fixture
def inventory_manager():
    return InventoryManager(
        max_exposure_usd=10000.0,
        min_exposure_usd=-10000.0,
        target_balance=0.0,
    )


@pytest.fixture
def risk_manager(settings, inventory_manager):
    return RiskManager(settings, inventory_manager)


@pytest.fixture
def quote_engine(settings, inventory_manager):
    return QuoteEngine(settings, inventory_manager)


@pytest.fixture
def tracker(settings):
    t = PaperTradingTracker(settings)
    yield t
    t.close()


@pytest.fixture
def paper_book(tracker, inventory_manager):
    book = PaperOrderBook(tracker, inventory_manager)
    yield book
    book.close()


def make_order(
    market="test-market-123",
    side="BUY",
    price="0.50",
    size="100",
    token_id="token-yes",
):
    return {
        "market": market,
        "side": side,
        "price": price,
        "size": size,
        "token_id": token_id,
    }


# ============================================================
# Feature 1: Position Limits
# ============================================================


class TestPositionLimits:
    def test_buy_blocked_when_yes_at_max(self, risk_manager, inventory_manager):
        """BUY YES is blocked when YES position would exceed max_yes_position."""
        inventory_manager.update_inventory(480.0, 0.0, 0.50)

        valid, reason = risk_manager.validate_order(
            "BUY", 25.0 * 0.50, outcome="YES", size_tokens=25.0
        )
        assert not valid
        assert "Position limit" in reason

    def test_buy_allowed_when_under_limit(self, risk_manager, inventory_manager):
        """BUY YES is allowed when position is under the limit."""
        # Keep balanced to avoid skew check blocking
        inventory_manager.update_inventory(100.0, 100.0, 0.50)

        valid, reason = risk_manager.validate_order(
            "BUY", 10.0 * 0.50, outcome="YES", size_tokens=10.0
        )
        assert valid

    def test_buy_blocked_when_no_at_max(self, risk_manager, inventory_manager):
        """BUY NO is blocked when NO position would exceed max_no_position."""
        inventory_manager.update_inventory(0.0, 490.0, 0.50)

        valid, reason = risk_manager.validate_order(
            "BUY", 15.0 * 0.50, outcome="NO", size_tokens=15.0
        )
        assert not valid

    def test_sell_allowed_when_at_max(self, risk_manager, inventory_manager):
        """SELL is always allowed regardless of position limits."""
        inventory_manager.update_inventory(500.0, 0.0, 0.50)

        valid, reason = risk_manager.validate_order(
            "SELL", 10.0 * 0.50, outcome="YES", size_tokens=10.0
        )
        assert valid

    def test_position_limit_exact_boundary(self, risk_manager, inventory_manager):
        """BUY up to the exact limit is allowed."""
        # Keep balanced to avoid skew check blocking
        inventory_manager.update_inventory(490.0, 490.0, 0.50)

        valid, _ = risk_manager.validate_order("BUY", 10.0 * 0.50, outcome="YES", size_tokens=10.0)
        assert valid

        valid, _ = risk_manager.validate_order("BUY", 11.0 * 0.50, outcome="YES", size_tokens=11.0)
        assert not valid


# ============================================================
# Feature 2: SELL Fill Simulation
# ============================================================


class TestSellFillSimulation:
    def test_yes_sell_fills_when_bid_above_price(self, paper_book, tracker, inventory_manager):
        """YES SELL fills when best_bid >= sell_price."""
        # Give some inventory first
        inventory_manager.update_inventory(100.0, 0.0, 0.50)

        order = make_order(side="SELL", price="0.49", size="50")
        order_id = tracker.record_order(order, "YES")
        paper_book.add_order(order_id, order, "YES")

        # best_bid = 0.50 >= 0.49 -> should fill
        orderbook = {"best_bid": 0.50, "best_ask": 0.55}
        filled = paper_book.check_fills(orderbook)

        assert order_id in filled

    def test_yes_sell_does_not_fill_below_price(self, paper_book, tracker, inventory_manager):
        """YES SELL does not fill when best_bid < sell_price."""
        inventory_manager.update_inventory(100.0, 0.0, 0.50)

        order = make_order(side="SELL", price="0.52", size="50")
        order_id = tracker.record_order(order, "YES")
        paper_book.add_order(order_id, order, "YES")

        # best_bid = 0.50 < 0.52 -> should NOT fill
        orderbook = {"best_bid": 0.50, "best_ask": 0.55}
        filled = paper_book.check_fills(orderbook)

        assert len(filled) == 0

    def test_no_sell_fills_when_no_bid_above_price(self, paper_book, tracker, inventory_manager):
        """NO SELL fills when NO bid (1 - best_ask) >= sell_price."""
        inventory_manager.update_inventory(0.0, 100.0, 0.50)

        order = make_order(side="SELL", price="0.44", size="50")
        order_id = tracker.record_order(order, "NO")
        paper_book.add_order(order_id, order, "NO")

        # NO bid = 1 - best_ask = 1 - 0.55 = 0.45 >= 0.44 -> should fill
        orderbook = {"best_bid": 0.50, "best_ask": 0.55}
        filled = paper_book.check_fills(orderbook)

        assert order_id in filled

    def test_sell_fill_reduces_inventory(self, paper_book, tracker, inventory_manager):
        """SELL fills reduce the inventory position."""
        inventory_manager.update_inventory(100.0, 0.0, 0.50)
        assert inventory_manager.inventory.yes_position == 100.0

        order = make_order(side="SELL", price="0.49", size="30")
        order_id = tracker.record_order(order, "YES")
        paper_book.add_order(order_id, order, "YES")

        orderbook = {"best_bid": 0.50, "best_ask": 0.55}
        paper_book.check_fills(orderbook)

        assert inventory_manager.inventory.yes_position == 70.0

    def test_no_sell_fill_reduces_no_inventory(self, paper_book, tracker, inventory_manager):
        """NO SELL fills reduce NO inventory."""
        inventory_manager.update_inventory(0.0, 100.0, 0.50)
        assert inventory_manager.inventory.no_position == 100.0

        order = make_order(side="SELL", price="0.44", size="40")
        order_id = tracker.record_order(order, "NO")
        paper_book.add_order(order_id, order, "NO")

        # NO bid = 1 - 0.55 = 0.45 >= 0.44 -> fills
        orderbook = {"best_bid": 0.50, "best_ask": 0.55}
        paper_book.check_fills(orderbook)

        assert inventory_manager.inventory.no_position == 60.0


# ============================================================
# Feature 3: Unwind SELL Quote Generation
# ============================================================


class TestUnwindQuotes:
    def _set_inventory(self, inv_manager, yes_pos, no_pos, price=0.50):
        """Helper to set up inventory state."""
        inv_manager.update_inventory(yes_pos, no_pos, price)

    def test_no_unwind_below_threshold(self, quote_engine, inventory_manager):
        """No unwind quotes when skew is below the threshold."""
        self._set_inventory(inventory_manager, 100.0, 80.0)

        quotes = quote_engine.generate_unwind_quotes("mkt", 0.48, 0.52, "yes-token", "no-token")
        assert len(quotes) == 0

    def test_unwind_sells_yes_when_overweight(self, quote_engine, inventory_manager, settings):
        """Generates SELL YES when too much YES (net_exp > 0, skew > threshold)."""
        # Create high YES imbalance
        self._set_inventory(inventory_manager, 300.0, 50.0)
        skew = inventory_manager.inventory.get_skew()
        assert skew > settings.unwind_skew_threshold

        quotes = quote_engine.generate_unwind_quotes("mkt", 0.48, 0.52, "yes-token", "no-token")

        assert len(quotes) == 1
        q = quotes[0]
        assert q.side == "SELL"
        assert q.token_id == "yes-token"
        assert q.size > 0
        assert q.size <= inventory_manager.inventory.yes_position

    def test_unwind_sells_no_when_overweight(self, quote_engine, inventory_manager, settings):
        """Generates SELL NO when too much NO (net_exp < 0, skew > threshold)."""
        self._set_inventory(inventory_manager, 50.0, 300.0)
        skew = inventory_manager.inventory.get_skew()
        assert skew > settings.unwind_skew_threshold

        quotes = quote_engine.generate_unwind_quotes("mkt", 0.48, 0.52, "yes-token", "no-token")

        assert len(quotes) == 1
        q = quotes[0]
        assert q.side == "SELL"
        assert q.token_id == "no-token"
        assert q.size > 0
        assert q.size <= inventory_manager.inventory.no_position

    def test_unwind_does_not_cross_spread(self, quote_engine, inventory_manager):
        """Unwind SELL YES price stays above best_bid (passive)."""
        self._set_inventory(inventory_manager, 300.0, 50.0)

        best_bid = 0.48
        best_ask = 0.52
        quotes = quote_engine.generate_unwind_quotes(
            "mkt", best_bid, best_ask, "yes-token", "no-token"
        )

        assert len(quotes) == 1
        assert quotes[0].price > best_bid

    def test_unwind_no_does_not_cross_spread(self, quote_engine, inventory_manager):
        """Unwind SELL NO price stays above NO best_bid (= 1 - best_ask)."""
        self._set_inventory(inventory_manager, 50.0, 300.0)

        best_bid = 0.48
        best_ask = 0.52
        no_best_bid = 1.0 - best_ask  # 0.48

        quotes = quote_engine.generate_unwind_quotes(
            "mkt", best_bid, best_ask, "yes-token", "no-token"
        )

        assert len(quotes) == 1
        assert quotes[0].price > no_best_bid

    def test_unwind_size_limited_by_inventory(self, quote_engine, inventory_manager, settings):
        """Unwind size cannot exceed current inventory position."""
        # Small inventory, big unwind_size_multiplier
        self._set_inventory(inventory_manager, 5.0, 0.0, 0.90)
        # Force skew high by having very unbalanced position
        # yes_value = 5 * 0.9 = 4.5, no_value = 0 → net_exp = 4.5, total = 4.5
        # skew = 4.5 / 4.5 = 1.0

        quotes = quote_engine.generate_unwind_quotes("mkt", 0.88, 0.92, "yes-token", "no-token")

        if quotes:
            assert quotes[0].size <= 5.0

    def test_unwind_applies_discount(self, quote_engine, inventory_manager, settings):
        """Unwind price is below best_ask by the configured discount."""
        self._set_inventory(inventory_manager, 300.0, 50.0)

        best_ask = 0.52
        quotes = quote_engine.generate_unwind_quotes("mkt", 0.48, best_ask, "yes-token", "no-token")

        expected_price = best_ask * (1 - settings.unwind_price_discount_bps / 10000)
        assert len(quotes) == 1
        assert abs(quotes[0].price - expected_price) < 0.001


# ============================================================
# Feature 4: Unrealized P&L
# ============================================================


class TestUnrealizedPnl:
    def test_unrealized_pnl_yes_position(self, tracker):
        """Unrealized P&L for a YES position marked to market."""
        # Buy YES at 0.45
        oid = tracker.record_order(make_order(price="0.45", size="100"), "YES")
        tracker.mark_filled(oid, 0.45)

        # Current market: YES = 0.55 → unrealized = 100 * (0.55 - 0.45) = 10.0
        unrealized = tracker.compute_unrealized_pnl(0.55)
        assert abs(unrealized - 10.0) < 0.01

    def test_unrealized_pnl_no_position(self, tracker):
        """Unrealized P&L for a NO position marked to market."""
        # Buy NO at 0.52
        oid = tracker.record_order(make_order(side="BUY", price="0.52", size="100"), "NO")
        tracker.mark_filled(oid, 0.52)

        # Current YES = 0.55 → NO = 0.45
        # Unrealized = 100 * (0.45 - 0.52) = -7.0
        unrealized = tracker.compute_unrealized_pnl(0.55)
        assert abs(unrealized - (-7.0)) < 0.01

    def test_unrealized_pnl_mixed_positions(self, tracker):
        """When YES and NO are fully paired, unrealized is 0 (spread is realized)."""
        y1 = tracker.record_order(make_order(price="0.45", size="100"), "YES")
        n1 = tracker.record_order(make_order(price="0.52", size="100"), "NO")
        tracker.mark_filled(y1, 0.45)
        tracker.mark_filled(n1, 0.52)

        # 100 YES + 100 NO are fully spread-paired → unrealized = 0
        # The spread P&L (3.0) is accounted for in realized
        unrealized = tracker.compute_unrealized_pnl(0.50)
        assert abs(unrealized) < 0.01

    def test_unrealized_pnl_after_partial_sell(self, tracker):
        """Unrealized P&L accounts for SELL fills reducing position."""
        y1 = tracker.record_order(make_order(price="0.45", size="100"), "YES")
        tracker.mark_filled(y1, 0.45)

        # Sell 40 units
        s1 = tracker.record_order(make_order(side="SELL", price="0.50", size="40"), "YES")
        tracker.mark_filled(s1, 0.50)

        # Remaining: 60 units at cost 0.45 each
        # Market YES = 0.55 → unrealized = 60 * (0.55 - 0.45) = 6.0
        unrealized = tracker.compute_unrealized_pnl(0.55)
        assert abs(unrealized - 6.0) < 0.01

    def test_unrealized_pnl_zero_for_no_inventory(self, tracker):
        """Unrealized P&L is 0 when all positions are closed."""
        y1 = tracker.record_order(make_order(price="0.45", size="100"), "YES")
        tracker.mark_filled(y1, 0.45)

        s1 = tracker.record_order(make_order(side="SELL", price="0.50", size="100"), "YES")
        tracker.mark_filled(s1, 0.50)

        unrealized = tracker.compute_unrealized_pnl(0.55)
        assert abs(unrealized) < 0.01

    def test_report_shows_unrealized_and_total(self, tracker):
        """TradingReport includes unrealized_pnl and total_pnl."""
        y1 = tracker.record_order(make_order(price="0.45", size="100"), "YES")
        n1 = tracker.record_order(make_order(price="0.52", size="100"), "NO")
        tracker.mark_filled(y1, 0.45)
        tracker.mark_filled(n1, 0.52)

        report = tracker.generate_report("session", current_yes_price=0.50)

        # Realized (spread): (1.0 - 0.45 - 0.52) * 100 = 3.0
        assert abs(report.realized_pnl - 3.0) < 0.01

        # Unrealized: YES=100*(0.50-0.45)=5, NO=100*(0.50-0.52)=-2 = 3.0
        # But 100 units already paired for realized, so unrealized from remaining = 0
        # Actually: the _compute_pnl pairs YES BUY with NO BUY (100 units each)
        # After pairing, no remaining inventory -> unrealized = 0
        # Total = realized + unrealized = 3.0 + 0.0
        assert abs(report.total_pnl - report.realized_pnl - report.unrealized_pnl) < 0.01

    def test_report_with_unmatched_inventory(self, tracker):
        """Report shows unrealized for unmatched inventory."""
        y1 = tracker.record_order(make_order(price="0.45", size="200"), "YES")
        n1 = tracker.record_order(make_order(price="0.52", size="100"), "NO")
        tracker.mark_filled(y1, 0.45)
        tracker.mark_filled(n1, 0.52)

        report = tracker.generate_report("session", current_yes_price=0.55)

        # Realized from spread: (1.0 - 0.45 - 0.52) * 100 = 3.0
        assert abs(report.realized_pnl - 3.0) < 0.01
        # Unrealized: 100 remaining YES at cost 0.45, market 0.55
        # = 100 * (0.55 - 0.45) = 10.0
        assert abs(report.unrealized_pnl - 10.0) < 0.01
        assert abs(report.total_pnl - 13.0) < 0.01

    def test_print_report_includes_unrealized(self, tracker):
        """print_report output includes Unrealized P&L and Total P&L lines."""
        y1 = tracker.record_order(make_order(price="0.45", size="100"), "YES")
        tracker.mark_filled(y1, 0.45)

        text = tracker.print_report("session", current_yes_price=0.55)
        assert "Unrealized P&L:" in text
        assert "Total P&L:" in text


# ============================================================
# Integration: P&L with SELL fills
# ============================================================


class TestPnlWithSellFills:
    def test_realized_pnl_from_unwind_sell(self, tracker):
        """Selling YES tokens realizes P&L from the buy-sell spread."""
        y1 = tracker.record_order(make_order(price="0.45", size="100"), "YES")
        tracker.mark_filled(y1, 0.45)

        s1 = tracker.record_order(make_order(side="SELL", price="0.50", size="100"), "YES")
        tracker.mark_filled(s1, 0.50)

        report = tracker.generate_report("session", current_yes_price=0.50)
        # Realized from sell: (0.50 - 0.45) * 100 = 5.0
        assert abs(report.realized_pnl - 5.0) < 0.01
        assert abs(report.unrealized_pnl) < 0.01

    def test_inventory_report_reflects_sells(self, tracker):
        """Report inventory accounts for SELL fills reducing positions."""
        y1 = tracker.record_order(make_order(price="0.45", size="200"), "YES")
        tracker.mark_filled(y1, 0.45)

        s1 = tracker.record_order(make_order(side="SELL", price="0.50", size="80"), "YES")
        tracker.mark_filled(s1, 0.50)

        report = tracker.generate_report("session", current_yes_price=0.50)
        assert abs(report.yes_inventory_final - 120.0) < 0.01


# ============================================================
# Paper Pair Redemption
# ============================================================


class TestPaperPairRedemption:
    def test_redeem_pairs_reduces_both_sides(self, inventory_manager):
        """redeem_pairs reduces both YES and NO positions by the matched amount."""
        inventory_manager.update_inventory(300.0, 0.0, 0.50)
        inventory_manager.update_inventory(0.0, 250.0, 0.50)

        redeemed = inventory_manager.redeem_pairs(0.50)

        assert abs(redeemed - 250.0) < 0.01
        assert abs(inventory_manager.inventory.yes_position - 50.0) < 0.01
        assert abs(inventory_manager.inventory.no_position - 0.0) < 0.01

    def test_redeem_pairs_returns_zero_when_empty(self, inventory_manager):
        """redeem_pairs returns 0 when one side has no position."""
        inventory_manager.update_inventory(300.0, 0.0, 0.50)

        redeemed = inventory_manager.redeem_pairs(0.50)
        assert redeemed == 0.0

    def test_redeem_pairs_recalculates_exposure(self, inventory_manager):
        """After redemption, exposure reflects only the remaining inventory."""
        inventory_manager.update_inventory(300.0, 0.0, 0.50)
        inventory_manager.update_inventory(0.0, 300.0, 0.50)

        # Before: yes=300, no=300, exposure ~0
        inventory_manager.redeem_pairs(0.50)

        # After: yes=0, no=0, exposure = 0
        assert abs(inventory_manager.inventory.net_exposure_usd) < 0.01
        assert abs(inventory_manager.inventory.total_value_usd) < 0.01

    def test_redeem_frees_position_limits(self, settings, inventory_manager, risk_manager):
        """After redemption, BUY orders are allowed again under position limits."""
        settings.max_yes_position = 300.0
        settings.max_no_position = 300.0
        inventory_manager.update_inventory(300.0, 0.0, 0.50)
        inventory_manager.update_inventory(0.0, 300.0, 0.50)

        # Blocked before redemption
        assert not risk_manager.check_position_limits("BUY", 10.0, "YES")
        assert not risk_manager.check_position_limits("BUY", 10.0, "NO")

        inventory_manager.redeem_pairs(0.50)

        # Allowed after redemption
        assert risk_manager.check_position_limits("BUY", 10.0, "YES")
        assert risk_manager.check_position_limits("BUY", 10.0, "NO")

    def test_record_redemption_reduces_report_inventory(self, tracker):
        """Redemption records in DB reduce reported inventory."""
        y1 = tracker.record_order(make_order(price="0.45", size="300"), "YES")
        n1 = tracker.record_order(make_order(price="0.53", size="300"), "NO")
        tracker.mark_filled(y1, 0.45)
        tracker.mark_filled(n1, 0.53)

        # Before redemption
        r1 = tracker.generate_report("session", current_yes_price=0.50)
        assert abs(r1.yes_inventory_final - 300.0) < 0.01
        assert abs(r1.no_inventory_final - 300.0) < 0.01

        # Redeem 300 pairs
        tracker.record_redemption(300.0, "test-market-123", "yes-token", "no-token")

        # After redemption
        r2 = tracker.generate_report("session", current_yes_price=0.50)
        assert abs(r2.yes_inventory_final - 0.0) < 0.01
        assert abs(r2.no_inventory_final - 0.0) < 0.01

    def test_redemption_does_not_affect_realized_pnl(self, tracker):
        """Spread P&L is correctly computed regardless of redemptions."""
        y1 = tracker.record_order(make_order(price="0.45", size="100"), "YES")
        n1 = tracker.record_order(make_order(price="0.52", size="100"), "NO")
        tracker.mark_filled(y1, 0.45)
        tracker.mark_filled(n1, 0.52)

        # P&L before redemption
        r1 = tracker.generate_report("session", current_yes_price=0.50)
        pnl_before = r1.realized_pnl

        # Redeem the pair
        tracker.record_redemption(100.0, "test-market-123", "yes-token", "no-token")

        # P&L after redemption should be the same
        r2 = tracker.generate_report("session", current_yes_price=0.50)
        assert abs(r2.realized_pnl - pnl_before) < 0.01
        # Spread: (1.0 - 0.45 - 0.52) * 100 = 3.0
        assert abs(r2.realized_pnl - 3.0) < 0.01

    def test_partial_redemption(self, tracker):
        """Partial redemption leaves excess inventory correctly."""
        y1 = tracker.record_order(make_order(price="0.45", size="300"), "YES")
        n1 = tracker.record_order(make_order(price="0.53", size="250"), "NO")
        tracker.mark_filled(y1, 0.45)
        tracker.mark_filled(n1, 0.53)

        # Redeem the matched amount (250)
        tracker.record_redemption(250.0, "test-market-123", "yes-token", "no-token")

        r = tracker.generate_report("session", current_yes_price=0.50)
        assert abs(r.yes_inventory_final - 50.0) < 0.01
        assert abs(r.no_inventory_final - 0.0) < 0.01
