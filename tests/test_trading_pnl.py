from __future__ import annotations

import io
import json
import os
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont
from pydantic import ValidationError
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError

from src.market_environment.application.queries.trading_pnl import LocalSessions, TradingPnlQueries
from src.market_environment.application.commands.trading_pnl import TradingPnlCommands
from src.market_environment.application.commands.trading_pnl_backfill import TradingPnlBackfill
from src.market_environment.application.commands.trading_pnl_calculation import TradingPnlCalculation
from src.market_environment.application.ports.trading_pnl import (
    ACTION_ESTIMATE_ISSUE, PnlActionObservation, PnlCorporateAction, PnlCorporateActions, PnlHistory,
    PnlMarketEvidenceError,
)
from src.market_environment.domain.analysis.trading_pnl import aggregate_executions, project_holdings, simulated_commission
from src.market_environment.domain.models.trading_pnl import EvidenceBatch, Trade, ValuationEvidence
from src.market_environment.infrastructure.persistence.postgres.trading_pnl import trading_pnl_store
from src.market_environment.infrastructure.providers.fuyao.limits_client import FuyaoClient
from src.market_environment.infrastructure.providers.fuyao.market import FuyaoMarketClient
from src.market_environment.infrastructure.providers.fuyao.trading_pnl import FuyaoPnlMarketEvidence
from src.market_environment.infrastructure.trading_pnl_ocr import (
    Screenshot, ScreenshotError, ScreenshotRecognizer, ScreenshotTimeout, Word, image_digest, parse_trade_rows,
    parse_trade_rows_legacy,
)
from src.market_environment.interfaces.http.routers.trading_pnl import router
from src.market_environment.postgres_schema import create_schema


PREVIOUS = date(2026, 1, 20)
DAY = date(2026, 1, 21)
CODE = "603019.SH"
SYNTHETIC_LABELS = (
    (26, 25, "今日盈亏"), (26, 80, "2026年03月"), (760, 80, "5笔"),
    (26, 140, "2026年02月"), (760, 140, "2笔"), (26, 200, "2026年01月"),
    (26, 285, "模拟买入"), (250, 285, "样本股票"), (560, 285, "100股"), (715, 285, "9,815.00"),
    (26, 330, "01-21"), (250, 330, CODE), (560, 330, "98.15"), (730, 330, "全部成交"),
    (26, 410, "模拟买入"), (250, 410, "样本股票"), (560, 410, "100股"), (715, 410, "9,796.00"),
    (26, 455, "01-21"), (250, 455, CODE), (560, 455, "97.96"), (730, 455, "全部成交"),
    (26, 535, "模拟卖出"), (250, 535, "样本股票"), (555, 535, "40/100股"), (715, 535, "4,000.00"),
    (26, 580, "01-22"), (250, 580, CODE), (560, 580, "100.00"), (730, 580, "部分成交"),
    (26, 660, "模拟卖出"), (250, 660, "样本股票"), (560, 660, "100股"),
    (26, 705, "01-22"), (250, 705, CODE), (730, 705, "已撤单"),
)
RECOVERY_LABELS = (
    (26, 26, "今日盈亏"), (715, 26, "9,815.00"),
    (26, 87, "2026年03月"), (760, 87, "2笔"), (26, 150, "2026年01月"),
    (26, 242, "模拟买入"), (250, 242, "样本股票"), (560, 242, "100股"), (715, 242, "9,815.00"),
    (26, 286, "01-21"), (560, 286, "98.15"),
    (26, 335, "模拟买入"), (250, 335, "中科曙先"), (560, 335, "100股"), (715, 335, "9,796.00"),
    (26, 378, "01-21"), (250, 378, CODE), (560, 378, "97.96"), (730, 378, "全部成交"),
    (26, 441, "模拟卖出"), (250, 441, "样本股票"), (558, 441, "100股"), (715, 441, "9,800.00"),
    (26, 480, "01-22"), (250, 480, CODE), (560, 480, "98.00"), (730, 480, "全部成交"),
)
# 原图中每笔交易第二行的 y 坐标，用于区分近邻和误检。
RECOVERY_ANNOTATIONS = ((286, "9815.00"), (378, "9796.00"), (480, "9800.00"))


def trade(**changes):
    fields = dict(date=DAY, security=CODE, side="buy", status="filled", filled_quantity=100, price="98.15", amount="9815.00")
    return Trade.model_validate({**fields, **changes})


def synthetic_image(labels=SYNTHETIC_LABELS, *, height=770, font_size=31) -> bytes:
    font_path = Path(os.environ.get("TRADING_PNL_TEST_FONT", "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"))
    if not font_path.exists():
        pytest.skip("Chinese font for the synthetic OCR fixture is not installed")
    image = Image.new("RGB", (920, height), "white")
    canvas = ImageDraw.Draw(image)
    font = ImageFont.truetype(str(font_path), font_size)
    for x, y, label in labels:
        canvas.text((x, y), label, font=font, fill="#222222")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


@pytest.mark.parametrize(("side", "settled", "split", "unallocated"), [
    ("buy", "9820.12", {}, "5.12"),
    ("sell", "9808.70", {"commission": "5.00"}, "1.30"),
    ("sell", "9808.70", {"commission": "5.00", "other_fees": "1.30"}, "0"),
    ("buy", "9815.00", {}, "0"),
])
def test_settlement_is_applied_once(side, settled, split, unallocated):
    record = trade(side=side, amount=None, settlement_amount=settled, settlement_source="user-confirmed", **split)
    executions, issues = aggregate_executions([record])
    assert not issues and len(executions) == 1
    assert record.amount == Decimal("9815")
    assert executions[0].cash_amount == Decimal(settled)
    assert executions[0].unallocated_fees == Decimal(unallocated)
    assert executions[0].fee_source == "settlement" and not executions[0].fees_pending


def test_settlement_rejects_conflicts_and_incomplete_cumulative_evidence():
    with pytest.raises(ValidationError, match="费用分项"):
        trade(settlement_amount="9820.12", settlement_source="user-confirmed", commission="5.00", other_fees="1.00")
    with pytest.raises(ValidationError, match="买卖方向"):
        trade(side="sell", settlement_amount="9820.12", settlement_source="user-confirmed")
    with pytest.raises(ValidationError, match="金额口径"):
        trade(settlement_amount="9820.12")
    with pytest.raises(ValidationError, match="成交额"):
        trade(amount=None, order_id="order", cumulative=True, settlement_amount="9820.12", settlement_source="user-confirmed")

    fill = trade(order_id="order", settlement_amount="9820.12", settlement_source="user-confirmed")
    summary = trade(order_id="order", cumulative=True, status="canceled",
                    settlement_amount="9820.12", settlement_source="user-confirmed")
    (execution,), issues = aggregate_executions([fill, summary])
    assert not issues and not execution.fees_pending and execution.cash_amount == Decimal("9820.12")
    disagreeing = summary.model_copy(update={"settlement_amount": Decimal("9821.00")})
    assert aggregate_executions([fill, disagreeing])[0][0].fees_pending
    broad = trade(order_id="order", cumulative=True, filled_quantity=200, amount="19630.00")
    assert aggregate_executions([fill, broad])[0][0].fees_pending


def test_calendar_and_prices_require_exact_date_evidence():
    calendar = LocalSessions({
        PREVIOUS: SimpleNamespace(actual_as_of=PREVIOUS, previous_as_of=None, is_session=True),
        DAY: SimpleNamespace(actual_as_of=DAY, previous_as_of=PREVIOUS, is_session=True),
    })
    assert calendar.resolution(DAY).previous_as_of == PREVIOUS
    assert not LocalSessions({DAY: calendar.sessions[DAY]}).resolution(DAY).sufficient
    with pytest.raises(ValidationError):
        EvidenceBatch.model_validate({"sessions": [{"date": DAY, "is_session": True, "source": "fixture"}]})
    with pytest.raises(ValidationError):
        ValuationEvidence(date=DAY, actual_date=PREVIOUS, security=CODE, close=Decimal(100), price_kind="original-close", source="fixture")
    with pytest.raises(ValidationError):
        ValuationEvidence(date=DAY, actual_date=DAY, security=CODE, source="fixture")
    candidate = ValuationEvidence(date=DAY, actual_date=DAY, security=CODE, close=Decimal(100), price_kind="original-close", source="fixture")
    assert not candidate.actions_confirmed
    repo = SimpleNamespace(
        original_closes=lambda *_: [
            {"as_of": PREVIOUS, "security_id": CODE, "original_close": 99.0, "source": "previous", "source_revision": "one"},
            {"as_of": DAY, "security_id": "000001.SZ", "original_close": 88.0, "source": "wrong-security", "source_revision": "one"},
        ], valuations=lambda *_: {(DAY, CODE): candidate},
    )
    result = TradingPnlQueries._prices(repo, {DAY: {"opening": {}, "previous_date": PREVIOUS.isoformat(), "closing": {CODE: 100}}}, DAY, DAY)
    assert result == {(DAY, CODE): {"close": Decimal(100), "source": "fixture", "price_kind": "original-close"}}


def test_simulation_fees_split_fills_and_cancellation():
    first = trade()
    second = trade(price="97.96", amount="9796.00")
    executions, issues = aggregate_executions([first, second])
    assert issues == []
    assert sum(row.gross for row in executions) == Decimal("19611.00")
    assert sum(row.commission for row in executions) == Decimal("10.00")
    assert simulated_commission(Decimal(40000)) == Decimal("10.00")
    assert project_holdings({}, executions, {})[:2] == ({CODE: 200}, Decimal(0))
    partial = trade(filled_quantity=40, ordered_quantity=100, price="100.00", amount="4000.00",
                    status="partial", side="sell", order_id="order-a", cumulative=True)
    canceled = partial.model_copy(update={"status": "canceled", "commission": Decimal("3.75"), "other_fees": Decimal("2.00")})
    executions, issues = aggregate_executions([partial, canceled])
    assert not issues
    assert len(executions) == 1 and executions[0].quantity == 40
    assert executions[0].gross - executions[0].commission - executions[0].other_fees == Decimal("3994.25")
    separate = [trade(order_id="split", trade_id=str(index)) for index in range(2)]
    assert aggregate_executions(separate)[0][0].commission == Decimal("5.00")
    assert aggregate_executions([trade(fees_pending=True)])[0][0].fees_pending


def test_negative_holdings_and_selling_entire_position():
    action = ValuationEvidence(date=DAY, actual_date=DAY, security=CODE, actions_confirmed=True, source="no company actions")
    sell, _ = aggregate_executions([trade(side="sell")])
    assert project_holdings({CODE: 100}, sell, {CODE: action})[0] == {}
    assert project_holdings({CODE: 50}, sell, {CODE: action})[-1] == [f"negative-position:{CODE}"]
    assert project_holdings({CODE: 100}, sell, {})[-1] == [f"missing-actions:{CODE}"]
    calendar = LocalSessions({
        PREVIOUS: SimpleNamespace(actual_as_of=PREVIOUS, previous_as_of=None, is_session=True),
        DAY: SimpleNamespace(actual_as_of=DAY, previous_as_of=PREVIOUS, is_session=True),
    })
    result = TradingPnlQueries(None, lambda: date(2026, 11, 28))._value(
        DAY, {"opening_date": PREVIOUS}, calendar,
        {"opening": {CODE: 100}, "closing": {}, "previous_date": PREVIOUS.isoformat(), "executions": [],
         "actions": [], "issues": [], "buy_cost": "0", "sell_proceeds": "9810", "commission": "5",
         "other_fees": "0", "cash_adjustment": "0"},
        {(PREVIOUS, CODE): {"close": Decimal(98), "source": "fixture", "price_kind": "original-close"}},
    )
    assert result["pnl"] == "10.00" and not result["issues"]


def test_screenshot_rows_and_missing_context():
    words = [Word(x, y, 30, 31, value) for x, y, value in SYNTHETIC_LABELS]
    rows, hints = parse_trade_rows(words, 920, 770)
    assert len(rows) == 4 and len(hints) == 4
    assert Trade.model_validate(rows[0]["fields"]).amount == Decimal("9815.00")
    assert Trade.model_validate(rows[1]["fields"]).date == DAY
    assert rows[2]["fields"]["filled_quantity"] == 40
    assert rows[2]["fields"]["ordered_quantity"] == 100
    assert rows[3]["fields"]["filled_quantity"] is None
    unreadable = [word for word in words if word.text != "全部成交"]
    rows, _ = parse_trade_rows(unreadable, 920, 770, status_words=[Word(40, 330, 100, 31, "全部交成")])
    assert rows[0]["fields"]["status"] == "filled"
    assert rows[1]["fields"]["status"] == ""
    cropped, _ = parse_trade_rows(words[6:14], 920, 770)
    assert cropped[0]["fields"]["date"] == ""
    with pytest.raises(ValidationError):
        Trade.model_validate({**rows[0]["fields"], "amount": "9999.00"})
    with pytest.raises(ScreenshotError, match="无法解码"):
        ScreenshotRecognizer()(b"not a screenshot")


def test_trade_location_recovers_incomplete_row_without_merging_adjacent_trades():
    words = [Word(x, y, 30, 31, value) for x, y, value in RECOVERY_LABELS]
    rows, hints = parse_trade_rows(words, 920, 550)
    assert [row["fields"]["amount"] for row in rows] == [amount for _, amount in RECOVERY_ANNOTATIONS]
    assert all(row["region"][0] <= (y + 15) / 550 <= row["region"][1]
               for row, (y, _) in zip(rows, RECOVERY_ANNOTATIONS, strict=True))
    first, second, third = (row["fields"] for row in rows)
    assert (first["date"], first["side"], first["security"], first["status"]) == (DAY.isoformat(), "buy", "", "")
    assert second["name"] == "中科曙先" and second["security"] == CODE
    assert third["side"] == "sell"
    assert hints == ["识别到今日盈亏摘要，请核对其交易日和估值时点", "2026年03月2笔", "2026年01月"]
    legacy, _ = parse_trade_rows_legacy(words, 920, 550)
    assert [row["fields"]["amount"] for row in legacy] == ["9796.00", "9800.00"]


def test_optional_ocr_timeout_keeps_located_trades(monkeypatch):
    ocr = ScreenshotRecognizer()
    words = [Word(x, y, 30, 31, value) for x, y, value in RECOVERY_LABELS]
    deadlines = []

    def recognize(_image, languages, deadline):
        deadlines.append(deadline)
        if languages == "chi_sim":
            raise ScreenshotTimeout("识别超时")
        return words

    monkeypatch.setattr(ocr, "_recognize", recognize)
    image = io.BytesIO()
    Image.new("RGB", (920, 550), "white").save(image, format="PNG")
    assert len(ocr(image.getvalue()).rows) == 3
    assert len(deadlines) == 3 and len(set(deadlines)) == 1
    with pytest.raises(ScreenshotTimeout):
        ocr.legacy(image.getvalue())


def test_real_local_ocr_on_synthetic_layout():
    executable = os.environ.get("TRADING_PNL_TEST_TESSERACT")
    if not executable:
        pytest.skip("set TRADING_PNL_TEST_TESSERACT to verify local Chinese OCR")
    parsed = ScreenshotRecognizer(executable)(synthetic_image())
    assert len(parsed.rows) == 4
    assert [row["fields"]["status"] for row in parsed.rows] == ["filled", "filled", "partial", "canceled"]
    assert Trade.model_validate(parsed.rows[0]["fields"]).amount == Decimal("9815.00")
    assert Trade.model_validate(parsed.rows[1]["fields"]).amount == Decimal("9796.00")


def test_ocr_limits_and_timeout(monkeypatch):
    import subprocess

    from src.market_environment.domain.models.trading_pnl import MAX_IMAGE_BYTES

    with pytest.raises(ScreenshotError, match="5 MB"):
        ScreenshotRecognizer()(b"x" * (MAX_IMAGE_BYTES + 1))
    with io.BytesIO() as image:
        Image.new("RGB", (7, 7), "white").save(image, format="PNG")
        raw = image.getvalue()

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("tesseract", 1)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(ScreenshotError, match="识别超时"):
        ScreenshotRecognizer()(raw)


def test_ocr_pixel_and_candidate_limits(monkeypatch):
    from src.market_environment.infrastructure import trading_pnl_ocr

    image = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(image, format="PNG")
    recognizer = ScreenshotRecognizer()
    with monkeypatch.context() as limits:
        limits.setattr(trading_pnl_ocr, "MAX_PIXELS", 63)
        with pytest.raises(ScreenshotError, match="像素尺寸"):
            recognizer(image.getvalue())
    monkeypatch.setattr(recognizer, "_recognize", lambda *_: [])
    rows = [{"fields": {"status": "filled"}}] * 121
    monkeypatch.setattr(trading_pnl_ocr, "parse_trade_rows", lambda *_, **__: (rows, []))
    with pytest.raises(ScreenshotError, match="请按月份分段上传"):
        recognizer(image.getvalue())


def upgrade_ledger_revision(connection, revision):
    from importlib.util import module_from_spec, spec_from_file_location

    version = Path(__file__).resolve().parents[1] / "alembic/versions" / f"{revision}.py"
    spec = spec_from_file_location(revision, version)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        module.upgrade()


