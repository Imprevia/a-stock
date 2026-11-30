"""Follow an admitted full collection with date-bound personal ledger work."""

from datetime import date
import logging

from .trading_pnl_calculation import TradingPnlCalculation
from ..ports import CollectionQueryPort
from ..ports.trading_pnl import TradingPnlRepository


logger = logging.getLogger(__name__)
MARKET_TERMINAL = frozenset({"success", "partial", "failed"})


class ScheduledTradingPnl:
    def __init__(self, calculation: TradingPnlCalculation, collection: CollectionQueryPort) -> None:
        self.calculation = calculation
        self.collection = collection

    def register(self, repo: TradingPnlRepository, run_id: str, day: date) -> None:
        repo.record_scheduled_run(run_id, day)

    def status(self, run_id: str) -> dict | None:
        with self.calculation.store() as repo:
            day = repo.scheduled_run_date(run_id)
            if day is None:
                return None
            row = repo.calculation(f"scheduled:{day.isoformat()}")
            result = row["result"] if row else None
            status = result["status"] if result else "pending"
            if status == "running" and not row["active"]:
                status = "retry"
            return {"date": day, "status": status}

    def process(self, run_id: str) -> None:
        try:
            market = self.collection.get_run(run_id)
            if market is None or market.run.status not in MARKET_TERMINAL:
                return
            with self.calculation.store() as repo:
                day = repo.scheduled_run_date(run_id)
                if day is None:
                    return
                recovery = repo.recoverable_scheduled_dates(day)
            for interrupted in recovery:
                self._calculate(interrupted)
            self._calculate(day)
        except Exception as exc:
            logger.warning("Scheduled P&L worker failed for run %s (%s)", run_id, type(exc).__name__)

    def _calculate(self, day: date) -> None:
        try:
            self.calculation.run_scheduled(day)
        except Exception as exc:
            logger.warning("Scheduled P&L calculation failed for %s (%s)", day, type(exc).__name__)
