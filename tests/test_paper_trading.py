from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.config import Settings
from src.execution.order_executor import OrderExecutor
from src.inventory.inventory_manager import InventoryManager
from src.services.paper_order_book import PaperOrderBook
from src.services.paper_trading_tracker import PaperTradingTracker


@pytest.fixture
def tmp_db(tmp_path):
    return str(tmp_path / "test_paper.db")


@pytest.fixture
def settings(tmp_db):
    return Settings(
        private_key="0x" + "a" * 64,
        public_address="0x" + "b" * 40,
        market_id="test-market-123",
        paper_trading=True,
        paper_trading_db_path=tmp_db,
    )


@pytest.fixture
def tracker(settings):
    t = PaperTradingTracker(settings)
    yield t
    t.close()


@pytest.fixture
def inventory_manager():
    return InventoryManager(
        max_exposure_usd=10000.0,
        min_exposure_usd=-10000.0,
        target_balance=0.0,
    )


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
# PaperTradingTracker Tests
# ============================================================


class TestPaperTradingTracker:
    def test_tables_created(self, tracker):
        tables = tracker.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        table_names = [t["name"] for t in tables]
        assert "paper_orders" in table_names
        assert "sessions" in table_names

    def test_session_created(self, tracker):
        session = tracker.conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (tracker.session_id,)
        ).fetchone()
        assert session is not None
        assert session["market_id"] == "test-market-123"
        assert session["ended_at"] is None

    def test_record_order(self, tracker):
        order = make_order()
        order_id = tracker.record_order(order, "YES")

        assert order_id.startswith("paper-")
        assert len(order_id) == 18  # paper- + 12 hex chars

        row = tracker.conn.execute(
            "SELECT * FROM paper_orders WHERE id = ?", (order_id,)
        ).fetchone()
        assert row is not None
        assert row["status"] == "OPEN"
        assert row["outcome"] == "YES"
        assert row["price"] == 0.50
        assert row["size"] == 100.0

    def test_mark_filled(self, tracker):
        order_id = tracker.record_order(make_order(), "YES")
        tracker.mark_filled(order_id, 0.48)

        row = tracker.conn.execute(
            "SELECT * FROM paper_orders WHERE id = ?", (order_id,)
        ).fetchone()
        assert row["status"] == "FILLED"
        assert row["fill_price"] == 0.48
        assert row["filled_at"] is not None

    def test_mark_filled_only_open(self, tracker):
        order_id = tracker.record_order(make_order(), "YES")
        tracker.mark_cancelled(order_id)

        # Should not change cancelled to filled
        tracker.mark_filled(order_id, 0.48)
        row = tracker.conn.execute(
            "SELECT * FROM paper_orders WHERE id = ?", (order_id,)
        ).fetchone()
        assert row["status"] == "CANCELLED"

    def test_mark_cancelled(self, tracker):
        order_id = tracker.record_order(make_order(), "NO")
        tracker.mark_cancelled(order_id)

        row = tracker.conn.execute(
            "SELECT * FROM paper_orders WHERE id = ?", (order_id,)
        ).fetchone()
        assert row["status"] == "CANCELLED"

    def test_mark_cancelled_only_open(self, tracker):
        order_id = tracker.record_order(make_order(), "YES")
        tracker.mark_filled(order_id, 0.50)

        # Should not change filled to cancelled
        tracker.mark_cancelled(order_id)
        row = tracker.conn.execute(
            "SELECT * FROM paper_orders WHERE id = ?", (order_id,)
        ).fetchone()
        assert row["status"] == "FILLED"

    def test_cancel_all(self, tracker):
        ids = []
        for _ in range(5):
            ids.append(tracker.record_order(make_order(), "YES"))

        # Fill one first
        tracker.mark_filled(ids[0], 0.50)

        cancelled = tracker.cancel_all("test-market-123")
        assert cancelled == 4  # 5 total - 1 already filled

    def test_get_open_orders(self, tracker):
        tracker.record_order(make_order(), "YES")
        tracker.record_order(make_order(), "NO")
        filled_id = tracker.record_order(make_order(), "YES")
        tracker.mark_filled(filled_id, 0.50)

        open_orders = tracker.get_open_orders()
        assert len(open_orders) == 2
        assert all(o.status == "OPEN" for o in open_orders)

    def test_generate_report_empty(self, tracker):
        report = tracker.generate_report("session")
        assert report.total_orders == 0
        assert report.total_fills == 0
        assert report.fill_rate_pct == 0.0
        assert report.realized_pnl == 0.0

    def test_generate_report_with_orders(self, tracker):
        # Place 4 orders
        y1 = tracker.record_order(make_order(price="0.45"), "YES")
        y2 = tracker.record_order(make_order(price="0.46"), "YES")
        n1 = tracker.record_order(make_order(price="0.52"), "NO")
        n2 = tracker.record_order(make_order(price="0.53"), "NO")

        # Fill 3, cancel 1
        tracker.mark_filled(y1, 0.45)
        tracker.mark_filled(n1, 0.52)
        tracker.mark_filled(y2, 0.46)
        tracker.mark_cancelled(n2)

        report = tracker.generate_report("session")
        assert report.total_orders == 4
        assert report.yes_orders == 2
        assert report.no_orders == 2
        assert report.total_fills == 3
        assert report.total_cancels == 1
        assert report.fill_rate_pct == 75.0

    def test_pnl_computation_paired_fills(self, tracker):
        """P&L for a matched YES/NO pair: 1.0 - yes_price - no_price per unit."""
        y1 = tracker.record_order(make_order(price="0.45", size="100"), "YES")
        n1 = tracker.record_order(make_order(price="0.52", size="100"), "NO")
        tracker.mark_filled(y1, 0.45)
        tracker.mark_filled(n1, 0.52)

        report = tracker.generate_report("session")
        # P&L = (1.0 - 0.45 - 0.52) * 100 = 0.03 * 100 = 3.0
        assert abs(report.realized_pnl - 3.0) < 0.01

    def test_pnl_computation_unpaired(self, tracker):
        """Unpaired fills contribute 0 to P&L."""
        y1 = tracker.record_order(make_order(price="0.45", size="100"), "YES")
        tracker.mark_filled(y1, 0.45)

        report = tracker.generate_report("session")
        assert report.realized_pnl == 0.0

    def test_pnl_partial_pairing(self, tracker):
        """When YES has 200 units and NO has 100, only 100 are paired."""
        y1 = tracker.record_order(make_order(price="0.45", size="200"), "YES")
        n1 = tracker.record_order(make_order(price="0.52", size="100"), "NO")
        tracker.mark_filled(y1, 0.45)
        tracker.mark_filled(n1, 0.52)

        report = tracker.generate_report("session")
        # P&L = (1.0 - 0.45 - 0.52) * 100 = 3.0 (only 100 matched)
        assert abs(report.realized_pnl - 3.0) < 0.01

    def test_print_report(self, tracker):
        tracker.record_order(make_order(), "YES")
        text = tracker.print_report("session")
        assert "PAPER TRADING REPORT" in text
        assert "Total Orders:" in text

    def test_end_session(self, tracker):
        tracker.end_session()
        session = tracker.conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (tracker.session_id,)
        ).fetchone()
        assert session["ended_at"] is not None

    def test_persistence_across_restarts(self, settings):
        """Data persists when reopening with same DB path."""
        tracker1 = PaperTradingTracker(settings)
        order_id = tracker1.record_order(make_order(), "YES")
        tracker1.close()

        tracker2 = PaperTradingTracker(settings)
        row = tracker2.conn.execute(
            "SELECT * FROM paper_orders WHERE id = ?", (order_id,)
        ).fetchone()
        assert row is not None
        tracker2.close()


