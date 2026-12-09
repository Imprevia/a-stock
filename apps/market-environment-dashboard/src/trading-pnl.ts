export type TradeFields = Record<string, string | number | boolean | null>
export type LedgerStatus = 'ok' | 'estimated' | 'closed' | 'setup' | 'before-start' | 'future' | 'insufficient'
export type Decision = 'add' | 'skip' | 'keep-distinct'

export interface DaySummary {
  date: string
  status: LedgerStatus
  pnl: string | null
  estimated_pnl?: string | null
  action_estimate_date?: string | null
  same_day_retry?: 'awaiting-evidence' | 'window-closed'
  issues: string[]
  has_recorded_fills?: boolean
  blocking_coverage_date?: string | null
  blocking_holdings_date?: string | null
  blocking_holdings_issues?: string[]
}

export interface ImportedTrade {
  id: number
  date: string
  security: string
  name: string | null
  side: string
  quantity: number
  price: string | null
}

export interface ImportResult {
  batch_id: string | null
  imported: ImportedTrade[]
  saved?: { id: number; date: string }[]
  skipped: unknown[]
}

export interface BatchCoverage {
  revision: number
  pending_dates: string[]
}

export interface CalculationResult {
  status: 'running' | 'complete' | 'partial' | 'waiting-settlement' | 'retry'
  start: string
  end: string | null
  missing: { date: string; security?: string; reason: string }[]
  revision: number
}

export function calculationRequest(batch: string, method: 'GET' | 'POST' = 'GET'): Promise<CalculationResult> {
  return ledgerRequest(`/calculations/${encodeURIComponent(batch)}`, method === 'POST' ? {} : undefined)
}

export function calculationQuery(query: Record<string, unknown>): { batch?: string; start?: string; end?: string } {
  const { batch, start, end } = query
  const isDate = (value: unknown): value is string => typeof value === 'string' && /^20\d{2}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$/.test(value)
  return {
    ...(typeof batch === 'string' && batch ? { batch } : {}),
    ...(isDate(start) && isDate(end) && start <= end ? { start, end } : {}),
  }
}

export function dayPnl(day: DaySummary): string | null {
  if (day.status === 'estimated') return day.estimated_pnl ?? null
  return day.status === 'ok' ? day.pnl : null
}

export function dayPnlLabel(day: DaySummary): string {
  const value = dayPnl(day)
  if (value == null) {
    if (day.same_day_retry === 'awaiting-evidence') return '待补算'
    if (day.same_day_retry === 'window-closed') return '补算截止'
    return statusText[day.status]
  }
  return day.status === 'estimated' ? `估算 ${currency(value)}` : currency(value)
}

export interface LedgerMonth {
  month: string
  days: DaySummary[]
  revision: number
  opening_date: string | null
  settled_through: string
  account_summary: AccountSummary
  holdings_recovery?: HoldingsRecovery | null
}

export interface HoldingsRecovery {
  date: string
  affected_days: number
  fixes: { issue: string; kind: 'retry' | 'review' }[]
}

interface AccountMetric {
  amount: string | null
  status: 'ok' | 'estimated' | 'insufficient'
  issues: string[]
}

export interface AccountSummary {
  as_of: string | null
  latest_verified: boolean
  opening_cash: string | null
  net_funding: string | null
  effective_net_funding: string | null
  net_funding_confirmed_as_of: string | null
  total_assets: AccountMetric
  market_value: AccountMetric
  total_pnl: AccountMetric
  holdings_gap?: { date: string; issues: string[] } | null
  holdings_recovery?: HoldingsRecovery | null
  coverage_gap_date?: string | null
}

export interface MarketBackfillResult {
  revision: number
  status: 'complete' | 'partial' | 'insufficient'
  added: { sessions: number; valuations: number }
  remaining: { date: string; issues: string[] }[]
  missing_closes: { date: string; security: string; reason: string }[]
}

export interface Position {
  security: string
  quantity: number
  close: string | null
  value: string | null
  source: string | null
}

export type LedgerRecord = TradeFields & { id: number; revision: number }

export interface TradePage {
  trades: {
    id: number; date: string; security: string; name: string; side: 'buy' | 'sell'; status: string
    filled_quantity: number; price: string | null; amount: string | null; settlement_amount?: string | null
  }[]
  next_before: { date: string; id: number } | null
}

export interface ReviewNote {
  text: string
  revision: number
}

export interface ReviewChangeIssue {
  side: 'calendar' | 'previous' | 'current'
  date: string
  reason: string
  retry_on?: string | null
}