@pytest.fixture
def ledger_db(request):
    from uuid import uuid4

    url = os.environ.get("MARKET_ENVIRONMENT_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires isolated MARKET_ENVIRONMENT_TEST_DATABASE_URL")
    schema = f"pnl_{uuid4().hex}"
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        create_schema(engine)
        with engine.begin() as connection:
            revisions = ["0009_trading_pnl", "0010_pnl_calculation", "0011_pnl_account"]
            if getattr(request, "param", None) != "before-recognition":
                revisions.append("0012_pnl_recognition")
                if getattr(request, "param", None) != "before-review-notes":
                    revisions.append("0013_pnl_review_notes")
            revisions.append("0014_pnl_action_observations")
            if getattr(request, "param", None) != "before-review-closes":
                revisions.append("0015_pnl_review_closes")
            for revision in revisions:
                upgrade_ledger_revision(connection, revision)
                if revision == "0009_trading_pnl" and getattr(request, "param", False) is True:
                    connection.execute(text("UPDATE trading_pnl_state SET opening_date='2026-01-20', revision=4"))
                    connection.execute(text("INSERT INTO trading_pnl_coverage VALUES ('2026-01-21', 'no-trades')"))
                    evidence = ValuationEvidence.model_validate(valuation("2026-01-21", "102.50", cash="10"))
                    connection.execute(text("""INSERT INTO trading_pnl_valuations(as_of, security, data)
                                             VALUES ('2026-01-21', :security, CAST(:data AS jsonb))"""),
                                       {"security": CODE, "data": evidence.model_dump_json()})
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def fake_screenshot(blob: bytes) -> Screenshot:
    fields = trade().model_dump(mode="json")
    rows = [{"fields": fields, "raw": "识别草稿", "region": [0.1, 0.2]}]
    if blob == b"two-records":
        rows.append({"fields": trade(price="97.96", amount="9796.00").model_dump(mode="json"), "raw": "第二笔", "region": [0.3, 0.4]})
    return Screenshot(image_digest(blob), b"preview", "image/jpeg", rows, ["2026年01月2笔"])


def ledger_client(engine, recognizer=fake_screenshot, source=None, settled=date(2026, 11, 27), *, legacy=None,
                  today=date(2026, 11, 28)):
    app = FastAPI()
    app.include_router(router)
    store = trading_pnl_store(engine)
    clock = lambda: today
    queries = TradingPnlQueries(store, clock, lambda: settled)
    backfill_service = TradingPnlBackfill(store, queries, source) if source else None
    app.state.container = SimpleNamespace(
        reads=SimpleNamespace(trading_pnl=queries),
        commands=SimpleNamespace(
            trading_pnl=TradingPnlCommands(store, clock, recognizer, image_digest, recognize_legacy=legacy),
            trading_pnl_backfill=backfill_service,
            trading_pnl_calculation=TradingPnlCalculation(backfill_service) if backfill_service else None,
        ),
    )
    return TestClient(app)


def post(client, path, payload, status=200):
    response = client.post(f"/api/trading-pnl{path}", json=payload)
    assert response.status_code == status, response.text
    return response.json()


def get(client, path):
    response = client.get(f"/api/trading-pnl{path}")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def upload(client, blob):
    response = client.post("/api/trading-pnl/drafts", files=[("images", ("fixture.png", blob, "image/png"))])
    assert response.status_code == 200, response.text
    return response.json()


def seed_security_names(engine, records):
    with engine.begin() as connection:
        for n, (day, code, name, quality, provider, timestamp) in enumerate(records):
            revision = f"{provider}:fixture"
            sector = f"{880001 + n}.TI"
            params = {"revision": revision, "sector": sector, "provider": provider, "day": day, "security": code,
                      "name": name, "quality": quality, "timestamp": timestamp, "checksum": f"fixture-{n}"}
            connection.execute(text("""INSERT INTO ths_catalog_revisions(revision_id, provider,
                capability_revision, provider_timestamp, fetched_at, row_count, tag_counts_json, tag_checksums_json, checksum)
                VALUES (:revision, :provider, 'fixture', :timestamp, CURRENT_TIMESTAMP, 1, '{}'::jsonb, '{}'::jsonb, :checksum)
                ON CONFLICT DO NOTHING"""), params)
            connection.execute(text("""INSERT INTO ths_sector_identities(provider, thscode, first_seen_revision_id, created_at)
                VALUES (:provider, :sector, :revision, CURRENT_TIMESTAMP) ON CONFLICT DO NOTHING"""), params)
            connection.execute(text("""INSERT INTO ths_sector_memberships(provider, thscode, member_security_id,
                membership_as_of, source_revision, member_name, provider_timestamp, fetched_at, checksum, quality_status)
                VALUES (:provider, :sector, :security, :day, :revision, :name, :timestamp, CURRENT_TIMESTAMP, :checksum, :quality)
                ON CONFLICT DO NOTHING"""), params)


def name_evidence(day, code, name, *, quality="ok", provider="fuyao", actual=None):
    timestamp = datetime.combine(actual or day, time(1), tzinfo=ZoneInfo("Asia/Shanghai"))
    return day, code, name, quality, provider, timestamp


def confirmation(draft, key="confirmation_20260121", decision="add", count=None):
    rows = [row for image in draft["images"] for row in image["rows"]]
    return {"key": key, "revision": draft["revision"], "rows": [
        {"digest": row["digest"], "row_number": row["row_number"], "fields": row["fields"].copy(), "decision": decision}
        for row in rows[:count]
    ]}


def session(day, previous=None, is_session=True):
    return {"date": day, "actual_date": day, "previous_date": previous, "is_session": is_session, "source": "synthetic calendar"}


def valuation(day, close, shares=0, cash="0", kind="original-close"):
    return {"date": day, "actual_date": day, "security": CODE, "close": close,
            "price_kind": kind if close is not None else None, "actions_confirmed": True,
            "share_delta": shares, "cash_adjustment": cash, "source": "synthetic settlement"}


def set_up(client):
    post(client, "/opening", {"date": "2026-01-20", "positions": {}})
    post(client, "/evidence", {"sessions": [session("2026-01-20"), session("2026-01-21", "2026-01-20"),
        session("2026-01-22", "2026-01-21"), session("2026-01-23", "2026-01-22"),
        session("2026-01-26", is_session=False), session("2026-01-27", "2026-01-23")]})


def test_month_trade_records_paginate_by_date_and_id(ledger_db):
    records = [trade(date="2026-01-22", status="canceled", filled_quantity=0, price=None, amount=None),
               trade(), trade(price="97.96", amount="9796.00")]

    def recognize(blob):
        rows = [{"fields": row.model_dump(mode="json")} for row in records]
        return Screenshot(image_digest(blob), b"preview", "image/jpeg", rows, [])

    client = ledger_client(ledger_db, recognize)
    set_up(client)
    draft = upload(client, b"review-trade-records")
    assert get(client, "/trades?month=2026-01")["trades"] == []
    for row in draft["images"][0]["rows"]:
        row["fields"]["name"] = "样本股"
    post(client, f"/drafts/{draft['id']}/confirm", confirmation(draft))
    before = ""
    collected = []
    for _ in records:
        page = get(client, f"/trades?month=2026-01&limit=1{before}")
        collected.extend(page["trades"])
        cursor = page["next_before"]
        if cursor:
            before = f"&before_date={cursor['date']}&before_id={cursor['id']}"
    assert cursor is None
    assert [row["date"] for row in collected] == ["2026-01-22", "2026-01-21", "2026-01-21"]
    assert collected[0]["status"] == "canceled"
    single_day = get(client, "/days/2026-01-21")["trades"]
    assert [row["id"] for row in collected[1:]] == [row["id"] for row in reversed(single_day)]
    assert get(client, "/trades?month=2026-02") == {"trades": [], "next_before": None}
    for query in ("month=2026-13", "month=2026-01&limit=101", "month=2026-01&before_id=1",
                  "month=2026-01&before_date=2025-12-31&before_id=1"):
        assert client.get(f"/api/trading-pnl/trades?{query}").status_code == 422


def test_monthly_security_pnl_uses_exact_prices_and_reconciles_to_calendar(ledger_db):
    previous, monday, tuesday, wednesday, thursday, friday = (
        "2026-02-27", "2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05", "2026-03-06",
    )
    first, second, sold, bought, superseded = "000001.SZ", "000002.SZ", "000003.SZ", CODE, "000004.SZ"
    records = [
        trade(date=monday, security=sold, name="流水卖出股", side="sell", filled_quantity=1, price="10", amount="10"),
        trade(date=monday, name="流水买入股", price="10.60", filled_quantity=40, amount="424", commission="2", trade_id="first"),
        trade(date=monday, name="流水买入股", price="10.60", filled_quantity=60, amount="636", commission="3", trade_id="second"),
        trade(date=wednesday, security=superseded, price="10.60", amount="1060"),
        trade(date=friday, price="10.60", amount="1060"),
    ]

    def recognize(blob):
        recognized = records[:4] if blob == b"review-multiple-securities" else [trade(date=tuesday, name="仅草稿简称")]
        rows = [{"fields": row.model_dump(mode="json")} for row in recognized]
        return Screenshot(image_digest(blob), b"preview", "image/jpeg", rows, [])

    def close(day, code, price, **kwargs):
        return {**valuation(day, price, **kwargs), "security": code}

    client = ledger_client(ledger_db, recognize, settled=date.fromisoformat(thursday))
    post(client, "/opening", {"date": previous, "positions": {first: 1, second: 1, sold: 1}})
    listing = [previous, monday, tuesday, wednesday, thursday, friday]
    evidence = {
        "sessions": [session(day, listing[index - 1] if index else None) for index, day in enumerate(listing)],
        "valuations": (
            [close(previous, code, "10") for code in (first, second, sold, bought)]
            + [close(monday, first, "10.004"), close(monday, second, "10.004"), close(monday, sold, "9"),
               close(monday, bought, "10.50"), close(tuesday, first, "10.004", kind="suspended-valuation"),
               close(tuesday, second, "10.004", cash="1"), close(tuesday, bought, "10.50")]
        ),
    }
    post(client, "/evidence", evidence)
    draft = upload(client, b"review-multiple-securities")
    committed = post(client, f"/drafts/{draft['id']}/confirm", confirmation(draft))
    post(client, "/coverage", {"start": monday, "end": monday, "kind": "complete", "revision": committed["revision"]})
    upload(client, b"review-unconfirmed")
    seed_security_names(ledger_db, [
        name_evidence(date.fromisoformat(monday), sold, "成分卖出股"),
        name_evidence(date.fromisoformat(monday), first, "成分简称甲"),
        name_evidence(date.fromisoformat(monday), first, "成分简称乙"),
    ])
    with trading_pnl_store(ledger_db)(write=True) as repo:
        repo.set_calculation_horizon(committed["batch_id"], date.fromisoformat(thursday))
        digest = draft["images"][0]["digest"]
        revision = repo.state()["revision"]
        repo.put_trade(records[-1], digest, 100, None, revision)
        for number, (day, security, name) in enumerate([
            (monday, first, "有流水但成分冲突"),
            (monday, second, "流水简称甲"),
            (monday, second, "流水简称乙"),
            (monday, bought, "  流水买入股  "),
            (monday, bought, bought.lower()),
            (monday, bought, bought[:6]),
            (tuesday, bought, " \t "),
            (tuesday, "603019.SZ", "其他交易所简称"),
        ], start=101):
            canceled = trade(date=day, security=security, status="canceled", filled_quantity=0, price=None, amount=None)
            repo.put_trade(canceled.model_copy(update={"name": name}), digest, number, None, revision)
    post(client, "/evidence", {"valuations": [close(tuesday, bought, "10.50")]})

    statements = []

    def listener(conn, cursor, statement, *args):
        statements.append(statement.strip().split()[0])

    event.listen(ledger_db, "before_cursor_execute", listener)
    try:
        response = get(client, "/details?month=2026-03")
    finally:
        event.remove(ledger_db, "before_cursor_execute", listener)
    assert set(statements) <= {"SELECT", "SET", "SHOW"}
    days = {row["date"]: row for row in response["days"]}
    assert list(days) == [thursday, wednesday, tuesday, monday]
    rows = {row["security"]: row for row in days[monday]["securities"]}
    assert list(rows) == sorted((first, second, sold, bought))
    assert {code: row["name"] for code, row in rows.items()} == {
        first: None, second: None, sold: "成分卖出股", bought: "流水买入股",
    }
    assert [rows[code]["pnl"] for code in (first, second, sold, bought)] == ["0.01", "0.00", "-5.00", "-15.00"]
    assert all(row["historical_name_date"] is None for row in rows.values())
    assert rows[bought]["change_pct"] == "5.00" and rows[sold]["change_pct"] == "-10.00"

    rows = {row["security"]: row for row in days[tuesday]["securities"]}
    assert days[tuesday]["status"] == "estimated"
    assert rows[first]["change_pct"] is None and rows[first]["pnl"] == "0.00"
    assert rows[first]["change_issues"] == [{"side": "current", "date": tuesday,
                                             "reason": "suspended-no-close", "retry_on": None}]
    assert rows[second]["has_action"] and rows[second]["pnl"] == "1.00"
    assert rows[bought]["change_pct"] == "0.00" and rows[bought]["pnl"] == "0.00"
    assert rows[bought]["name"] == "流水买入股"
    assert rows[bought]["historical_name_date"] == monday
    assert "603019.SZ" not in rows
    assert all(row["pnl"] is None for row in days[wednesday]["securities"])
    assert superseded in {row["security"] for row in days[wednesday]["securities"]}
    assert days[thursday]["issues"] and days[thursday]["securities"] == []

    calendar = {row["date"]: row for row in get(client, "/months/2026-03")["days"]}
    for as_of in (monday, tuesday):
        expected = calendar[as_of]["pnl"] or calendar[as_of]["estimated_pnl"]
        assert expected is not None
        assert sum(Decimal(row["pnl"]) for row in days[as_of]["securities"]) == Decimal(expected)
        day = get(client, f"/days/{as_of}")
        assert day["status"] == days[as_of]["status"] and expected == (day["pnl"] or day["estimated_pnl"])


def test_detail_names_use_most_recent_valid_trade_before_each_day(ledger_db):
    opening, first, draft_day, last_month = "2026-02-24", "2026-02-25", "2026-02-26", "2026-02-27"
    monday, rename, wednesday, thursday, future = "2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05", "2026-03-06"
    history_conflict, same_day_conflict, missing, board = "000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"
    held = (history_conflict, same_day_conflict, missing, board)

    def recognize(blob):
        pending = trade(date=draft_day, security=missing, name="草稿简称")
        return Screenshot(image_digest(blob), b"preview", "image/jpeg", [{"fields": pending.model_dump(mode="json")}], [])

    client = ledger_client(ledger_db, recognize, settled=date.fromisoformat(thursday))
    post(client, "/opening", {"date": opening, "positions": dict.fromkeys(held, 1)})
    draft = upload(client, b"pending-name")
    digest = draft["images"][0]["digest"]
    with trading_pnl_store(ledger_db)(write=True) as repo:
        revision = repo.state()["revision"]
        repo.put_trade(trade(date=first, name="旧简称", price="10", amount="1000"), digest, 1, None, revision)
        names = [
            (first, CODE, "  旧简称  "),
            (last_month, CODE, " \t "),
            (last_month, CODE, CODE.lower()),
            (last_month, CODE, CODE[:6]),
            (rename, CODE, "新简称"),
            (future, CODE, "未来改名"),
            (first, history_conflict, "更早的历史简称"),
            (last_month, history_conflict, "历史冲突甲"),
            (last_month, history_conflict, "历史冲突乙"),
            (first, same_day_conflict, "旧流水简称"),
            (monday, same_day_conflict, "当日冲突甲"),
            (monday, same_day_conflict, "当日冲突乙"),
            (future, missing, "未来流水简称"),
            (last_month, "000003.SH", "不同交易所简称"),
            (first, board, "历史流水简称"),
            (monday, board, "当日流水简称"),
        ]
        for number, (day, code, name) in enumerate(names, start=2):
            canceled = trade(date=day, security=code, status="canceled", filled_quantity=0, price=None, amount=None)
            repo.put_trade(canceled.model_copy(update={"name": name}), digest, number, None, revision)

    listing = [opening, first, draft_day, last_month, monday, rename, wednesday, thursday, future]
    evidence = post(client, "/evidence", {
        "sessions": [session(day, listing[index - 1] if index else None) for index, day in enumerate(listing)],
        "valuations": [{**valuation(day, "10"), "security": code}
                       for day in listing[:-1] for code in (*held, CODE)],
    })
    post(client, "/coverage", {"start": first, "end": thursday, "kind": "complete", "revision": evidence["revision"]})
    seed_security_names(ledger_db, [
        name_evidence(date.fromisoformat(last_month), missing, "跨日板块简称"),
        name_evidence(date.fromisoformat(monday), board, "当日板块简称"),
        name_evidence(date.fromisoformat(rename), board, "成分冲突甲"),
        name_evidence(date.fromisoformat(rename), board, "成分冲突乙"),
    ])

    path = "/details?month=2026-03"
    note_response = client.put(f"/api/trading-pnl/details/{monday}/{CODE}/note",
                               json={"text": "跨月持仓备注", "revision": 0})
    assert note_response.status_code == 200, note_response.text
    statements = []

    def capture(conn, cursor, statement, *args):
        statements.append(statement)

    def read_details(expected_history_queries):
        statements.clear()
        event.listen(ledger_db, "before_cursor_execute", capture)
        try:
            result = get(client, path)["days"]
        finally:
            event.remove(ledger_db, "before_cursor_execute", capture)
        assert {statement.split()[0] for statement in statements} <= {"SELECT", "SET", "SHOW"}
        assert sum("wanted.before_date" in statement for statement in statements) == expected_history_queries
        return {day["date"]: {row["security"]: row for row in day["securities"]} for day in result}

    days = read_details(expected_history_queries=1)

    def label(day, code):
        row = days[day][code]
        return row["name"], row["historical_name_date"]

    assert label(monday, CODE) == ("旧简称", first)
    assert label(rename, CODE) == ("新简称", None)
    assert label(wednesday, CODE) == label(thursday, CODE) == ("新简称", rename)
    assert label(monday, board) == ("当日板块简称", None)
    assert label(rename, board) == (None, None)
    assert label(monday, history_conflict) == (None, None)
    assert label(monday, same_day_conflict) == (None, None)
    assert all(label(day, missing) == (None, None) for day in days)
    assert future not in days
    assert days[monday][CODE]["note"] == note_response.json()
    assert days[monday][CODE]["change_pct"] == "0.00"

    # With same-day evidence available throughout, names change without a history read.
    seed_security_names(ledger_db, [name_evidence(date.fromisoformat(day), code, "补充的当日成分简称")
                                    for day, rows in days.items() for code in rows])
    same_day = read_details(expected_history_queries=0)
    assert same_day[thursday][CODE]["name"] == "补充的当日成分简称"
    assert same_day[thursday][CODE]["historical_name_date"] is None
    for day, rows in days.items():
        for code, row in rows.items():
            for field in ("pnl", "change_pct", "note"):
                assert row[field] == same_day[day][code][field]


