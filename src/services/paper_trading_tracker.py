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
        self.conn.executescript("""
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
        """)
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

    def _compute_pnl(self, session_filter: str, params: tuple) -> tuple[float, float]:
        """Compute realized P&L using FIFO pairing of YES/NO fills.

        Returns (realized_pnl, avg_spread_bps).
        """
        yes_fills = self.conn.execute(
            f"SELECT price, fill_price, size FROM paper_orders "
            f"WHERE outcome = 'YES' AND status = 'FILLED' AND {session_filter} "
            f"ORDER BY filled_at ASC",
            params,
        ).fetchall()
        no_fills = self.conn.execute(
            f"SELECT price, fill_price, size FROM paper_orders "
            f"WHERE outcome = 'NO' AND status = 'FILLED' AND {session_filter} "
            f"ORDER BY filled_at ASC",
            params,
        ).fetchall()

        yes_queue: list[tuple[float, float]] = [(r["fill_price"], r["size"]) for r in yes_fills]
        no_queue: list[tuple[float, float]] = [(r["fill_price"], r["size"]) for r in no_fills]

        realized_pnl = 0.0
        spread_bps_list: list[float] = []
        yi = 0
        ni = 0
        yes_remaining = list(yes_queue)
        no_remaining = list(no_queue)

        while yi < len(yes_remaining) and ni < len(no_remaining):
            y_price, y_size = yes_remaining[yi]
            n_price, n_size = no_remaining[ni]

            matched = min(y_size, n_size)
            pnl = (1.0 - y_price - n_price) * matched
            realized_pnl += pnl

            if matched > 0:
                spread = (1.0 - y_price - n_price) * 10000
                spread_bps_list.append(spread)

            yes_remaining[yi] = (y_price, y_size - matched)
            no_remaining[ni] = (n_price, n_size - matched)

            if yes_remaining[yi][1] <= 0:
                yi += 1
            if no_remaining[ni][1] <= 0:
                ni += 1

        avg_spread_bps = sum(spread_bps_list) / len(spread_bps_list) if spread_bps_list else 0.0
        return realized_pnl, avg_spread_bps

    def generate_report(self, period: str = "session") -> TradingReport:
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

        # Final inventory from fills
        inv_row = self.conn.execute(
            f"""SELECT
                COALESCE(SUM(CASE WHEN outcome = 'YES' THEN size ELSE 0 END), 0) as yes_inv,
                COALESCE(SUM(CASE WHEN outcome = 'NO' THEN size ELSE 0 END), 0) as no_inv
            FROM paper_orders WHERE status = 'FILLED' AND {session_filter}""",
            params,
        ).fetchone()
        yes_inv = inv_row["yes_inv"]
        no_inv = inv_row["no_inv"]
        total_inv = yes_inv + no_inv
        skew = abs(yes_inv - no_inv) / total_inv if total_inv > 0 else 0.0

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
            avg_spread_captured_bps=avg_spread_bps,
            max_exposure_usd=max_exposure,
            avg_exposure_usd=avg_exposure,
            yes_inventory_final=yes_inv,
            no_inventory_final=no_inv,
            inventory_skew=skew,
        )

    def print_report(self, period: str = "session") -> str:
        report = self.generate_report(period)
        pnl_sign = "+" if report.realized_pnl >= 0 else ""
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
  Realized P&L:      {pnl_sign}${report.realized_pnl:.4f}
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

    def log_report(self, period: str = "session"):
        report = self.generate_report(period)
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
