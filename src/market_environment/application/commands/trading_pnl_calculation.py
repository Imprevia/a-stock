"""Explicit, replayable post-import P&L calculation."""

from collections import defaultdict
from hashlib import sha256
from datetime import date, timedelta
from time import monotonic
from uuid import uuid4

from ...domain.models.trading_pnl import EvidenceBatch, ValuationEvidence
from ..ports.trading_pnl import (
    ACTION_ESTIMATE_ISSUE, ACTION_REVIEW_REASONS, PnlActionObservation, PnlActionObservationSource, PnlCorporateActionSource,
    PnlMarketEvidenceError,
)
from ..queries.trading_pnl import LocalSessions, day_range
from .trading_pnl import PnlCommandError, save_evidence
from .trading_pnl_backfill import HISTORY_PHASE_SECONDS, MAX_VALUATIONS, TradingPnlBackfill, _missing_sessions, _new_sessions
from .trading_pnl_projection import missing_actions, rebuild, replay_start
from .trading_pnl_review_closes import HISTORICAL_REVIEW_DAYS, ReviewCloseBatch


def _result(status: str, start: date, end: date | None, revision: int, missing=()) -> dict:
    return {"status": status, "start": start.isoformat(), "end": end.isoformat() if end else None,
            "revision": revision, "missing": list(missing)}


def _issues(days, extra=()) -> list[dict]:
    missing = {(row["date"], row.get("security"), row["reason"]) for row in extra}
    for row in days:
        for issue in row["issues"]:
            if issue == ACTION_ESTIMATE_ISSUE:
                if origin := row.get("action_estimate_date"):
                    missing.add((row["date"].isoformat(), None, f"action-estimate-dependency:{origin}"))
                continue
            if row["status"] == "estimated" and issue.startswith("coverage-unconfirmed"):
                continue
            reason, _, detail = issue.partition(":")
            evidence_date, _, security = detail.rpartition(":")
            if security.endswith((".SH", ".SZ", ".BJ")):
                label = f"{reason}:{evidence_date}" if evidence_date else reason
                missing.add((row["date"].isoformat(), security, label))
            else:
                missing.add((row["date"].isoformat(), None, issue))
        blocker = row.get("blocking_holdings_date")
        if blocker and str(blocker) != row["date"].isoformat():
            for issue in row.get("blocking_holdings_issues", ()):
                reason, _, security = issue.partition(":")
                missing.add((row["date"].isoformat(), security or None, f"{reason}:{blocker}"))
    return [{"date": day, "reason": reason, **({"security": security} if security else {})}
            for day, security, reason in sorted(missing, key=lambda item: (item[0], item[1] or "", item[2]))]