@pytest.mark.parametrize("ledger_db", ["before-review-notes"], indirect=True)
def test_review_note_migration_versions_and_replay(ledger_db):
    client = ledger_client(ledger_db)
    set_up(client)
    draft = upload(client, b"review-note-migration")
    committed = post(client, f"/drafts/{draft['id']}/confirm", confirmation(draft))
    identifier = committed["saved"][0]["id"]
    original = get(client, f"/days/{DAY}")
    with ledger_db.begin() as connection:
        upgrade_ledger_revision(connection, "0013_pnl_review_notes")
    other_client = ledger_client(ledger_db)
    assert get(other_client, f"/days/{DAY}") == original
    assert get(client, "/trades?month=2026-01")["trades"][0]["id"] == identifier
    path = f"/api/trading-pnl/details/{DAY}/{CODE}/note"

    def read_note(client):
        days = get(client, "/details?month=2026-01")["days"]
        return next((row["note"] for day in days if day["date"] == str(DAY)
                     for row in day["securities"] if row["security"] == CODE), None)

    def put(client, revision, body, status=200, url=path):
        response = client.put(url, json={"text": body, "revision": revision})
        assert response.status_code == status, response.text
        return response.json()

    assert read_note(client) == {"text": "", "revision": 0}
    assert put(client, 0, "观察承接\n<em>原文</em>") == {"text": "观察承接\n<em>原文</em>", "revision": 1}
    assert read_note(other_client)["revision"] == 1
    assert put(other_client, 1, "继续观察")["revision"] == 2
    assert put(client, 1, "旧页面", 409)["detail"]["note"] == {"text": "继续观察", "revision": 2}
    assert get(client, f"/days/{DAY}") == original
    assert read_note(client)["text"] == "继续观察"
    put(client, 2, "字" * 1001, 422)
    put(client, 2, "A\0B", 422)
    put(client, 2, "无效", 422, path.replace(CODE, "XYZ"))
    put(client, 2, "无效", 422, path.replace(str(DAY), "2026-02-30"))
    put(client, 0, "无持仓", 404, path.replace(CODE, "000001.SZ"))

    evidence_revision = post(client, "/evidence", {"valuations": [valuation(str(DAY), "102.50")]})["revision"]
    post(client, "/coverage", {"start": str(DAY), "end": str(DAY), "kind": "complete", "revision": evidence_revision})
    assert get(client, f"/days/{DAY}")["status"] == "ok"
    assert read_note(client)["revision"] == 2
    correction = f"/trades/{identifier}/correction"
    moved = trade(date="2026-01-22").model_dump(mode="json")
    revision = get(client, f"/days/{DAY}")["trades"][0]["revision"]
    post(client, correction, {"trade": moved, "revision": revision})
    assert read_note(client) is None
    days = get(client, "/details?month=2026-01")["days"]
    next_day = next(day for day in days if day["date"] == "2026-01-22")
    assert next_day["securities"][0]["note"] == {"text": "", "revision": 0}
    put(client, 2, "记录已移除", 404)
    revision = get(client, "/days/2026-01-22")["trades"][0]["revision"]
    post(client, correction, {"trade": trade().model_dump(mode="json"), "revision": revision})
    assert read_note(client)["text"] == "继续观察"
    assert put(client, 2, "") == {"text": "", "revision": 3}
    assert read_note(other_client) == {"text": "", "revision": 3}


@pytest.mark.parametrize("ledger_db", [True], indirect=True)
def test_funding_confirmation_preserves_existing_ledger_and_audits_changes(ledger_db):
    client = ledger_client(ledger_db, settled=DAY)
    store = trading_pnl_store(ledger_db)
    day = DAY.isoformat()
    with store() as repo:
        assert repo.funding(PREVIOUS, DAY) == {}
        assert repo.coverage(DAY, DAY)[DAY] == "no-trades"
    revision = post(client, "/evidence", {"sessions": [session(PREVIOUS.isoformat()), session(day, PREVIOUS.isoformat())]})["revision"]
    saved = post(client, "/funding", {"revision": revision, "opening_cash": "100000.00", "as_of": day, "net_funding": "0"})
    for body, status in [
        ({"revision": revision, "opening_cash": "999"}, 409),
        ({"revision": saved["revision"], "as_of": "2026-01-22", "net_funding": "0"}, 422),
        ({"revision": saved["revision"], "opening_cash": "1.001"}, 422),
    ]:
        assert client.post("/api/trading-pnl/funding", json=body).status_code == status
    post(client, "/funding", {"revision": saved["revision"], "as_of": day, "net_funding": "-123.45"})
    with store() as repo:
        assert repo.funding(PREVIOUS, DAY) == {PREVIOUS: Decimal("100000.00"), DAY: Decimal("-123.45")}
        assert repo.coverage(DAY, DAY)[DAY] == "no-trades"
    with ledger_db.connect() as connection:
        result = connection.execute(text("SELECT data FROM trading_pnl_audit ORDER BY revision DESC LIMIT 1")).scalar_one()
    assert result["changes"][day] == {"before": "0.00", "after": "-123.45"}


def test_account_overview_uses_latest_date_and_independent_evidence(ledger_db):
    second = date(2026, 1, 22)
    third = date(2026, 1, 23)
    market = FixtureMarketEvidence([])
    client = ledger_client(ledger_db, source=market, settled=third)
    day = DAY.isoformat()
    set_up(client)
    uploaded = upload(client, b"account-trade")
    post(client, f"/drafts/{uploaded['id']}/confirm", confirmation(uploaded))
    latest = get(client, "/months/2026-01")
    post(client, "/coverage", {"start": day, "end": third.isoformat(), "kind": "complete", "revision": latest["revision"]})
    post(client, "/evidence", {"valuations": [
        valuation(day, "98.50"), valuation(second.isoformat(), None, cash="10"),
        valuation(third.isoformat(), None),
    ]})
    blocked = get(client, "/months/2025-05")["account_summary"]
    assert blocked["total_assets"]["amount"] is None
    assert f"missing-close:{third.isoformat()}:{CODE}" in blocked["total_assets"]["issues"]
    post(client, "/evidence", {"valuations": [valuation(third.isoformat(), "100")]})
    overview = get(client, "/months/2025-05")["account_summary"]
    assert overview["as_of"] == third.isoformat()
    assert overview["market_value"]["amount"] == "10000.00"
    assert overview["total_pnl"]["amount"] == "190.00"
    assert overview["total_assets"]["issues"] == ["opening-cash-missing"]
    revision = get(client, "/months/2026-01")["revision"]
    revision = post(client, "/funding", {"revision": revision, "opening_cash": "10000"})["revision"]
    defaulted = get(client, "/months/2025-05")["account_summary"]
    assert defaulted["total_assets"] == {"amount": "10190.00", "status": "ok", "issues": []}
    assert defaulted["net_funding"] is None
    assert defaulted["effective_net_funding"] == "0.00"
    assert defaulted["net_funding_confirmed_as_of"] is None
    with trading_pnl_store(ledger_db)() as repo:
        assert repo.state()["revision"] == revision
        assert repo.funding(PREVIOUS, third) == {PREVIOUS: Decimal("10000.00")}
        assert repo.latest_net_funding(PREVIOUS, third) is None
    post(client, "/funding", {"revision": revision, "as_of": third.isoformat(), "net_funding": "-100"})
    updated = get(client, "/months/2026-01")["account_summary"]
    assert updated["total_assets"]["amount"] == "10090.00"
    assert updated["total_pnl"] == overview["total_pnl"]
    assert updated["market_value"] == overview["market_value"]
    assert market.calls == []


def test_account_overview_carries_latest_confirmed_net_funding_across_settled_days(ledger_db):
    second, third, fourth = (date(2026, 1, day) for day in (22, 23, 27))
    market = FixtureMarketEvidence([])
    client = ledger_client(ledger_db, source=market, settled=fourth)
    set_up(client)
    revision = get(client, "/months/2026-01")["revision"]
    revision = cover(client, DAY.isoformat(), revision, kind="no-trades", end=fourth.isoformat())

    def confirm(day, amount, **fields):
        nonlocal revision
        revision = post(client, "/funding", {"revision": revision, "as_of": day.isoformat(),
                                            "net_funding": amount, **fields})["revision"]

    def summary_at(day):
        view = ledger_client(ledger_db, source=market, settled=day)
        month = get(view, "/months/2026-01")
        assert month["revision"] == revision
        assert month["account_summary"]["as_of"] == day.isoformat()
        return month["account_summary"]

    def funding_used(summary):
        return (summary["net_funding"], summary["effective_net_funding"], summary["net_funding_confirmed_as_of"],
                summary["total_assets"]["amount"])

    confirm(DAY, "1000", opening_cash="10000")
    confirm(third, "-120")
    assert funding_used(summary_at(second)) == (None, "1000.00", DAY.isoformat(), "11000.00")
    assert funding_used(summary_at(third)) == ("-120.00", "-120.00", third.isoformat(), "9880.00")
    assert funding_used(summary_at(fourth)) == (None, "-120.00", third.isoformat(), "9880.00")
    confirm(third, "0")
    assert funding_used(summary_at(third)) == ("0.00", "0.00", third.isoformat(), "10000.00")
    assert funding_used(summary_at(fourth)) == (None, "0.00", third.isoformat(), "10000.00")
    assert market.calls == []


def cover(client, day, revision, kind="complete", end=None):
    return post(client, "/coverage", {"start": day, "end": end or day, "revision": revision, "kind": kind})["revision"]


def test_settlement_screenshot_preview_and_confirm_with_isolated_postgres(ledger_db):
    from concurrent.futures import ThreadPoolExecutor

    executable = os.environ.get("TRADING_PNL_TEST_TESSERACT")
    labels = [
        (26, 25, "2026年01月"),
        (26, 92, "模拟买入"), (250, 92, "样本股票"), (560, 92, "100股"), (705, 92, "结算金额1835.02"),
        (26, 132, "01-21"), (250, 132, CODE), (560, 132, "18.30"), (735, 132, "全部成交"),
        (26, 196, "模拟卖出"), (250, 196, "样本股票"), (560, 196, "100股"), (705, 196, "结算金额"),
        (26, 236, "01-22"), (250, 236, CODE), (560, 236, "20.50"), (735, 236, "全部成交"),
        (26, 300, "模拟卖出"), (250, 300, "样本股票"), (560, 300, "100股"),
        (26, 340, "01-22"), (250, 340, CODE), (560, 340, "20.40"), (735, 340, "全部撤单"),
    ]
    def parse_fixture(blob):
        rows, hints = parse_trade_rows([Word(x, y, 25 * len(label), 25, label) for x, y, label in labels], 920, 405)
        return Screenshot(image_digest(blob), b"preview", "image/jpeg", rows, hints)

    client = ledger_client(ledger_db, ScreenshotRecognizer(executable) if executable else parse_fixture, settled=date(2026, 1, 22))
    set_up(client)
    blob = synthetic_image(labels, height=405, font_size=25) if executable else b"settlement-fixture"
    draft = upload(client, blob)
    draft_path = f'/drafts/{draft["id"]}'
    buy, sell, canceled = draft["images"][0]["rows"]
    assert buy["fields"]["amount"] == "1830.00" and buy["settlement_fee"] == "5.02"
    assert buy["screenshot_amount"] == "1835.02" and not buy["issues"]
    assert sell["fields"]["settlement_amount"] is None and sell["issues"]
    assert canceled["fields"]["filled_quantity"] == 0 and canceled["fields"]["status"] == "canceled"
    buy["fields"]["date"] = "2026-01-21"
    sell["fields"]["side"] = "sell"
    sell["fields"]["settlement_amount"] = "2043.97"
    canceled["fields"]["side"] = "sell"
    review = post(client, f"{draft_path}/preview", {"rows": [
        {"digest": row["digest"], "row_number": row["row_number"], "fields": row["fields"]} for row in (buy, sell, canceled)
    ]})
    assert review["images"][0]["rows"][1]["settlement_fee"] == "6.03"
    assert get(client, "/days/2026-01-21")["trades"] == []
    payload = confirmation(review, key="settlement_confirmation")
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(post, client, f"{draft_path}/confirm", payload) for _ in range(2)]
        first, replay = [future.result(timeout=10) for future in futures]
    assert first == replay and len(first["saved"]) == 3
    assert all(row["blocked"] for row in upload(client, blob)["images"][0]["rows"])

    revision = post(client, "/evidence", {"valuations": [
        valuation("2026-01-21", "20.00"), valuation("2026-01-22", None),
    ]})["revision"]
    cover(client, "2026-01-21", revision, end="2026-01-22")
    bought = get(client, "/days/2026-01-21")
    sold = get(client, "/days/2026-01-22")
    assert bought["components"]["buy_cost"] == "1835.02"
    assert sold["components"]["sell_proceeds"] == "2043.97"
    assert sold["executions"][0]["unallocated_fees"] == "6.03"
    assert get(client, "/months/2026-01")["account_summary"]["total_pnl"]["amount"] == "208.95"
    record = next(row for row in sold["trades"] if row["status"] == "filled")
    assert record["settlement_source"] == "user-confirmed"
    edited = trade(date="2026-01-22", side="sell", price="20.50", amount=None,
                   settlement_amount="2044.00", settlement_source="user-confirmed").model_dump(mode="json")
    post(client, f'/trades/{record["id"]}/correction', {"revision": record["revision"], "trade": edited})
    assert get(client, "/days/2026-01-22")["components"]["sell_proceeds"] == "2044.00"
    with ledger_db.connect() as connection:
        audit = connection.execute(text("SELECT data FROM trading_pnl_audit WHERE data->>'kind'='confirm'")).scalar_one()
    assert audit["decisions"][0]["fields"]["settlement_amount"] == "1835.02"


