"""Provider-free month and date queries for the personal ledger."""

from __future__ import annotations

from bisect import bisect_left
from calendar import monthrange
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cache
from typing import Mapping

from ...domain.analysis.trading_pnl import ZERO, money, security_pnl, value_positions
from ...trading_sessions import TradingDayResolver, validate_actual_session_date
from ..ports.trading_pnl import (
    ACTION_ESTIMATE_ISSUE, ACTION_RETRY_REASONS, ACTION_REVIEW_REASONS, RETRYABLE_PNL_REASONS,
    Row, TradingPnlRepository, TradingPnlStore,
)


ACTION_DIAGNOSTICS = ACTION_REVIEW_REASONS | ACTION_RETRY_REASONS
SAME_DAY_ACTION_RETRY_REASONS = ACTION_RETRY_REASONS - {ACTION_ESTIMATE_ISSUE}
SAME_DAY_RETRY_CUTOFF = time(17)


class LocalSessions:
    def __init__(self, sessions: Mapping) -> None:
        self.sessions = sessions

    def get_trading_session(self, as_of: date):
        return self.sessions.get(as_of)

    def resolution(self, as_of: date, *, require_previous: bool = True):
        return TradingDayResolver(self).resolve(as_of, require_previous=require_previous)

    def closed(self, as_of: date) -> bool:
        if as_of.weekday() >= 5:
            return True
        known = self.sessions.get(as_of)
        if known is not None:
            return not known.is_session and validate_actual_session_date(as_of, known.actual_as_of).valid
        return any(
            session.previous_as_of is not None and session.previous_as_of < as_of < day
            and self.resolution(day).sufficient
            for day, session in self.sessions.items()
        )


def day_range(start: date, end: date):
    for step in range((end - start).days + 1):
        yield start + timedelta(days=step)


def review_securities(projection: dict, fills: set[str]) -> set[str]:
    return set(projection.get("opening") or {}) | set(projection.get("closing") or {}) | fills


@dataclass(frozen=True)
class ReviewCloseCoverage:
    securities: Mapping[date, set[str]]
    previous: Mapping[date, date]

    def reference_dates(self) -> dict[tuple[date, str], set[date]]:
        references: dict[tuple[date, str], set[date]] = {}
        for day, securities in self.securities.items():
            if day in self.previous:
                for security in securities:
                    for price_date in (day, self.previous[day]):
                        references.setdefault((price_date, security), set()).add(day)
        return references


def review_close_coverage(
    repo: TradingPnlRepository, start: date, end: date, *, calendar: LocalSessions | None = None,
    rows: Mapping[date, dict] | None = None,
) -> ReviewCloseCoverage:
    if start > end:
        return ReviewCloseCoverage({}, {})
    if calendar is None:
        calendar = LocalSessions(repo.sessions(start - timedelta(days=32), end + timedelta(days=32)))
    if rows is None:
        rows = {row["as_of"]: row["data"] for row in repo.days(start, end)}
    fills = repo.filled_securities(start, end)
    candidates = {
        day: review_securities(rows.get(day, {}), fills.get(day, set()))
        for day in day_range(start, end)
        if not calendar.closed(day) and (
            day in fills or day in rows or calendar.resolution(day, require_previous=False).sufficient
        )
    }
    previous = {day: resolution.previous_as_of for day in candidates
                if (resolution := calendar.resolution(day)).sufficient}
    return ReviewCloseCoverage(candidates, previous)


def review_note(row: Mapping | None) -> dict:
    return {"text": row["text"], "revision": row["revision"]} if row is not None else {"text": "", "revision": 0}


def _review_name_labels(rows: Iterable[Row]) -> dict[tuple[date, str], set[str]]:
    names: dict[tuple[date, str], set[str]] = {}
    for row in rows:
        security = row["security"]
        name = row["name"].strip()
        if name and name.upper() not in (security, security.partition(".")[0]):
            names.setdefault((row["as_of"], security), set()).add(name)
    return names