export interface SecurityReview {
  security: string
  name: string | null
  historical_name_date?: string | null
  pnl: string | null
  change_pct: string | null
  change_issues?: ReviewChangeIssue[]
  has_action: boolean
  note: ReviewNote
}

export type ReviewDay = Pick<DaySummary, 'date' | 'status' | 'issues' | 'blocking_coverage_date' | 'blocking_holdings_date' | 'blocking_holdings_issues' | 'action_estimate_date' | 'same_day_retry'> & {
  securities: SecurityReview[]
}

export interface LedgerDay extends DaySummary {
  previous_date: string | null
  opening: Position[]
  closing: Position[]
  available_closes: { security: string; close: string; source: string }[]
  components: Record<string, string | null> | null
  executions: { security: string; side: string; quantity: number; commission: string; other_fees: string; unallocated_fees?: string; fee_source: string }[]
  actions: { security: string; share_delta: number; cash_adjustment: string; source: string }[]
  trades: LedgerRecord[]
  next_after: number | null
  coverage: 'complete' | 'no-trades' | null
  revision: number
}

export interface DraftRow {
  digest: string
  row_number: number
  fields: TradeFields
  raw: string
  region: [number, number]
  issues: string[]
  blocked: boolean
  screenshot_amount?: string | null
  settlement_fee?: string | null
  name_review?: {
    status: 'verified' | 'differs' | 'missing' | 'conflict' | 'identity-needed'
    ocr_name: string
    reference_name?: string
    as_of?: string
    sources?: string[]
  }
  matches: { kind: string; id?: number; digest?: string; row_number?: number; fields: TradeFields }[]
}

export interface Draft {
  id: string
  revision: number
  images: { digest: string; hints: string[]; rows: DraftRow[]; legacy_recognition?: boolean }[]
}

export const LEDGER_API = '/api/trading-pnl'

export class LedgerError extends Error {
  constructor(message: string, public readonly status: number, public readonly detail?: {
    added?: MarketBackfillResult['added']
    note?: ReviewNote
  }) {
    super(message)
  }
}

export async function ledgerRequest<T>(path: string, body?: unknown, method: 'POST' | 'PUT' = 'POST'): Promise<T> {
  const form = body instanceof FormData
  const response = await fetch(`${LEDGER_API}${path}`, body === undefined ? {} : {
    method,
    headers: form ? undefined : { 'Content-Type': 'application/json' },
    body: form ? body : JSON.stringify(body),
  })
  const payload = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = payload?.detail
    const reason = typeof detail === 'string' ? detail
      : Array.isArray(detail) ? detail.map((item: { msg: string }) => item.msg).join('，')
      : detail?.message
    throw new LedgerError(reason || '请求失败，请重试', response.status, detail)
  }
  return payload as T
}

export function shanghaiDate(): string {
  return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' }).format(new Date())
}

export function currency(value: string | null | undefined): string {
  if (value == null) return '—'
  const formatted = new Intl.NumberFormat('zh-CN', { style: 'currency', currency: 'CNY' }).format(Number(value))
  return Number(value) > 0 ? `+${formatted}` : formatted
}

export function amount(value: string | null | undefined): string {
  if (value == null) return '—'
  return new Intl.NumberFormat('zh-CN', { style: 'currency', currency: 'CNY' }).format(Number(value))
}

export function statusLabel(status: string): string {
  return ({ filled: '全部成交', partial: '部分成交', pending: '未成交委托', canceled: '撤单' } as Record<string, string>)[status] ?? status
}

