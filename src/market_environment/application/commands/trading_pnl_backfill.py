"""Explicit, staged acquisition of historical ledger market evidence."""

from bisect import bisect_left
from collections import defaultdict
from datetime import date, timedelta
from time import monotonic
from uuid import uuid4

from ...domain.models.trading_pnl import EvidenceBatch, SessionEvidence
from ...trading_sessions import validate_actual_session_date
from ..ports.trading_pnl import PnlMarketEvidenceError, PnlMarketEvidenceSource, TradingPnlStore
from ..queries.trading_pnl import LocalSessions, TradingPnlQueries, day_range
from .trading_pnl import PnlCommandError, save_evidence
from .trading_pnl_review_closes import ReviewCloseBatch


MAX_VALUATIONS = 1000
HISTORY_PHASE_SECONDS = 20
CALENDAR_SOURCE = "Fuyao · A 股交易日历"


def _missing_sessions(local, start: date, end: date, opening: date) -> bool:
    calendar = LocalSessions(local)
    for day in day_range(start, end):
        if calendar.closed(day):
            continue
        resolution = calendar.resolution(day)
        if not resolution.sufficient:
            return True
        previous = resolution.previous_as_of
        if previous and opening < previous < start and not calendar.resolution(previous).sufficient:
            return True
    return False


def _new_sessions(local, remote: tuple[date, ...], start: date, end: date, opening: date) -> list[SessionEvidence]:
    if not remote or remote[-1] < start or remote[0] > end:
        return []
    first = max(bisect_left(remote, opening), bisect_left(remote, start) - 2)
    previous_by_day = {
        day: remote[index - 1] if index else None
        for index, day in enumerate(remote)
        if index >= first and day <= end
    }
    dates = set(previous_by_day) | {
        day for day in day_range(max(start, remote[0]), min(end, remote[-1]))
        if day.weekday() < 5
    }
    result = []
    for day in sorted(dates):
        is_session = day in previous_by_day
        previous = previous_by_day.get(day)
        existing = local.get(day)
        if existing is not None and validate_actual_session_date(day, existing.actual_as_of).valid:
            can_extend = is_session and existing.is_session and existing.previous_as_of is None and previous is not None
            if not can_extend:
                continue
        result.append(SessionEvidence(
            date=day, actual_date=day, previous_date=previous, is_session=is_session, source=CALENDAR_SOURCE,
        ))
    return result