def test_http_import_value_and_rebuild_with_isolated_postgres(ledger_db):
    executable = os.environ.get("TRADING_PNL_TEST_TESSERACT")
    client = ledger_client(ledger_db, ScreenshotRecognizer(executable) if executable else fake_screenshot)
    set_up(client)
    blob = synthetic_image() if executable else b"two-records"
    draft = upload(client, blob)
    assert upload(client, blob)["id"] == draft["id"]
    assert get(client, "/days/2026-01-21")["trades"] == []
    image = draft["images"][0]
    assert client.get(f'/api/trading-pnl/drafts/{draft["id"]}/images/{image["digest"]}').status_code == 200
    payload = confirmation(draft, count=2)
    confirmed = post(client, f'/drafts/{draft["id"]}/confirm', payload)
    assert len(confirmed["saved"]) == 2
    assert post(client, f'/drafts/{draft["id"]}/confirm', payload) == confirmed
    assert client.get(f'/api/trading-pnl/drafts/{draft["id"]}/images/{image["digest"]}').status_code == 404
    repeat = upload(client, blob)
    assert all(row["blocked"] and row["matches"][0]["kind"] == "same-image" for row in repeat["images"][0]["rows"][:2])
    first = get(client, "/days/2026-01-21")
    assert first["pnl"] is None and len(first["trades"]) == 2
    cover(client, "2026-01-21", first["revision"])
    assert get(client, "/days/2026-01-21")["issues"] == [f"missing-close:2026-01-21:{CODE}"]
    revision = post(client, "/evidence", {"valuations": [valuation("2026-01-21", "100.00"), valuation("2026-01-22", "102.00"),
        valuation("2026-01-23", "52.00", shares=200, cash="10.00"), valuation("2026-01-27", "52.00", kind="suspended-valuation")]})["revision"]
    revision = cover(client, "2026-01-23", revision, "no-trades", end="2026-01-27")
    assert "prior-holdings-unconfirmed" in get(client, "/days/2026-01-23")["issues"]
    cover(client, "2026-01-22", revision, "no-trades")
    statements = []
    listener = lambda connection, cursor, sql, *args: statements.append(sql.lstrip().split()[0].upper())
    event.listen(ledger_db, "before_cursor_execute", listener)
    try:
        month = {item["date"]: item for item in get(client, "/months/2026-01")["days"]}
        first = get(client, "/days/2026-01-21?limit=1")
        second_page = get(client, f'/days/2026-01-21?limit=1&after={first["next_after"]}')
    finally:
        event.remove(ledger_db, "before_cursor_execute", listener)
    assert {"INSERT", "UPDATE", "DELETE", "CREATE"}.isdisjoint(statements)
    assert first["pnl"] == month["2026-01-21"]["pnl"] == "379.00"
    assert first["components"]["buy_cost"] == "19621.00"
    assert first["closing"][0]["quantity"] == 200
    assert len(first["trades"]) == len(second_page["trades"]) == 1
    assert month["2026-01-22"]["pnl"] == "400.00"
    assert month["2026-01-23"]["pnl"] == "410.00"
    assert month["2026-01-26"]["status"] == "closed"
    assert month["2026-01-27"]["pnl"] == "0.00"

    post(client, "/evidence", {"valuations": [{**valuation("2026-01-21", None), "source": "separate company action report"}]})
    assert get(client, "/days/2026-01-21")["closing"][0]["source"] == "synthetic settlement"

    record = first["trades"][0]
    corrected = trade(date="2026-01-22").model_dump(mode="json")
    correction = post(client, f'/trades/{record["id"]}/correction', {"revision": record["revision"], "trade": corrected})
    assert correction["affected_dates"] == ["2026-01-21", "2026-01-22"]
    revision = correction["revision"]
    assert get(client, "/days/2026-01-21")["coverage"] is None
    assert get(client, "/days/2026-01-22")["coverage"] is None
    cover(client, "2026-01-21", revision, end="2026-01-22")
    assert get(client, "/days/2026-01-21")["pnl"] == "199.00"
    assert get(client, "/days/2026-01-22")["pnl"] == "580.00"


class FixtureMarketEvidence:
    def __init__(self, days):
        self.days = tuple(date.fromisoformat(day) for day in days)
        self.prices = {}
        self.calls = []
        self.before_history = lambda: None
        self.before_actions = lambda: None
        self.actions = ()

    def corporate_actions(self, security, start, end):
        self.calls.append(("actions", security, start.isoformat(), end.isoformat()))
        self.before_actions()
        return PnlCorporateActions(security, start, end, "Fuyao actions fixture", tuple(
            action for action in self.actions if start <= action.date <= end
        ))

    def trading_days(self):
        self.calls.append(("calendar",))
        return self.days

    def closes(self, security, start, end):
        self.calls.append((security, start.isoformat(), end.isoformat()))
        self.before_history()
        return PnlHistory(tuple(ValuationEvidence(
            date=day, actual_date=day, security=security, close=price, price_kind="original-close", source="Fuyao fixture",
        ) for day, price in self.prices.items() if start <= day <= end))


@pytest.mark.parametrize("entry", ["scheduled", "import", "history"])
def test_pnl_review_close_coverage_for_fills_and_holdings(ledger_db, entry):
    previous, target = date(2026, 2, 27), date(2026, 3, 2)
    prior_day, trade_day = previous.isoformat(), target.isoformat()
    sold, held, intraday, canceled = ("000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ")
    records = [
        trade(date=target),
        trade(date=target, security=sold, side="sell"),
        trade(date=target, security=intraday),
        trade(date=target, security=intraday, side="sell"),
        trade(date=target, security=canceled, status="canceled", filled_quantity=0, price=None, amount=None),
    ]

    def recognize(blob):
        return Screenshot(image_digest(blob), b"preview", "image/jpeg",
                          [{"fields": record.model_dump(mode="json")} for record in records], [])

    def close(day, code, price, **kwargs):
        return {**valuation(day, price, **kwargs), "security": code}

    market = FixtureMarketEvidence([prior_day, trade_day])
    market.prices = {previous: "100", target: "103"}
    client = ledger_client(ledger_db, recognize, market, settled=target)
    post(client, "/opening", {"date": prior_day, "positions": {sold: 100, held: 100}})
    post(client, "/evidence", {
        "sessions": [session(prior_day), session(trade_day, prior_day)],
        "valuations": [
            close(prior_day, sold, "100"), close(prior_day, held, "100"), close(trade_day, held, "100"),
            close(trade_day, sold, None), close(trade_day, CODE, "103"),
        ],
    })
    draft = upload(client, b"review-close-trades")
    saved = post(client, f"/drafts/{draft['id']}/confirm", confirmation(draft))
    confirmed = post(client, "/coverage", {"start": trade_day, "end": trade_day, "kind": "complete", "revision": saved["revision"]})

    def rows():
        day, = get(client, "/details?month=2026-03")["days"]
        return {row["security"]: row for row in day["securities"]}

    initial = rows()
    assert {code: row["change_pct"] for code, row in initial.items()} == {
        CODE: None, sold: None, held: "0.00", intraday: None,
    }
    assert all(row["pnl"] is not None for row in initial.values())
    assert initial[CODE]["change_issues"] == [{"side": "previous", "date": prior_day, "reason": "close-missing", "retry_on": None}]
    assert initial[sold]["change_issues"] == [{"side": "current", "date": trade_day, "reason": "close-missing", "retry_on": None}]
    if entry == "scheduled":
        result = client.app.state.container.commands.trading_pnl_calculation.run_scheduled(target)
    elif entry == "history":
        payload = {"start": trade_day, "end": trade_day, "scope": "review-closes", "revision": confirmed["revision"]}
        post(client, "/evidence/fuyao", {**payload, "revision": 0}, 409)
        post(client, "/evidence/fuyao", {**payload, "end": "2026-03-03"}, 422)
        statements = []

        def capture(connection, cursor, statement, *args):
            statements.append(statement.split()[0])

        event.listen(ledger_db, "before_cursor_execute", capture)
        try:
            preview = post(client, "/evidence/fuyao", {**payload, "preview": True})
        finally:
            event.remove(ledger_db, "before_cursor_execute", capture)
        assert set(statements) <= {"SELECT", "SET", "SHOW"}
        assert not market.calls
        assert preview["status"] == "preview" and preview["calendar_gaps"] == []
        assert {(item["date"], item["security"]) for item in preview["missing_closes"]} == {
            (prior_day, CODE), (trade_day, sold), (prior_day, intraday), (trade_day, intraday),
        }
        assert all(item["review_dates"] == [trade_day] for item in preview["missing_closes"])
        before = get(client, f"/days/{trade_day}")
        result = post(client, "/evidence/fuyao", payload)
        assert (result["added"], result["retryable"], result["unavailable"]) == (4, 0, 0)
        assert post(client, "/evidence/fuyao", payload)["added"] == 0
        assert get(client, f"/days/{trade_day}") == before
    else:
        result = post(client, f"/calculations/{saved['batch_id']}", {})
    assert result["status"] == "complete"
    refreshed = rows()
    assert {code: row["change_pct"] for code, row in refreshed.items()} == {
        CODE: "3.00", sold: "3.00", held: "0.00", intraday: "3.00",
    }
    assert {code: row["pnl"] for code, row in refreshed.items()} == {code: row["pnl"] for code, row in initial.items()}
    assert set(market.calls) == {(CODE, prior_day, prior_day), (sold, trade_day, trade_day), (intraday, prior_day, trade_day)}
    with trading_pnl_store(ledger_db)() as repo:
        assert (target, sold) not in TradingPnlQueries._prices(repo, {}, target, target, keys={(target, sold)})
        assert repo.review_prices({(target, sold)})[target, sold]["close"] == Decimal("103")


@pytest.mark.parametrize("corrected", [False, True])
def test_pnl_review_retries_without_reopening_calculated_pnl(ledger_db, corrected):
    next_day = date(2026, 1, 22)
    opening, first, later = PREVIOUS.isoformat(), DAY.isoformat(), next_day.isoformat()
    replacement = "600000.SH"
    market = FixtureMarketEvidence([opening, first, later])
    market.prices[PREVIOUS] = "100"
    client = ledger_client(ledger_db, source=market, settled=next_day)
    calculation = client.app.state.container.commands.trading_pnl_calculation
    post(client, "/opening", {"date": opening, "positions": {}})
    post(client, "/evidence", {"sessions": [session(opening), session(first, opening), session(later, first)],
        "valuations": [
            valuation(first, "101"), valuation(later, "102"),
            {**valuation(first, "101"), "security": replacement}, {**valuation(later, "102"), "security": replacement},
        ]})
    draft = upload(client, b"review-retry")
    saved = post(client, f"/drafts/{draft['id']}/confirm", confirmation(draft))
    post(client, "/coverage", {"start": first, "end": first, "kind": "complete", "revision": saved["revision"]})

    def limited():
        raise PnlMarketEvidenceError("fuyao-history-rate-limited")

    market.before_history = limited
    first_run = calculation.run_scheduled(DAY)
    assert first_run["status"] == "complete" and not first_run["missing"]
    initial = get(client, "/details?month=2026-01")["days"][-1]["securities"][0]
    assert initial["change_issues"] == [{
        "side": "previous", "date": opening, "reason": "fuyao-history-rate-limited", "retry_on": later,
    }]
    assert initial["pnl"] is not None
    assert calculation.run_scheduled(DAY) == first_run
    assert market.calls == [(CODE, opening, opening)]

    if corrected:
        identifier = saved["saved"][0]["id"]
        post(client, f"/trades/{identifier}/correction", {
            "revision": saved["revision"], "trade": trade(security=replacement).model_dump(mode="json"),
        })
    market.before_history = lambda: None
    calculation.run_scheduled(next_day)
    refreshed, = get(client, "/details?month=2026-01")["days"][-1]["securities"]
    assert refreshed["security"] == (replacement if corrected else CODE)
    assert refreshed["change_pct"] == "1.00" and refreshed["change_issues"] == []
    assert refreshed["pnl"] == initial["pnl"]
    assert market.calls == [(CODE, opening, opening), (refreshed["security"], opening, opening)]


@pytest.mark.parametrize("ledger_db", ["before-review-closes"], indirect=True)
def test_pnl_review_close_migration_keeps_valuations(ledger_db):
    opening, target = PREVIOUS.isoformat(), DAY.isoformat()
    client = ledger_client(ledger_db, settled=DAY)
    post(client, "/opening", {"date": opening, "positions": {CODE: 100}})
    evidence = post(client, "/evidence", {"sessions": [session(opening), session(target, opening)], "valuations": [
        valuation(opening, "100"), valuation(target, "102"),
    ]})
    post(client, "/coverage", {"start": target, "end": target, "kind": "no-trades", "revision": evidence["revision"]})
    before = get(client, f"/days/{target}")
    with ledger_db.begin() as connection:
        upgrade_ledger_revision(connection, "0015_pnl_review_closes")
    assert get(client, f"/days/{target}") == before
    row, = get(client, "/details?month=2026-01")["days"][0]["securities"]
    assert (row["change_pct"], row["pnl"], row["change_issues"]) == ("2.00", "200.00", [])


def test_pnl_review_close_backfill_rejects_in_flight_ledger_change(ledger_db):
    opening, target = PREVIOUS.isoformat(), DAY.isoformat()
    market = FixtureMarketEvidence([opening, target])
    market.prices[PREVIOUS] = "100"
    client = ledger_client(ledger_db, source=market, settled=DAY)
    post(client, "/opening", {"date": opening, "positions": {}})
    post(client, "/evidence", {"sessions": [session(opening)],
                               "valuations": [valuation(target, "102")]})
    draft = upload(client, b"review-close-in-flight")
    saved = post(client, f"/drafts/{draft['id']}/confirm", confirmation(draft))
    identifier = saved["saved"][0]["id"]
    replacement = "600000.SH"
    revised = {}
    payload = {"start": target, "end": target, "scope": "review-closes", "revision": saved["revision"]}
    preview = post(client, "/evidence/fuyao", {**payload, "preview": True})
    assert preview["calendar_gaps"] == [{"date": target, "securities": [CODE]}]
    assert preview["missing_closes"] == [] and not market.calls
    unresolved, = get(client, "/details?month=2026-01")["days"][0]["securities"]
    assert unresolved["change_issues"] == [{"side": "calendar", "date": target, "reason": "calendar-unverified"}]
    calendar = post(client, "/evidence", {"sessions": [session(target, opening)]})
    payload["revision"] = calendar["revision"]

    def during_history():
        market.before_history = lambda: None
        revised.update(post(client, f"/trades/{identifier}/correction", {
            "revision": saved["revision"], "trade": trade(security=replacement).model_dump(mode="json"),
        }))

    market.before_history = during_history
    post(client, "/evidence/fuyao", payload, 409)
    with trading_pnl_store(ledger_db)() as repo:
        assert repo.review_prices({(PREVIOUS, CODE)}) == {}
    preview = post(client, "/evidence/fuyao", {**payload, "revision": revised["revision"], "preview": True})
    assert {row["security"] for row in preview["missing_closes"]} == {replacement}
    assert post(client, "/evidence/fuyao", {**payload, "revision": revised["revision"]})["added"] == 1


def test_scheduled_action_estimate_replays_three_holdings_without_confirming_actions(ledger_db):
    following = date(2026, 1, 22)
    opening, day, later = (item.isoformat() for item in (PREVIOUS, DAY, following))
    codes = ("000823.SZ", "002579.SZ", "300324.SZ")
    market = FixtureMarketEvidence([opening, day, later])
    market.prices.update({DAY: "101", following: "102"})
    client = ledger_client(ledger_db, source=market, settled=following)
    post(client, "/opening", {"date": opening, "positions": dict.fromkeys(codes, 100)})
    seeded = post(client, "/evidence", {
        "sessions": [session(opening), session(day, opening), session(later, day)],
        "valuations": [
            {**valuation(as_of, close), "security": code}
            for as_of, close in ((opening, "100"), (later, "102")) for code in codes
        ],
    })
    cover(client, day, seeded["revision"], kind="no-trades", end=later)
    primary = client.app.state.container.commands.trading_pnl_calculation
    observation = PnlActionObservation(ACTION_ESTIMATE_ISSUE, "20260121", "a" * 64)
    outage = PnlActionObservation("action-observation-unavailable")
    returned = observation
    requested = []

    def observe(keys):
        requested.append(keys)
        return dict.fromkeys(keys, returned)

    calculation = TradingPnlCalculation(primary.backfill, action_observer=SimpleNamespace(observe=observe))
    computed = calculation.run_scheduled(DAY)
    assert computed["status"] == "partial"
    assert requested == [{(DAY, code) for code in codes}]
    daily = get(client, f"/days/{day}")
    assert (daily["status"], daily["pnl"], daily["estimated_pnl"]) == ("estimated", None, "300.00")
    assert daily["coverage"] == "no-trades" and not daily["actions"]
    assert daily["action_estimate_date"] == day
    month = get(client, "/months/2026-01")
    assert next(row for row in month["days"] if row["date"] == day)["estimated_pnl"] == "300.00"
    detail = next(row for row in get(client, "/details?month=2026-01")["days"] if row["date"] == day)
    assert sum(Decimal(row["pnl"]) for row in detail["securities"]) == Decimal("300.00")
    assert detail["action_estimate_date"] == day
    with calculation.store() as repo:
        assert all(not row.actions_confirmed for row in repo.valuations(DAY, DAY).values())

    assert calculation.run_scheduled(following)["status"] == "partial"
    daily = get(client, f"/days/{later}")
    assert daily["status"] == "estimated" and daily["action_estimate_date"] == day
    assert daily["pnl"] is None and daily["estimated_pnl"] == "300.00"
    assert get(client, "/months/2026-01")["account_summary"]["total_pnl"]["status"] == "estimated"

    returned = outage
    calculation.run_scheduled(DAY)
    daily = get(client, f"/days/{day}")
    assert daily["status"] == "insufficient" and daily["estimated_pnl"] is None
    assert len(daily["available_closes"]) == 3
    assert get(client, f"/days/{later}")["status"] == "insufficient"

    post(client, "/evidence", {"valuations": [{**valuation(day, None), "security": code} for code in codes]})
    for expected in (day, later):
        daily = get(client, f"/days/{expected}")
        assert (daily["status"], daily["pnl"], daily["estimated_pnl"]) == ("ok", "300.00", None)
        assert daily["coverage"] == "no-trades"


