"""Bounded acquisition work for the two closes used by ledger review."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from ...domain.models.trading_pnl import ValuationEvidence
from ..ports.trading_pnl import RETRYABLE_PNL_REASONS
from ..queries.trading_pnl import review_close_coverage


HISTORICAL_REVIEW_DAYS = 5


@dataclass
class ReviewCloseBatch:
    references: dict[tuple[date, str], set[date]]
    calendar_gaps: dict[date, set[str]]
    days: set[date]
    diagnostics: dict

    @classmethod
    def load(cls, repo, queries, start, end, historical=()):
        coverage = review_close_coverage(repo, start, end)
        references = coverage.reference_dates()
        days = set(coverage.securities)
        gaps = {day: codes for day, codes in coverage.securities.items() if codes and day not in coverage.previous}
        for day in historical:
            days.add(day)
            if start <= day <= end:
                continue
            history = review_close_coverage(repo, day, day)
            for key, targets in history.reference_dates().items():
                references.setdefault(key, set()).update(targets)
            if day in history.securities and day not in history.previous and history.securities[day]:
                gaps[day] = history.securities[day]
        _, diagnostics = queries.review_closes(repo, set(references))
        return cls(references, gaps, days, diagnostics)

    def eligible(self, through: date, *, explicit: bool = False) -> set[tuple[date, str]]:
        return {key for key, record in self.diagnostics.items() if
                (explicit and record["reason"] != "suspended-no-close")
                or record["reason"] == "close-missing"
                or (record["retry_on"] is not None and record["retry_on"] <= through)}

    def preview(self) -> dict:
        return {
            "missing_closes": [{"date": day, "security": security,
                               "review_dates": sorted(self.references[day, security]),
                               **self.diagnostics[day, security]} for day, security in sorted(self.diagnostics)],
            "calendar_gaps": [{"date": day, "securities": sorted(codes)} for day, codes in sorted(self.calendar_gaps.items())],
        }

    def save(self, repo, *, attempted, values: list[ValuationEvidence], failures, through):
        values_by_key = {(value.date, value.security): value for value in values}
        active = set(self.diagnostics)
        records = []
        for day, security in sorted(active & attempted):
            key = day, security
            value = values_by_key.get(key)
            if value is not None:
                records.append(dict(as_of=day, security=security, close=value.close,
                                    source=value.price_source or value.source, reason=None, retry_on=None))
                del self.diagnostics[key]
                continue
            if self.diagnostics[key]["reason"] == "suspended-no-close":
                continue
            reason = failures.get(key, "fuyao-close-missing")
            delay = 1 if reason in RETRYABLE_PNL_REASONS else 7 if reason == "fuyao-close-missing" else None
            retry_on = through + timedelta(days=delay) if delay is not None else None
            self.diagnostics[key] = {"reason": reason, "retry_on": retry_on}
            records.append(dict(as_of=day, security=security, close=None, source=None, **self.diagnostics[key]))
        repo.put_review_prices(records)
        next_dates = {day: None for day in self.days}
        for key, diagnostic in self.diagnostics.items():
            if next_date := diagnostic["retry_on"]:
                for day in self.references[key]:
                    next_dates[day] = min(next_dates[day] or next_date, next_date)
        for day in self.calendar_gaps:
            next_dates[day] = through + timedelta(days=1)
        repo.finish_review_work(next_dates)
        return sum(record["close"] is not None for record in records)
