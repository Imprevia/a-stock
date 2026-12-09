"""PostgreSQL storage for the personal trading ledger."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import Connection, text
from sqlalchemy.exc import ProgrammingError

from ....application.ports.trading_pnl import PnlActionObservation, RETRYABLE_PNL_REASONS
from ....domain.models.trading_pnl import LedgerUnavailable, Opening, Trade, ValuationEvidence
from .repositories import PostgresTradingSessionRepository


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _trade_json(trade: Trade) -> str:
    exclude = {"settlement_amount", "settlement_source"} if trade.settlement_amount is None else None
    return trade.model_dump_json(exclude=exclude)


def trading_pnl_store(engine):
    @contextmanager
    def store(*, write: bool = False):
        try:
            with engine.connect() as connection:
                if not write:
                    connection = connection.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
                with connection.begin():
                    yield PostgresTradingPnl(connection)
        except ProgrammingError as exc:
            state = getattr(exc.orig, "sqlstate", None)
            if (state == "42P01" and "trading_pnl_" in str(exc.orig)
                    or state == "42703" and "recognition_version" in str(exc.orig)):
                raise LedgerUnavailable("请先为个人台账运行数据库迁移") from exc
            raise
    return store


class PostgresTradingPnl:
    def __init__(self, connection: Connection) -> None:
        self.connection = connection

    def _one(self, query: str, **values):
        return self.connection.execute(text(query), values).mappings().first()

    def _all(self, query: str, **values):
        return self.connection.execute(text(query), values).mappings().all()

    def _write(self, query: str, **values):
        return self.connection.execute(text(query), values)

    def state(self, *, lock: bool = False):
        suffix = " FOR UPDATE" if lock else ""
        return self._one(f"SELECT revision, opening_date, opening_positions FROM trading_pnl_state WHERE singleton{suffix}")

    def set_opening(self, opening: Opening) -> None:
        self._write("""UPDATE trading_pnl_state SET opening_date=:day,
                    opening_positions=CAST(:positions AS jsonb) WHERE singleton""",
                    day=opening.date, positions=_json(opening.positions))

    def set_revision(self, revision: int) -> None:
        self._write("UPDATE trading_pnl_state SET revision=:revision WHERE singleton", revision=revision)

    def funding(self, opening: date, through: date):
        return {row["as_of"]: row["amount"] for row in self._all("""
            SELECT as_of, amount FROM trading_pnl_funding
            WHERE opening_date=:opening AND as_of IN (:opening, :through)
        """, opening=opening, through=through)}

    def latest_net_funding(self, opening: date, through: date) -> tuple[date, Decimal] | None:
        row = self._one("""
            SELECT as_of, amount FROM trading_pnl_funding
            WHERE opening_date=:opening AND as_of > :opening AND as_of <= :through
            ORDER BY as_of DESC LIMIT 1
        """, opening=opening, through=through)
        return (row["as_of"], row["amount"]) if row is not None else None

    def put_funding(self, opening: date, amounts) -> None:
        for day, amount in amounts.items():
            self._write("""INSERT INTO trading_pnl_funding(opening_date, as_of, amount)
                        VALUES (:opening, :day, :amount)
                        ON CONFLICT (opening_date, as_of) DO UPDATE SET amount=EXCLUDED.amount""",
                        opening=opening, day=day, amount=amount)

    def reset_funding(self) -> None:
        self._write("DELETE FROM trading_pnl_funding")

    def operation(self, key: str):
        return self._one("SELECT kind, input_hash, result FROM trading_pnl_operations WHERE id=:key", key=key)

    def record_operation(self, key: str, kind: str, fingerprint: str, result: dict) -> None:
        self._write("""INSERT INTO trading_pnl_operations(id, kind, input_hash, result)
                    VALUES (:key, :kind, :fingerprint, CAST(:result AS jsonb))""",
                    key=key, kind=kind, fingerprint=fingerprint, result=_json(result))

    def record_calculation_batch(self, batch_id: str, start: date) -> None:
        self._write("""INSERT INTO trading_pnl_calculations(batch_id, start_date) VALUES (:batch, :start)""",
                    batch=batch_id, start=start)

    def record_scheduled_run(self, run_id: str, day: date) -> None:
        self._write("""INSERT INTO trading_pnl_scheduled_runs(run_id, as_of)
                    VALUES (:run, :day) ON CONFLICT (run_id) DO NOTHING""", run=run_id, day=day)

    def scheduled_run_date(self, run_id: str) -> date | None:
        row = self._one("SELECT as_of FROM trading_pnl_scheduled_runs WHERE run_id=:run", run=run_id)
        return row["as_of"] if row else None

    def recoverable_scheduled_dates(self, before: date):
        return [row["as_of"] for row in self._all("""
            SELECT DISTINCT intent.as_of FROM trading_pnl_scheduled_runs AS intent
            JOIN collection_runs AS market USING(run_id)
            LEFT JOIN trading_pnl_calculations AS pnl
              ON pnl.batch_id = 'scheduled:' || to_char(intent.as_of, 'YYYY-MM-DD')
            LEFT JOIN trading_pnl_days AS projected ON projected.as_of = intent.as_of
            WHERE intent.as_of < :day AND market.status IN ('success', 'partial', 'failed')
              AND (pnl.expires_at IS NULL OR pnl.expires_at <= clock_timestamp())
              AND (pnl.result IS NULL OR pnl.result->>'status' IN ('running', 'retry')
                   OR projected.revision > CAST(pnl.result->>'revision' AS bigint)
                   OR (pnl.result->>'status' = 'partial' AND EXISTS (
                       SELECT 1 FROM jsonb_array_elements(pnl.result->'missing') AS item
                       WHERE item->>'reason' = ANY(:reasons)
                   )))
            ORDER BY intent.as_of LIMIT 1
        """, day=before, reasons=sorted(RETRYABLE_PNL_REASONS))]

    def other_calculation_active(self, batch_id: str) -> bool:
        return self._one("""SELECT 1 FROM trading_pnl_calculations
                         WHERE batch_id<>:batch AND expires_at>clock_timestamp() LIMIT 1""", batch=batch_id) is not None

    def market_price_version(self, day: date, keys: set[tuple[date, str]]) -> str:
        if not keys:
            return ""
        rows = self.original_closes(min(as_of for as_of, _ in keys), day, sorted({code for _, code in keys}))
        return _json([str(row["checksum"]) for row in rows if (row["as_of"], row["security_id"]) in keys])

    def calculation(self, batch_id: str):
        return self._one("""SELECT start_date, horizon, result, token,
                           expires_at > clock_timestamp() AS active
                           FROM trading_pnl_calculations WHERE batch_id=:batch""", batch=batch_id)

    def calculation_horizon(self) -> date | None:
        return self._one("SELECT max(horizon) AS day FROM trading_pnl_calculations")["day"]

    def calculation_start(self) -> date | None:
        return self._one("SELECT min(start_date) AS day FROM trading_pnl_calculations WHERE horizon IS NOT NULL")["day"]

    def batch_trade_dates(self, batch_id: str) -> set[date]:
        rows = self._all("""
            SELECT DISTINCT CAST(decision->'fields'->>'date' AS date) AS day
            FROM trading_pnl_audit AS audit
            CROSS JOIN LATERAL jsonb_array_elements(audit.data->'decisions') AS decision
            WHERE audit.data->>'kind' = 'confirm' AND audit.data->>'batch_id' = :batch
              AND decision ? 'trade_id'
        """, batch=batch_id)
        return {row["day"] for row in rows}

    def retryable_evidence_start(self, before: date) -> date | None:
        return self._one("""
            SELECT min(CAST(item->>'date' AS date)) AS day
            FROM trading_pnl_calculations AS calculation
            CROSS JOIN LATERAL jsonb_array_elements(calculation.result->'missing') AS item
            WHERE calculation.result->>'status' = 'partial'
              AND item->>'date' < :before AND item->>'reason' = ANY(:reasons)
              AND NOT EXISTS (
                  SELECT 1 FROM trading_pnl_calculations AS updated
                  WHERE updated.batch_id <> calculation.batch_id
                    AND updated.result->>'status' = 'complete'
                    AND CAST(updated.result->>'revision' AS integer) >= CAST(calculation.result->>'revision' AS integer)
                    AND updated.result->>'evidence_start' <= item->>'date'
                    AND updated.result->>'end' >= item->>'date'
              )
        """, before=before.isoformat(), reasons=sorted(RETRYABLE_PNL_REASONS))["day"]

    def claim_calculation(self, batch_id: str, token: str, result: dict) -> None:
        self._write("""UPDATE trading_pnl_calculations SET token=:token,
                    expires_at=clock_timestamp() + interval '2 minutes', result=CAST(:result AS jsonb)
                    WHERE batch_id=:batch""", batch=batch_id, token=token, result=_json(result))

    def set_calculation_horizon(self, batch_id: str, end: date) -> None:
        self._write("""UPDATE trading_pnl_calculations SET horizon=greatest(horizon, :end)
                    WHERE batch_id=:batch""", batch=batch_id, end=end)

    def finish_calculation(self, batch_id: str, result: dict) -> None:
        self._write("""UPDATE trading_pnl_calculations SET token=NULL, expires_at=NULL,
                    result=CAST(:result AS jsonb) WHERE batch_id=:batch""",
                    batch=batch_id, result=_json(result))

    def cached_action_window(self, security: str, start: date, end: date) -> bool:
        return self._one("""SELECT 1 FROM trading_pnl_action_windows
                          WHERE security=:security AND start_date<=:start AND end_date>=:end
                          AND expires_at>clock_timestamp() LIMIT 1""", security=security, start=start, end=end) is not None

    def save_action_events(self, actions) -> None:
        self._write("DELETE FROM trading_pnl_action_windows WHERE expires_at<=clock_timestamp()")
        self._write("""INSERT INTO trading_pnl_action_windows(security, start_date, end_date, expires_at)
                    VALUES (:security, :start, :end, clock_timestamp() + interval '15 minutes')
                    ON CONFLICT (security, start_date, end_date) DO UPDATE SET expires_at=EXCLUDED.expires_at""",
                    security=actions.security, start=actions.start, end=actions.end)
        metadata = {"source": actions.source, "start": actions.start.isoformat(), "end": actions.end.isoformat()}
        for event in actions.events:
            data = {**metadata, "dividend_per_share": str(event.dividend_per_share),
                    "per_share_bonus": str(event.per_share_bonus)}
            self._write("""INSERT INTO trading_pnl_action_events AS events(security, ex_date, data)
                        VALUES (:security, :day, CAST(:data AS jsonb))
                        ON CONFLICT (security, ex_date) DO UPDATE SET data=events.data || jsonb_build_object('conflict', TRUE)
                        WHERE (events.data->>'dividend_per_share')::numeric IS DISTINCT FROM :dividend
                           OR (events.data->>'per_share_bonus')::numeric IS DISTINCT FROM :bonus""",
                        security=actions.security, day=event.date, data=_json(data),
                        dividend=event.dividend_per_share, bonus=event.per_share_bonus)
        for day in actions.conflicts:
            self._write("""INSERT INTO trading_pnl_action_events AS events(security, ex_date, data)
                        VALUES (:security, :day, CAST(:data AS jsonb))
                        ON CONFLICT (security, ex_date) DO UPDATE SET data=events.data || jsonb_build_object('conflict', TRUE)""",
                        security=actions.security, day=day, data=_json({**metadata, "conflict": True}))

    def save_action_observation(self, day: date, security: str, observation: PnlActionObservation) -> bool:
        payload = asdict(observation)
        for key in ("disclosure_from", "disclosure_through"):
            if payload[key] is not None:
                payload[key] = payload[key].isoformat()
        row = self._one("""
            INSERT INTO trading_pnl_action_observations AS current (as_of, security, data)
            VALUES (:day, :security, CAST(:data AS jsonb))
            ON CONFLICT (as_of, security) DO UPDATE SET data=EXCLUDED.data
            WHERE current.data IS DISTINCT FROM EXCLUDED.data
            RETURNING as_of
        """, day=day, security=security, data=_json(payload))
        return row is not None

    def action_observations(self, start: date, end: date) -> dict[tuple[date, str], str]:
        rows = self._all("""
            SELECT observation.as_of, observation.security, observation.data->>'reason' AS reason
            FROM trading_pnl_action_observations AS observation
            WHERE observation.as_of BETWEEN :start AND :end
              AND NOT EXISTS (
                  SELECT 1 FROM trading_pnl_action_events AS event
                  WHERE event.ex_date=observation.as_of AND event.security=observation.security
              )
        """, start=start, end=end)
        return {(row["as_of"], row["security"]): row["reason"] for row in rows}

    def action_issue(self, day: date, security: str) -> str | None:
        row = self._one("SELECT data FROM trading_pnl_action_events WHERE security=:security AND ex_date=:day",
                        security=security, day=day)
        if row is None:
            return None
        return "fuyao-conflicting-action" if row["data"].get("conflict") else "fuyao-action-entitlement-unverified"

    def recent_calculation_issues(self, revision: int, start: date, end: date):
        return self._all("""
            SELECT item->>'date' AS date, item->>'security' AS security, item->>'reason' AS reason
            FROM trading_pnl_calculations AS calculation
            CROSS JOIN LATERAL jsonb_array_elements(calculation.result->'missing') AS item
            WHERE calculation.result->>'revision' = :revision
              AND item->>'date' BETWEEN :start AND :end
            ORDER BY calculation.start_date, calculation.horizon NULLS FIRST, calculation.batch_id
        """, revision=str(revision), start=start.isoformat(), end=end.isoformat())

    def scheduled_calculation_issues(self, day: date):
        return self._all("""
            SELECT item->>'security' AS security, item->>'reason' AS reason
            FROM trading_pnl_calculations AS calculation
            CROSS JOIN LATERAL jsonb_array_elements(calculation.result->'missing') AS item
            WHERE calculation.batch_id LIKE 'scheduled:%' AND item->>'date' = :day
            ORDER BY CAST(calculation.result->>'revision' AS bigint) DESC,
                     calculation.start_date DESC, calculation.horizon DESC NULLS LAST, calculation.batch_id
        """, day=day.isoformat())

    def audit(self, revision: int, data: dict) -> None:
        self._write("INSERT INTO trading_pnl_audit(revision, data) VALUES (:revision, CAST(:data AS jsonb))",
                    revision=revision, data=_json(data))

    def cached_image(self, digest: str):
        return self._one("""SELECT digest, preview, rows, hints, recognition_version FROM trading_pnl_images
                         WHERE digest=:digest AND preview IS NOT NULL AND expires_at > CURRENT_TIMESTAMP""", digest=digest)

    def image_recognition_states(self, digests: list[str]):
        rows = self._all("""SELECT i.digest, i.recognition_version,
                    i.preview IS NOT NULL AND i.expires_at > CURRENT_TIMESTAMP AS cached,
                    EXISTS (SELECT 1 FROM trading_pnl_trades t WHERE t.digest=i.digest) AS confirmed
                    FROM trading_pnl_images i WHERE i.digest=ANY(:digests)""", digests=digests)
        return {row["digest"]: row for row in rows}

    def put_image(self, image, version: int) -> None:
        self._write("""INSERT INTO trading_pnl_images(digest, preview, rows, hints, recognition_version, expires_at)
                    VALUES (:digest, :preview, CAST(:rows AS jsonb), CAST(:hints AS jsonb),
                            :version, CURRENT_TIMESTAMP + interval '1 day')
                    ON CONFLICT(digest) DO UPDATE SET preview=EXCLUDED.preview, rows=EXCLUDED.rows,
                    hints=EXCLUDED.hints, recognition_version=EXCLUDED.recognition_version,
                    expires_at=EXCLUDED.expires_at
                    WHERE trading_pnl_images.preview IS NULL OR trading_pnl_images.expires_at <= CURRENT_TIMESTAMP""",
                    digest=image.digest, preview=image.image, rows=_json(image.rows), hints=_json(image.hints),
                    version=version)

    def put_draft(self, identifier: str, images: list[str]) -> str:
        self._write("""UPDATE trading_pnl_images SET expires_at=CURRENT_TIMESTAMP + interval '1 day'
                    WHERE digest=ANY(:images)""", images=images)
        existing = self._one("""SELECT id FROM trading_pnl_drafts WHERE images=CAST(:images AS jsonb)
                             AND NOT finished AND expires_at > CURRENT_TIMESTAMP LIMIT 1""", images=_json(images))
        if existing:
            return existing["id"]
        self._write("""INSERT INTO trading_pnl_drafts(id, images, expires_at)
                    VALUES (:id, CAST(:images AS jsonb), CURRENT_TIMESTAMP + interval '1 day')""",
                    id=identifier, images=_json(images))
        return identifier

    def draft(self, identifier: str):
        return self._one("""SELECT id, images FROM trading_pnl_drafts WHERE id=:id
                         AND NOT finished AND expires_at > CURRENT_TIMESTAMP""", id=identifier)

    def finish_draft(self, identifier: str) -> None:
        self._write("UPDATE trading_pnl_drafts SET finished=TRUE WHERE id=:id", id=identifier)
        self.cleanup_images()

    def cleanup_images(self) -> None:
        self._write("""UPDATE trading_pnl_images AS image SET preview=NULL, rows=NULL, hints=NULL
                    WHERE preview IS NOT NULL AND (expires_at <= CURRENT_TIMESTAMP OR NOT EXISTS (
                        SELECT 1 FROM trading_pnl_drafts AS draft
                        WHERE NOT draft.finished AND draft.expires_at > CURRENT_TIMESTAMP
                        AND draft.images @> jsonb_build_array(image.digest)))""")

    def screenshot_security_names(self, keys: set[tuple[date, str]]):
        return self._all("""SELECT DISTINCT wanted.as_of, wanted.security,
                                btrim(m.member_name) AS name, m.provider AS source
            FROM jsonb_to_recordset(CAST(:keys AS jsonb)) AS wanted(as_of date, security text)
            JOIN ths_sector_memberships m
              ON m.membership_as_of=wanted.as_of AND m.member_security_id=wanted.security
            WHERE m.quality_status='ok'
              AND CAST(m.provider_timestamp AT TIME ZONE 'Asia/Shanghai' AS date)=wanted.as_of
              AND length(btrim(m.member_name)) BETWEEN 1 AND 60
              AND upper(btrim(m.member_name)) NOT IN (wanted.security, left(wanted.security, 6))
            ORDER BY wanted.as_of, wanted.security, name, source""",
            keys=_json([{"as_of": day.isoformat(), "security": security} for day, security in sorted(keys)]))

    def from_image(self, digest: str, number: int):
        return self._one("SELECT id, data FROM trading_pnl_trades WHERE digest=:digest AND row_number=:n", digest=digest, n=number)

    def strong_match(self, strong_id: str):
        return self._one("SELECT id, data FROM trading_pnl_trades WHERE strong_id=:identity", identity=strong_id)

    def candidates(self, trade: Trade):
        return self._all("""SELECT id, data FROM trading_pnl_trades
                         WHERE trade_date=:day AND security=:security AND side=:side
                         AND data->>'status'=:status AND CAST(data->>'filled_quantity' AS integer)=:quantity
                         AND CAST(data->>'price' AS numeric) IS NOT DISTINCT FROM CAST(:price AS numeric)
                         AND CAST(data->>'amount' AS numeric) IS NOT DISTINCT FROM CAST(:amount AS numeric)
                         AND (CAST(:trade_id AS text) IS NULL OR data->>'trade_id' IS NULL OR data->>'trade_id'=:trade_id)
                         AND (CAST(:event_id AS text) IS NULL OR data->>'event_id' IS NULL OR data->>'event_id'=:event_id)
                         AND (CAST(:order_id AS text) IS NULL OR data->>'order_id' IS NULL OR data->>'order_id'=:order_id)
                         AND (CAST(:time AS time) IS NULL OR data->>'time' IS NULL OR CAST(data->>'time' AS time)=:time)
                         ORDER BY id LIMIT 50""",
                         day=trade.date, security=trade.security, side=trade.side, status=trade.status,
                         quantity=trade.filled_quantity, price=trade.price, amount=trade.amount, trade_id=trade.trade_id,
                         event_id=trade.event_id, order_id=trade.order_id, time=trade.time)

    def put_trade(self, trade: Trade, digest: str, number: int, strong_id: str | None, revision: int) -> int:
        return self._write("""INSERT INTO trading_pnl_trades(trade_date, security, side, data, digest, row_number, strong_id, revision)
                           VALUES (:day, :security, :side, CAST(:data AS jsonb), :digest, :number, :identity, :revision)
                           RETURNING id""", day=trade.date, security=trade.security, side=trade.side,
                           data=_trade_json(trade), digest=digest, number=number, identity=strong_id,
                           revision=revision).scalar_one()

    def trade(self, identifier: int):
        return self._one("SELECT id, data, revision FROM trading_pnl_trades WHERE id=:id", id=identifier)

    def correct_trade(self, identifier: int, trade: Trade, strong_id: str | None, revision: int) -> None:
        self._write("""UPDATE trading_pnl_trades SET trade_date=:day, security=:security, side=:side,
                    data=CAST(:data AS jsonb), strong_id=:identity, revision=:revision WHERE id=:id""",
                    id=identifier, day=trade.date, security=trade.security, side=trade.side,
                    data=_trade_json(trade), identity=strong_id, revision=revision)

    def trades(self, start: date, end: date, limit: int | None = None, after: int = 0):
        return self._all("""SELECT id, data, revision, digest, row_number FROM trading_pnl_trades
                         WHERE trade_date BETWEEN :start AND :end AND id > :after
                         ORDER BY trade_date, id LIMIT :limit""",
                         start=start, end=end, after=after, limit=limit)

    def filled_trade_dates(self, start: date, end: date) -> set[date]:
        return {row["trade_date"] for row in self._all(
            """SELECT DISTINCT trade_date FROM trading_pnl_trades WHERE trade_date BETWEEN :start AND :end
               AND CAST(data->>'filled_quantity' AS BIGINT) > 0""", start=start, end=end)}

    def trade_page(self, start: date, end: date, limit: int, before: tuple[date, int] | None):
        before_day, before_id = before or (None, None)
        return self._all("""SELECT id, trade_date, data FROM trading_pnl_trades
                         WHERE trade_date BETWEEN :start AND :end
                           AND (CAST(:before_day AS date) IS NULL
                                OR (trade_date, id) < (CAST(:before_day AS date), CAST(:before_id AS bigint)))
                         ORDER BY trade_date DESC, id DESC LIMIT :limit""",
                         start=start, end=end, before_day=before_day, before_id=before_id, limit=limit)

    def trade_security_names(self, keys: set[tuple[date, str]]):
        return self._all("""SELECT DISTINCT wanted.as_of, wanted.security, t.data->>'name' AS name
            FROM jsonb_to_recordset(CAST(:keys AS jsonb)) AS wanted(as_of date, security text)
            JOIN trading_pnl_trades t ON t.trade_date=wanted.as_of AND t.security=wanted.security
            WHERE jsonb_typeof(t.data->'name')='string'""",
            keys=_json([{"as_of": day.isoformat(), "security": security} for day, security in sorted(keys)]))

    def historical_trade_security_names(self, keys: set[tuple[date, str]]):
        return self._all("""SELECT DISTINCT t.trade_date AS as_of, t.security, t.data->>'name' AS name
            FROM (
                SELECT security, max(as_of) AS before_date
                FROM jsonb_to_recordset(CAST(:keys AS jsonb)) AS requested(as_of date, security text)
                GROUP BY security
            ) AS wanted
            JOIN trading_pnl_trades t ON t.security=wanted.security AND t.trade_date<wanted.before_date
            WHERE jsonb_typeof(t.data->'name')='string'""",
            keys=_json([{"as_of": day.isoformat(), "security": security} for day, security in sorted(keys)]))

    def filled_securities(self, start: date, end: date) -> dict[date, set[str]]:
        rows = self._all("""SELECT DISTINCT trade_date, security FROM trading_pnl_trades
                         WHERE trade_date BETWEEN :start AND :end
                         AND CAST(data->>'filled_quantity' AS bigint) > 0""", start=start, end=end)
        result: dict[date, set[str]] = {}
        for row in rows:
            result.setdefault(row["trade_date"], set()).add(row["security"])
        return result

    def review_notes(self, start: date, end: date):
        rows = self._all("""SELECT as_of, security, body AS text, revision FROM trading_pnl_review_notes
                         WHERE as_of BETWEEN :start AND :end""", start=start, end=end)
        return {(row["as_of"], row["security"]): row for row in rows}

    def review_prices(self, keys):
        if not keys:
            return {}
        rows = self._all("""SELECT evidence.* FROM jsonb_to_recordset(CAST(:keys AS jsonb)) AS wanted(as_of date, security text)
            JOIN trading_pnl_review_prices AS evidence USING (as_of, security)""",
            keys=_json([{"as_of": day.isoformat(), "security": security} for day, security in sorted(keys)]))
        return {(row["as_of"], row["security"]): row for row in rows}

    def put_review_prices(self, records):
        if records:
            self.connection.execute(text("""INSERT INTO trading_pnl_review_prices(as_of, security, close, source, reason, retry_on)
                VALUES (:as_of, :security, :close, :source, :reason, :retry_on)
                ON CONFLICT (as_of, security) DO UPDATE SET close=EXCLUDED.close, source=EXCLUDED.source,
                    reason=EXCLUDED.reason, retry_on=EXCLUDED.retry_on
                WHERE trading_pnl_review_prices.close IS NULL"""), list(records))

    def mark_review_work(self, start: date) -> None:
        self._write("""INSERT INTO trading_pnl_review_work(as_of, retry_on)
            SELECT affected.as_of, affected.as_of FROM (
                SELECT CAST(:start AS date) AS as_of
                UNION SELECT as_of FROM trading_pnl_days WHERE as_of >= :start
                UNION SELECT trade_date FROM trading_pnl_trades WHERE trade_date >= :start
            ) AS affected
            ON CONFLICT (as_of) DO UPDATE SET retry_on=least(trading_pnl_review_work.retry_on, EXCLUDED.retry_on)
        """, start=start)

    def due_review_days(self, through: date, limit: int):
        return [row["as_of"] for row in self._all("""SELECT as_of FROM trading_pnl_review_work
            WHERE as_of <= :through AND retry_on <= :through ORDER BY retry_on, as_of LIMIT :limit
        """, through=through, limit=limit)]

    def finish_review_work(self, dates):
        finished = sorted(day for day, next_date in dates.items() if next_date is None)
        if finished:
            self._write("DELETE FROM trading_pnl_review_work WHERE as_of=ANY(:dates)", dates=finished)
        pending = [{"as_of": day, "retry_on": next_date} for day, next_date in dates.items() if next_date is not None]
        if pending:
            self.connection.execute(text("""INSERT INTO trading_pnl_review_work(as_of, retry_on)
                VALUES (:as_of, :retry_on)
                ON CONFLICT (as_of) DO UPDATE SET retry_on=EXCLUDED.retry_on
            """), pending)

    def put_review_note(self, day: date, security: str, body: str, expected: int):
        if expected == 0:
            return self._one("""INSERT INTO trading_pnl_review_notes(as_of, security, body, revision)
                             VALUES (:day, :security, :body, 1) ON CONFLICT (as_of, security) DO NOTHING
                             RETURNING body AS text, revision""", day=day, security=security, body=body)
        return self._one("""UPDATE trading_pnl_review_notes
                         SET body=:body, revision=revision+1, updated_at=CURRENT_TIMESTAMP
                         WHERE as_of=:day AND security=:security AND revision=:expected
                         RETURNING body AS text, revision""", day=day, security=security, body=body, expected=expected)

    def coverage(self, start: date, end: date) -> dict[date, str]:
        return {row["as_of"]: row["kind"] for row in self._all(
            "SELECT as_of, kind FROM trading_pnl_coverage WHERE as_of BETWEEN :start AND :end", start=start, end=end)}

    def put_coverage(self, days: list[date], kind: str) -> None:
        self._write("""INSERT INTO trading_pnl_coverage(as_of, kind) SELECT unnest(CAST(:days AS date[])), :kind
                    ON CONFLICT(as_of) DO UPDATE SET kind=EXCLUDED.kind""", days=days, kind=kind)

    def clear_coverage(self, days: set[date]) -> None:
        self._write("DELETE FROM trading_pnl_coverage WHERE as_of=ANY(:days)", days=sorted(days))

    def sessions(self, start: date, end: date):
        existing = PostgresTradingSessionRepository(self.connection).list_between(start, end)
        days = {session.as_of: session for session in existing}
        imported = self._all("SELECT * FROM trading_pnl_sessions WHERE as_of BETWEEN :start AND :end", start=start, end=end)
        for row in imported:
            current = days.get(row["as_of"])
            if current is None or current.actual_as_of is None or (current.is_session and current.previous_as_of is None):
                days[row["as_of"]] = SimpleNamespace(**row)
        return days

    def import_evidence(self, batch) -> None:
        for session in batch.sessions:
            self._write("""INSERT INTO trading_pnl_sessions(as_of, actual_as_of, previous_as_of, is_session, source)
                        VALUES (:day, :actual, :previous, :session, :source) ON CONFLICT(as_of) DO UPDATE
                        SET previous_as_of=EXCLUDED.previous_as_of, is_session=EXCLUDED.is_session, source=EXCLUDED.source""",
                        day=session.date, actual=session.actual_date, previous=session.previous_date,
                        session=session.is_session, source=session.source)
        for value in batch.valuations:
            stored = self._one("SELECT data FROM trading_pnl_valuations WHERE as_of=:day AND security=:security",
                               day=value.date, security=value.security)
            previous = ValuationEvidence.model_validate(stored["data"]) if stored else value
            price = value if value.close is not None else previous
            action = value if value.actions_confirmed else previous
            merged = value.model_copy(update={
                "close": price.close, "price_kind": price.price_kind,
                "price_source": (price.price_source or price.source) if price.close is not None else None,
                "actions_confirmed": action.actions_confirmed, "share_delta": action.share_delta,
                "cash_adjustment": action.cash_adjustment,
                "action_source": (action.action_source or action.source) if action.actions_confirmed else None,
            })
            self._write("""INSERT INTO trading_pnl_valuations(as_of, security, data)
                        VALUES (:day, :security, CAST(:data AS jsonb)) ON CONFLICT(as_of, security) DO UPDATE SET data=EXCLUDED.data""",
                        day=value.date, security=value.security, data=merged.model_dump_json())

    def valuations(self, start: date, end: date) -> dict[tuple[date, str], ValuationEvidence]:
        rows = self._all("SELECT data FROM trading_pnl_valuations WHERE as_of BETWEEN :start AND :end", start=start, end=end)
        values = [ValuationEvidence.model_validate(row["data"]) for row in rows]
        return {(value.date, value.security): value for value in values}

    def original_closes(self, start: date, end: date, securities: list[str]):
        return self._all("""SELECT as_of, security_id, original_close, source, source_revision, checksum
                         FROM sector_security_daily_facts
                         WHERE as_of BETWEEN :start AND :end AND security_id=ANY(:securities)
                         AND requested_as_of=as_of AND actual_as_of=as_of AND original_close > 0
                         AND quality_status IN ('ok', 'partial', 'degraded', 'fallback-derived')
                         ORDER BY as_of, security_id, fetched_at DESC NULLS LAST, source_revision, checksum""",
                         start=start, end=end, securities=securities)

    def last_covered_date(self) -> date | None:
        return self._one("""SELECT greatest((SELECT max(as_of) FROM trading_pnl_coverage),
                    (SELECT max(trade_date) FROM trading_pnl_trades)) AS date""")["date"]

    def days(self, start: date, end: date):
        return self._all("SELECT as_of, revision, data FROM trading_pnl_days WHERE as_of BETWEEN :start AND :end ORDER BY as_of",
                         start=start, end=end)

    def first_coverage_gap(self, before: date) -> date | None:
        return self._one("""SELECT min(as_of) AS day FROM trading_pnl_days WHERE as_of < :before
                            AND (data->'issues') @> '["coverage-unconfirmed"]'::jsonb""", before=before)["day"]

    def latest_day(self, before: date):
        return self._one("SELECT as_of, data FROM trading_pnl_days WHERE as_of < :before ORDER BY as_of DESC LIMIT 1",
                         before=before)

    def reset_days(self, start: date, *, keep) -> None:
        self._write("DELETE FROM trading_pnl_days WHERE as_of >= :start AND NOT (as_of=ANY(:keep))",
                    start=start, keep=list(keep))

    def put_day(self, day: date, revision: int, data: dict) -> None:
        self._write("""INSERT INTO trading_pnl_days AS projected(as_of, revision, data)
                    VALUES (:day, :revision, CAST(:data AS jsonb))
                    ON CONFLICT (as_of) DO UPDATE SET revision=EXCLUDED.revision, data=EXCLUDED.data
                    WHERE projected.data IS DISTINCT FROM EXCLUDED.data""",
                    day=day, revision=revision, data=_json(data))