def test_scheduled_pnl_saves_candidate_closes_before_actions(ledger_db):
    second, bought = "600000.SH", "000001.SZ"
    opening, day = PREVIOUS.isoformat(), DAY.isoformat()
    market = FixtureMarketEvidence([opening, day])
    client = ledger_client(ledger_db, source=market, settled=DAY)
    calculation = client.app.state.container.commands.trading_pnl_calculation
    post(client, "/opening", {"date": opening, "positions": {CODE: 100, second: 100}})
    post(client, "/evidence", {
        "sessions": [session(opening), session(day, opening)],
        "valuations": [valuation(opening, "100"), {**valuation(opening, "100"), "security": second}],
    })

    def confirm_trade(blob, key, **fields):
        draft = upload(client, blob)
        request = confirmation(draft, key)
        request["rows"][0]["fields"] = trade(**fields).model_dump(mode="json")
        post(client, f"/drafts/{draft['id']}/confirm", request)

    confirm_trade(b"candidate-buy", "candidate_buy_first", security=bought)
    confirm_trade(b"candidate-sell", "candidate_sell_first", side="sell", security=second)
    market.prices[DAY] = "101"
    original = market.closes

    def closes(security, start, end):
        result = original(security, start, end)
        wrong_security = {**valuation(day, "999"), "security": "000002.SZ"}
        wrong_day = {**valuation("2026-01-22", "999"), "security": security}
        return PnlHistory((*result.values, ValuationEvidence.model_validate(wrong_security),
                           ValuationEvidence.model_validate(wrong_day)))

    market.closes = closes

    def before_actions():
        detail = get(client, f"/days/{day}")
        assert {row["security"] for row in detail["available_closes"]} == {CODE, second, bought}
        assert detail["estimated_pnl"] is None

    market.before_actions = before_actions
    assert calculation.run_scheduled(DAY)["status"] == "partial"
    post(client, "/evidence", {
        "valuations": [valuation(day, None), {**valuation(day, None), "security": second}],
    })
    detail = get(client, f"/days/{day}")
    assert detail["status"] == "estimated"
    assert {row["security"] for row in detail["closing"]} == {CODE, bought}
    assert detail["components"]["closing_value"] == "20200.00"
    assert [row["security"] for row in detail["available_closes"]] == [second]
    with calculation.store() as repo:
        assert set(repo.valuations(DAY, date(2026, 1, 22))) == {(DAY, code) for code in (CODE, second, bought)}


@pytest.mark.parametrize(("coverage", "reason"), [
    ("verified", None),
    ("empty", "fallback-action-coverage-unknown"),
    ("stale", "fallback-invalid-actions"),
    ("conflict", "fallback-conflicting-action"),
    ("event", "fallback-action-entitlement-unverified"),
    ("unavailable", "fallback-actions-unavailable"),
    ("known-event", "fuyao-action-entitlement-unverified"),
])
def test_scheduled_pnl_requires_verified_fallback_coverage(ledger_db, coverage, reason):
    opening, day = PREVIOUS.isoformat(), DAY.isoformat()
    market = FixtureMarketEvidence([opening, day])
    market.prices[DAY] = "101"
    client = ledger_client(ledger_db, source=market, settled=DAY)
    post(client, "/opening", {"date": opening, "positions": {CODE: 100}})
    post(client, "/evidence", {"sessions": [session(opening), session(day, opening)],
                               "valuations": [valuation(opening, "100")]})
    primary = client.app.state.container.commands.trading_pnl_calculation
    event = PnlCorporateAction(DAY, Decimal("0.50"), Decimal("0"))
    if coverage == "known-event":
        with primary.store(write=True) as repo:
            repo.save_action_events(PnlCorporateActions(CODE, DAY, DAY, "primary fixture", (event,)))
            repo.connection.execute(text("UPDATE trading_pnl_action_windows SET expires_at='2000-01-01'"))

    def primary_actions():
        raise PnlMarketEvidenceError("fuyao-action-coverage-unknown")

    market.before_actions = primary_actions
    fallback_calls = []

    def fallback(security, start, end):
        fallback_calls.append((security, start, end))
        if coverage == "unavailable":
            raise PnlMarketEvidenceError("fallback-actions-unavailable")
        return PnlCorporateActions(
            security, PREVIOUS if coverage == "stale" else start, end, "verified source fixture",
            (event,) if coverage == "event" else (),
            conflicts=frozenset({DAY}) if coverage == "conflict" else frozenset(),
            verified_no_event=frozenset() if coverage == "empty" else frozenset({DAY}),
        )

    calculation = TradingPnlCalculation(primary.backfill, action_fallback=SimpleNamespace(corporate_actions=fallback))
    result = calculation.run_scheduled(DAY)
    detail = get(client, f"/days/{day}")
    assert fallback_calls == [(CODE, DAY, DAY)]
    if reason:
        assert {"date": day, "reason": reason, "security": CODE} in result["missing"]
        assert detail["estimated_pnl"] is None and detail["available_closes"][0]["close"] == "101"
        assert f"{reason}:{CODE}" in detail["issues"]
        month = get(client, "/months/2026-01")
        assert month["holdings_recovery"]["fixes"] == [{
            "issue": f"{reason}:{CODE}", "kind": "retry" if coverage == "unavailable" else "review",
        }]
    else:
        assert result["status"] == "complete" and detail["estimated_pnl"] == "100.00"
        assert detail["actions"] == [{"security": CODE, "share_delta": 0,
                                      "cash_adjustment": "0.00", "source": "verified source fixture"}]
        assert calculation.run_scheduled(DAY) == result
        assert fallback_calls == [(CODE, DAY, DAY)]


@pytest.mark.parametrize(("verified", "observed", "covered", "expected"), [
    (True, False, True, "ok"),
    (True, False, False, "estimated"),
    (False, True, True, "estimated"),
    (False, False, True, "insufficient"),
])
def test_december_three_holdings_require_verified_action_coverage(ledger_db, verified, observed, covered, expected):
    previous, target = date(2026, 11, 30), date(2026, 12, 1)
    previous_day, day = previous.isoformat(), target.isoformat()
    positions = {"000823.SZ": 100, "002579.SZ": 200, "300324.SZ": 300}
    market = FixtureMarketEvidence([previous_day, day])
    market.prices[target] = "101"
    client = ledger_client(ledger_db, source=market, settled=target, today=target)
    post(client, "/opening", {"date": previous_day, "positions": positions})
    seeded = post(client, "/evidence", {
        "sessions": [session(previous_day), session(day, previous_day)],
        "valuations": [{**valuation(previous_day, "100"), "security": code} for code in positions],
    })
    if covered:
        cover(client, day, seeded["revision"], kind="no-trades")

    def unknown_primary():
        raise PnlMarketEvidenceError("fuyao-action-coverage-unknown")

    market.before_actions = unknown_primary
    fallback_calls = []

    def fallback(code, start, end):
        fallback_calls.append((code, start, end))
        return PnlCorporateActions(
            code, start, end, "固定备用覆盖样本", (),
            verified_no_event=frozenset({target}) if verified else frozenset(),
        )

    observer = SimpleNamespace(observe=lambda keys: dict.fromkeys(
        keys, PnlActionObservation(ACTION_ESTIMATE_ISSUE, "20261201", "a" * 64)
    )) if observed else None
    base = client.app.state.container.commands.trading_pnl_calculation
    calculation = TradingPnlCalculation(
        base.backfill, action_fallback=SimpleNamespace(corporate_actions=fallback), action_observer=observer,
    )
    result = calculation.run_scheduled(target)
    assert result["status"] == ("complete" if verified else "partial")
    assert set(fallback_calls) == {(code, target, target) for code in positions}
    if verified:
        assert calculation.run_scheduled(target) == result
        assert len(fallback_calls) == 3

    market_calls = list(market.calls)
    read_statements = []

    def capture(_connection, _cursor, statement, *_args):
        read_statements.append(statement.split()[0].upper())

    event.listen(ledger_db, "before_cursor_execute", capture)
    try:
        daily = get(client, f"/days/{day}")
        monthly = get(client, "/months/2026-12")
        detail, = get(client, "/details?month=2026-12")["days"]
    finally:
        event.remove(ledger_db, "before_cursor_execute", capture)
    assert read_statements and set(read_statements) <= {"SELECT", "SET", "SHOW"}
    assert market.calls == market_calls and len(fallback_calls) == 3
    tile = next(row for row in monthly["days"] if row["date"] == day)
    assert daily["status"] == tile["status"] == detail["status"] == expected
    assert daily["coverage"] == ("no-trades" if covered else None)
    assert daily["pnl"] == tile["pnl"] == ("600.00" if expected == "ok" else None)
    assert daily["estimated_pnl"] == tile["estimated_pnl"] == ("600.00" if expected == "estimated" else None)
    assert bool(daily["actions"]) is verified
    assert daily["action_estimate_date"] == (day if observed else None)
    rows = {row["security"]: row for row in detail["securities"]}
    assert set(rows) == set(positions)
    assert {row["change_pct"] for row in rows.values()} == {"1.00"}
    assert {row["security"]: row["close"] for row in daily["closing"] + daily["available_closes"]} == dict.fromkeys(positions, "101")
    if expected == "insufficient":
        assert all(row["pnl"] is None for row in rows.values())
        assert {f"fallback-action-coverage-unknown:{code}" for code in positions} <= set(daily["issues"])
    else:
        assert {code: Decimal(row["pnl"]) for code, row in rows.items()} == positions

    with calculation.store() as repo:
        evidence = repo.valuations(target, target)
        assert set(evidence) == {(target, code) for code in positions}
        assert {row.actions_confirmed for row in evidence.values()} == {verified}


