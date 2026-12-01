"""Collect dated indications of corporate actions for provisional P&L."""

from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import re
from time import monotonic
from urllib.parse import urlencode, urlsplit

import pyarrow as pa
import pyarrow.parquet as parquet

from src.trading_system.data.provider_transport import TransportFailure, TransportPolicyGateway, TransportRequest

from ...application.ports.trading_pnl import ACTION_ESTIMATE_ISSUE, PnlActionObservation, PnlMarketEvidenceError
from .fuyao.limits_client import MARKET_TIME_ZONE
from .fuyao.market import FuyaoMarketClient, FuyaoMarketError


_DUMP_ID = "a_share_adjustment_factors_event_none_all"
_DUMP_PATH = "/api/dump/market-dumps/adjustment-factors/download-url"
_DISCLOSURE_HOST = "https://www.cninfo.com.cn"
_DISCLOSURE_LOOKBACK = timedelta(days=60)
_DISCLOSURE_PAGE_SIZE = 30
_MAX_DISCLOSURE_PAGES = 6
_MAX_DUMP_BYTES = 8 * 1024 * 1024
_MAX_SECURITIES = 10
_TIMEOUT = 4
_COLUMNS = ("thscode", "ex_date_ms")
_SECURITY = re.compile(r"[0-9]{6}\.(SH|SZ|BJ)")
_ACTION_NOTICE = re.compile(
    r"权益分派|利润分配实施|分红派息|现金分红|现金红利|除[权息]|配股|送红股|送股|转增股本|"
    r"合股|拆股|股东权益分配|减资实施|换股实施|股份注销|新增股份.*上市"
)


def _shanghai_date(value: int) -> date:
    if type(value) is not int:
        raise ValueError("invalid provider timestamp")
    return datetime.fromtimestamp(value / 1000, MARKET_TIME_ZONE).date()