class TradingPnlBackfill:
    def __init__(self, store: TradingPnlStore, queries: TradingPnlQueries,
                 source: PnlMarketEvidenceSource) -> None:
        self.store = store
        self.queries = queries
        self.source = source

    def run(self, start: date, end: date, expected: int) -> dict:
        if end < start or (end - start).days > 365 or end > self.queries.settled_through():
            raise PnlCommandError("补齐范围应在已结算的 366 个自然日以内")
        counts = {"sessions": 0, "valuations": 0}
        with self.store() as repo:
            state = repo.state()
            self._check_revision(state, expected, counts)
            opening = state["opening_date"]
            if opening is None or start <= opening:
                raise PnlCommandError("请先确认期初，补齐范围应在期初之后")
            local = self._local_calendar(repo, start, end)
        revision = expected
        calendar_error = None
        if _missing_sessions(local, start, end, opening):
            try:
                remote = self.source.trading_days()
            except PnlMarketEvidenceError as exc:
                calendar_error = exc.reason
            else:
                if _new_sessions(local, remote, start, end, opening):
                    with self.store(write=True) as repo:
                        state = repo.state(lock=True)
                        self._check_revision(state, revision, counts)
                        sessions = _new_sessions(self._local_calendar(repo, start, end), remote, start, end, opening)
                        if sessions:
                            revision = save_evidence(repo, EvidenceBatch(sessions=sessions), revision, "fuyao-calendar")
                            counts["sessions"] = len(sessions)

        with self.store() as repo:
            self._check_revision(repo.state(), revision, counts)
            missing = self.queries.missing_prices(repo, start, end)
        pending, failures = self._fetch_prices(missing)
        if pending:
            with self.store(write=True) as repo:
                self._check_revision(repo.state(lock=True), revision, counts)
                still_missing = self.queries.missing_prices(repo, start, end)
                values = [row for row in pending if (row.date, row.security) in still_missing]
                if values:
                    revision = save_evidence(repo, EvidenceBatch(valuations=values), revision, "fuyao-closes")
                    counts["valuations"] = len(values)

        with self.store() as repo:
            state = repo.state()
            self._check_revision(state, revision, counts)
            days = self.queries.range_summary(repo, state, start, end)
            missing = self.queries.missing_prices(repo, start, end)
            calendar = LocalSessions(self._local_calendar(repo, start, end))
            earlier_coverage_gap = (repo.first_coverage_gap(start)
                                    if any("prior-holdings-unconfirmed" in day["issues"] for day in days) else None)
        for day in days:
            if "calendar-missing" in day["issues"]:
                resolution = calendar.resolution(day["date"])
                if resolution.sufficient:
                    day["issues"].append(f"calendar-chain-gap:{resolution.previous_as_of}")
                else:
                    day["issues"].append(calendar_error or "fuyao-calendar-coverage")
            if earlier_coverage_gap and "prior-holdings-unconfirmed" in day["issues"]:
                day["issues"].append(f"coverage-blocked:{earlier_coverage_gap}")
        missing_closes = [
            {"date": day, "security": security, "reason": failures.get((day, security), "fuyao-close-missing")}
            for day, security in sorted(missing)
        ]
        remaining = [{"date": day["date"], "issues": day["issues"]} for day in days if day["issues"]]
        if not remaining and not missing_closes:
            status = "complete"
        elif any(counts.values()) or any(day["status"] == "ok" for day in days):
            status = "partial"
        else:
            status = "insufficient"
        return {"revision": revision, "status": status, "added": counts,
                "remaining": remaining, "missing_closes": missing_closes}

    def run_review(self, start: date, end: date, expected: int, preview: bool) -> dict:
        through = min(self.queries.today(), self.queries.settled_through())
        if end < start or (end - start).days > 365 or end > through:
            raise PnlCommandError("补齐范围应在已结算的 366 个自然日以内")
        batch_id, token = "review-closes", uuid4().hex
        with self.store(write=not preview) as repo:
            state = repo.state(lock=not preview)
            self._check_revision(state, expected, {})
            if state["opening_date"] is None or start <= state["opening_date"]:
                raise PnlCommandError("请先确认期初，补齐范围应在期初之后")
            plan = ReviewCloseBatch.load(repo, self.queries, start, end)
            if preview:
                return {"revision": expected, "status": "preview", **plan.preview()}
            missing = plan.eligible(through, explicit=True)
            if not missing:
                return self._review_result(expected, plan, 0)
            run = repo.calculation(batch_id)
            if (run and run["active"]) or repo.other_calculation_active(batch_id):
                raise PnlCommandError("台账计算正在进行，请稍后补齐", 409)
            if not run:
                repo.record_calculation_batch(batch_id, start)
            repo.claim_calculation(batch_id, token, {"status": "review-closes"})
        try:
            values, failures = self._fetch_prices(missing)
            with self.store(write=True) as repo:
                self._check_revision(repo.state(lock=True), expected, {})
                run = repo.calculation(batch_id)
                if run["token"] != token or not run["active"]:
                    raise PnlCommandError("补齐状态已更新，请重试", 409)
                plan = ReviewCloseBatch.load(repo, self.queries, start, end)
                added = plan.save(repo, attempted=missing, values=values, failures=failures, through=through)
                repo.audit(expected, {
                    "kind": "review-closes", "start": start.isoformat(), "end": end.isoformat(), "added": added,
                    "requested": len(missing),
                })
                result = self._review_result(expected, plan, added)
                repo.finish_calculation(batch_id, {"status": "review-closes"})
                return result
        except BaseException:
            with self.store(write=True) as repo:
                repo.state(lock=True)
                if repo.calculation(batch_id)["token"] == token:
                    repo.finish_calculation(batch_id, {"status": "review-closes"})
            raise

    @staticmethod
    def _review_result(revision, plan, added):
        retryable = sum(record["retry_on"] is not None for record in plan.diagnostics.values())
        return {
            "revision": revision, "status": "partial" if plan.diagnostics or plan.calendar_gaps else "complete",
            "added": added, "retryable": retryable, "unavailable": len(plan.diagnostics) - retryable,
            **plan.preview(),
        }

    def _fetch_prices(self, missing, *, deadline=None, limit=MAX_VALUATIONS, priority=None,
                      valuation_keys=None, historical_keys=()):
        dates_by_security = defaultdict(list)
        for day, security in sorted(missing):
            dates_by_security[security].append(day)
        pending = []
        failures = {}
        if deadline is None:
            deadline = monotonic() + HISTORY_PHASE_SECONDS
        def group_priority(item):
            security, dates = item
            if valuation_keys is None:
                return (priority not in dates,)
            keys = {(day, security) for day in dates}
            return ((priority, security) not in valuation_keys, not bool(keys.intersection(historical_keys)),
                    not bool(keys.intersection(valuation_keys)), priority not in dates)

        for security, dates in sorted(dates_by_security.items(), key=group_priority):
            if len(pending) == limit or monotonic() >= deadline:
                failures.update(((day, security), "fuyao-batch-limit") for day in dates)
                continue
            try:
                found = self.source.closes(security, dates[0], dates[-1])
            except PnlMarketEvidenceError as exc:
                failures.update(((day, security), exc.reason) for day in dates)
                continue
            eligible = [row for row in found.values if row.security == security and (row.date, security) in missing
                        and row.actual_date == row.date and row.close is not None and row.price_kind == "original-close"
                        and row.date not in found.invalid_dates]
            if valuation_keys is not None:
                eligible.sort(key=lambda row: ((row.date, security) not in valuation_keys, row.date != priority, row.date))
            room = limit - len(pending)
            failures.update(((row.date, security), "fuyao-batch-limit") for row in eligible[room:])
            failures.update(((day, security), "fuyao-invalid-history") for day in found.invalid_dates)
            pending.extend(eligible[:room])
        return pending, failures

    @staticmethod
    def _local_calendar(repo, start: date, end: date):
        return repo.sessions(start - timedelta(days=32), end + timedelta(days=32))

    @staticmethod
    def _check_revision(state, expected: int, counts: dict) -> None:
        if state["revision"] != expected:
            raise PnlCommandError("台账已更新，请刷新后补齐剩余数据", 409,
                                  detail={"revision": state["revision"], "added": counts})