def test_late_action_packet_recovers_on_same_day_without_market_recollection(ledger_db):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event
    from src.market_environment.application.commands import FullCollectionCommand, RecoverableCollectionSubmissionService
    from src.market_environment.application.commands.scheduled_trading_pnl import ScheduledTradingPnl
    from src.market_environment.bootstrap.registries import _postgres_repository_bundle
    from src.market_environment.infrastructure.persistence.postgres.connection import PostgresConnectionFactory
    from src.market_environment.infrastructure.persistence.postgres.unit_of_work import MarketEnvironmentUnitOfWork
    from src.market_environment.interfaces.http.dependencies import (
        get_automation_write_enabled, get_collection_queries, get_full_collection_commands,
    )
    from src.market_environment.interfaces.http.routers.collection import router as collection_router

    previous, target = date(2026, 12, 1), date(2026, 12, 2)
    current = datetime(2026, 12, 2, 15, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    positions = {"000823.SZ": 100, "002579.SZ": 200, "300324.SZ": 300}
    market = FixtureMarketEvidence([previous.isoformat(), target.isoformat()])
    market.prices[target] = "101"
    client = ledger_client(ledger_db, source=market, settled=target, today=target)
    reads = client.app.state.container.reads.trading_pnl
    reads.today = lambda: current.date()
    reads.market_now = lambda: current
    post(client, "/opening", {"date": previous.isoformat(), "positions": positions})
    seeded = post(client, "/evidence", {
        "sessions": [session(previous.isoformat()), session(target.isoformat(), previous.isoformat())],
        "valuations": [{**valuation(previous.isoformat(), "100"), "security": code} for code in positions],
    })
    cover(client, target.isoformat(), seeded["revision"], kind="no-trades")

    action_reason = "fuyao-action-coverage-unknown"
    observation = PnlActionObservation("action-observation-delayed", "20261201", "a" * 64)
    observations = []
    fetching, release = Event(), Event()

    def get_actions():
        raise PnlMarketEvidenceError(action_reason)

    def observe(keys):
        if keys:
            observations.append(set(keys))
            if observation.reason == ACTION_ESTIMATE_ISSUE:
                fetching.set()
                assert release.wait(10)
        return dict.fromkeys(keys, observation)

    market.before_actions = get_actions
    base = client.app.state.container.commands.trading_pnl_calculation
    calculation = TradingPnlCalculation(base.backfill, action_observer=SimpleNamespace(observe=observe))
    connections = PostgresConnectionFactory(ledger_db)

    def unit_of_work():
        return MarketEnvironmentUnitOfWork(connections, _postgres_repository_bundle)

    def get_run(run_id):
        with unit_of_work() as repo:
            run = repo.collection_runs.get_run(run_id)
            return SimpleNamespace(run=run, tasks=repo.collection_tasks.list_tasks(run_id)) if run else None

    market_runs = []

    def execute_market(run_id):
        market_runs.append(run_id)
        with ledger_db.begin() as db:
            db.execute(text("""UPDATE collection_tasks
                SET status='success', source='fixed-market', observations=1, settled=1
                WHERE run_id=:run"""), {"run": run_id})
            db.execute(text("UPDATE collection_runs SET status='partial' WHERE run_id=:run"), {"run": run_id})

    def submit(operation, *args):
        future = Future()
        future.set_result(operation(*args))
        return future

    queries = SimpleNamespace(get_run=get_run, collection_status=lambda day: {"datasets": []})
    commands = SimpleNamespace(prepare_run_submission=lambda run_id, **_: get_run(run_id).tasks,
                               execute_run=execute_market)
    scheduled = ScheduledTradingPnl(calculation, queries)
    queries.pnl_status = scheduled.status
    submission = RecoverableCollectionSubmissionService(
        unit_of_work, commands, queries, SimpleNamespace(submit=submit), clock=lambda: current,
        after_execution=scheduled.process,
    )
    full = FullCollectionCommand(unit_of_work, submission, queries, lambda: current, time(15, 10),
                                 scheduled_pnl=scheduled)
    client.app.include_router(collection_router)
    client.app.dependency_overrides.update({
        get_automation_write_enabled: lambda: True,
        get_collection_queries: lambda: queries,
        get_full_collection_commands: lambda: full,
    })

    def dispatch():
        response = client.post("/api/market-environment/collection-runs/full",
                               headers={"Idempotency-Key": "original-fixture-slot"})
        assert response.status_code == 200, response.text
        return response.json()

    first = dispatch()
    waiting = {"date": target.isoformat(), "status": "partial", "sameDayRetry": "awaiting-evidence"}
    assert first["pnlCalculation"] == waiting
    assert first["status"] == "partial"
    history_calls = list(market.calls)
    expected_keys = {(target, code) for code in positions}
    assert observations == [expected_keys]

    read_statements = []

    def capture(_connection, _cursor, statement, *_args):
        read_statements.append(statement.split()[0].upper())

    event.listen(ledger_db, "before_cursor_execute", capture)
    try:
        assert client.get(first["statusUrl"]).json()["pnlCalculation"] == waiting
        daily = get(client, f"/days/{target}")
        assert daily["same_day_retry"] == "awaiting-evidence"
        assert daily["pnl"] is None and daily["estimated_pnl"] is None
        current = current.replace(hour=17, minute=0)
        assert client.get(first["statusUrl"]).json()["pnlCalculation"]["sameDayRetry"] == "window-closed"
        assert get(client, f"/days/{target}")["same_day_retry"] == "window-closed"
        current += timedelta(days=1)
        assert client.get(first["statusUrl"]).json()["pnlCalculation"]["sameDayRetry"] == "window-closed"
    finally:
        event.remove(ledger_db, "before_cursor_execute", capture)
    assert read_statements and set(read_statements) <= {"SELECT", "SET", "SHOW"}
    assert observations == [expected_keys] and market.calls == history_calls

    current = datetime(2026, 12, 2, 16, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
    action_reason = "fuyao-actions-rate-limited"
    assert dispatch()["pnlCalculation"] == waiting
    assert observations == [expected_keys]
    action_reason = "fuyao-action-coverage-unknown"
    observation = PnlActionObservation("action-observation-event", "20261202", "b" * 64)
    current = current.replace(minute=30)
    assert dispatch()["pnlCalculation"] == {"date": target.isoformat(), "status": "partial"}
    assert get(client, f"/days/{target}")["estimated_pnl"] is None

    observation = PnlActionObservation(ACTION_ESTIMATE_ISSUE, "20261202", "c" * 64)
    current = current.replace(minute=50)
    with ThreadPoolExecutor(max_workers=1) as pool:
        replay = pool.submit(dispatch)
        try:
            assert fetching.wait(10)
            assert dispatch()["pnlCalculation"] == {"date": target.isoformat(), "status": "running"}
        finally:
            release.set()
        resumed = replay.result(timeout=10)
    assert resumed["runId"] == first["runId"]
    assert resumed["tasks"] == first["tasks"]
    assert market_runs == [first["runId"]]
    retries = market.calls[len(history_calls):]
    assert len(retries) == 9
    assert set(retries) == {("actions", code, target.isoformat(), target.isoformat()) for code in positions}
    assert observations == [expected_keys] * 3
    assert "sameDayRetry" not in resumed["pnlCalculation"]
    daily = get(client, f"/days/{target}")
    tile = next(row for row in get(client, "/months/2026-12")["days"] if row["date"] == target.isoformat())
    detail, = get(client, "/details?month=2026-12")["days"]
    assert daily["status"] == tile["status"] == detail["status"] == "estimated"
    assert daily["estimated_pnl"] == tile["estimated_pnl"] == "600.00"
    assert daily["pnl"] is None and daily["coverage"] == "no-trades"
    assert {row["security"]: Decimal(row["pnl"]) for row in detail["securities"]} == positions

    with calculation.store() as repo:
        evidence = repo.valuations(target, target)
        assert set(evidence) == {(target, code) for code in positions}
        assert not any(row.actions_confirmed for row in evidence.values())


def test_cross_month_holdings_gap_keeps_trades_and_funding_readable(ledger_db):
    dates = ["2026-03-26", "2026-03-27", "2026-03-30", "2026-04-01"]
    opening, bought, blocked, target = dates
    market = FixtureMarketEvidence(dates)
    client = ledger_client(ledger_db, source=market, settled=date.fromisoformat(target))
    post(client, "/opening", {"date": opening, "positions": {}})
    post(client, "/evidence", {
        "sessions": [session(opening), session(bought, opening), session(blocked, bought),
                     session("2026-03-31", is_session=False), session(target, blocked)],
        "valuations": [valuation(bought, "100"),
                       {**valuation(blocked, "101"), "actions_confirmed": False},
                       valuation(target, "103")],
    })
    draft = upload(client, b"continuity-fixture")
    confirm = confirmation(draft)
    confirm["rows"][0]["fields"] = trade(date=bought).model_dump(mode="json")
    saved = post(client, f"/drafts/{draft['id']}/confirm", confirm)
    post(client, "/funding", {"revision": saved["revision"], "opening_cash": "100000",
                              "as_of": target, "net_funding": "0"})
    computed = post(client, f"/calculations/{saved['batch_id']}", {})
    assert computed["status"] == "partial"
    before_read = market.calls.copy()
    day = get(client, f"/days/{blocked}")
    assert day["available_closes"][0]["close"] == "101"
    assert day["pnl"] is None and day["estimated_pnl"] is None
    assert get(client, f"/days/{bought}")["trades"][0]["id"] == saved["saved"][0]["id"]
    month = get(client, "/months/2026-04")
    target_day = next(row for row in month["days"] if row["date"] == target)
    assert target_day["blocking_holdings_date"] == blocked
    account = month["account_summary"]
    assert (account["as_of"], account["opening_cash"], account["net_funding"]) == (target, "100000.00", "0.00")
    assert account["holdings_gap"] == {"date": blocked, "issues": [f"missing-actions:{CODE}"]}
    assert month["holdings_recovery"] == {"date": blocked, "affected_days": 1, "fixes": [
        {"issue": f"missing-actions:{CODE}", "kind": "review"},
    ]}
    assert account["holdings_recovery"]["affected_days"] == 2
    assert account["coverage_gap_date"] == bought
    assert all(account[key]["amount"] is None for key in ("total_assets", "market_value", "total_pnl"))
    assert market.calls == before_read

    entitlements = {"valuations": [valuation(blocked, None, cash="20")]}
    for _ in range(2):
        post(client, "/evidence", entitlements)
        restored = get(client, "/months/2026-04")
        final = restored["account_summary"]
        assert restored["holdings_recovery"] is None
        assert final["holdings_recovery"] is None
        assert final["total_pnl"]["amount"] == "500.00"
        assert final["total_assets"]["amount"] == "100500.00"
        assert final["market_value"]["amount"] == "10300.00"
        assert all(final[key]["status"] == "estimated" for key in ("total_assets", "market_value", "total_pnl"))
        assert next(row for row in restored["days"] if row["date"] == target)["estimated_pnl"] == "200.00"
        assert get(client, f"/days/{target}")["estimated_pnl"] == "200.00"


def test_calculation_retries_earlier_price_gap_and_preserves_verified_prices(ledger_db):
    dates = ("2026-01-20", "2026-01-21", "2026-01-22", "2026-01-23", "2026-01-26")
    _, bought, held, sold, target = (date.fromisoformat(day) for day in dates)
    market = FixtureMarketEvidence(dates)
    client = ledger_client(ledger_db, source=market, settled=target)
    calc = client.app.state.container.commands.trading_pnl_calculation
    post(client, "/opening", {"date": dates[0], "positions": {}})
    post(client, "/evidence", {"sessions": [session(dates[0]), *[session(day, prior) for prior, day in zip(dates, dates[1:])]],
                              "valuations": [valuation(dates[1], "100"), valuation(dates[2], None),
                                             valuation(dates[3], "103"), valuation(dates[4], "106")]})
    draft = upload(client, b"two-records")
    data = confirmation(draft)
    data["rows"][1]["fields"] = trade(date=sold, side="sell").model_dump(mode="json")
    saved = post(client, f"/drafts/{draft['id']}/confirm", data)
    cover(client, bought.isoformat(), saved["revision"])

    def rate_limited():
        raise PnlMarketEvidenceError("fuyao-history-rate-limited")

    market.before_history = rate_limited
    first = calc.run_scheduled(held)
    assert first["status"] == "partial"
    assert {"date": held.isoformat(), "security": CODE, "reason": "fuyao-history-rate-limited"} in first["missing"]
    market.calls.clear()
    market.prices = {PREVIOUS: "99", held: "101"}
    market.before_history = lambda: None
    second = calc.run_scheduled(target)
    assert second["status"] == "complete"
    assert market.calls == [(CODE, PREVIOUS.isoformat(), held.isoformat())]
    assert get(client, f"/days/{bought}")["closing"][0]["close"] == "100"
    assert get(client, f"/days/{sold}")["opening"][0]["close"] == "101"
    assert get(client, f"/days/{target}")["estimated_pnl"] == "0.00"
    bought_review = next(day for day in get(client, "/details?month=2026-01")["days"] if day["date"] == bought.isoformat())
    assert bought_review["securities"][0]["change_pct"] == "1.01"


def test_batch_coverage_is_atomic_explicit_and_compatible_with_range_confirmation(ledger_db):
    days = ["2026-01-29", "2026-01-30", "2026-02-02", "2026-02-03"]
    client = ledger_client(ledger_db)
    post(client, "/opening", {"date": days[0], "positions": {}})
    post(client, "/evidence", {"sessions": [session(days[0]), *[session(day, prior) for prior, day in zip(days, days[1:])]]})
    draft = upload(client, b"two-records")
    data = confirmation(draft)
    for index, day in enumerate((days[1], days[3])):
        data["rows"][index]["fields"] = trade(date=day).model_dump(mode="json")
    confirmed = post(client, f"/drafts/{draft['id']}/confirm", data)
    path = f"/batches/{confirmed['batch_id']}/coverage"
    assert get(client, path) == {"revision": confirmed["revision"], "pending_dates": [days[1], days[3]]}
    post(client, path, {"dates": [days[1], days[2]], "revision": confirmed["revision"]}, 422)
    assert get(client, f"/days/{days[1]}")["coverage"] is None
    changed = post(client, path, {"dates": [days[3]], "revision": confirmed["revision"]})
    assert changed["confirmed_days"] == 1
    assert get(client, path) == {"revision": changed["revision"], "pending_dates": [days[1]]}
    post(client, path, {"dates": [days[1]], "revision": confirmed["revision"]}, 409)
    assert get(client, f"/days/{days[2]}")["coverage"] is None
    cover(client, days[1], changed["revision"])
    assert get(client, path)["pending_dates"] == []


def test_scheduled_pnl_full_endpoint_preserves_market_run_and_recovers(ledger_db):
    from concurrent.futures import Future
    from src.market_environment.application.commands import FullCollectionCommand, RecoverableCollectionSubmissionService
    from src.market_environment.application.commands.scheduled_trading_pnl import ScheduledTradingPnl
    from src.market_environment.bootstrap.registries import _postgres_repository_bundle
    from src.market_environment.infrastructure.persistence.postgres.connection import PostgresConnectionFactory
    from src.market_environment.infrastructure.persistence.postgres.unit_of_work import MarketEnvironmentUnitOfWork
    from src.market_environment.interfaces.http.dependencies import (
        get_automation_write_enabled, get_collection_queries, get_full_collection_commands,
    )
    from src.market_environment.interfaces.http.routers.collection import router as collection_router

    next_day = date(2026, 1, 22)
    other_holding = "600001.SH"
    market = FixtureMarketEvidence([PREVIOUS.isoformat(), DAY.isoformat(), next_day.isoformat()])
    market.prices[DAY] = "101"
    client = ledger_client(ledger_db, source=market, settled=next_day)
    post(client, "/opening", {"date": PREVIOUS.isoformat(), "positions": {CODE: 100, other_holding: 100}})
    post(client, "/evidence", {
        "sessions": [session(PREVIOUS.isoformat()), session(DAY.isoformat(), PREVIOUS.isoformat()),
                     session(next_day.isoformat(), DAY.isoformat())],
        "valuations": [valuation(PREVIOUS.isoformat(), "100"), valuation(DAY.isoformat(), None, cash="3"),
                       valuation(next_day.isoformat(), "103", cash="7"),
                       *({**valuation(day.isoformat(), "50"), "security": other_holding}
                         for day in (PREVIOUS, DAY, next_day))],
    })

    connections = PostgresConnectionFactory(ledger_db)
    uow = lambda: MarketEnvironmentUnitOfWork(connections, _postgres_repository_bundle)
    market_calls = []
    current = datetime(2026, 1, 21, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))

    def get_run(run_id):
        with uow() as repo:
            run = repo.collection_runs.get_run(run_id)
            return SimpleNamespace(run=run, tasks=repo.collection_tasks.list_tasks(run_id)) if run else None

    def execute_market(run_id):
        market_calls.append(run_id)
        with ledger_db.begin() as db:
            db.execute(text("""UPDATE collection_tasks
                SET status='success', source='fixed-market', observations=1, settled=1
                WHERE run_id=:run"""), {"run": run_id})
            db.execute(text("UPDATE collection_runs SET status='partial' WHERE run_id=:run"), {"run": run_id})

    def submit(operation, *args):
        future = Future()
        future.set_result(operation(*args))
        return future

    queries = SimpleNamespace(get_run=get_run, collection_status=lambda day: {"datasets": []})
    commands = SimpleNamespace(prepare_run_submission=lambda run_id, **_: get_run(run_id).tasks,
                               execute_run=execute_market)
    calc = client.app.state.container.commands.trading_pnl_calculation
    pnl = ScheduledTradingPnl(calc, queries)
    queries.pnl_status = pnl.status
    submission = RecoverableCollectionSubmissionService(
        uow, commands, queries, SimpleNamespace(submit=submit), clock=lambda: current,
        after_execution=pnl.process,
    )
    full = FullCollectionCommand(uow, submission, queries, lambda: current, time(15, 30), scheduled_pnl=pnl)
    client.app.include_router(collection_router)
    client.app.dependency_overrides.update({
        get_automation_write_enabled: lambda: True,
        get_collection_queries: lambda: queries,
        get_full_collection_commands: lambda: full,
    })

    def dispatch(key):
        resp = client.post("/api/market-environment/collection-runs/full", headers={"Idempotency-Key": key})
        assert resp.status_code == 200, resp.text
        return resp.json()

    # Leave the original day's rejected fetch retryable, while its market run stays terminal.
    def interrupted():
        raise RuntimeError("offline fixture interruption")

    market.before_history = interrupted
    first = dispatch("scheduled-ledger-test-first")
    assert first["pnlCalculation"] == {"date": DAY.isoformat(), "status": "retry"}
    assert first["status"] == "partial" and first["totalTasks"] == 7
    assert first["tasks"][0]["source"] == "fixed-market"
    assert client.get(first["statusUrl"]).json()["pnlCalculation"] == first["pnlCalculation"]
    assert market_calls == [first["runId"]]

    def set_lease(expired):
        with ledger_db.begin() as db:
            db.execute(text("""UPDATE trading_pnl_calculations SET token='worker-interrupted',
                expires_at=clock_timestamp() + (:seconds * interval '1 second'),
                result=jsonb_set(result, '{status}', '"running"') WHERE batch_id=:batch"""),
                {"seconds": -1 if expired else 600, "batch": f"scheduled:{DAY.isoformat()}"})

    set_lease(expired=False)
    calls_before = market.calls.copy()
    same_day = dispatch("scheduled-ledger-test-first")
    assert same_day["runId"] == first["runId"]
    assert same_day["pnlCalculation"]["status"] == "running"
    assert market.calls == calls_before
    set_lease(expired=True)
    assert client.get(first["statusUrl"]).json()["pnlCalculation"]["status"] == "retry"
    assert market.calls == calls_before

    # A later authorized run resumes the original date, and does not re-run its market datasets.
    market.before_history = lambda: None
    current = datetime(2026, 1, 22, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    second = dispatch("scheduled-ledger-test-second")
    assert second["pnlCalculation"] == {"date": next_day.isoformat(), "status": "complete"}
    assert client.get(first["statusUrl"]).json()["pnlCalculation"]["status"] == "complete"
    assert dispatch("scheduled-ledger-test-second")["runId"] == second["runId"]
    assert market_calls == [first["runId"], second["runId"]]
    january = get(client, "/months/2026-01")
    assert january["account_summary"]["as_of"] == next_day.isoformat()
    assert january["account_summary"]["total_pnl"]["amount"] == "310.00"
    dated = {row["date"]: row for row in january["days"]}
    assert dated[DAY.isoformat()]["estimated_pnl"] == "103.00"
    assert dated[next_day.isoformat()]["estimated_pnl"] == get(client, f"/days/{next_day}")["estimated_pnl"] == "207.00"
    assert get(client, f"/days/{next_day}")["coverage"] is None

    holiday = date(2026, 1, 23)
    assert calc.run_scheduled(holiday)["status"] == "waiting-settlement"
    calc.queries.settled_through = lambda: holiday
    assert calc.run_scheduled(holiday)["status"] == "partial"
    post(client, "/evidence", {"sessions": [session(holiday.isoformat(), is_session=False)]})
    market.calls.clear()
    assert calc.run_scheduled(holiday)["status"] == "skipped"
    assert market.calls == []

    # A late confirmation invalidates only the projected dates whose holdings actually changed.
    bought_code, corrected_code = "000001.SZ", "600000.SH"
    draft = upload(client, b"scheduled-late-buy")
    data = confirmation(draft, "scheduled_late_buy_test")
    bought_trade = trade(date=next_day, security=bought_code, settlement_amount="9820.00", settlement_source="user-confirmed")
    data["rows"][0]["fields"] = bought_trade.model_dump(mode="json")
    saved = post(client, f"/drafts/{draft['id']}/confirm", data)
    detail = get(client, f"/days/{next_day}")
    assert detail["estimated_pnl"] is None
    assert f"missing-close:{next_day}:{bought_code}" in detail["issues"]
    with calc.store() as repo:
        assert repo.recoverable_scheduled_dates(date(2026, 1, 26)) == [next_day]
    market.prices[next_day] = "102"
    trade_path = f"/trades/{saved['saved'][0]['id']}/correction"
    revised = {}
    same_settlement = bought_trade.model_copy(update={"price": Decimal("98.16"), "amount": Decimal("9816.00")})

    def correct_during_price_fetch():
        market.before_history = lambda: None
        revised.update(post(client, trade_path, {
            "revision": saved["revision"], "trade": same_settlement.model_dump(mode="json"),
        }))

    market.before_history = correct_during_price_fetch
    assert dispatch("scheduled-ledger-test-second")["pnlCalculation"]["status"] == "retry"
    with calc.store() as repo:
        assert (next_day, bought_code) not in repo.valuations(next_day, next_day)
    market.calls.clear()
    assert dispatch("scheduled-ledger-test-second")["pnlCalculation"]["status"] == "complete"
    assert market_calls == [first["runId"], second["runId"]]
    assert market.calls == [(bought_code, DAY.isoformat(), next_day.isoformat())]
    assert get(client, f"/days/{next_day}")["estimated_pnl"] == "587.00"
    assert next(row for row in get(client, "/details?month=2026-01")["days"][0]["securities"]
                if row["security"] == bought_code)["change_pct"] == "0.99"

    corrected = same_settlement.model_copy(update={"security": corrected_code})
    post(client, trade_path, {
        "revision": revised["revision"], "trade": corrected.model_dump(mode="json"),
    })
    later = date(2026, 1, 26)
    post(client, "/evidence", {
        "sessions": [session(later.isoformat(), next_day.isoformat())],
        "valuations": [valuation(later.isoformat(), "104"),
                       {**valuation(later.isoformat(), "104"), "security": corrected_code},
                       {**valuation(later.isoformat(), "50"), "security": other_holding}],
    })
    calc.queries.settled_through = lambda: later
    current = datetime(2026, 1, 26, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    market.prices[next_day] = "104"
    market.calls.clear()
    assert dispatch("scheduled-ledger-test-later")["pnlCalculation"]["status"] == "complete"
    assert market.calls == [(corrected_code, DAY.isoformat(), next_day.isoformat())]
    assert get(client, f"/days/{next_day}")["estimated_pnl"] == "787.00"
    assert get(client, f"/days/{DAY}")["estimated_pnl"] == "103.00"
    with calc.store() as repo:
        assert repo.recoverable_scheduled_dates(later) == []


def backfill(client, start, end=None, *, status=200, revision=None):
    if revision is None:
        revision = get(client, f"/days/{start}")["revision"]
    return post(client, "/evidence/fuyao", {"start": start, "end": end or start, "revision": revision}, status=status)


def test_official_fuyao_history_backfills_exact_close_and_keeps_daily_reasons(ledger_db):
    dates = [date(2026, 1, day) for day in (21, 22, 23, 26)]
    first, existing, conflicting, missing = dates
    shanghai = ZoneInfo("Asia/Shanghai")

    def timestamp(day):
        return int(datetime.combine(day, time(), shanghai).timestamp()) * 1000

    requests = []

    def history(url, *, params, **kwargs):
        requests.append((url, params))
        items = [
            {"date_ms": timestamp(first), "close_price": "98.23"},
            {"date_ms": timestamp(existing), "close_price": "1"},
            {"date_ms": timestamp(conflicting), "close_price": "200", "adjust": "forward"},
        ]
        payload = {"code": 0, "data": {"timestamp": timestamp(conflicting), "item": items}}
        return SimpleNamespace(status_code=200, json=lambda: payload)

    market = FuyaoPnlMarketEvidence(
        FuyaoClient("fixture", session=SimpleNamespace()),
        FuyaoMarketClient("fixture", session=SimpleNamespace(get=history), max_retries=0),
    )
    client = ledger_client(ledger_db, source=market)
    post(client, "/opening", {"date": PREVIOUS.isoformat(), "positions": {}})
    post(client, "/evidence", {
        "sessions": [session(PREVIOUS.isoformat(), "2026-01-19"), *(
            session(current.isoformat(), prior.isoformat()) for prior, current in zip([PREVIOUS, *dates[:-1]], dates)
        )],
        "valuations": [
            valuation(existing.isoformat(), "100"),
            valuation(conflicting.isoformat(), None),
            valuation(missing.isoformat(), None),
        ],
    })
    draft = upload(client, b"two-records")
    confirmed = post(client, f'/drafts/{draft["id"]}/confirm', confirmation(draft))
    cover(client, first.isoformat(), confirmed["revision"], end=missing.isoformat())
    before = get(client, f"/days/{first}")
    assert before["coverage"] == "complete"
    assert before["pnl"] is None
    assert not requests

    result = backfill(client, first.isoformat())
    assert result["status"] == "complete" and result["added"] == {"sessions": 0, "valuations": 1}
    detail = get(client, f"/days/{first}")
    month = get(client, "/months/2026-01")
    assert next(day for day in month["days"] if day["date"] == first.isoformat())["pnl"] == detail["pnl"] == "25.00"
    assert detail["trades"] == before["trades"] and detail["coverage"] == "complete"
    assert detail["closing"][0]["source"] == "Fuyao · 个股不复权日线"
    assert Decimal(get(client, f"/days/{existing}")["closing"][0]["close"]) == Decimal("100")
    repeated = backfill(client, first.isoformat())
    assert repeated["revision"] == result["revision"] and repeated["added"] == {"sessions": 0, "valuations": 0}
    assert requests == [("https://fuyao.aicubes.cn/api/a-share/prices/historical", {
        "thscode": CODE, "interval": "1d", "adjust": "none",
        "start": timestamp(first), "end": timestamp(existing) - 1,
    })]

    partial = backfill(client, first.isoformat(), missing.isoformat())
    assert partial["added"]["valuations"] == 0 and len(requests) == 2
    assert partial["missing_closes"] == [
        {"date": conflicting.isoformat(), "security": CODE, "reason": "fuyao-invalid-history"},
        {"date": missing.isoformat(), "security": CODE, "reason": "fuyao-close-missing"},
    ]
    assert get(client, f"/days/{existing}")["closing"][0]["source"] == "synthetic settlement"


@pytest.mark.parametrize(("variant", "expected"), [
    ("valid", "fuyao-action-entitlement-unverified"),
    ("empty", "fuyao-action-coverage-unknown"),
    ("duplicate", "fuyao-action-entitlement-unverified"),
    ("conflict", "fuyao-conflicting-action"),
    ("missing", "fuyao-invalid-actions"),
    ("wrong-security", "fuyao-invalid-actions"),
    ("wrong-date", "fuyao-invalid-actions"),
    ("wrong-unit", "fuyao-invalid-actions"),
])
def test_fuyao_corporate_action_contract(variant, expected):
    event_date = date(2015, 7, 17)
    data = {"thscode": "600519.SH", "ticker": "600519"}
    row = {"ticker": "600519", "ex_date_ms": 1437062400000,
           "dividend_per_share": 4.374, "per_share_bonus": 0.1}
    data["item"] = [row]
    if variant == "empty":
        data["item"] = []
    elif variant == "duplicate":
        data["item"].append(dict(row))
    elif variant == "conflict":
        data["item"].append(dict(row, per_share_bonus=0.2))
    elif variant == "missing":
        del data["item"]
    elif variant == "wrong-security":
        data["thscode"] = "000001.SZ"
    elif variant == "wrong-date":
        row["ex_date_ms"] += 1000
    elif variant == "wrong-unit":
        row["dividend_per_share"] = "4.374%"

    def response(url, *, params, **kwargs):
        assert url.endswith("/api/a-share/corporate-actions/adjustment-factors")
        assert params == {"thscode": "600519.SH", "from": "2015-07-17", "to": "2015-07-17"}
        return SimpleNamespace(status_code=200, json=lambda: {"code": 0, "data": data})

    adapter = FuyaoPnlMarketEvidence(
        FuyaoClient("fixture", session=SimpleNamespace()),
        FuyaoMarketClient("fixture", session=SimpleNamespace(get=response), max_retries=0),
    )
    if expected == "fuyao-invalid-actions":
        with pytest.raises(PnlMarketEvidenceError, match=expected):
            adapter.corporate_actions("600519.SH", event_date, event_date)
        return

    result = adapter.corporate_actions("600519.SH", event_date, event_date)
    assert result.missing_reason(event_date) == expected
    if variant in {"valid", "duplicate"}:
        event, = result.events
        assert event.dividend_per_share == Decimal("4.374")
        assert event.per_share_bonus == Decimal("0.1")
    else:
        assert not result.events


@pytest.mark.parametrize(("code", "reason"), [(3002, "fuyao-action-coverage-unknown"), (3003, "fuyao-actions-rejected")])
def test_fuyao_corporate_action_distinguishes_coverage_from_rejection(code, reason, caplog):
    def response(url, **kwargs):
        return SimpleNamespace(status_code=200, json=lambda: {"code": code, "data": {}})

    adapter = FuyaoPnlMarketEvidence(FuyaoClient("fixture"),
                                     FuyaoMarketClient("fixture", session=SimpleNamespace(get=response), max_retries=0))
    with pytest.raises(PnlMarketEvidenceError, match=reason):
        adapter.corporate_actions(CODE, DAY, DAY)
    assert f"business_code={code}" in caplog.text


def test_import_calculation_estimates_and_rebuilds_after_action_evidence(ledger_db):
    second = date(2026, 1, 22)
    friday = date(2026, 1, 23)
    saturday = date(2026, 1, 24)
    market = FixtureMarketEvidence(["2026-01-19", PREVIOUS.isoformat(), DAY.isoformat(), second.isoformat(), friday.isoformat()])
    market.prices.update({DAY: "98.23", second: "100", friday: "101"})
    market.actions = (PnlCorporateAction(second, Decimal("0.1"), Decimal(0)),)
    executable = os.environ.get("TRADING_PNL_TEST_TESSERACT")
    if executable:
        ocr = ScreenshotRecognizer(executable, timeout=30)
        client = ledger_client(ledger_db, lambda blob: ocr(blob) if blob.startswith(b"\x89PNG") else fake_screenshot(blob),
                               source=market, settled=saturday)
        screenshot = synthetic_image()
    else:
        client = ledger_client(ledger_db, source=market, settled=saturday)
        screenshot = b"synthetic-calculation-first"
    post(client, "/opening", {"date": PREVIOUS.isoformat(), "positions": {}})
    draft = upload(client, screenshot)
    request = confirmation(draft, count=1)
    path = f'/drafts/{draft["id"]}/confirm'
    confirmed = post(client, path, request)
    assert confirmed == post(client, path, request)
    assert confirmed["imported"][0]["quantity"] == 100
    batch = f'/calculations/{confirmed["batch_id"]}'
    assert client.get(f"/api/trading-pnl{batch}").status_code == 404
    assert not market.calls

    result = post(client, batch, {})
    assert (result["status"], result["start"], result["end"]) == ("partial", DAY.isoformat(), friday.isoformat())
    assert {"date": second.isoformat(), "security": CODE, "reason": "fuyao-action-entitlement-unverified"} in result["missing"]
    assert get(client, batch) == result
    before_read = market.calls.copy()
    first = get(client, f"/days/{DAY}")
    assert first["status"] == "estimated" and first["pnl"] is None and first["estimated_pnl"] == "3.00"
    assert get(client, f"/days/{second}")["estimated_pnl"] is None
    assert not [row for row in get(client, "/months/2026-01")["days"] if row["date"] == second.isoformat() and row["pnl"]]
    assert market.calls == before_read

    post(client, "/evidence", {"valuations": [valuation(second.isoformat(), None, cash="10"),
                                                valuation(friday.isoformat(), None)]})
    post(client, batch, {})
    detail = get(client, f"/days/{second}")
    assert detail["status"] == "estimated" and detail["estimated_pnl"] == "187.00"
    month = get(client, "/months/2026-01")
    assert next(row for row in month["days"] if row["date"] == second.isoformat())["estimated_pnl"] == detail["estimated_pnl"]
    cover(client, DAY.isoformat(), detail["revision"], end=friday.isoformat())
    assert get(client, f"/days/{second}")["pnl"] == "187.00"

    sale = upload(client, b"synthetic-late-sale")
    change = confirmation(sale, key="synthetic_sale_batch_22")
    change["rows"][0]["fields"] = trade(date=second, side="sell", amount="10000.00", price="100").model_dump(mode="json")
    saved_sale = post(client, f'/drafts/{sale["id"]}/confirm', change)
    market.calls.clear()
    sale_result = post(client, f'/calculations/{saved_sale["batch_id"]}', {})
    assert sale_result["start"] == second.isoformat() and sale_result["end"] == friday.isoformat()
    assert get(client, f"/days/{friday}")["estimated_pnl"] == "0.00"
    assert not any(call[0] == CODE and call[2] >= friday.isoformat() for call in market.calls)
    with ledger_db.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM trading_pnl_action_events")).scalar_one() == 1


def test_calculation_claims_one_batch_and_fences_concurrent_writes(ledger_db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    market = FixtureMarketEvidence(["2026-01-19", PREVIOUS.isoformat(), DAY.isoformat()])
    market.prices[DAY] = "98.23"
    client = ledger_client(ledger_db, source=market, settled=DAY)
    post(client, "/opening", {"date": PREVIOUS.isoformat(), "positions": {}})
    draft = upload(client, b"synthetic-concurrent-calculation")
    confirmed = post(client, f'/drafts/{draft["id"]}/confirm', confirmation(draft))
    batch = f'/calculations/{confirmed["batch_id"]}'
    fetching = Event()
    resume = Event()

    def before_history():
        fetching.set()
        assert resume.wait(10)

    market.before_history = before_history
    with ThreadPoolExecutor(max_workers=1) as workers:
        calculation = workers.submit(post, client, batch, {})
        try:
            assert fetching.wait(10)
            assert get(client, batch)["status"] == "running"
            assert post(client, batch, {})["status"] == "running"
            post(client, "/evidence", {"valuations": [valuation(DAY.isoformat(), "100")]})
        finally:
            resume.set()
        assert calculation.result(timeout=10)["status"] == "retry"
    initial_calls = [("calendar",), (CODE, PREVIOUS.isoformat(), DAY.isoformat())]
    assert market.calls == initial_calls
    market.prices[PREVIOUS] = "99"
    assert post(client, batch, {})["status"] == "complete"
    assert market.calls == [*initial_calls, (CODE, PREVIOUS.isoformat(), PREVIOUS.isoformat())]
    assert get(client, f"/days/{DAY}")["estimated_pnl"] == "180.00"
    assert get(client, "/details?month=2026-01")["days"][-1]["securities"][0]["change_pct"] == "1.01"


@pytest.mark.parametrize("ledger_db", [True], indirect=True)
def test_calculation_migration_preserves_existing_ledger(ledger_db):
    client = ledger_client(ledger_db)
    assert get(client, "/months/2026-01")["opening_date"] == PREVIOUS.isoformat()
    assert get(client, f"/days/{DAY}")["coverage"] == "no-trades"
    post(client, "/evidence", {"valuations": [valuation(DAY.isoformat(), None, cash="11")]})
    with trading_pnl_store(ledger_db)() as repo:
        evidence = repo.valuations(DAY, DAY)[DAY, CODE]
        assert evidence.close == Decimal("102.50")
        assert evidence.cash_adjustment == Decimal("11")
        assert repo.calculation_horizon() is None


def test_calculation_boundaries_use_only_added_rows(ledger_db):
    market = FixtureMarketEvidence([])
    client = ledger_client(ledger_db, source=market, settled=date(2026, 11, 26))
    post(client, "/opening", {"date": PREVIOUS.isoformat(), "positions": {}})
    first = upload(client, b"all-skipped")
    skipped = post(client, f'/drafts/{first["id"]}/confirm', confirmation(first, key="all_rows_were_skipped", decision="skip"))
    assert skipped["batch_id"] is None and skipped["imported"] == []
    draft = upload(client, b"two-records")
    request = confirmation(draft)
    request["rows"][0]["decision"] = "skip"
    request["rows"][1]["fields"]["date"] = "2026-11-27"
    confirmed = post(client, f'/drafts/{draft["id"]}/confirm', request)
    batch = f'/calculations/{confirmed["batch_id"]}'
    assert post(client, batch, {}) == {"status": "waiting-settlement", "start": "2026-11-27", "end": None,
                                       "revision": confirmed["revision"], "missing": []}
    assert not market.calls


def test_calculation_batch_replay_starts_with_earliest_cross_month_addition(ledger_db):
    def recognize(blob):
        parsed = fake_screenshot(blob)
        for trade_date, price in (('2026-02-02', '99.00'), ('2026-03-02', '100.00')):
            fields = trade(date=trade_date, price=price, amount=Decimal(price) * 100).model_dump(mode="json")
            parsed.rows.append({"fields": fields, "raw": "跨月样例", "region": [0.2, 0.2]})
        return parsed

    market = FixtureMarketEvidence([])
    client = ledger_client(ledger_db, recognize, source=market, settled=date(2026, 1, 30))
    post(client, "/opening", {"date": PREVIOUS.isoformat(), "positions": {}})
    before = upload(client, b"cross-month-records")
    post(client, f'/drafts/{before["id"]}/confirm', confirmation(before, count=1))
    draft = upload(client, b"cross-month-records")
    change = confirmation(draft, key="cross_month_new_records")
    change["rows"][0]["decision"] = "skip"
    confirmed = post(client, f'/drafts/{draft["id"]}/confirm', change)
    assert [item["date"] for item in confirmed["imported"]] == ["2026-02-02", "2026-03-02"]
    result = post(client, f'/calculations/{confirmed["batch_id"]}', {})
    assert result["start"] == "2026-02-02" and result["status"] == "waiting-settlement"
    assert not market.calls


def test_fuyao_backfill_persists_calendar_and_recovers_price_in_isolated_postgres(ledger_db):
    market = FixtureMarketEvidence(["2026-01-19", "2026-01-20", "2026-01-21", "2026-01-23", "2026-01-26"])
    client = ledger_client(ledger_db, source=market)
    post(client, "/opening", {"date": "2026-01-20", "positions": {}})
    draft = upload(client, b"two-records")
    confirmed = post(client, f'/drafts/{draft["id"]}/confirm', confirmation(draft))
    cover(client, "2026-01-21", confirmed["revision"])
    assert backfill(client, "2026-11-28", status=422)
    assert backfill(client, "2026-11-29", status=422)
    assert not market.calls
    def unavailable():
        with ledger_db.begin() as conn:
            conn.execute(text("SELECT revision FROM trading_pnl_state FOR UPDATE NOWAIT"))
        raise PnlMarketEvidenceError("fuyao-history-unavailable")
    market.before_history = unavailable
    first = backfill(client, "2026-01-21", "2026-01-22")
    assert first["status"] == "partial" and first["added"] == {"sessions": 3, "valuations": 0}
    assert first["missing_closes"] == [{"date": "2026-01-21", "security": CODE, "reason": "fuyao-history-unavailable"}]
    assert get(client, "/days/2026-01-22")["status"] == "closed"
    assert get(client, "/days/2026-01-21")["coverage"] == "complete"

    market.before_history = lambda: None
    market.prices[DAY] = "98.23"
    assert backfill(client, "2026-01-21", status=409, revision=confirmed["revision"])["detail"]["revision"] == first["revision"]
    second = backfill(client, "2026-01-21", "2026-01-22")
    assert second == {"revision": first["revision"] + 1, "status": "complete", "added": {"sessions": 0, "valuations": 1},
                      "remaining": [], "missing_closes": []}
    assert get(client, "/days/2026-01-21")["pnl"] == "25.00"
    assert get(client, "/days/2026-01-21")["closing"][0]["source"] == "Fuyao fixture"
    month = get(client, "/months/2026-01")
    assert next(day for day in month["days"] if day["date"] == "2026-01-21")["pnl"] == "25.00"
    expected_calls = [("calendar",), (CODE, "2026-01-21", "2026-01-21"), (CODE, "2026-01-21", "2026-01-21")]
    assert market.calls == expected_calls
    repeat = backfill(client, "2026-01-21", "2026-01-22")
    assert repeat["revision"] == second["revision"] and repeat["added"] == {"sessions": 0, "valuations": 0}
    assert market.calls == expected_calls
    outside = backfill(client, "2026-02-03")
    assert outside["status"] == "insufficient"
    assert outside["remaining"] == [{"date": "2026-02-03", "issues": ["calendar-missing", "fuyao-calendar-coverage"]}]


def test_fuyao_backfill_checks_revision_after_network_and_prefers_local_evidence(ledger_db):
    market = FixtureMarketEvidence(["2026-01-20", "2026-01-21", "2026-01-22"])
    client = ledger_client(ledger_db, source=market)
    post(client, "/opening", {"date": "2026-01-20", "positions": {}})
    draft = upload(client, b"one-record")
    confirmed = post(client, f'/drafts/{draft["id"]}/confirm', confirmation(draft))
    cover(client, "2026-01-21", confirmed["revision"])
    market.prices[DAY] = "99.00"
    market.before_history = lambda: post(client, "/evidence", {"valuations": [
        valuation("2026-01-21", "100.00", kind="suspended-valuation"),
    ]})
    result = backfill(client, "2026-01-21", status=409)
    assert result["detail"]["added"] == {"sessions": 2, "valuations": 0}
    assert get(client, "/days/2026-01-21")["closing"][0]["close"] == "100.00"
    retry = backfill(client, "2026-01-21")
    assert retry["status"] == "complete" and retry["added"] == {"sessions": 0, "valuations": 0}
    assert market.calls == [("calendar",), (CODE, "2026-01-21", "2026-01-21")]


def test_fuyao_backfill_selected_range_loads_previous_session_valuation(ledger_db):
    market = FixtureMarketEvidence(["2026-01-19", "2026-01-20", "2026-01-21", "2026-01-22"])
    market.prices = {DAY: "98.23", date(2026, 1, 22): "99.23"}
    client = ledger_client(ledger_db, source=market)
    post(client, "/opening", {"date": "2026-01-20", "positions": {}})
    draft = upload(client, b"one-record")
    confirmed = post(client, f'/drafts/{draft["id"]}/confirm', confirmation(draft))
    cover(client, "2026-01-21", confirmed["revision"])
    result = post(client, "/evidence", {"valuations": [valuation("2026-01-22", None)]})
    cover(client, "2026-01-22", result["revision"], "no-trades")
    result = backfill(client, "2026-01-22")
    assert result["status"] == "complete" and result["added"] == {"sessions": 3, "valuations": 2}
    assert market.calls == [("calendar",), (CODE, "2026-01-21", "2026-01-22")]
    following = get(client, "/days/2026-01-22")
    assert following["opening"][0]["close"] == "98.23"
    assert following["pnl"] == "100.00"


@pytest.mark.parametrize("sold,remaining,after_pnl", [(200, 0, "0.00"), (100, 100, "100.00")])
def test_late_sale_reopens_only_affected_coverage_and_revalues_remaining_holdings(ledger_db, sold, remaining, after_pnl):
    market = FixtureMarketEvidence(["2026-03-18", "2026-03-19", "2026-03-20", "2026-03-23", "2026-03-24"])
    market.prices = {date(2026, 3, 18): "100", date(2026, 3, 19): "101",
                     date(2026, 3, 20): "102", date(2026, 3, 23): "103"}
    client = ledger_client(ledger_db, source=market)
    post(client, "/opening", {"date": "2026-03-18", "positions": {CODE: 200}})
    revision = post(client, "/evidence", {"sessions": [
        session("2026-03-18"), session("2026-03-19", "2026-03-18"), session("2026-03-20", "2026-03-19"),
        session("2026-03-23", "2026-03-20"),
    ], "valuations": [
        valuation("2026-03-19", None), valuation("2026-03-20", None), valuation("2026-03-23", None),
    ]})["revision"]
    cover(client, "2026-03-19", revision, "no-trades", "2026-03-23")

    draft = upload(client, b"late-sale")
    sale = confirmation(draft)
    sale["rows"][0]["fields"] = trade(date="2026-03-20", side="sell", filled_quantity=sold,
                                     price="102", amount=str(sold * 102)).model_dump(mode="json")
    confirmed = post(client, f'/drafts/{draft["id"]}/confirm', sale)
    assert confirmed["saved"][0]["date"] == "2026-03-20"
    assert get(client, "/days/2026-03-19")["coverage"] == "no-trades"
    assert get(client, "/days/2026-03-20")["coverage"] is None
    blocked = get(client, "/days/2026-03-23")
    assert blocked["coverage"] == "no-trades" and blocked["pnl"] is None
    assert blocked["blocking_coverage_date"] == "2026-03-20"

    cover(client, "2026-03-20", confirmed["revision"])
    result = backfill(client, "2026-03-19", "2026-03-23")
    assert result["status"] == "complete"
    assert market.calls == [(CODE, "2026-03-18", "2026-03-23" if remaining else "2026-03-19")]
    later = get(client, "/days/2026-03-23")
    assert sum(row["quantity"] for row in later["closing"]) == remaining
    assert later["pnl"] == after_pnl
    assert post(client, f'/drafts/{draft["id"]}/confirm', sale) == confirmed
    assert get(client, "/days/2026-03-20")["coverage"] == "complete"


def test_concurrent_confirmation_stale_review_and_rollback(ledger_db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    client = ledger_client(ledger_db)
    set_up(client)
    first = upload(client, b"first")
    overlap = upload(client, b"different screenshot, same fields")
    payload = confirmation(first)
    barrier = Barrier(2)

    def simultaneous():
        barrier.wait(timeout=5)
        return post(client, f'/drafts/{first["id"]}/confirm', payload)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(simultaneous) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]
    assert results[0] == results[1]
    post(client, f'/drafts/{first["id"]}/confirm', {**payload, "revision": 0}, 409)
    stale = confirmation(overlap, key="overlap_confirmation")
    post(client, f'/drafts/{overlap["id"]}/confirm', stale, 409)
    overlap = get(client, f'/drafts/{overlap["id"]}')
    assert overlap["images"][0]["rows"][0]["matches"][0]["kind"] == "possible"
    invalid = confirmation(overlap, key="overlap_confirmation")
    post(client, f'/drafts/{overlap["id"]}/confirm', invalid, 409)
    kept = confirmation(overlap, key="overlap_confirmation", decision="keep-distinct")
    post(client, f'/drafts/{overlap["id"]}/confirm', kept)
    assert len(get(client, "/days/2026-01-21")["trades"]) == 2

    two = upload(client, b"two-records")
    broken = confirmation(two, key="atomic_failure_test", decision="keep-distinct")
    broken["rows"][1]["fields"]["amount"] = "1.00"
    post(client, f'/drafts/{two["id"]}/confirm', broken, 422)
    assert len(get(client, "/days/2026-01-21")["trades"]) == 2
    confirm_two = confirmation(two, key="atomic_failure_test", decision="keep-distinct")
    confirm_two["rows"][0]["fields"]["trade_id"] = "source-1"
    post(client, f'/drafts/{two["id"]}/confirm', confirm_two)
    identified = upload(client, b"new image with a known source id")
    same_fields = confirmation(identified)["rows"][0]
    same_fields["fields"]["trade_id"] = "source-1"
    preview = post(client, f'/drafts/{identified["id"]}/preview', {"rows": [
        {key: value for key, value in same_fields.items() if key != "decision"}
    ]})
    assert preview["images"][0]["rows"][0]["matches"][0]["kind"] == "same-id"
    with trading_pnl_store(ledger_db)(write=True) as repo:
        existing = repo.trades(DAY, DAY)[0]
        assert repo.cached_image(two["images"][0]["digest"]) is None
    with pytest.raises(IntegrityError):
        with trading_pnl_store(ledger_db)(write=True) as repo:
            repo.put_trade(trade(), existing["digest"], existing["row_number"], None, 100)
    assert len(get(client, "/days/2026-01-21")["trades"]) == 4


def test_expired_draft_preview_is_purged(ledger_db):
    client = ledger_client(ledger_db)
    draft = upload(client, b"expires")
    digest = draft["images"][0]["digest"]
    with ledger_db.begin() as connection:
        connection.execute(text("UPDATE trading_pnl_images SET expires_at=CURRENT_TIMESTAMP - interval '1 second'"))
    assert client.get(f'/api/trading-pnl/drafts/{draft["id"]}/images/{digest}').status_code == 404
    store = trading_pnl_store(ledger_db)
    TradingPnlCommands(store, lambda: DAY, fake_screenshot, image_digest).cleanup_previews()
    with ledger_db.connect() as connection:
        stored = connection.execute(text("SELECT preview, rows, hints, recognition_version FROM trading_pnl_images WHERE digest=:digest"),
                                    {"digest": digest}).one()
    assert tuple(stored) == (None, None, None, 2)


@pytest.mark.parametrize("ledger_db", ["before-recognition"], indirect=True)
def test_recognition_migration_preserves_draft_and_confirmed_image_row_numbers(ledger_db):
    from dataclasses import replace

    old_blob = b"two-records"
    active_blob = b"old active draft"
    expired_blob = b"old expired draft"
    active_id = "0" * 32
    calls = []

    def legacy(blob):
        calls.append(("legacy", blob))
        return fake_screenshot(blob)

    def current(blob):
        calls.append(("current", blob))
        image = fake_screenshot(blob)
        recovered = {"fields": trade(price="96.25", amount="9625.00").model_dump(mode="json"),
                     "raw": "找回的第一行", "region": [0.01, 0.08]}
        return replace(image, rows=[recovered, *image.rows])

    client = ledger_client(ledger_db, current, legacy=legacy)
    set_up(client)
    store = trading_pnl_store(ledger_db)
    with ledger_db.begin() as connection:
        for blob in (old_blob, active_blob, expired_blob):
            image = fake_screenshot(blob)
            connection.execute(text("""INSERT INTO trading_pnl_images(digest, preview, rows, hints, expires_at)
                VALUES (:digest, :preview, CAST(:rows AS jsonb), '[]'::jsonb, CURRENT_TIMESTAMP + :expiration)"""),
                {"digest": image.digest, "preview": image.image, "rows": json.dumps(image.rows),
                 "expiration": timedelta(hours=1 if blob == active_blob else -1)})
        connection.execute(text("""INSERT INTO trading_pnl_drafts(id, images, expires_at)
            VALUES (:id, CAST(:images AS jsonb), CURRENT_TIMESTAMP + interval '1 hour')"""),
            {"id": active_id, "images": json.dumps([image_digest(active_blob)])})
    with store(write=True) as repo:
        prior = repo.put_trade(trade(), image_digest(old_blob), 0, None, repo.state()["revision"])
    with ledger_db.begin() as connection:
        upgrade_ledger_revision(connection, "0012_pnl_recognition")

    active = upload(client, active_blob)
    assert active["id"] == active_id and active["images"][0]["legacy_recognition"]
    assert not calls
    old = upload(client, old_blob)
    image = old["images"][0]
    assert image["legacy_recognition"]
    assert image["rows"][0]["matches"][0]["id"] == prior
    assert image["rows"][0]["fields"]["price"] == "98.15"
    assert image["rows"][1]["fields"]["price"] == "97.96" and not image["rows"][1]["blocked"]
    assert calls == [("legacy", old_blob)]

    updated = upload(client, expired_blob)
    assert not updated["images"][0]["legacy_recognition"]
    assert updated["images"][0]["rows"][0]["fields"]["price"] == "96.25"
    assert calls[-1] == ("current", expired_blob)
    payload = confirmation(updated, key="confirm_recovered_image", count=1)
    saved = post(client, f'/drafts/{updated["id"]}/confirm', payload)
    assert len(saved["saved"]) == 1
    repeated = upload(client, expired_blob)["images"][0]
    assert not repeated["legacy_recognition"] and repeated["rows"][0]["blocked"]
    assert repeated["rows"][0]["matches"][0]["id"] == saved["saved"][0]["id"]
    assert repeated["rows"][0]["fields"]["price"] == "96.25"


def test_concurrent_uploads_share_version_and_draft(ledger_db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(2)

    def recognize(blob):
        barrier.wait(timeout=5)
        return fake_screenshot(blob)

    client = ledger_client(ledger_db, recognize)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(upload, client, b"two-records") for _ in range(2)]
        first, second = (future.result(timeout=10) for future in futures)
    assert first == second and not first["images"][0]["legacy_recognition"]
    assert [row["row_number"] for row in first["images"][0]["rows"]] == [0, 1]


def test_draft_names_use_full_code_and_agreeing_same_day_evidence(ledger_db):
    tomorrow = DAY + timedelta(days=1)
    other_code = "603019.SZ"
    seed_security_names(ledger_db, [
        name_evidence(DAY, CODE, "中科曙光"),
        name_evidence(DAY, CODE, "中科曙光", provider="fixture"),
        name_evidence(DAY, CODE, "603019"),
        name_evidence(DAY, CODE, CODE),
        name_evidence(DAY, CODE, "错误的低质量简称", quality="degraded"),
        name_evidence(DAY, CODE, "日期不匹配", actual=tomorrow),
        name_evidence(tomorrow, CODE, "历史简称甲"),
        name_evidence(tomorrow, CODE, "历史简称乙", provider="fixture"),
        name_evidence(DAY, other_code, "不同交易所"),
    ])
    client = ledger_client(ledger_db)
    set_up(client)
    draft = upload(client, b"fixture")
    row = draft["images"][0]["rows"][0]
    assert row["fields"]["name"] == "中科曙光"
    assert row["name_review"] == {"status": "verified", "ocr_name": "", "reference_name": "中科曙光",
                                 "as_of": DAY.isoformat(), "sources": ["fixture", "fuyao"]}
    assert not get(client, f"/days/{DAY}")["trades"]
    endpoint = f'/drafts/{draft["id"]}/preview'
    original = {"digest": row["digest"], "row_number": row["row_number"],
                "fields": row["fields"], "name_edited": False}

    def reviewed(**changes):
        return post(client, endpoint, {"rows": [{**original, "fields": {**row["fields"], **changes}}]})["images"][0]["rows"][0]

    renamed = reviewed(security=other_code)
    assert renamed["fields"]["name"] == "不同交易所"
    assert reviewed(date=tomorrow.isoformat())["name_review"]["status"] == "conflict"
    missing = reviewed(date=(tomorrow + timedelta(days=1)).isoformat())
    assert missing["name_review"]["status"] == "missing" and missing["fields"]["name"] == ""
    assert reviewed(security="603019")["name_review"]["status"] == "identity-needed"
    for manual in ("个人核对简称", ""):
        fields = {**row["fields"], "security": other_code, "name": manual}
        result = post(client, endpoint, {"rows": [{**original, "fields": fields, "name_edited": True}]})
        checked = result["images"][0]["rows"][0]
        assert checked["fields"]["name"] == manual
        assert checked["name_review"]["status"] == "differs" and checked["name_review"]["reference_name"] == "不同交易所"

    # A new snapshot between preview and confirm must not replace the value the user reviewed.
    with ledger_db.begin() as connection:
        connection.execute(text("""UPDATE ths_sector_memberships SET member_name='后来入库的简称'
            WHERE membership_as_of=:day AND member_security_id=:code"""), {"day": DAY, "code": CODE})
    submitted = confirmation(draft)
    result = post(client, f'/drafts/{draft["id"]}/confirm', submitted)
    assert result["imported"][0]["name"] == "中科曙光"
    assert post(client, f'/drafts/{draft["id"]}/confirm', submitted) == result


def test_recovered_rows_and_names_through_real_ocr_and_postgres(ledger_db):
    from time import monotonic

    executable = os.environ.get("TRADING_PNL_TEST_TESSERACT")
    if not executable:
        pytest.skip("set TRADING_PNL_TEST_TESSERACT to verify local Chinese OCR")
    ocr = ScreenshotRecognizer(executable)
    client = ledger_client(ledger_db, ocr, legacy=ocr.legacy)
    set_up(client)
    seed_security_names(ledger_db, [name_evidence(DAY, CODE, "中科曙光")])
    for size in (28, 31):
        image = synthetic_image(RECOVERY_LABELS, height=550, font_size=size)
        start = monotonic()
        draft = upload(client, image)
        elapsed = monotonic() - start
        rows = draft["images"][0]["rows"]
        matched = sum(any(row["region"][0] <= (y + size / 2) / 550 <= row["region"][1] for row in rows)
                      for y, _ in RECOVERY_ANNOTATIONS)
        resolved = sum(row["name_review"]["status"] == "verified" and row["fields"]["name"] == "中科曙光" for row in rows)
        print(f"OCR {size}px: {matched}/{len(RECOVERY_ANNOTATIONS)} rows, {len(rows) - matched} false positives, "
              f"{resolved}/1 names verified, {elapsed:.2f}s upload")
        assert matched == len(rows) == len(RECOVERY_ANNOTATIONS)
        assert [row["fields"]["amount"] for row in rows] == [amount for _, amount in RECOVERY_ANNOTATIONS]
        recovered, corrected, _ = rows
        assert recovered["fields"]["security"] == recovered["fields"]["status"] == ""
        assert {"请核对证券代码", "请核对委托状态"}.issubset(recovered["issues"])
        assert recovered["name_review"]["status"] == "identity-needed"
        assert corrected["fields"]["name"] == "中科曙光" and corrected["name_review"]["ocr_name"] != "中科曙光"
        assert resolved == 1

    assert not get(client, f"/days/{DAY}")["trades"]
    endpoint = f'/drafts/{draft["id"]}'
    pending = confirmation(draft, key="recovered_ocr_confirmation", count=1)
    post(client, endpoint + "/confirm", pending, 422)
    fields = {**pending["rows"][0]["fields"], "security": CODE, "status": "filled", "filled_quantity": 100}
    updated = post(client, endpoint + "/preview", {"rows": [{
        "digest": recovered["digest"], "row_number": recovered["row_number"], "fields": fields, "name_edited": False,
    }]})
    assert updated["images"][0]["rows"][0]["name_review"]["status"] == "verified"
    payload = confirmation(updated, key="recovered_ocr_confirmation", count=2)
    result = post(client, endpoint + "/confirm", payload)
    assert [row["name"] for row in result["imported"]] == ["中科曙光", "中科曙光"]
    assert len(get(client, f"/days/{DAY}")["trades"]) == 2
