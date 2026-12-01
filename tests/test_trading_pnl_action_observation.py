import json
from datetime import date, datetime, time
from hashlib import sha256
from types import SimpleNamespace
from urllib.parse import parse_qs

import pyarrow as pa
import pyarrow.parquet as parquet
import pytest

from src.market_environment.application.ports.trading_pnl import ACTION_ESTIMATE_ISSUE
from src.market_environment.infrastructure.providers.fuyao.limits_client import MARKET_TIME_ZONE
from src.market_environment.infrastructure.providers.trading_pnl_action_observation import TradingPnlActionObserver
from src.trading_system.data.provider_transport import TransportResponse


DAY = date(2026, 12, 1)
CODE = "000823.SZ"
ISSUER = "fixture000823"


@pytest.mark.parametrize(("scenario", "expected"), [
    ("clear", ACTION_ESTIMATE_ISSUE),
    ("late", "action-observation-delayed"),
    ("checksum", "action-observation-invalid"),
    ("dump-event", "action-observation-event"),
    ("notice", "action-observation-event"),
    ("missing-page", "action-observation-invalid"),
    ("wrong-issuer", "action-observation-invalid"),
    ("unavailable", "action-observation-unavailable"),
])
def test_observation_checks_both_sources(scenario, expected):
    event_day = DAY if scenario == "dump-event" else date(2026, 5, 12)
    stamp = int(datetime.combine(event_day, time.min, MARKET_TIME_ZONE).timestamp()) * 1000
    output = pa.BufferOutputStream()
    parquet.write_table(pa.table({"thscode": [CODE], "ex_date_ms": [stamp]}), output)
    dump = output.getvalue().to_pybytes()
    generated = date(2026, 11, 30) if scenario == "late" else DAY
    version = generated.strftime("%Y%m%d")
    calls = []

    def response(request, **_):
        calls.append(request)
        if request.url.startswith("https://o.thsi.cn/"):
            return TransportResponse(200, body=dump, headers={
                "X-Amz-Meta-Sha256": "invalid" if scenario == "checksum" else sha256(dump).hexdigest(),
                "X-Amz-Meta-Dump-Id": "a_share_adjustment_factors_event_none_all",
                "X-Amz-Meta-Generated-At": f"{generated}T16:00:00+08:00",
                "X-Amz-Meta-Version": version, "X-Amz-Meta-Coverage-Start-Date": "1991-02-26",
                "X-Amz-Meta-Coverage-End-Date": "2026-12-08", "X-Amz-Meta-Row-Count": "1",
            })
        if request.url.endswith("szse_stock.json"):
            return TransportResponse(200, body=json.dumps({"stockList": [{"code": "000823", "orgId": ISSUER}]}))
        assert parse_qs(request.body)["stock"] == [f"000823,{ISSUER}"]
        if scenario == "unavailable":
            return TransportResponse(503)
        notice = {
            "announcementId": "fixture-announcement", "announcementTitle": "权益分派实施公告",
            "announcementTime": int(datetime.combine(DAY, time.min, MARKET_TIME_ZONE).timestamp()) * 1000,
            "secCode": "000823", "orgId": "wrong" if scenario == "wrong-issuer" else ISSUER,
        }
        notices = [notice] if scenario in {"notice", "wrong-issuer"} else []
        count = 1 if scenario == "missing-page" else len(notices)
        return TransportResponse(200, body=json.dumps({
            "totalAnnouncement": count, "totalRecordNum": count, "announcements": notices, "hasMore": False,
        }))

    signed_url = f"https://o.thsi.cn/fixture/{version}/events.parquet?signature=fixture"
    market = SimpleNamespace(request=lambda *_args, **_kwargs: SimpleNamespace(data={"presigned_url": signed_url}))
    observer = TradingPnlActionObserver(
        market, SimpleNamespace(request=response), now=lambda: datetime.combine(DAY, time(18), MARKET_TIME_ZONE),
    )
    result = observer.observe({(DAY, CODE)})[DAY, CODE]
    assert result.reason == expected
    assert all(not call.allow_redirects and call.max_response_bytes for call in calls)
    if scenario == "clear":
        assert result.dump_version == version
        assert result.disclosure_through == DAY and len(result.disclosure_checksum) == 64
        assert len(calls) == 3