class TradingPnlCalculation:
    def __init__(self, backfill: TradingPnlBackfill, *, action_fallback: PnlCorporateActionSource | None = None,
                 action_observer: PnlActionObservationSource | None = None) -> None:
        self.backfill = backfill
        self.store = backfill.store
        self.source = backfill.source
        self.queries = backfill.queries
        self.action_fallback = action_fallback
        self.action_observer = action_observer

    def status(self, batch_id: str) -> dict:
        with self.store() as repo:
            run = repo.calculation(batch_id)
            if not run or run["result"] is None:
                raise PnlCommandError("该批次尚未开始计算", 404)
            result = run["result"]
            state = repo.state()
            if result["status"] == "running" and not run["active"]:
                return _result("retry", run["start_date"], run["horizon"], state["revision"])
            if result["status"] in {"complete", "partial"} and result["revision"] != state["revision"] and result["end"]:
                end = date.fromisoformat(result["end"])
                days = self.queries.range_summary(repo, state, run["start_date"], end)
                tail = [item for item in result["missing"] if item["date"] > result["end"]]
                missing = _issues(days, tail)
                return _result("partial" if missing else "complete", run["start_date"], end, state["revision"], missing)
            return result

    def run(self, batch_id: str) -> dict:
        return self._run(batch_id, self.queries.settled_through())

    def run_scheduled(self, day: date, *, recover_history: bool = True) -> dict:
        return self._run(f"scheduled:{day.isoformat()}", day, scheduled=True, recover_history=recover_history)

    def _market_version(self, repo, day: date) -> str:
        rows = {row["as_of"]: row["data"] for row in repo.days(day, day)}
        keys = self.queries._valuation_keys(rows, include_unverified=False)
        return sha256(repo.market_price_version(day, keys).encode()).hexdigest()

    def _run(self, batch_id: str, cutoff: date, *, scheduled: bool = False, recover_history: bool = True) -> dict:
        token = uuid4().hex
        with self.store(write=True) as repo:
            state = repo.state(lock=True)
            run = repo.calculation(batch_id)
            if scheduled and cutoff > self.queries.settled_through():
                return _result("waiting-settlement", cutoff, None, state["revision"])
            if scheduled and not run:
                repo.record_calculation_batch(batch_id, cutoff)
                run = repo.calculation(batch_id)
            if not run:
                raise PnlCommandError("找不到有新增记录的入账批次", 404)
            if run["active"]:
                return run["result"]
            start = run["start_date"]
            revision = state["revision"]
            if scheduled:
                latest = run["result"] or {}
                if latest.get("status") == "complete":
                    projected = repo.days(cutoff, cutoff)
                    if (projected and projected[0]["revision"] <= latest["revision"]
                            and latest.get("market_version") == self._market_version(repo, cutoff)
                            and (not recover_history or not repo.due_review_days(cutoff, 1))
                            and not ReviewCloseBatch.load(repo, self.queries, cutoff, cutoff).eligible(cutoff)):
                        return latest
                if latest.get("status") == "skipped" and latest.get("revision") == revision:
                    return latest
                opening = state["opening_date"]
                calendar = LocalSessions(repo.sessions(cutoff - timedelta(days=32), cutoff + timedelta(days=32)))
                if calendar.closed(cutoff) or (opening and cutoff <= opening):
                    return self._finish_scheduled(repo, batch_id, cutoff, revision, "skipped")
                if opening is None:
                    return self._finish_scheduled(repo, batch_id, cutoff, revision, "partial", [
                        {"date": cutoff.isoformat(), "reason": "opening-required"},
                    ])
            if repo.other_calculation_active(batch_id):
                result = _result("retry", start, run["horizon"], revision)
                repo.finish_calculation(batch_id, result)
                return result
            if start > cutoff:
                result = _result("waiting-settlement", start, None, revision)
                repo.finish_calculation(batch_id, result)
                return result
            reviewed = {}
            if scheduled and (opening := state["opening_date"]):
                for issue in repo.recent_calculation_issues(revision, opening, cutoff):
                    if issue["security"] and issue["reason"] in ACTION_REVIEW_REASONS:
                        if (self.action_observer is not None and issue["reason"].startswith("action-observation-")
                                or (self.action_fallback is not None or self.action_observer is not None)
                                and issue["reason"] == "fuyao-action-coverage-unknown"):
                            continue
                        reviewed[date.fromisoformat(issue["date"]), issue["security"]] = issue["reason"]
            repo.claim_calculation(batch_id, token, _result("running", start, None, revision))
        try:
            return self._calculate(batch_id, token, start, cutoff, revision, reviewed, scheduled=scheduled,
                                   recover_history=recover_history)
        except PnlCommandError as exc:
            if exc.status != 409:
                raise
            with self.store(write=True) as repo:
                state = repo.state(lock=True)
                run = repo.calculation(batch_id)
                if run["token"] != token:
                    return run["result"]
                result = _result("retry", start, run["horizon"], state["revision"])
                repo.finish_calculation(batch_id, result)
                return result
        except Exception:
            if scheduled:
                with self.store(write=True) as repo:
                    state = repo.state(lock=True)
                    run = repo.calculation(batch_id)
                    if run["token"] == token:
                        repo.finish_calculation(batch_id, _result("retry", start, run["horizon"], state["revision"]))
            raise

    def _finish_scheduled(self, repo, batch_id, day, revision, status, missing=()):
        result = _result(status, day, day if status == "complete" else None, revision, missing)
        result["market_version"] = self._market_version(repo, day)
        repo.finish_calculation(batch_id, result)
        return result

    @staticmethod
    def _check(repo, batch_id: str, token: str, revision: int):
        state = repo.state(lock=True)
        run = repo.calculation(batch_id)
        if state["revision"] != revision or run["token"] != token or not run["active"]:
            raise PnlCommandError("台账或计算状态已更新，请重试", 409)
        return state

    def _calculate(self, batch_id: str, token: str, start: date, cutoff: date, revision: int,
                   reviewed: dict[tuple[date, str], str], *, scheduled: bool,
                   recover_history: bool) -> dict:
        with self.store() as repo:
            opening = repo.state()["opening_date"]
            evidence_start = replay_start(repo, start)
            if opening is None or evidence_start is None:
                raise PnlCommandError("请先确认期初", 409)
            if retry_from := repo.retryable_evidence_start(evidence_start):
                evidence_start = max(opening + timedelta(days=1), replay_start(repo, retry_from) or retry_from)
            local = self.backfill._local_calendar(repo, evidence_start, cutoff)
            historical = (repo.due_review_days(cutoff, HISTORICAL_REVIEW_DAYS + 1)
                          if scheduled and recover_history else ())
            needs_calendar = [
                day for day in historical if opening < day < evidence_start
                and _missing_sessions(self.backfill._local_calendar(repo, day, day), day, day, opening)
            ]
        calendar_error = "fuyao-calendar-coverage"
        remote = ()
        if needs_calendar or _missing_sessions(local, evidence_start, cutoff, opening):
            try:
                remote = self.source.trading_days()
            except PnlMarketEvidenceError as exc:
                calendar_error = exc.reason
        with self.store(write=True) as repo:
            state = self._check(repo, batch_id, token, revision)
            if remote:
                sessions_by_day = {value.date: value for value in _new_sessions(local, remote, evidence_start, cutoff, opening)}
                for day in needs_calendar:
                    for value in _new_sessions(self.backfill._local_calendar(repo, day, day), remote, day, day, opening):
                        sessions_by_day.setdefault(value.date, value)
                sessions = sorted(sessions_by_day.values(), key=lambda value: value.date)
                for offset in range(0, len(sessions), 366):
                    batch = EvidenceBatch(sessions=sessions[offset:offset + 366])
                    revision = save_evidence(repo, batch, revision, "fuyao-calendar")
            local = self.backfill._local_calendar(repo, evidence_start, cutoff)
            calendar = LocalSessions(local)
            end = max((day for day in local if start <= day <= cutoff and calendar.resolution(day).sufficient
                       and local[day].is_session), default=None)
            unverified = [{"date": day.isoformat(), "reason": calendar_error}
                          for day in day_range(evidence_start, cutoff)
                          if not calendar.closed(day) and not calendar.resolution(day).sufficient]
            if end is None:
                if scheduled:
                    return self._finish_scheduled(repo, batch_id, cutoff, revision,
                                                  "skipped" if calendar.closed(cutoff) else "partial", unverified)
                result = _result("partial" if unverified else "waiting-settlement", start, None, revision, unverified)
                repo.finish_calculation(batch_id, result)
                return result
            current = repo.calculation(batch_id)["horizon"]
            if current is None or end > current:
                repo.set_calculation_horizon(batch_id, end)
                revision += 1
                rebuild(repo, evidence_start, revision)
                repo.set_revision(revision)
            start_state = _result("running", start, end, revision)
            repo.claim_calculation(batch_id, token, start_state)
            action_dates = defaultdict(list)
            review_issues = []
            for day, security in sorted(missing_actions(repo, evidence_start, end)):
                if reason := reviewed.get((day, security)):
                    review_issues.append({"date": day.isoformat(), "security": security, "reason": reason})
                else:
                    action_dates[security].append(day)
            cached = {
                security: {day: repo.action_issue(day, security) for day in dates}
                for security, dates in action_dates.items()
                if repo.cached_action_window(security, dates[0], dates[-1])
            }
            missing_prices = self._missing_prices(repo, evidence_start, end, scheduled=scheduled)
            review_days = tuple(day for day in historical if opening < day < start)[:HISTORICAL_REVIEW_DAYS]
            review = ReviewCloseBatch.load(repo, self.queries, start, end, review_days)
            comparison_keys = review.eligible(cutoff)
            older_keys = {key for key in comparison_keys if min(review.references[key]) < start}
        price_deadline = monotonic() + HISTORY_PHASE_SECONDS
        fetched, price_failures = self.backfill._fetch_prices(
            missing_prices | comparison_keys, deadline=price_deadline, priority=end,
            valuation_keys=missing_prices, historical_keys=older_keys,
        )
        pending = [value for value in fetched if (value.date, value.security) in missing_prices]
        if pending or review.days:
            with self.store(write=True) as repo:
                self._check(repo, batch_id, token, revision)
                if pending:
                    revision = save_evidence(repo, EvidenceBatch(valuations=pending), revision, "fuyao-closes")
                    repo.claim_calculation(batch_id, token, _result("running", start, end, revision))
                ReviewCloseBatch.load(repo, self.queries, start, end, review_days).save(
                    repo, attempted=comparison_keys, values=fetched, failures=price_failures, through=cutoff,
                )
        actions, verified, action_failures = self._fetch_actions(action_dates, cached, scheduled=scheduled)
        observations = {}
        if scheduled and self.action_observer is not None:
            eligible = {(date.fromisoformat(item["date"]), item["security"]) for item in action_failures
                        if item["reason"] in {"fuyao-action-coverage-unknown", "fallback-action-coverage-unknown"}}
            received = self.action_observer.observe(eligible)
            observations = {key: received.get(key, PnlActionObservation("action-observation-unavailable"))
                            for key in eligible}
            action_failures = [item for item in action_failures
                               if (date.fromisoformat(item["date"]), item["security"]) not in observations]
        with self.store(write=True) as repo:
            self._check(repo, batch_id, token, revision)
            existing = repo.action_observations(evidence_start, end) if (
                actions or scheduled and self.action_observer is not None
            ) else {}
            changed_observations = set()
            for window in actions:
                repo.save_action_events(window)
                affected = window.conflicts | {event.date for event in window.events}
                changed_observations.update(
                    day for day in affected if existing.get((day, window.security)) == ACTION_ESTIMATE_ISSUE
                )
            if scheduled and self.action_observer is not None:
                for item in action_failures:
                    key = date.fromisoformat(item["date"]), item["security"]
                    if key in existing:
                        observations[key] = PnlActionObservation("action-observation-unavailable")
                for (day, security), observation in observations.items():
                    if reason := repo.action_issue(day, security):
                        observation = PnlActionObservation(reason)
                    if repo.save_action_observation(day, security, observation):
                        changed_observations.add(day)
                    action_failures.append({"date": day.isoformat(), "security": security, "reason": observation.reason})
            if changed_observations:
                revision += 1
                rebuild(repo, min(changed_observations), revision)
                repo.set_revision(revision)
            confirmations = []
            for value in verified:
                if reason := repo.action_issue(value.date, value.security):
                    action_failures.append({"date": value.date.isoformat(), "security": value.security, "reason": reason})
                else:
                    confirmations.append(value)
            for offset in range(0, len(confirmations), MAX_VALUATIONS):
                batch = EvidenceBatch(valuations=confirmations[offset:offset + MAX_VALUATIONS])
                revision = save_evidence(repo, batch, revision, "verified-action-coverage")
            if confirmations or changed_observations:
                repo.claim_calculation(batch_id, token, _result("running", start, end, revision))
            new_prices = self._missing_prices(repo, evidence_start, end, scheduled=scheduled) - missing_prices
            review = ReviewCloseBatch.load(repo, self.queries, start, end, review_days)
            new_comparison = review.eligible(cutoff) - comparison_keys
        extra, failures = self.backfill._fetch_prices(
            (new_prices | new_comparison) - missing_prices - comparison_keys, deadline=price_deadline,
            limit=MAX_VALUATIONS - len(fetched), priority=end, valuation_keys=new_prices,
        )
        price_failures.update(failures)
        new_valuations = [value for value in (*fetched, *extra) if (value.date, value.security) in new_prices]
        with self.store(write=True) as repo:
            state = self._check(repo, batch_id, token, revision)
            if new_valuations:
                revision = save_evidence(repo, EvidenceBatch(valuations=new_valuations), revision, "fuyao-closes")
                state = repo.state()
            ReviewCloseBatch.load(repo, self.queries, start, end, review_days).save(
                repo, attempted=new_comparison, values=[*fetched, *extra], failures=price_failures, through=cutoff,
            )
            days = self.queries.range_summary(repo, state, start, end)
            remaining_prices = self._missing_prices(repo, evidence_start, end, scheduled=scheduled)
            missing = _issues(days, [*unverified, *review_issues, *action_failures, *(
                {"date": day.isoformat(), "security": security,
                 "reason": price_failures.get((day, security), "fuyao-close-missing")}
                for day, security in remaining_prices
            )])
            result = _result("partial" if missing else "complete", start, end, revision, missing)
            result["evidence_start"] = evidence_start.isoformat()
            if scheduled:
                result["market_version"] = self._market_version(repo, cutoff)
            repo.finish_calculation(batch_id, result)
            return result

    def _missing_prices(self, repo, start: date, end: date, *, scheduled: bool):
        missing = self.queries.missing_prices(repo, start, end, include_unverified=False)
        if scheduled:
            # The target session is verified even when its closing holdings are blocked.
            missing.update(self.queries.missing_prices(repo, end, end))
        return missing

    def _fetch_actions(self, dates_by_security, cached, *, scheduled: bool):
        actions = []
        missing = []
        verified = []
        deadline = monotonic() + HISTORY_PHASE_SECONDS
        for security, dates in dates_by_security.items():
            if security in cached:
                reasons = {day: cached[security][day] or "fuyao-action-coverage-unknown" for day in dates}
            else:
                window = None
                reason = "fuyao-actions-batch-limit"
                if monotonic() < deadline:
                    try:
                        window = self.source.corporate_actions(security, dates[0], dates[-1])
                    except PnlMarketEvidenceError as exc:
                        reason = exc.reason
                if window is not None:
                    actions.append(window)
                reasons = {day: window.missing_reason(day) if window else reason for day in dates}
            if scheduled and self.action_fallback is not None:
                unknown = [day for day in dates if reasons[day] == "fuyao-action-coverage-unknown"]
                if unknown:
                    confirmations, outcomes = self._verify_action_coverage(security, unknown, deadline)
                    verified.extend(confirmations)
                    reasons.update(outcomes)
            missing.extend({"date": day.isoformat(), "security": security, "reason": reason}
                           for day, reason in reasons.items() if reason is not None)
        return actions, verified, missing

    def _verify_action_coverage(self, security, dates, deadline):
        if monotonic() >= deadline:
            return [], dict.fromkeys(dates, "fuyao-actions-batch-limit")
        try:
            window = self.action_fallback.corporate_actions(security, dates[0], dates[-1])
        except PnlMarketEvidenceError as exc:
            return [], dict.fromkeys(dates, exc.reason)
        if ((window.security, window.start, window.end) != (security, dates[0], dates[-1])
                or not 1 <= len(window.source.strip()) <= 120):
            return [], dict.fromkeys(dates, "fallback-invalid-actions")
        evidence = []
        outcomes = {}
        for day in dates:
            reason = window.missing_reason(day)
            if reason == "fuyao-action-coverage-unknown" and day in window.verified_no_event:
                evidence.append(ValuationEvidence(date=day, actual_date=day, security=security,
                                                  actions_confirmed=True, source=window.source))
                outcomes[day] = None
            else:
                outcomes[day] = reason.replace("fuyao-", "fallback-", 1)
        return evidence, outcomes