def _review_historical_names(
    rows: Iterable[Row], keys: set[tuple[date, str]],
) -> dict[tuple[date, str], tuple[date, str]]:
    labels = _review_name_labels(rows)
    dates_by_security: dict[str, list[date]] = {}
    for as_of, security in sorted(labels):
        dates_by_security.setdefault(security, []).append(as_of)

    names = {}
    for as_of, security in keys:
        history = dates_by_security.get(security, [])
        previous = bisect_left(history, as_of)
        if previous:
            name_date = history[previous - 1]
            candidates = labels[name_date, security]
            if len(candidates) == 1:
                names[as_of, security] = (name_date, next(iter(candidates)))
    return names


class TradingPnlQueries:
    def __init__(self, store: TradingPnlStore, today: Callable[[], date],
                 settled_through: Callable[[], date] | None = None, *,
                 market_now: Callable[[], datetime] | None = None) -> None:
        self.store = store
        self.today = today
        self.settled_through = settled_through or today
        self.market_now = market_now

    def _same_day_retry(self, repo: TradingPnlRepository, daily: dict) -> dict:
        if self.market_now is None or daily["status"] != "insufficient":
            return {}
        day = daily["date"]
        current = self.market_now()
        if day > current.date():
            return {}
        issues = {tuple(issue.split(":", 1)) for issue in daily["issues"]}
        unresolved = {item[1] for item in issues if len(item) == 2 and item[0] == "missing-actions"}
        if not unresolved:
            return {}
        run = repo.calculation(f"scheduled:{day.isoformat()}")
        result = run["result"] if run else None
        if not result or result["status"] != "partial":
            return {}
        reasons = {
            (item["reason"], item.get("security")) for item in result["missing"]
            if item["date"] == day.isoformat()
        } | {item for item in issues if len(item) == 2}
        blocked = {security for reason, security in reasons if reason in ACTION_REVIEW_REASONS}
        retryable = {security for reason, security in reasons if reason in SAME_DAY_ACTION_RETRY_REASONS}
        if not (unresolved & retryable) - blocked:
            return {}
        return {"same_day_retry": "awaiting-evidence"
                if day == current.date() and current.time() < SAME_DAY_RETRY_CUTOFF else "window-closed"}

    def trades(self, start: date, end: date, before: tuple[date, int] | None, limit: int) -> dict:
        with self.store() as repo:
            rows = repo.trade_page(start, end, limit + 1, before)
            page = rows[:limit]
            return {
                "trades": [{**row["data"], "id": row["id"]} for row in page],
                "next_before": {"date": page[-1]["trade_date"], "id": page[-1]["id"]} if len(rows) > limit else None,
            }

    def batch_coverage(self, batch_id: str) -> dict | None:
        with self.store() as repo:
            affected = sorted(repo.batch_trade_dates(batch_id))
            if not affected:
                return None
            coverage = repo.coverage(affected[0], affected[-1])
            return {"revision": repo.state()["revision"], "pending_dates": [day for day in affected if day not in coverage]}

    def details(self, start: date, end: date) -> dict:
        with self.store() as repo:
            state = repo.state()
            cutoff = min(end, self.today(), self.settled_through())
            if state["opening_date"] is None or state["opening_date"] >= cutoff:
                return {"days": []}
            start = max(start, state["opening_date"] + timedelta(days=1))
            if start > cutoff:
                return {"days": []}
            calendar = LocalSessions(repo.sessions(start - timedelta(days=32), cutoff + timedelta(days=32)))
            rows = {row["as_of"]: row["data"] for row in repo.days(start, cutoff)}
            prices = self._prices(repo, rows, start, cutoff)
            estimate_range = (repo.calculation_start(), repo.calculation_horizon())
            action_issue = self._action_issue_lookup(repo)
            coverage = review_close_coverage(repo, start, cutoff, calendar=calendar, rows=rows)
            candidates, previous_dates = coverage.securities, coverage.previous
            original, diagnostics = self.review_closes(repo, set(coverage.reference_dates()))
            actions = repo.valuations(start, cutoff) if candidates else {}
            notes = repo.review_notes(start, cutoff) if candidates else {}
            name_keys = {(day, security) for day, securities in candidates.items() for security in securities}
            names = _review_name_labels(repo.screenshot_security_names(name_keys))
            missing_name_keys = name_keys - names.keys()
            if missing_name_keys:
                names.update(_review_name_labels(repo.trade_security_names(missing_name_keys)))
                missing_name_keys -= names.keys()
            historical_names = {}
            if missing_name_keys:
                historical_names = _review_historical_names(
                    repo.historical_trade_security_names(missing_name_keys), missing_name_keys,
                )
            result = []
            for day, securities in reversed(candidates.items()):
                daily = self._value(day, state, calendar, rows.get(day), prices, estimate_range, action_issue)
                total = daily["pnl"] if daily["status"] == "ok" else daily["estimated_pnl"]
                if not securities and daily["status"] != "insufficient":
                    continue
                amounts = security_pnl(day, daily["previous_date"], rows[day], prices, total) if total is not None else {}
                entries = []
                for security in sorted(securities):
                    previous = previous_dates.get(day)
                    before = original.get((previous, security))
                    current = original.get((day, security))
                    change = money((current["close"] / before["close"] - 1) * 100) if before and current else None
                    if previous is None:
                        change_issues = [{"side": "calendar", "date": day, "reason": "calendar-unverified"}]
                    else:
                        change_issues = [
                            {"side": side, "date": price_date, **diagnostics[price_date, security]}
                            for side, price_date in (("previous", previous), ("current", day))
                            if (price_date, security) not in original
                        ]
                    action = actions.get((day, security))
                    labels = names.get((day, security), set())
                    historical_date, historical_name = historical_names.get((day, security), (None, None))
                    entries.append({
                        "security": security, "name": next(iter(labels)) if len(labels) == 1 else historical_name,
                        "historical_name_date": historical_date,
                        "pnl": amounts.get(security), "change_pct": change, "change_issues": change_issues,
                        "has_action": bool(action and action.actions_confirmed and (action.share_delta or action.cash_adjustment)),
                        "note": review_note(notes.get((day, security))),
                    })
                result.append({
                    "date": day, "status": daily["status"], "issues": daily["issues"],
                    "action_estimate_date": daily["action_estimate_date"],
                    "blocking_holdings_date": daily["blocking_holdings_date"],
                    "blocking_holdings_issues": daily["blocking_holdings_issues"], "securities": entries,
                    **self._same_day_retry(repo, daily),
                })
            return {"days": result}

    @classmethod
    def review_closes(cls, repo: TradingPnlRepository, keys: set[tuple[date, str]]) -> tuple[dict, dict]:
        if not keys:
            return {}, {}
        start, end = min(day for day, _ in keys), max(day for day, _ in keys)
        valuations = repo.valuations(start, end)
        original = cls._prices(repo, {}, start, end, keys=keys, original_only=True, valuations=valuations)
        diagnostics = {}
        missing = keys - original.keys()
        stored = repo.review_prices(missing)
        for key in missing:
            record = stored.get(key)
            if record is not None and record["close"] is not None:
                original[key] = {"close": record["close"], "source": record["source"], "price_kind": "original-close"}
            elif (value := valuations.get(key)) is not None and value.price_kind == "suspended-valuation":
                diagnostics[key] = {"reason": "suspended-no-close", "retry_on": None}
            else:
                diagnostics[key] = {"reason": record["reason"] if record else "close-missing",
                                    "retry_on": record["retry_on"] if record else None}
        return original, diagnostics

    def month(self, year: int, month: int) -> dict:
        start = date(year, month, 1)
        end = start.replace(day=monthrange(year, month)[1])
        with self.store() as repo:
            state = repo.state()
            days = self.range_summary(repo, state, start, end, include_diagnostics=True)
            filled_dates = repo.filled_trade_dates(start, end)
            for day in days:
                day["has_recorded_fills"] = day["date"] in filled_dates
            settled_through = self.settled_through()
            summary = self.account_summary(repo, state, min(self.today(), settled_through))
            first_blocked = next((day for day in days if day["status"] == "insufficient" and day["blocking_holdings_date"]), None)
            recovery = None
            if first_blocked:
                blocker = first_blocked["blocking_holdings_date"]
                affected = sum(day["status"] == "insufficient" and day["blocking_holdings_date"] == blocker for day in days)
                recovery = self._recovery(repo, state["revision"], blocker,
                                          first_blocked["blocking_holdings_issues"], affected)
            return {"month": start.strftime("%Y-%m"), "days": days, "revision": state["revision"],
                    "opening_date": state["opening_date"], "opening_positions": state["opening_positions"],
                    "settled_through": settled_through, "account_summary": summary, "holdings_recovery": recovery}

    def account_summary(self, repo: TradingPnlRepository, state, cutoff: date) -> dict:
        opening = state["opening_date"]
        if opening is None or opening > cutoff:
            missing = self._account_metric(None, ["opening-required"])
            return {"as_of": None, "latest_verified": False, "opening_cash": None, "net_funding": None,
                    "effective_net_funding": None, "net_funding_confirmed_as_of": None,
                    "total_assets": missing, "market_value": missing, "total_pnl": missing}

        calendar = LocalSessions(repo.sessions(opening, cutoff + timedelta(days=32)))
        target = max((day for day, session in calendar.sessions.items()
                      if opening < day <= cutoff and session.is_session
                      and calendar.resolution(day, require_previous=False).sufficient), default=opening)
        latest_verified = all(calendar.closed(day) for day in day_range(target + timedelta(days=1), cutoff))
        positions = state["opening_positions"]
        rows = {row["as_of"]: row["data"] for row in repo.days(opening + timedelta(days=1), target)} if target > opening else {}
        target_row = rows.get(target) or {}
        closing = positions if target == opening else target_row.get("closing")
        endpoints = {opening: {"opening": {}, "closing": positions, "previous_date": None},
                     target: {"opening": {}, "closing": closing, "previous_date": None}}
        prices = self._prices(repo, endpoints, opening, target)
        initial, _, initial_issues = value_positions(opening, positions, prices)
        market_value, _, holding_issues = value_positions(target, closing, prices) if closing is not None else (
            None, [], target_row.get("issues") or ["prior-holdings-unconfirmed"])
        estimate_start, estimate_end = repo.calculation_start(), repo.calculation_horizon()
        coverage_gap = target_row.get("coverage_gap_date")
        within_estimate_range = (estimate_start is not None and estimate_end is not None
                                 and estimate_start <= target <= estimate_end)
        estimated = coverage_gap is not None and within_estimate_range
        if coverage_gap is not None and not estimated:
            market_value = None
            holding_issues = [*holding_issues, "coverage-unconfirmed"]
        estimate_issues = ["coverage-unconfirmed"] if estimated else []
        if target_row.get("action_estimate_date"):
            if within_estimate_range:
                estimate_issues.append(ACTION_ESTIMATE_ISSUE)
            else:
                market_value = None
                holding_issues.append(ACTION_ESTIMATE_ISSUE)

        cash_change, flow_issues = self._account_cash_change(calendar, rows, opening, target, estimate_issues)
        funding = repo.funding(opening, target)
        opening_cash = funding.get(opening)
        net_funding = ZERO if target == opening else funding.get(target)
        funding_date = None
        effective_net_funding = ZERO
        if target > opening:
            if net_funding is not None:
                funding_date, effective_net_funding = target, net_funding
            elif (previous_funding := repo.latest_net_funding(opening, target)) is not None:
                funding_date, effective_net_funding = previous_funding
        asset_issues = [*holding_issues, *flow_issues]
        if opening_cash is None:
            asset_issues.append("opening-cash-missing")
        assets = (None if asset_issues or market_value is None or opening_cash is None
                  else market_value + cash_change + opening_cash + effective_net_funding)
        pnl_issues = [*holding_issues, *flow_issues, *initial_issues]
        pnl = None if pnl_issues or market_value is None or initial is None else market_value - initial + cash_change
        action_issue = self._action_issue_lookup(repo)
        blocker = self._holdings_gap(target_row, action_issue)
        if blocker is None and closing is None:
            for day, row in rows.items():
                issues = [issue for issue in row["issues"] if issue.partition(":")[0] in (
                    "missing-actions", "negative-position", "order-conflict", "calendar-missing",
                )]
                if issues:
                    blocker = {"date": day, "issues": self._describe_issues(day, issues, action_issue)}
                    break
        if blocker is None:
            close_issues = [issue for issue in holding_issues if issue.startswith("missing-close:")]
            if close_issues:
                blocker = {"date": target, "issues": close_issues}
        recovery = None
        if blocker:
            blocked_date = blocker["date"]
            affected = sum(row.get("blocking_holdings_date") == blocked_date.isoformat()
                           and not calendar.closed(day) for day, row in rows.items())
            recovery = self._recovery(repo, state["revision"], blocked_date, blocker["issues"], affected or 1)
        return {
            "as_of": target, "latest_verified": latest_verified,
            "opening_cash": money(opening_cash) if opening_cash is not None else None,
            "net_funding": money(net_funding) if net_funding is not None else None,
            "effective_net_funding": money(effective_net_funding),
            "net_funding_confirmed_as_of": funding_date,
            "total_assets": self._account_metric(assets, asset_issues, estimate_issues),
            "market_value": self._account_metric(market_value, holding_issues, estimate_issues),
            "total_pnl": self._account_metric(pnl, pnl_issues, estimate_issues),
            "holdings_gap": blocker,
            "holdings_recovery": recovery,
            "coverage_gap_date": coverage_gap,
        }

    @staticmethod
    def _action_issue_lookup(repo):
        @cache
        def diagnostics(day):
            by_security = {}
            for row in repo.scheduled_calculation_issues(day):
                if row["reason"] in ACTION_DIAGNOSTICS:
                    by_security.setdefault(row["security"], row["reason"])
            return by_security

        @cache
        def lookup(day, security):
            return repo.action_issue(day, security) or diagnostics(day).get(security)

        return lookup

    @staticmethod
    def _recovery(repo, revision: int, day: date, issues: list[str], affected: int) -> dict:
        recorded = repo.recent_calculation_issues(revision, day, day)
        actions = {security: kind for kind, _, security in (issue.partition(":") for issue in issues)
                   if kind in ACTION_DIAGNOSTICS and f"missing-actions:{security}" in issues}
        fixes = []
        for issue in issues:
            kind, _, security = issue.partition(":")
            if kind in ACTION_DIAGNOSTICS and security in actions:
                continue
            if kind == "missing-actions" and security in actions:
                reason = actions[security]
                fixes.append({"issue": f"{reason}:{security}", "kind": "retry" if reason in ACTION_RETRY_REASONS else "review"})
                continue
            relevant = {
                "missing-actions": "fuyao-actions-", "missing-close": "fuyao-history-", "calendar-missing": "fuyao-calendar-",
            }.get(kind)
            alternatives = (row["reason"] for row in recorded
                            if (row["security"] or "") == security.split(":")[-1])
            retry = next((reason for reason in alternatives if relevant and reason in RETRYABLE_PNL_REASONS
                          and (reason.startswith(relevant) or kind == "missing-close" and reason == "fuyao-batch-limit")), None)
            fixes.append({"issue": f"{retry}:{security}".rstrip(":") if retry else issue,
                          "kind": "retry" if retry else "review"})
        return {"date": day, "affected_days": affected, "fixes": fixes}

    @staticmethod
    def _account_cash_change(calendar, rows, opening, target, estimate_issues) -> tuple[Decimal, list[str]]:
        change = ZERO
        issues = []
        previous = opening
        for day, row in sorted(rows.items()):
            resolution = calendar.resolution(day)
            if not resolution.sufficient or resolution.previous_as_of != previous:
                issues.append("calendar-missing")
            issues.extend(issue for issue in row["issues"] if issue.partition(":")[0] not in estimate_issues)
            if row["closing"] is None:
                issues.append("prior-holdings-unconfirmed")
            change += Decimal(row["sell_proceeds"]) - Decimal(row["buy_cost"]) + Decimal(row["cash_adjustment"])
            previous = day
        if previous != target or any(
            opening < day <= target and session.is_session and day not in rows
            for day, session in calendar.sessions.items()
        ):
            issues.append("calendar-missing")
        return change, issues

    @staticmethod
    def _account_metric(value: Decimal | None, issues, estimate_issues=()) -> dict:
        if value is None or issues:
            return {"amount": None, "status": "insufficient", "issues": list(dict.fromkeys(issues))}
        return {"amount": money(value), "status": "estimated" if estimate_issues else "ok",
                "issues": list(estimate_issues)}

    def range_summary(self, repo: TradingPnlRepository, state, start: date, end: date, *,
                      projections: Mapping[date, dict] | None = None, include_diagnostics: bool = False) -> list[dict]:
        calendar = LocalSessions(repo.sessions(start - timedelta(days=32), end + timedelta(days=32)))
        if projections is None:
            rows = {row["as_of"]: row["data"] for row in repo.days(start, end)}
            estimate_range = (repo.calculation_start(), repo.calculation_horizon())
        else:
            rows = {day: row for day, row in projections.items() if start <= day <= end}
            estimate_range = (start, end)
        prices = self._prices(repo, rows, start, end)
        action_issue = self._action_issue_lookup(repo) if include_diagnostics else cache(repo.action_issue)
        keys = ("date", "status", "pnl", "estimated_pnl", "issues", "blocking_coverage_date",
                "blocking_holdings_date", "blocking_holdings_issues", "action_estimate_date")
        days = []
        for day in day_range(start, end):
            result = self._value(day, state, calendar, rows.get(day), prices, estimate_range, action_issue)
            summary = {key: result[key] for key in keys}
            if include_diagnostics:
                summary.update(self._same_day_retry(repo, result))
            days.append(summary)
        return days

    def day(self, day: date, after: int = 0, limit: int = 50) -> dict:
        with self.store() as repo:
            state = repo.state()
            calendar = LocalSessions(repo.sessions(day - timedelta(days=32), day + timedelta(days=32)))
            rows = {row["as_of"]: row["data"] for row in repo.days(day, day)}
            candidates = self._valuation_securities(rows[day]) if day in rows else set()
            keys = self._valuation_keys(rows) | {(day, security) for security in candidates}
            prices = self._prices(repo, rows, day, day, keys=keys)
            estimate_range = (repo.calculation_start(), repo.calculation_horizon())
            action_issue = self._action_issue_lookup(repo)
            result = self._value(day, state, calendar, rows.get(day), prices, estimate_range, action_issue)
            if result["components"] is not None:
                displayed = {position["security"] for position in result["closing"]}
                result["available_closes"] = [
                    {"security": security, "close": format(prices[day, security]["close"], "f"),
                     "source": prices[day, security]["source"]}
                    for security in sorted(candidates - displayed) if (day, security) in prices
                ]
            if result["blocking_coverage_date"] is None and "prior-holdings-unconfirmed" in result["issues"]:
                result["blocking_coverage_date"] = repo.first_coverage_gap(day)
            records = repo.trades(day, day, limit=limit + 1, after=after)
            result["trades"] = [
                {**row["data"], "id": row["id"], "revision": row["revision"],
                 "source": {"image_hash": row["digest"], "row_number": row["row_number"]}}
                for row in records[:limit]
            ]
            result["next_after"] = records[limit - 1]["id"] if len(records) > limit else None
            result["has_recorded_fills"] = day in repo.filled_trade_dates(day, day)
            return {**result, **self._same_day_retry(repo, result),
                    "revision": state["revision"], "coverage": repo.coverage(day, day).get(day)}

    def _value(self, day, state, calendar, row, prices, estimate_range=(None, None), action_issue=None) -> dict:
        result = {"date": day, "status": "insufficient", "pnl": None, "estimated_pnl": None,
                  "issues": [], "opening": [], "closing": [], "available_closes": [],
                  "blocking_coverage_date": None, "blocking_holdings_date": None, "blocking_holdings_issues": [],
                  "previous_date": None, "components": None, "executions": [], "actions": [],
                  "action_estimate_date": None}
        opening_date = state["opening_date"]
        first, horizon = estimate_range
        if calendar.closed(day):
            return {**result, "status": "closed"}
        if day > min(self.today(), self.settled_through()):
            return {**result, "status": "future"}
        if not opening_date:
            return {**result, "status": "setup", "issues": ["opening-required"]}
        if day <= opening_date:
            return {**result, "status": "before-start"}
        resolved = calendar.resolution(day)
        if row is None:
            issue = "coverage-unconfirmed" if resolved.sufficient else "calendar-missing"
            return {**result, "issues": [issue]}
        issues = list(row["issues"])
        coverage_gap = date.fromisoformat(row["coverage_gap_date"]) if row.get("coverage_gap_date") else None
        can_estimate = first is not None and horizon is not None and first <= day <= horizon
        action_estimate_date = row.get("action_estimate_date")
        result["action_estimate_date"] = action_estimate_date
        if coverage_gap is not None:
            if can_estimate or coverage_gap < day:
                result["blocking_coverage_date"] = coverage_gap
            if can_estimate and "coverage-unconfirmed" not in issues:
                issues.append("coverage-unconfirmed")
            if not can_estimate and coverage_gap < day and "prior-holdings-unconfirmed" not in issues:
                issues.append("prior-holdings-unconfirmed")
        if blocker := self._holdings_gap(row, action_issue):
            result["blocking_holdings_date"] = blocker["date"]
            result["blocking_holdings_issues"] = blocker["issues"]
        issues = self._describe_issues(day, issues, action_issue)
        previous_date = date.fromisoformat(row["previous_date"]) if row["previous_date"] else None
        if (not resolved.sufficient or previous_date != resolved.previous_as_of) and "calendar-missing" not in issues:
            issues.append("calendar-missing")
        before = None
        after = None
        usable_opening = can_estimate or coverage_gap is None or coverage_gap == day
        usable_closing = can_estimate or coverage_gap is None
        if usable_opening and row["opening"] is not None and previous_date is not None:
            before, result["opening"], problems = value_positions(previous_date, row["opening"], prices)
            issues.extend(problems)
        if usable_closing and row["closing"] is not None:
            after, result["closing"], problems = value_positions(day, row["closing"], prices)
            issues.extend(problems)
        result.update(previous_date=previous_date, executions=row["executions"], actions=row["actions"], issues=issues)
        result["components"] = {
            "opening_value": money(before) if before is not None else None,
            "closing_value": money(after) if after is not None else None,
            "buy_cost": row["buy_cost"], "sell_proceeds": row["sell_proceeds"],
            "commission": row["commission"], "other_fees": row["other_fees"], "cash_adjustment": row["cash_adjustment"],
            "unallocated_fees": row.get("unallocated_fees", "0.00"),
        }
        if before is not None and after is not None:
            pnl = money(after - before + Decimal(row["sell_proceeds"]) - Decimal(row["buy_cost"]) + Decimal(row["cash_adjustment"]))
            if not issues and coverage_gap is None and action_estimate_date is None:
                result.update(status="ok", pnl=pnl)
            elif (can_estimate and (coverage_gap is not None or action_estimate_date is not None)
                  and all(issue.partition(":")[0] in {"coverage-unconfirmed", ACTION_ESTIMATE_ISSUE} for issue in issues)):
                result.update(status="estimated", estimated_pnl=pnl)
        return result

    @staticmethod
    def _holdings_gap(row: dict, action_issue: Callable[[date, str], str | None] | None) -> dict | None:
        if value := row.get("blocking_holdings_date"):
            blocking_day = date.fromisoformat(value)
            return {"date": blocking_day,
                    "issues": TradingPnlQueries._describe_issues(blocking_day, row["blocking_holdings_issues"], action_issue)}
        return None

    @staticmethod
    def _describe_issues(day: date, issues: list[str], action_issue: Callable[[date, str], str | None] | None) -> list[str]:
        described = list(issues)
        for issue in issues:
            kind, _, security = issue.partition(":")
            if (kind == "missing-actions" and action_issue is not None
                    and not any(value.endswith(f":{security}") and value.startswith("action-observation-") for value in issues)
                    and (reason := action_issue(day, security))):
                described.append(f"{reason}:{security}")
        return described

    @staticmethod
    def _valuation_securities(projection: dict) -> set[str]:
        return set(projection["opening"] or {}) | {item["security"] for item in projection.get("executions", [])}

    @staticmethod
    def _valuation_keys(rows: Mapping[date, dict], *, include_unverified: bool = True) -> set[tuple[date, str]]:
        keys = set()
        for day, projection in rows.items():
            securities = projection["closing"]
            if securities is None:
                securities = TradingPnlQueries._valuation_securities(projection) if include_unverified else ()
            keys.update((day, security) for security in securities)
            if previous_date := projection["previous_date"]:
                keys.update((date.fromisoformat(previous_date), security) for security in projection["opening"] or {})
        return keys

    @classmethod
    def missing_prices(cls, repo: TradingPnlRepository, start: date, end: date, *,
                       projections: Mapping[date, dict] | None = None,
                       include_unverified: bool = True) -> set[tuple[date, str]]:
        rows = ({row["as_of"]: row["data"] for row in repo.days(start, end)} if projections is None
                else {day: row for day, row in projections.items() if start <= day <= end})
        keys = cls._valuation_keys(rows, include_unverified=include_unverified)
        return keys - cls._prices(repo, rows, start, end, keys=keys).keys()

    @classmethod
    def _prices(cls, repo: TradingPnlRepository, rows: Mapping[date, dict], start: date, end: date, *,
                keys: set[tuple[date, str]] | None = None, original_only: bool = False,
                valuations: Mapping | None = None) -> dict:
        if keys is None:
            keys = cls._valuation_keys(rows)
        if not keys:
            return {}
        start = min(start, min(day for day, _ in keys))
        securities = sorted({security for _, security in keys})
        prices = {}
        for row in repo.original_closes(start, end, securities):
            key = (row["as_of"], row["security_id"])
            price = Decimal(str(row["original_close"]))
            if key in keys and price.is_finite() and price > ZERO:
                prices.setdefault(key, {"close": price, "source": f'{row["source"]} · {row["source_revision"]}',
                                        "price_kind": "original-close"})
        for key, row in (repo.valuations(start, end) if valuations is None else valuations).items():
            if row.close is not None and key in keys and (not original_only or row.price_kind == "original-close"):
                candidate = {"close": row.close, "source": row.price_source or row.source, "price_kind": row.price_kind}
                if row.price_kind == "suspended-valuation":
                    prices[key] = candidate
                else:
                    prices.setdefault(key, candidate)
        return prices