class TradingPnlActionObserver:
    def __init__(self, market: FuyaoMarketClient, gateway: TransportPolicyGateway, *,
                 now: Callable[[], datetime]) -> None:
        self.market = market
        self.gateway = gateway
        self.now = now

    def _request(self, method, url, *, body=None, headers=None, bound=1_500_000):
        try:
            response = self.gateway.request(TransportRequest(
                method, url, body=body, headers=headers, timeout=_TIMEOUT,
                allow_redirects=False, max_response_bytes=bound, source_id="pnl-action-observation",
            ), cache_ttl=0.0)
        except TransportFailure:
            raise PnlMarketEvidenceError("action-observation-unavailable") from None
        if response.status_code != 200:
            raise PnlMarketEvidenceError("action-observation-unavailable")
        return response

    def _dump(self, now):
        result = self.market.request(_DUMP_PATH, requested_date=now.date()).data
        signed_url = result.get("presigned_url")
        if not isinstance(signed_url, str):
            raise ValueError("missing signed dump URL")
        url = urlsplit(signed_url)
        if (url.scheme != "https" or url.netloc != "o.thsi.cn" or not url.query
                or not url.path.endswith(".parquet")):
            raise ValueError("invalid signed dump target")
        response = self._request("GET", signed_url, bound=_MAX_DUMP_BYTES)
        headers = {key.lower(): value for key, value in response.headers.items()}
        checksum = sha256(response.body).hexdigest()
        if (headers.get("x-amz-meta-sha256") != checksum
                or headers.get("x-amz-meta-dump-id") != _DUMP_ID):
            raise ValueError("invalid dump identity or checksum")
        generated = datetime.fromisoformat(headers["x-amz-meta-generated-at"])
        if generated.utcoffset() is None:
            raise ValueError("dump timestamp lacks timezone")
        generated = generated.astimezone(MARKET_TIME_ZONE)
        version = headers["x-amz-meta-version"]
        if (generated > now or generated.time() < time(15) or generated.strftime("%Y%m%d") != version
                or version not in url.path.split("/")):
            raise ValueError("invalid dump version or generation time")
        start = date.fromisoformat(headers["x-amz-meta-coverage-start-date"])
        end = date.fromisoformat(headers["x-amz-meta-coverage-end-date"])
        if start > end:
            raise ValueError("invalid event range")
        file = parquet.ParquetFile(pa.BufferReader(response.body))
        if (file.metadata.num_rows != int(headers["x-amz-meta-row-count"])
                or not 1 <= file.metadata.num_rows <= 250_000):
            raise ValueError("invalid dump row count")
        events = set()
        for row in file.read(columns=_COLUMNS).to_pylist():
            security = row["thscode"]
            stamp = row["ex_date_ms"]
            day = _shanghai_date(stamp)
            if (not isinstance(security, str) or not _SECURITY.fullmatch(security) or not start <= day <= end
                    or stamp != int(datetime.combine(day, time.min, MARKET_TIME_ZONE).timestamp()) * 1000):
                raise ValueError("invalid dump event")
            events.add((day, security))
        # The event range can end before or after generation. Its endpoint is not a freshness watermark.
        return start, generated.date(), version, checksum, events

    def _issuers(self, codes):
        payload = self._request("GET", f"{_DISCLOSURE_HOST}/new/data/szse_stock.json").json()
        rows = [(row["code"], row["orgId"]) for row in payload["stockList"] if row["code"] in codes]
        totals = Counter(code for code, _ in rows)
        return {code: org for code, org in rows
                if totals[code] == 1 and isinstance(org, str) and re.fullmatch(r"[A-Za-z0-9]+", org)}

    def _disclosures(self, code, org, start, end, deadline):
        fingerprints = {}
        total = None
        potential_event = False
        for page in range(1, _MAX_DISCLOSURE_PAGES + 1):
            if monotonic() >= deadline:
                raise PnlMarketEvidenceError("action-observation-unavailable")
            payload = self._request(
                "POST", f"{_DISCLOSURE_HOST}/new/hisAnnouncement/query",
                body=urlencode({
                    "pageNum": page, "pageSize": _DISCLOSURE_PAGE_SIZE, "column": "szse",
                    "tabName": "fulltext", "stock": f"{code},{org}",
                    "seDate": f"{start}~{end}",
                }),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Referer": f"{_DISCLOSURE_HOST}/new/commonUrl/pageOfSearch?url=disclosure/list/search",
                    "X-Requested-With": "XMLHttpRequest", "User-Agent": "Mozilla/5.0",
                },
            ).json()
            reported_total = payload["totalAnnouncement"]
            if (type(reported_total) is not int or reported_total < 0
                    or reported_total != payload["totalRecordNum"] or total not in (None, reported_total)):
                raise ValueError("inconsistent announcement count")
            total = reported_total
            rows = payload["announcements"]
            if rows is None and total == 0:
                rows = []
            if not isinstance(rows, list):
                raise ValueError("invalid announcement page")
            for row in rows:
                identifier = row["announcementId"]
                day = _shanghai_date(row["announcementTime"])
                title = row["announcementTitle"]
                if (row["secCode"] != code or row["orgId"] != org or not start <= day <= end
                        or not isinstance(identifier, str) or not identifier or identifier in fingerprints
                        or not isinstance(title, str) or not title):
                    raise ValueError("invalid announcement identity")
                fingerprints[identifier] = f"{day} {title}"
                potential_event |= bool(_ACTION_NOTICE.search(re.sub(r"<[^>]*>", "", title)))
            if len(fingerprints) == total and payload["hasMore"] is False:
                digest = sha256(repr(sorted(fingerprints.items())).encode()).hexdigest()
                return potential_event, digest
            if payload["hasMore"] is not True or not rows or len(fingerprints) >= total:
                raise ValueError("incomplete announcement page")
        raise PnlMarketEvidenceError("action-observation-unavailable")

    def observe(self, dates: set[tuple[date, str]]) -> dict[tuple[date, str], PnlActionObservation]:
        if not dates:
            return {}
        now = self.now().astimezone(MARKET_TIME_ZONE)
        deadline = monotonic() + 20
        try:
            start, generated, version, checksum, events = self._dump(now)
        except (FuyaoMarketError, PnlMarketEvidenceError):
            return dict.fromkeys(dates, PnlActionObservation("action-observation-unavailable"))
        except (KeyError, OSError, OverflowError, ValueError, TypeError, pa.ArrowException):
            return dict.fromkeys(dates, PnlActionObservation("action-observation-invalid"))

        result = {}
        grouped = defaultdict(list)
        for day, security in sorted(dates, reverse=True):
            key = day, security
            if key in events:
                result[key] = PnlActionObservation("action-observation-event", version, checksum)
            elif day > generated:
                result[key] = PnlActionObservation("action-observation-delayed", version, checksum)
            elif day < start:
                result[key] = PnlActionObservation("action-observation-invalid", version, checksum)
            else:
                grouped[security].append(day)
        if not grouped:
            return result
        securities = list(grouped)[:_MAX_SECURITIES]
        try:
            issuers = self._issuers({security.partition(".")[0] for security in securities})
        except (KeyError, TypeError, ValueError, PnlMarketEvidenceError):
            issuers = {}
        for security, days in grouped.items():
            code = security.partition(".")[0]
            first = min(days) - _DISCLOSURE_LOOKBACK
            try:
                if security not in securities or code not in issuers:
                    raise PnlMarketEvidenceError("action-observation-unavailable")
                possible, digest = self._disclosures(code, issuers[code], first, now.date(), deadline)
                reason = "action-observation-event" if possible else ACTION_ESTIMATE_ISSUE
                observation = PnlActionObservation(reason, version, checksum, first, now.date(), digest)
            except PnlMarketEvidenceError as exc:
                observation = PnlActionObservation(exc.reason, version, checksum)
            except (KeyError, OverflowError, OSError, TypeError, ValueError):
                observation = PnlActionObservation("action-observation-invalid", version, checksum)
            result.update({(day, security): observation for day in days})
        return result