export function issueLabel(issue: string): string {
  const [key, first, second] = issue.split(':')
  const label = ({
    'opening-required': '请先确认期初持仓', 'coverage-unconfirmed': '交易流水待确认',
    'calendar-missing': '交易日历待补', 'prior-holdings-unconfirmed': '上一交易日持仓待核对',
    'fees-unconfirmed': '费用待核对', 'missing-actions': first ? `${first} 公司行动待核对` : '公司行动待核对',
    'missing-close': [...[first, second].filter(Boolean), '缺收盘价'].join(' '),
    'negative-position': first ? `${first} 持仓数量异常` : '持仓数量异常',
    'order-conflict': `委托 ${first} 的成交记录有冲突`,
    'coverage-blocked': `${first} 的交易流水待确认`,
    'calendar-chain-gap': `截至 ${first} 的持仓缺少连续交易日历`,
    'fuyao-calendar-coverage': '缺少可核实的 Fuyao 交易日关系',
    'fuyao-calendar-unavailable': 'Fuyao 交易日历暂不可用',
    'fuyao-invalid-calendar': 'Fuyao 交易日历未通过校验',
    'fuyao-close-missing': 'Fuyao 缺可用的不复权收盘价',
    'fuyao-history-unavailable': 'Fuyao 日线暂不可用',
    'fuyao-history-rejected': 'Fuyao 拒绝日线请求',
    'fuyao-history-permission': 'Fuyao 日线凭据或权限有问题',
    'fuyao-history-rate-limited': 'Fuyao 日线请求受限，请稍后重试',
    'fuyao-invalid-history': 'Fuyao 日线未通过校验',
    'fuyao-batch-limit': '本轮补齐达到上限，剩余数据可重试',
    'action-estimate-pending': first ? `${first} 公司行动待核` : '公司行动待核',
    'action-estimate-dependency': `${first} 的公司行动待核`,
    'action-observation-delayed': '同日事件包尚未更新',
    'action-observation-unavailable': '公司行动核对来源暂不可用',
    'action-observation-invalid': '公司行动核对来源未通过校验',
    'action-observation-event': '发现可能相关的公司行动，权益待核',
    'fuyao-action-coverage-unknown': 'Fuyao 公司行动覆盖待核验',
    'fuyao-action-entitlement-unverified': '公司行动的实际权益待核验',
    'fuyao-conflicting-action': 'Fuyao 公司行动记录存在冲突',
    'fuyao-invalid-actions': 'Fuyao 公司行动未通过校验',
    'fuyao-actions-unavailable': 'Fuyao 公司行动暂不可用',
    'fuyao-actions-rejected': 'Fuyao 拒绝公司行动请求',
    'fuyao-actions-permission': 'Fuyao 公司行动凭据或权限有问题',
    'fuyao-actions-rate-limited': 'Fuyao 公司行动请求受限，请稍后重试',
    'fuyao-actions-batch-limit': '本轮已达公司行动查询上限，剩余数据可重试',
    'fallback-action-coverage-unknown': '备用来源的公司行动覆盖待核验',
    'fallback-action-entitlement-unverified': '备用来源发现公司行动，实际权益待核验',
    'fallback-conflicting-action': '备用来源的公司行动记录存在冲突',
    'fallback-invalid-actions': '备用来源的公司行动证据未通过校验',
    'fallback-actions-unavailable': '备用公司行动来源暂不可用',
  } as Record<string, string>)[key]
  if (!label) return issue
  return first && /^(?:(fuyao|fallback)-.*action|action-observation-)/.test(key) ? `${first} ${label}` : label
}

function actionIssueDetails(issues: string[]): string[] {
  const detailed = new Set(issues.filter(issue => /^(?:(fuyao|fallback)-.*action|action-observation-)/.test(issue)).map(issue => issue.split(':')[1]))
  return issues.filter(issue => !issue.startsWith('missing-actions:') || !detailed.has(issue.split(':')[1]))
}

export function dayIssueLabels(day: Pick<DaySummary, 'date' | 'issues' | 'blocking_coverage_date' | 'blocking_holdings_date' | 'blocking_holdings_issues' | 'action_estimate_date' | 'same_day_retry'>): string[] {
  const issues = actionIssueDetails(day.issues).filter(issue => issue !== 'action-estimate-pending').map(issueLabel)
  if (day.same_day_retry === 'awaiting-evidence') issues.unshift('等待证据更新，今日补算窗口截至 17:00（上海时间）')
  if (day.same_day_retry === 'window-closed') issues.unshift('当日补算窗口已过，仍缺公司行动证据')
  if (day.action_estimate_date && day.action_estimate_date < day.date) {
    issues.push(`${day.action_estimate_date} 的公司行动待核`)
  }
  if (day.blocking_coverage_date && day.blocking_coverage_date < day.date) {
    issues.push(issueLabel(`coverage-blocked:${day.blocking_coverage_date}`))
  }
  if (day.blocking_holdings_date && day.blocking_holdings_date < day.date) {
    for (const issue of actionIssueDetails(day.blocking_holdings_issues ?? [])) {
      issues.push(`${day.blocking_holdings_date} · ${issueLabel(issue)}`)
    }
  }
  return [...new Set(issues)]
}

export function recordedTradeLabel(day: DaySummary): string | null {
  if (day.status === 'estimated' && day.has_recorded_fills === false) return '无已入账成交，按零笔成交估算'
  if (day.status === 'insufficient' && day.has_recorded_fills) return '有已入账成交'
  return null
}

export const statusText: Record<LedgerStatus, string> = {
  ok: '已计算', estimated: '估算', closed: '休市', setup: '待初始化', 'before-start': '起始日前', future: '未到日期', insufficient: '待补证据',
}

export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : '操作失败，请重试'
}