# ============================================================
# PaperOrderBook Tests
# ============================================================


class TestPaperOrderBook:
    def test_yes_buy_fills_when_ask_drops(self, paper_book, tracker):
        order = make_order(price="0.50", size="100")
        order_id = tracker.record_order(order, "YES")
        paper_book.add_order(order_id, order, "YES")

        # best_ask = 0.49 <= 0.50 -> should fill
        orderbook = {"best_bid": 0.48, "best_ask": 0.49}
        filled = paper_book.check_fills(orderbook)

        assert order_id in filled
        row = tracker.conn.execute(
            "SELECT * FROM paper_orders WHERE id = ?", (order_id,)
        ).fetchone()
        assert row["status"] == "FILLED"
        assert row["fill_price"] == 0.49

    def test_no_buy_fills_when_no_ask_drops(self, paper_book, tracker):
        order = make_order(price="0.52", size="100")
        order_id = tracker.record_order(order, "NO")
        paper_book.add_order(order_id, order, "NO")

        # NO ask = 1 - best_bid = 1 - 0.49 = 0.51, 0.51 <= 0.52 -> should fill
        orderbook = {"best_bid": 0.49, "best_ask": 0.55}
        filled = paper_book.check_fills(orderbook)

        assert order_id in filled

    def test_no_fill_when_prices_dont_cross(self, paper_book, tracker):
        order = make_order(price="0.45", size="100")
        order_id = tracker.record_order(order, "YES")
        paper_book.add_order(order_id, order, "YES")

        # best_ask = 0.50 > 0.45 -> should NOT fill
        orderbook = {"best_bid": 0.40, "best_ask": 0.50}
        filled = paper_book.check_fills(orderbook)

        assert len(filled) == 0

    def test_fill_updates_inventory(self, paper_book, tracker, inventory_manager):
        order = make_order(price="0.50", size="100")
        order_id = tracker.record_order(order, "YES")
        paper_book.add_order(order_id, order, "YES")

        orderbook = {"best_bid": 0.48, "best_ask": 0.49}
        paper_book.check_fills(orderbook)

        assert inventory_manager.inventory.yes_position == 100.0

    def test_fill_removes_from_memory(self, paper_book, tracker):
        order = make_order(price="0.50", size="100")
        order_id = tracker.record_order(order, "YES")
        paper_book.add_order(order_id, order, "YES")

        orderbook = {"best_bid": 0.48, "best_ask": 0.49}
        paper_book.check_fills(orderbook)

        assert order_id not in paper_book._orders

    def test_remove_order(self, paper_book, tracker):
        order = make_order()
        order_id = tracker.record_order(order, "YES")
        paper_book.add_order(order_id, order, "YES")

        paper_book.remove_order(order_id)
        assert order_id not in paper_book._orders

    def test_remove_all(self, paper_book, tracker):
        for _ in range(3):
            order = make_order()
            order_id = tracker.record_order(order, "YES")
            paper_book.add_order(order_id, order, "YES")

        paper_book.remove_all("test-market-123")
        assert len(paper_book._orders) == 0

    def test_no_fill_on_invalid_orderbook(self, paper_book, tracker):
        order = make_order(price="0.50", size="100")
        order_id = tracker.record_order(order, "YES")
        paper_book.add_order(order_id, order, "YES")

        orderbook = {"best_bid": 0, "best_ask": 0}
        filled = paper_book.check_fills(orderbook)
        assert len(filled) == 0


