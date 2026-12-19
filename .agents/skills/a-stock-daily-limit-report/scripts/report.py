"""Read exact-date market snapshots and render the daily chat report."""

import argparse
from collections import Counter
from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
import re
from urllib.parse import urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo('Asia/Shanghai')
BASE_URL = 'http://192.168.1.20:32001'
INDUSTRY = Path(__file__).resolve().parents[2] / (
    'a-stock-active-industry-scan/.cache/active-industry-scan/industry'
)
# SSE notice 2025-45; weekends are filtered independently.
HOLIDAYS = {2026: (('01-01', '01-03'), ('02-15', '02-23'), ('04-04', '04-06'),
                   ('05-01', '05-05'), ('06-19', '06-21'), ('09-25', '09-27'),
                   ('10-01', '10-07'))}
EXCHANGES = {'SZSE': ('深市', '.SZ'), 'SSE': ('沪市', '.SH'), 'BSE': ('北交所', '.BJ')}


class EvidenceError(ValueError):
    pass


def require(valid, message):
    if not valid:
        raise EvidenceError(message)


def is_closed(day):
    month_day = day.strftime('%m-%d')
    return day.weekday() >= 5 or any(
        start <= month_day <= end for start, end in HOLIDAYS.get(day.year, ())
    )


def http_json(url):
    with urlopen(url, timeout=8) as response:
        return json.load(response)


class Snapshot:
    def __init__(self, base_url, day, read):
        self.url = f'{base_url.rstrip("/")}/api/v2/market-environment/{day}/limits'
        self.day = day.isoformat()
        self.read = read
        self.revision = None
        self.summary = self.get()['data']
        require(self.summary['membershipQuality']['status'] in ('ok', 'degraded')
                and self.summary['membershipQuality']['asOf'] == self.day,
                '基础涨跌停池尚未确认完整')

    def get(self, path='', **query):
        if self.revision is not None:
            query['revision'] = self.revision
        response = self.read(self.url + path + ('?' + urlencode(query) if query else ''))
        require(response['asOf'] == response['quality']['actualDate'] == self.day, '行情日期不匹配')
        revision = response['snapshotRevision']
        require(isinstance(revision, str) and revision and self.revision in (None, revision), '快照版本不一致')
        self.revision = revision
        return response

    def pool(self, name, expected):
        require(type(expected) is int and expected >= 0, '股票池数量未确认')
        seen_cursors = set()
        rows = {}
        query = {'limit': 100}
        while True:
            page = self.get(f'/pools/{name}', **query)
            require(page['quality']['status'] in ('ok', 'degraded'), '股票池证据不足')
            items = page['data']['items']
            pagination = page['pagination']
            require(len(items) == pagination['returned'], '分页条数不一致')
            for row in items:
                code, exchange, identity = row['code'], row['exchange'], row['securityId']
                require(re.fullmatch(r'[0-9]{6}', code) and exchange in EXCHANGES
                        and identity == f'{exchange}:{code}' and identity not in rows
                        and row['poolType'] == ('limit_up' if name == 'promoted' else name), '证券身份或股票池不一致')
                rows[identity] = row
            require(len(rows) <= expected, '名单数量超过快照统计')
            cursor = pagination['nextCursor']
            require(type(pagination['hasMore']) is bool and pagination['hasMore'] == bool(cursor), '分页状态冲突')
            if not cursor:
                break
            require(bool(items) and cursor not in seen_cursors, '分页游标重复或无进展')
            seen_cursors.add(cursor)
            query['cursor'] = cursor
        require(len(rows) == expected, '逐股名单与快照统计不一致')
        return rows


def load_industry(day, folder):
    for path in sorted(folder.glob('level1-????-??-??.json'), reverse=True):
        try:
            vintage = date.fromisoformat(path.stem.removeprefix('level1-'))
            if vintage > day:
                continue
            data = json.loads(path.read_text(encoding='utf-8'))
            if data['asOf'] != vintage.isoformat() or data['level'] != 1:
                continue
            lookup = {}
            for board in data['boards']:
                if board['level'] == 1 and board['name'].strip():
                    for member in board['members']:
                        lookup.setdefault(member, set()).add(board['name'].strip())
            if lookup:
                return {code: next(iter(names)) for code, names in lookup.items() if len(names) == 1}, vintage
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return {}, None


