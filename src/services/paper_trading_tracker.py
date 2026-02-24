from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import structlog

from src.config import Settings

logger = structlog.get_logger(__name__)


@dataclass
class PaperOrderRecord:
    id: str
    market_id: str
    token_id: str
    side: str
    outcome: str
    price: float
    size: float
    status: str
    created_at: str
    filled_at: str | None
    fill_price: float | None
    session_id: str


@dataclass
class TradingReport:
    total_orders: int
    yes_orders: int
    no_orders: int
    total_fills: int
    total_cancels: int
    fill_rate_pct: float
    realized_pnl: float
    unrealized_pnl: float
    total_pnl: float
    avg_spread_captured_bps: float
    max_exposure_usd: float
    avg_exposure_usd: float
    yes_inventory_final: float
    no_inventory_final: float
    inventory_skew: float


class PaperTradingTracker:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db_path = settings.paper_trading_db_path
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._create_tables()
        self.session_id = self._start_session()
        logger.info(
            "paper_trading_tracker_initialized",
            db_path=self.db_path,
            session_id=self.session_id,
        )

    def _create_tables(self):
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS paper_orders (
                id          TEXT PRIMARY KEY,
                market_id   TEXT NOT NULL,
                token_id    TEXT NOT NULL,
                side        TEXT NOT NULL,
                outcome     TEXT NOT NULL,
                price       REAL NOT NULL,
                size        REAL NOT NULL,
                status      TEXT NOT NULL DEFAULT 'OPEN',
                created_at  TEXT NOT NULL,
                filled_at   TEXT,
                fill_price  REAL,
                session_id  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id           TEXT PRIMARY KEY,
                started_at   TEXT NOT NULL,
                ended_at     TEXT,
                market_id    TEXT NOT NULL,
                total_orders INTEGER DEFAULT 0,
                total_fills  INTEGER DEFAULT 0,
                total_cancels INTEGER DEFAULT 0,
                realized_pnl REAL DEFAULT 0.0
            );
        """
        )
        self.conn.commit()

    def _start_session(self) -> str:
        session_id = uuid.uuid4().hex[:12]
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT INTO sessions (id, started_at, market_id) VALUES (?, ?, ?)",
            (session_id, now, self.settings.market_id),
        )
        self.conn.commit()
        return session_id

    def record_order(self, order: dict[str, Any], outcome: str) -> str:
        order_id = f"paper-{uuid.uuid4().hex[:12]}"
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO paper_orders
               (id, market_id, token_id, side, outcome, price, size, status, created_at, session_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)""",
            (
                order_id,
                order.get("market", ""),
                order.get("token_id", ""),
                order.get("side", ""),
                outcome,
                float(order.get("price", 0)),
                float(order.get("size", 0)),
                now,
                self.session_id,
            ),
        )
        self.conn.execute(
            "UPDATE sessions SET total_orders = total_orders + 1 WHERE id = ?",
            (self.session_id,),
        )
        self.conn.commit()
        logger.info(
            "paper_order_placed",
            order_id=order_id,
            outcome=outcome,
            side=order.get("side"),
            price=order.get("price"),
            size=order.get("size"),
        )
        return order_id

    def mark_filled(self, order_id: str, fill_price: float):
        now = datetime.now(timezone.utc).isoformat()
        cursor = self.conn.execute(
            "UPDATE paper_orders SET status = 'FILLED', filled_at = ?, fill_price = ? "
            "WHERE id = ? AND status = 'OPEN'",
            (now, fill_price, order_id),
        )
        if cursor.rowcount > 0:
            self.conn.execute(
                "UPDATE sessions SET total_fills = total_fills + 1 WHERE id = ?",
                (self.session_id,),
            )
            self.conn.commit()
            logger.info(
                "paper_order_simulated_fill",
                order_id=order_id,
                fill_price=fill_price,
            )

    def mark_cancelled(self, order_id: str):
        cursor = self.conn.execute(
            "UPDATE paper_orders SET status = 'CANCELLED' WHERE id = ? AND status = 'OPEN'",
            (order_id,),
        )
        if cursor.rowcount > 0:
            self.conn.execute(
                "UPDATE sessions SET total_cancels = total_cancels + 1 WHERE id = ?",
                (self.session_id,),
            )
            self.conn.commit()
            logger.debug("paper_order_cancelled", order_id=order_id)

    def record_redemption(self, amount: float, market_id: str, yes_token_id: str, no_token_id: str):
        """Record redemption of matched YES/NO pairs in the database.

        Redeemed pairs are tracked with side='REDEEM' so the inventory query
        correctly reduces positions. P&L is not affected since spread farming
        profit is already captured by pairing YES BUY with NO BUY in _compute_pnl.
        """
        now = datetime.now(timezone.utc).isoformat()
        yes_id = f"redeem-yes-{uuid.uuid4().hex[:12]}"
        self.conn.execute(
            """INSERT INTO paper_orders
               (id, market_id, token_id, side, outcome, price, size, status, created_at, filled_at, fill_price, session_id)
               VALUES (?, ?, ?, 'REDEEM', 'YES', 0, ?, 'FILLED', ?, ?, 0, ?)""",
            (yes_id, market_id, yes_token_id, amount, now, now, self.session_id),
        )
        no_id = f"redeem-no-{uuid.uuid4().hex[:12]}"
        self.conn.execute(
            """INSERT INTO paper_orders
               (id, market_id, token_id, side, outcome, price, size, status, created_at, filled_at, fill_price, session_id)
               VALUES (?, ?, ?, 'REDEEM', 'NO', 0, ?, 'FILLED', ?, ?, 0, ?)""",
            (no_id, market_id, no_token_id, amount, now, now, self.session_id),
        )
        self.conn.commit()
        logger.info("redemption_recorded", amount=round(amount, 2))

    def cancel_all(self, market_id: str) -> int:
        cursor = self.conn.execute(
            "UPDATE paper_orders SET status = 'CANCELLED' "
            "WHERE market_id = ? AND status = 'OPEN' AND session_id = ?",
            (market_id, self.session_id),
        )
        cancelled = cursor.rowcount
        if cancelled > 0:
            self.conn.execute(
                "UPDATE sessions SET total_cancels = total_cancels + ? WHERE id = ?",
                (cancelled, self.session_id),
            )
            self.conn.commit()
        logger.info("paper_orders_cancelled_all", market_id=market_id, count=cancelled)
        return cancelled

    def get_open_orders(self) -> list[PaperOrderRecord]:
        rows = self.conn.execute(
            "SELECT * FROM paper_orders WHERE status = 'OPEN' AND session_id = ?",
            (self.session_id,),
        ).fetchall()
        return [
            PaperOrderRecord(
                id=r["id"],
                market_id=r["market_id"],
                token_id=r["token_id"],
                side=r["side"],
                outcome=r["outcome"],
                price=r["price"],
                size=r["size"],
                status=r["status"],
                created_at=r["created_at"],
                filled_at=r["filled_at"],
                fill_price=r["fill_price"],
                session_id=r["session_id"],
            )
            for r in rows
        ]

    def compute_unrealized_pnl(
        self, current_yes_price: float, session_filter: str = "", params: tuple = ()
    ) -> float:
        """Compute unrealized P&L on truly unmatched inventory.

        Steps:
        1. Remove SELL fills from BUY queue (FIFO per side) — those are realized via unwind
        2. Remove YES/NO spread pairs from remaining — those are realized via spread farming
        3. Mark remaining unmatched inventory to market

        This ensures no double-counting with the realized P&L from _compute_pnl.
        """
        if not session_filter:
            session_filter = "session_id = ?"
            params = (self.session_id,)

        yes_buys = self.conn.execute(
            f"SELECT fill_price, size FROM paper_orders "
            f"WHERE outcome = 'YES' AND side = 'BUY' AND status = 'FILLED' AND {session_filter} "
            f"ORDER BY filled_at ASC",
            params,
        ).fetchall()
        yes_sells = self.conn.execute(
            f"SELECT fill_price, size FROM paper_orders "
            f"WHERE outcome = 'YES' AND side = 'SELL' AND status = 'FILLED' AND {session_filter} "
            f"ORDER BY filled_at ASC",
            params,
        ).fetchall()
        no_buys = self.conn.execute(
            f"SELECT fill_price, size FROM paper_orders "
            f"WHERE outcome = 'NO' AND side = 'BUY' AND status = 'FILLED' AND {session_filter} "
            f"ORDER BY filled_at ASC",
            params,
        ).fetchall()
        no_sells = self.conn.execute(
            f"SELECT fill_price, size FROM paper_orders "
            f"WHERE outcome = 'NO' AND side = 'SELL' AND status = 'FILLED' AND {session_filter} "
            f"ORDER BY filled_at ASC",
            params,
        ).fetchall()

        # Step 1: Remove SELL fills from BUY queues (FIFO)
        yes_q: list[list[float]] = [[r["fill_price"], r["size"]] for r in yes_buys]
        yi = 0
        for sell in yes_sells:
            sell_rem = sell["size"]
            while sell_rem > 0 and yi < len(yes_q):
                consumed = min(yes_q[yi][1], sell_rem)
                yes_q[yi][1] -= consumed
                sell_rem -= consumed
                if yes_q[yi][1] <= 0:
                    yi += 1

        no_q: list[list[float]] = [[r["fill_price"], r["size"]] for r in no_buys]
        ni = 0
        for sell in no_sells:
            sell_rem = sell["size"]
            while sell_rem > 0 and ni < len(no_q):
                consumed = min(no_q[ni][1], sell_rem)
                no_q[ni][1] -= consumed
                sell_rem -= consumed
                if no_q[ni][1] <= 0:
                    ni += 1

        # Step 2: Remove YES/NO spread pairs (FIFO) — same logic as _compute_pnl
        while yi < len(yes_q) and ni < len(no_q):
            y_size = yes_q[yi][1]
            n_size = no_q[ni][1]
            matched = min(y_size, n_size)
            yes_q[yi][1] -= matched
            no_q[ni][1] -= matched
            if yes_q[yi][1] <= 0:
                yi += 1
            if no_q[ni][1] <= 0:
                ni += 1

        # Step 3: Mark remaining unmatched inventory to market
        current_no_price = 1.0 - current_yes_price
        unrealized = 0.0

        for price, size in yes_q:
            if size > 0:
                unrealized += size * (current_yes_price - price)
        for price, size in no_q:
            if size > 0:
                unrealized += size * (current_no_price - price)

        return unrealized

    def _compute_pnl(self, session_filter: str, params: tuple) -> tuple[float, float]:
        """Compute realized P&L from spread farming (YES/NO BUY pairs) and unwind (BUY+SELL).

        Steps:
        1. Pair same-side BUY/SELL fills (FIFO) for unwind P&L
        2. Pair remaining YES BUY with NO BUY fills for spread P&L

        Returns (realized_pnl, avg_spread_bps).
        """
        yes_buys = self.conn.execute(
            f"SELECT fill_price, size FROM paper_orders "
            f"WHERE outcome = 'YES' AND side = 'BUY' AND status = 'FILLED' AND {session_filter} "
            f"ORDER BY filled_at ASC",
            params,
        ).fetchall()
        yes_sells = self.conn.execute(
            f"SELECT fill_price, size FROM paper_orders "
            f"WHERE outcome = 'YES' AND side = 'SELL' AND status = 'FILLED' AND {session_filter} "
            f"ORDER BY filled_at ASC",
            params,
        ).fetchall()
        no_buys = self.conn.execute(
            f"SELECT fill_price, size FROM paper_orders "
            f"WHERE outcome = 'NO' AND side = 'BUY' AND status = 'FILLED' AND {session_filter} "
            f"ORDER BY filled_at ASC",
            params,
        ).fetchall()
        no_sells = self.conn.execute(
            f"SELECT fill_price, size FROM paper_orders "
            f"WHERE outcome = 'NO' AND side = 'SELL' AND status = 'FILLED' AND {session_filter} "
            f"ORDER BY filled_at ASC",
            params,
        ).fetchall()

        realized_pnl = 0.0

        # Step 1: Unwind P&L — pair YES BUY with YES SELL (FIFO)
        yes_buy_q: list[list[float]] = [[r["fill_price"], r["size"]] for r in yes_buys]
        yi = 0
        for sell in yes_sells:
            sell_price = sell["fill_price"]
            sell_remaining = sell["size"]
            while sell_remaining > 0 and yi < len(yes_buy_q):
                buy_price, buy_size = yes_buy_q[yi]
                matched = min(buy_size, sell_remaining)
                realized_pnl += (sell_price - buy_price) * matched
                yes_buy_q[yi][1] -= matched
                sell_remaining -= matched
                if yes_buy_q[yi][1] <= 0:
                    yi += 1

        # Step 1b: Unwind P&L — pair NO BUY with NO SELL (FIFO)
        no_buy_q: list[list[float]] = [[r["fill_price"], r["size"]] for r in no_buys]
        ni = 0
        for sell in no_sells:
            sell_price = sell["fill_price"]
            sell_remaining = sell["size"]
            while sell_remaining > 0 and ni < len(no_buy_q):
                buy_price, buy_size = no_buy_q[ni]
                matched = min(buy_size, sell_remaining)
                realized_pnl += (sell_price - buy_price) * matched
                no_buy_q[ni][1] -= matched
                sell_remaining -= matched
                if no_buy_q[ni][1] <= 0:
                    ni += 1

        # Step 2: Spread P&L — pair remaining YES BUY with remaining NO BUY fills
        spread_bps_list: list[float] = []
        # Continue from where unwind left off (yi, ni already advanced past consumed entries)
        while yi < len(yes_buy_q) and ni < len(no_buy_q):
            y_price, y_size = yes_buy_q[yi]
            n_price, n_size = no_buy_q[ni]

            matched = min(y_size, n_size)
            if matched > 0:
                pnl = (1.0 - y_price - n_price) * matched
                realized_pnl += pnl
                spread = (1.0 - y_price - n_price) * 10000
                spread_bps_list.append(spread)

            yes_buy_q[yi][1] -= matched
            no_buy_q[ni][1] -= matched

            if yes_buy_q[yi][1] <= 0:
                yi += 1
            if no_buy_q[ni][1] <= 0:
                ni += 1

        avg_spread_bps = sum(spread_bps_list) / len(spread_bps_list) if spread_bps_list else 0.0
        return realized_pnl, avg_spread_bps

    def generate_report(
        self, period: str = "session", current_yes_price: float = 0.0
    ) -> TradingReport:
        if period == "session":
            session_filter = "session_id = ?"
            params: tuple = (self.session_id,)
        else:
            session_filter = "1 = 1"
            params = ()

        row = self.conn.execute(
            f"""SELECT
                COUNT(*) as total_orders,
                SUM(CASE WHEN outcome = 'YES' THEN 1 ELSE 0 END) as yes_orders,
                SUM(CASE WHEN outcome = 'NO' THEN 1 ELSE 0 END) as no_orders,
                SUM(CASE WHEN status = 'FILLED' THEN 1 ELSE 0 END) as total_fills,
                SUM(CASE WHEN status = 'CANCELLED' THEN 1 ELSE 0 END) as total_cancels
            FROM paper_orders WHERE {session_filter}""",
            params,
        ).fetchone()

        total_orders = row["total_orders"] or 0
        total_fills = row["total_fills"] or 0
        total_cancels = row["total_cancels"] or 0
        yes_orders = row["yes_orders"] or 0
        no_orders = row["no_orders"] or 0
        fill_rate = (total_fills / total_orders * 100) if total_orders > 0 else 0.0

        realized_pnl, avg_spread_bps = self._compute_pnl(session_filter, params)

        # Exposure stats from filled orders
        exposure_row = self.conn.execute(
            f"""SELECT
                MAX(ABS(price * size)) as max_exposure,
                AVG(ABS(price * size)) as avg_exposure
            FROM paper_orders WHERE status = 'FILLED' AND {session_filter}""",
            params,
        ).fetchone()
        max_exposure = exposure_row["max_exposure"] or 0.0
        avg_exposure = exposure_row["avg_exposure"] or 0.0

        # Final inventory from fills (BUY adds, SELL/REDEEM subtracts)
        inv_row = self.conn.execute(
            f"""SELECT
                COALESCE(SUM(CASE WHEN outcome = 'YES' AND side = 'BUY' THEN size
                                  WHEN outcome = 'YES' AND side IN ('SELL', 'REDEEM') THEN -size
                                  ELSE 0 END), 0) as yes_inv,
                COALESCE(SUM(CASE WHEN outcome = 'NO' AND side = 'BUY' THEN size
                                  WHEN outcome = 'NO' AND side IN ('SELL', 'REDEEM') THEN -size
                                  ELSE 0 END), 0) as no_inv
            FROM paper_orders WHERE status = 'FILLED' AND {session_filter}""",
            params,
        ).fetchone()
        yes_inv = inv_row["yes_inv"]
        no_inv = inv_row["no_inv"]
        total_inv = yes_inv + no_inv
        skew = abs(yes_inv - no_inv) / total_inv if total_inv > 0 else 0.0

        # Unrealized P&L on unmatched inventory
        unrealized_pnl = 0.0
        if current_yes_price > 0:
            unrealized_pnl = self.compute_unrealized_pnl(current_yes_price, session_filter, params)
        total_pnl = realized_pnl + unrealized_pnl

        # Update session P&L
        if period == "session":
            self.conn.execute(
                "UPDATE sessions SET realized_pnl = ? WHERE id = ?",
                (realized_pnl, self.session_id),
            )
            self.conn.commit()

        return TradingReport(
            total_orders=total_orders,
            yes_orders=yes_orders,
            no_orders=no_orders,
            total_fills=total_fills,
            total_cancels=total_cancels,
            fill_rate_pct=fill_rate,
            realized_pnl=realized_pnl,
            unrealized_pnl=unrealized_pnl,
            total_pnl=total_pnl,
            avg_spread_captured_bps=avg_spread_bps,
            max_exposure_usd=max_exposure,
            avg_exposure_usd=avg_exposure,
            yes_inventory_final=yes_inv,
            no_inventory_final=no_inv,
            inventory_skew=skew,
        )

    def print_report(self, period: str = "session", current_yes_price: float = 0.0) -> str:
        report = self.generate_report(period, current_yes_price=current_yes_price)
        r_sign = "+" if report.realized_pnl >= 0 else ""
        u_sign = "+" if report.unrealized_pnl >= 0 else ""
        t_sign = "+" if report.total_pnl >= 0 else ""
        text = f"""
============================================================
  PAPER TRADING REPORT ({period.upper()})
============================================================
  Total Orders:      {report.total_orders:,}
    YES Orders:        {report.yes_orders:,}
    NO Orders:         {report.no_orders:,}
  Total Fills:         {report.total_fills:,}
  Total Cancels:       {report.total_cancels:,}
  Fill Rate:         {report.fill_rate_pct:.1f}%
------------------------------------------------------------
  Realized P&L:      {r_sign}${report.realized_pnl:.4f}
  Unrealized P&L:    {u_sign}${report.unrealized_pnl:.4f}
  Total P&L:         {t_sign}${report.total_pnl:.4f}
  Avg Spread (bps):  {report.avg_spread_captured_bps:.1f}
------------------------------------------------------------
  Max Exposure:      ${report.max_exposure_usd:,.2f}
  Avg Exposure:      ${report.avg_exposure_usd:,.2f}
  YES Inventory:     {report.yes_inventory_final:.2f}
  NO Inventory:      {report.no_inventory_final:.2f}
  Inventory Skew:    {report.inventory_skew:.4f}
============================================================"""
        print(text)
        return text

    def log_report(self, period: str = "session", current_yes_price: float = 0.0):
        report = self.generate_report(period, current_yes_price=current_yes_price)
        logger.info(
            "paper_trading_report",
            period=period,
            total_orders=report.total_orders,
            yes_orders=report.yes_orders,
            no_orders=report.no_orders,
            total_fills=report.total_fills,
            total_cancels=report.total_cancels,
            fill_rate_pct=report.fill_rate_pct,
            realized_pnl=report.realized_pnl,
            unrealized_pnl=report.unrealized_pnl,
            total_pnl=report.total_pnl,
            avg_spread_captured_bps=report.avg_spread_captured_bps,
            max_exposure_usd=report.max_exposure_usd,
            avg_exposure_usd=report.avg_exposure_usd,
            yes_inventory_final=report.yes_inventory_final,
            no_inventory_final=report.no_inventory_final,
            inventory_skew=report.inventory_skew,
        )

    def end_session(self):
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE sessions SET ended_at = ? WHERE id = ?",
            (now, self.session_id),
        )
        self.conn.commit()

    def close(self):
        self.end_session()
        self.conn.close()