# ============================================================
# OrderExecutor Paper Mode Tests
# ============================================================


class TestOrderExecutorPaperMode:
    @pytest.fixture
    def executor_paper(self, settings, tracker, paper_book):
        signer = MagicMock()
        executor = OrderExecutor(settings, signer, tracker, paper_book)
        return executor

    @pytest.fixture
    def executor_real(self):
        real_settings = Settings(
            private_key="0x" + "a" * 64,
            public_address="0x" + "b" * 40,
            market_id="test-market-123",
            paper_trading=False,
        )
        signer = MagicMock()
        return OrderExecutor(real_settings, signer)

    @pytest.mark.asyncio
    async def test_paper_place_order_returns_paper_id(self, executor_paper):
        order = make_order()
        result = await executor_paper.place_order(order, outcome="YES")

        assert result["id"].startswith("paper-")
        assert result["paper"] is True

    @pytest.mark.asyncio
    async def test_paper_place_order_no_http(self, executor_paper):
        """Paper mode should not make any HTTP calls."""
        order = make_order()
        with patch.object(executor_paper.client, "post", new_callable=AsyncMock) as mock_post:
            await executor_paper.place_order(order, outcome="YES")
            mock_post.assert_not_called()

    @pytest.mark.asyncio
    async def test_paper_cancel_order_no_http(self, executor_paper, tracker):
        order = make_order()
        result = await executor_paper.place_order(order, outcome="YES")
        order_id = result["id"]

        with patch.object(executor_paper.client, "delete", new_callable=AsyncMock) as mock_del:
            success = await executor_paper.cancel_order(order_id)
            assert success is True
            mock_del.assert_not_called()

    @pytest.mark.asyncio
    async def test_paper_cancel_all_no_http(self, executor_paper):
        for _ in range(3):
            await executor_paper.place_order(make_order(), outcome="YES")

        with patch.object(executor_paper.client, "delete", new_callable=AsyncMock) as mock_del:
            cancelled = await executor_paper.cancel_all_orders("test-market-123")
            assert cancelled == 3
            mock_del.assert_not_called()

    @pytest.mark.asyncio
    async def test_paper_batch_cancel_no_http(self, executor_paper):
        ids = []
        for _ in range(3):
            result = await executor_paper.place_order(make_order(), outcome="YES")
            ids.append(result["id"])

        with patch.object(executor_paper.client, "post", new_callable=AsyncMock) as mock_post:
            cancelled = await executor_paper.batch_cancel_orders(ids)
            assert cancelled == 3
            mock_post.assert_not_called()

    @pytest.mark.asyncio
    async def test_real_mode_no_paper_tracker(self, executor_real):
        """Real mode executor should have no paper tracker."""
        assert executor_real.paper_tracker is None
        assert executor_real.paper_book is None