def text(value):
    return re.sub(r'([\\|*`\[\]<>_])', r'\\\1', ' '.join(str(value).split()))


def stock(row):
    return f"{text(row['name'])}（{row['code']}）"


def percentage(part, total):
    return f'{part / total:.2%}' if total else '数据不足'


def signed_change(value):
    if value is None:
        return '—'
    number = Decimal(str(value))
    require(number.is_finite(), '存在无效涨跌幅')
    return f"{number.quantize(Decimal('.01'), rounding=ROUND_HALF_UP):+.2f}%"


def trading_day_report(day, base_url=BASE_URL, read=http_json, industry_dir=INDUSTRY):
    current = Snapshot(base_url, day, read)
    s = current.summary
    promotion = s['promotionQuality']
    empty_denominator = promotion.get('reason') == 'zero-denominator'
    require((promotion['status'] in ('ok', 'degraded') or empty_denominator)
            and s['promotionSampleAsOf'] == day.isoformat(), '晋级样本尚未就绪')
    previous = date.fromisoformat(s['promotionPreviousAsOf'])
    require(previous < day and not is_closed(previous), '前一交易日指针不合法')
    prior = Snapshot(base_url, previous, read)
    up = current.pool('limit_up', s['limitUpCount'])
    down = current.pool('limit_down', s['limitDownCount'])
    failed = current.pool('failed_limit_up', s['failedLimitUpCount'])
    promoted = current.pool('promoted', s['todayPromoted'])
    prior_up = prior.pool('limit_up', prior.summary['limitUpCount'])
    require(not (up.keys() & failed.keys() or up.keys() & down.keys() or failed.keys() & down.keys()), '涨跌停及炸板池成员重叠')
    require(promoted.keys() == up.keys() & prior_up.keys()
            and len(prior_up) == s['yesterdayLimitUpEligible'], '晋级与两日涨停交集不一致')
    streaks = {key: row['streakDays'] for key, row in up.items()}
    require(all(type(n) is int and n > 0 for n in streaks.values())
            and max(streaks.values(), default=None) == (s['maxStreak'] if up else None)
            and {key for key, n in streaks.items() if n > 1} == promoted.keys(), '连板梯队证据不一致')
    require(all(row['streakDays'] == streaks[key] and type(prior_up[key]['streakDays']) is int
                and streaks[key] == prior_up[key]['streakDays'] + 1 for key, row in promoted.items()), '晋级前后连板数不连续')
    for field, numerator, denominator in [('promotionRatio', len(promoted), len(prior_up)),
                                          ('failedLimitUpRatio', len(failed), len(up) + len(failed))]:
        ratio = s[field]
        require((denominator and type(ratio) in (int, float) and abs(float(ratio) - numerator / denominator) < .000051)
                or (not denominator and ratio is None), '统计比率与成员不一致')

    industry, vintage = load_industry(day, industry_dir)
    top = '、'.join(stock(row) + f" {row['streakDays'] - 1} 进 {row['streakDays']}"
                   for row in sorted(promoted.values(), key=lambda item: item['code'])
                   if row['streakDays'] == s['maxStreak'])
    if not top:
        top = '1 板' if up else '无涨停股'
    title = f'{day.year} 年 {day.month} 月 {day.day} 日 A 股盘后复盘'
    lines = [f'# {title}', '', f'**涨停 {len(up)} 只、跌停 {len(down)} 只、炸板 {len(failed)} 只、连板晋级 {len(promoted)} 只。** '
             f'{previous.month} 月 {previous.day} 日的 {len(prior_up)} 只涨停股中，有 {len(promoted)} 只在当日再次涨停，'
             f'**晋级率 {percentage(len(promoted), len(prior_up))}**。当日**炸板率 {percentage(len(failed), len(up) + len(failed))}**，最高板：**{top}**。',
             '', f'## 连板晋级｜{len(promoted)} 只', '', '| 晋级 | 股票 | 代码 | 同花顺一级行业 |', '|---|---|---|---|']
    levels = Counter(row['streakDays'] for row in promoted.values())
    counts = Counter()
    displayed = set()
    for row in sorted(promoted.values(), key=lambda item: (-item['streakDays'], item['code'])):
        level = row['streakDays']
        group = '' if level in displayed else f'**{level - 1} 进 {level}（{levels[level]} 只）**'
        displayed.add(level)
        name = industry.get(row['code'] + EXCHANGES[row['exchange']][1])
        if name:
            counts[name] += 1
        lines.append(f"| {group} | {text(row['name'])} | {row['code']} | {text(name or '未核实')} |")
    if promoted:
        lines += ['', f'{len(promoted)} 只晋级股已计入 {len(up)} 只涨停股。']
    else:
        lines += ['', '无晋级股。']
    if counts:
        clustered = {name: count for name, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])) if count > 1}
        if clustered:
            lines += ['', '晋级较集中的行业为' + '、'.join(f'{text(name)}（{count} 只）' for name, count in clustered.items()) + '。']
    for name, rows in [('首板涨停', [row for key, row in up.items() if streaks[key] == 1]),
                       ('收盘跌停', list(down.values()))]:
        lines += ['', f'## {name}｜{len(rows)} 只', '']
        for ex, (label, _) in EXCHANGES.items():
            stocks = [stock(row) for row in sorted(rows, key=lambda item: item['code']) if row['exchange'] == ex]
            if stocks:
                lines.append(f'- **{label} {len(stocks)} 只**　' + '、'.join(stocks) + '。')
        if not rows:
            lines.append('无。')
    lines += ['', f'## 炸板｜{len(failed)} 只', '', '盘中触及涨停、收盘未封板，按收盘涨幅从高到低排列。', '',
              '| 股票 | 收盘涨幅 | 开板次数 |', '|---|---:|---:|']
    for row in sorted(failed.values(), key=lambda item: (-(item.get('changePct') if item.get('changePct') is not None else float('-inf')), item['code'])):
        times = row.get('openTimes')
        lines.append(f"| {stock(row)} | {signed_change(row.get('changePct'))} | {times if type(times) is int and times >= 0 else '—'} |")
    if not failed:
        lines += ['', '无炸板股。']
    quality = s['membershipQuality']
    source = {'fuyao+eastmoney': '扶摇与东方财富合并口径', 'fuyao': '扶摇', 'eastmoney': '东方财富'}.get(quality.get('source'), '看板记录的行情来源')
    note = f'行情来自{source}，未按 ST 属性剔除股票。'
    if quality['status'] == 'degraded':
        note += '来源名单或附加字段存在差异，逐股名单按看板口径列出。'
    note += '晋级按相邻两日收盘涨停名单的交集复核。'
    if vintage:
        note += f'行业按 {vintage.isoformat()} 同花顺成分缓存匹配，不代表涨停题材。'
    else:
        note += '缺少适用的同花顺行业缓存，行业未核实。'
    return '\n'.join(lines + ['', f'{note} [盘后快照]({current.url})'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', type=date.fromisoformat, required=True)
    parser.add_argument('--base-url', default=BASE_URL)
    parser.add_argument('--industry-dir', type=Path, default=INDUSTRY)
    args = parser.parse_args()
    now = datetime.now(SHANGHAI)
    if is_closed(args.date):
        print(f'closed: {args.date} 休市（周末或上交所公告）')
        return 3
    if args.date > now.date() or (args.date == now.date() and now.time() < time(15)):
        print(f'pending: {args.date} 尚未收盘')
        return 2
    try:
        print(trading_day_report(args.date, args.base_url, industry_dir=args.industry_dir))
    except EvidenceError as exc:
        print(f'pending: {args.date} {exc}')
        return 2
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        calendar = '；年度休市公告尚未内置' if args.date.year not in HOLIDAYS else ''
        print(f'pending: {args.date} 看板不可用或当日证据尚未完整{calendar}')
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
