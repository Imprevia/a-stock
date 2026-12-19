from datetime import date
import importlib.util
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / '.agents/skills/a-stock-daily-limit-report/scripts/report.py'
spec = importlib.util.spec_from_file_location('daily_limit_report', SCRIPT)
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)
DAY = date(2026, 12, 11)


def reader(*, invalid=None):
    calls = []

    def read(url):
        request = urlsplit(url)
        query = parse_qs(request.query)
        calls.append(query)
        envelope = {'asOf': str(DAY), 'quality': {'actualDate': str(DAY), 'status': 'ok'}, 'snapshotRevision': 'r1'}
        if not query:
            envelope['data'] = {'membershipQuality': {'status': 'ok', 'asOf': str(DAY)}}
            return envelope
        assert query['revision'] == ['r1']
        last = 'cursor' in query
        code = '000002' if last and invalid != 'duplicate' else '000001'
        cursor = None if last else 'more'
        if invalid == 'revision' and last:
            envelope['snapshotRevision'] = 'r2'
        if invalid == 'date' and last:
            envelope['quality']['actualDate'] = '2026-12-10'
        envelope['data'] = {'items': [{'code': code, 'exchange': 'SZSE', 'securityId': f'SZSE:{code}', 'poolType': 'limit_up'}]}
        envelope['pagination'] = {'hasMore': not last, 'nextCursor': cursor, 'returned': 1}
        return envelope

    return read, calls


def test_pool_reads_every_page_at_the_same_revision():
    read, calls = reader()
    snapshot = report.Snapshot('http://fixture.invalid', DAY, read)
    assert list(snapshot.pool('limit_up', 2)) == ['SZSE:000001', 'SZSE:000002']
    assert calls[-1]['cursor'] == ['more']


@pytest.mark.parametrize('invalid', ['duplicate', 'revision', 'date'])
def test_pool_rejects_conflicting_pages(invalid):
    read, _ = reader(invalid=invalid)
    snapshot = report.Snapshot('http://fixture.invalid', DAY, read)
    with pytest.raises(report.EvidenceError):
        snapshot.pool('limit_up', 2)


def test_holiday_and_zero_denominator():
    assert report.is_closed(date(2026, 10, 7))
    assert report.is_closed(date(2026, 12, 12))
    assert not report.is_closed(DAY)
    assert report.percentage(0, 0) == '数据不足'
    assert report.percentage(0, 20) == '0.00%'
