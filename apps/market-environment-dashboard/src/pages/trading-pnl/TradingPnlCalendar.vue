<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { CalendarDays, ChevronLeft, ChevronRight, Upload } from 'lucide-vue-next'
import { amount, calculationQuery, currency, dayIssueLabels, dayPnl, dayPnlLabel, errorMessage, issueLabel, LedgerError, ledgerRequest, recordedTradeLabel, shanghaiDate, type DaySummary, type LedgerMonth, type MarketBackfillResult } from '../../trading-pnl'
import CalculationRange from './CalculationRange.vue'
import './trading-pnl.css'

const route = useRoute()
const router = useRouter()
const openingDate = ref('2026-01-20')
const coverageStart = ref('2026-01-21')
const coverageEnd = ref('2026-01-21')
const coverageKind = ref('complete')
const evidence = ref<File | null>(null)
const evidencePanel = ref<HTMLDetailsElement | null>(null)
const month = computed(() => typeof route.query.month === 'string' && /^20\d{2}-(0[1-9]|1[0-2])$/.test(route.query.month)
  ? route.query.month : shanghaiDate().slice(0, 7))
const resultQuery = computed(() => ({ ...calculationQuery(route.query), month: month.value }))
const data = ref<LedgerMonth | null>(null)
const openingCash = ref('')
const netFunding = ref('')
const account = computed(() => data.value?.account_summary)
const fundingDate = computed(() => {
  const asOf = account.value?.as_of
  const opening = data.value?.opening_date
  return asOf && opening && asOf > opening ? asOf : null
})
const appliedFunding = computed(() => account.value?.effective_net_funding ?? account.value?.net_funding)
const fundingSource = computed(() => {
  const summary = account.value
  if (!fundingDate.value || !summary || summary.effective_net_funding == null) return ''
  const confirmed = summary.net_funding_confirmed_as_of
  if (!confirmed) return '默认为零'
  return confirmed === fundingDate.value ? '当日已确认' : `沿用 ${confirmed} 确认值`
})
const fundingEdits = computed(() => {
  const currentCash = account.value?.opening_cash
  const date = fundingDate.value
  return {
    ...(openingCash.value && (currentCash == null || Number(openingCash.value) !== Number(currentCash))
      ? { opening_cash: openingCash.value } : {}),
    ...(date && netFunding.value && (appliedFunding.value == null || Number(netFunding.value) !== Number(appliedFunding.value))
      ? { net_funding: netFunding.value, as_of: date } : {}),
  }
})
const hasFundingEdits = computed(() => Object.keys(fundingEdits.value).length > 0)
const monthBlocker = computed(() => data.value?.month === month.value
  ? data.value?.days.find(day => day.status === 'insufficient' && day.blocking_holdings_date)
  : undefined)
const monthRecovery = computed(() => data.value?.month === month.value ? data.value.holdings_recovery : null)
const metrics = [
  { key: 'total_assets', label: '总资产' },
  { key: 'market_value', label: '持股市值' },
  { key: 'total_pnl', label: '总盈亏' },
] as const
const fundingIssues: Record<string, string> = {
  'opening-cash-missing': '待确认期初现金',
  'net-funding-missing': '待确认截至当日的累计净入金',
}
const error = ref('')
const notice = ref('')
const calculationRefresh = ref(0)
const loading = ref(false)
const saving = ref(false)
const marketStart = ref('')
const marketEnd = ref('')
const backfilling = ref(false)
const backfill = ref<(MarketBackfillResult & { start: string; end: string }) | null>(null)
const backfillTitle: Record<MarketBackfillResult['status'], string> = {
  complete: '所选日期的估值证据已齐备', partial: '已补齐部分数据', insufficient: '所选范围仍缺证据',
}
const weekdays = ['一', '二', '三', '四', '五', '六', '日']
const offset = computed(() => (new Date(`${month.value}-01T00:00:00Z`).getUTCDay() + 6) % 7)
const label = computed(() => month.value.replace('-', ' 年 ') + ' 月')
let requestNumber = 0

function tileLabel(day: DaySummary): string {
  return [`${day.date} ${dayPnlLabel(day)}`, recordedTradeLabel(day)].filter(Boolean).join(' · ')
}

function openEvidence(): void {
  if (!evidencePanel.value) return
  evidencePanel.value.open = true
  evidencePanel.value.scrollIntoView({ block: 'nearest' })
  evidencePanel.value.querySelector('input')?.focus({ preventScroll: true })
}

const marketBounds = computed(() => {
  if (!data.value?.opening_date || data.value.month !== month.value) return null
  const start = new Date(`${data.value.opening_date}T00:00:00Z`)
  start.setUTCDate(start.getUTCDate() + 1)
  return { start: start.toISOString().slice(0, 10), end: data.value.settled_through }
})
const remainingByDate = computed(() => {
  if (!backfill.value) return []
  const byDate = new Map<string, string[]>()
  for (const day of backfill.value.remaining) {
    byDate.set(day.date, day.issues.map(issueLabel))
  }
  for (const row of backfill.value.missing_closes) {
    const issues = byDate.get(row.date) ?? []
    issues.push(`${row.security} · ${issueLabel(row.reason)}`)
    byDate.set(row.date, issues)
  }
  return [...byDate.entries()].sort(([first], [second]) => first.localeCompare(second))
})

async function load(): Promise<void> {
  const sequence = ++requestNumber
  loading.value = true
  error.value = ''
  try {
    const result = await ledgerRequest<LedgerMonth>(`/months/${month.value}`)
    if (sequence === requestNumber) data.value = result
  } catch (reason) {
    if (sequence === requestNumber) { error.value = errorMessage(reason); data.value = null }
  } finally {
    if (sequence === requestNumber) loading.value = false
  }
}

function move(offsetMonths: number): void {
  const target = new Date(`${month.value}-01T00:00:00Z`)
  target.setUTCMonth(target.getUTCMonth() + offsetMonths)
  void router.push({ name: 'trading-pnl-calendar', query: { ...resultQuery.value, month: target.toISOString().slice(0, 7) } })
}

async function commit(action: () => Promise<void>): Promise<void> {
  if (saving.value) return
  saving.value = true
  notice.value = ''
  error.value = ''
  try { await action() } catch (reason) { error.value = errorMessage(reason) } finally { saving.value = false }
}

async function confirmOpening(): Promise<void> {
  await commit(async () => {
    await ledgerRequest('/opening', { date: openingDate.value, positions: {} })
    const next = new Date(`${openingDate.value}T00:00:00Z`)
    next.setUTCDate(next.getUTCDate() + 1)
    const startMonth = next.toISOString().slice(0, 7)
    if (startMonth === month.value) await load()
    else await router.replace({ query: { ...resultQuery.value, month: startMonth } })
    notice.value = '已确认期初空仓。'
  })
}

async function confirmRange(): Promise<void> {
  if (!data.value) return
  await commit(async () => {
    const result = await ledgerRequest<{confirmed_days: number}>('/coverage', {
      start: coverageStart.value, end: coverageEnd.value, kind: coverageKind.value, revision: data.value!.revision,
    })
    await load()
    calculationRefresh.value++
    notice.value = `已确认 ${result.confirmed_days} 天的流水覆盖。`
  })
}

async function confirmFunding(): Promise<void> {
  const current = data.value
  if (!current || loading.value || !hasFundingEdits.value) return
  const changes = fundingEdits.value
  await commit(async () => {
    await ledgerRequest('/funding', { revision: current.revision, ...changes })
    await load()
    notice.value = '资金已确认。'
  })
}

async function uploadEvidence(): Promise<void> {
  if (!evidence.value) return
  await commit(async () => {
    const file = evidence.value!
    if (file.size > 1024 * 1024) throw new Error('盘后证据文件限 1 MB，请分批导入。')
    const content = JSON.parse(await file.text()) as unknown
    await ledgerRequest('/evidence', content)
    evidence.value = null
    await load()
    calculationRefresh.value++
    notice.value = '盘后证据已导入并重新计算。'
  })
}

async function fillMarketEvidence(): Promise<void> {
  if (!data.value || !marketStart.value || !marketEnd.value || saving.value) return
  const range = { start: marketStart.value, end: marketEnd.value }
  backfill.value = null
  backfilling.value = true
  try {
    await commit(async () => {
      try {
        const result = await ledgerRequest<MarketBackfillResult>('/evidence/fuyao', {
          ...range, revision: data.value!.revision,
        })
        backfill.value = { ...result, ...range }
        calculationRefresh.value++
      } catch (reason) {
        if (reason instanceof LedgerError && reason.status === 409) {
          await load()
          const added = reason.detail?.added
          if (added?.sessions || added?.valuations) {
            calculationRefresh.value++
            notice.value = `已保存 ${added.sessions} 条交易日历、${added.valuations} 条收盘价。`
          }
        }
        throw reason
      }
      await load()
    })
  } finally {
    backfilling.value = false
  }
}

watch(month, load, { immediate: true })
watch([() => data.value?.revision, () => account.value?.opening_cash], () => {
  openingCash.value = account.value?.opening_cash ?? ''
})
watch([() => data.value?.revision, fundingDate, appliedFunding], () => {
  netFunding.value = fundingDate.value ? appliedFunding.value ?? '' : ''
})
watch([month, () => marketBounds.value?.start, () => marketBounds.value?.end], () => {
  const bounds = marketBounds.value
  if (!bounds?.end) return
  const first = `${month.value}-01`
  const last = new Date(`${first}T00:00:00Z`)
  last.setUTCMonth(last.getUTCMonth() + 1, 0)
  const start = first > bounds.start ? first : bounds.start
  const end = last.toISOString().slice(0, 10)
  marketEnd.value = end < bounds.end ? end : bounds.end
  marketStart.value = start <= marketEnd.value ? start : ''
  if (!marketStart.value) marketEnd.value = ''
}, { immediate: true })
</script>

<template>
  <section class="pnl-page" aria-labelledby="pnl-calendar-title">
    <header class="pnl-heading">
      <div>
        <h1 id="pnl-calendar-title">盈亏日历</h1>
        <p>模拟交易 · 含持仓涨跌的当日总盈亏</p>
      </div>
      <nav class="pnl-inline" aria-label="交易复盘入口">
        <RouterLink class="pnl-button" :to="{ name: 'trading-pnl-trades', query: resultQuery }">交易记录</RouterLink>
        <RouterLink class="pnl-button" :to="{ name: 'trading-pnl-details', query: resultQuery }">盈亏日历详情</RouterLink>
        <RouterLink class="pnl-button pnl-primary" :to="{ name: 'trading-pnl-import', query: { month } }">
          <Upload :size="17" aria-hidden="true" /> 导入交易截图
        </RouterLink>
      </nav>
    </header>
    <p v-if="error" class="pnl-message pnl-error" role="alert">{{ error }} <button type="button" class="pnl-button" @click="load">刷新</button></p>
    <p v-if="notice" class="pnl-message" role="status">{{ notice }}</p>
    <CalculationRange :month="month" :refresh-token="calculationRefresh" />
    <form v-if="data && !data.opening_date" class="pnl-panel pnl-form" @submit.prevent="confirmOpening">
      <h2>设置期初</h2>
      <label>收盘空仓日期<input v-model="openingDate" required type="date" :max="shanghaiDate()" /></label>
      <button type="submit" class="pnl-button pnl-primary" :disabled="saving">确认期初空仓</button>
    </form>
    <div class="pnl-panel">
      <section v-if="account" class="pnl-account" aria-label="账户概览">
        <p v-if="account.as_of" class="pnl-muted">
          {{ account.as_of }} 收盘<span v-if="!account.latest_verified"> · 最新交易日待核验</span>
        </p>
        <dl class="pnl-account-grid">
          <div v-for="metric in metrics" :key="metric.key">
            <dt>{{ metric.label }}</dt>
            <dd class="pnl-account-value" :class="{
              'pnl-positive': metric.key === 'total_pnl' && Number(account[metric.key].amount) > 0,
              'pnl-negative': metric.key === 'total_pnl' && Number(account[metric.key].amount) < 0,
            }">{{ metric.key === 'total_pnl' ? currency(account[metric.key].amount) : amount(account[metric.key].amount) }}</dd>
            <dd v-if="account[metric.key].status === 'estimated'" class="pnl-muted">估算 · {{ account[metric.key].issues.map(issue => issue === 'coverage-unconfirmed' ? '流水待确认' : issueLabel(issue)).join('、') }}</dd>
            <dd v-else-if="account[metric.key].status === 'insufficient'" class="pnl-muted">
              {{ account[metric.key].issues.map(issue => fundingIssues[issue] ?? issueLabel(issue)).join('；') }}
            </dd>
          </div>
        </dl>
        <div v-if="account.holdings_recovery" class="pnl-message">
          <RouterLink class="pnl-back" :to="{ name: 'trading-pnl-day', params: { date: account.holdings_recovery.date }, query: resultQuery }">
            查看 {{ account.holdings_recovery.date }} 证据缺项
          </RouterLink>
          <p>影响 {{ account.holdings_recovery.affected_days }} 个已结算交易日</p>
          <ul class="pnl-issues">
            <li v-for="fix in account.holdings_recovery.fixes" :key="fix.issue">
              {{ issueLabel(fix.issue) }} · {{ fix.kind === 'retry' ? '待盘后重试' : '待人工核对' }}
            </li>
          </ul>
          <button v-if="account.holdings_recovery.fixes.some(fix => fix.kind === 'review')" type="button" class="pnl-button"
            @click="openEvidence">补充已核验证据</button>
        </div>
        <p v-else-if="account.holdings_gap" class="pnl-muted">
          <RouterLink class="pnl-back" :to="{ name: 'trading-pnl-day', params: { date: account.holdings_gap.date }, query: resultQuery }">
            查看 {{ account.holdings_gap.date }} 证据缺项
          </RouterLink>
          <span> · {{ account.holdings_gap.issues.map(issueLabel).join('，') }}</span>
        </p>
        <p v-if="account.coverage_gap_date" class="pnl-muted">
          <RouterLink class="pnl-back" :to="{ name: 'trading-pnl-day', params: { date: account.coverage_gap_date }, query: resultQuery }">
            核对 {{ account.coverage_gap_date }} 起待确认的流水
          </RouterLink>
        </p>
        <details v-if="data?.opening_date">
          <summary>确认资金</summary>
          <form class="pnl-form" @submit.prevent="confirmFunding">
            <label>期初现金（元）<input v-model.trim="openingCash" inputmode="decimal" pattern="[0-9]+([.][0-9]{1,2})?" /></label>
            <label v-if="fundingDate">
              累计净入金（元）<input v-model.trim="netFunding" inputmode="decimal" pattern="-?[0-9]+([.][0-9]{1,2})?"
                :aria-describedby="fundingSource ? 'pnl-funding-source' : undefined" />
            </label>
            <button type="submit" class="pnl-button" :disabled="saving || loading || !hasFundingEdits">确认</button>
            <p v-if="fundingSource" id="pnl-funding-source" class="pnl-muted pnl-funding-source">
              计算采用 {{ amount(appliedFunding) }} · {{ fundingSource }}
            </p>
          </form>
        </details>
      </section>
      <div class="pnl-month-toolbar">
        <button type="button" class="pnl-button" aria-label="上一月" :disabled="month === '2000-01'" @click="move(-1)"><ChevronLeft :size="20" /></button>
        <h2><CalendarDays :size="19" aria-hidden="true" /> {{ label }}</h2>
        <button type="button" class="pnl-button" aria-label="下一月" :disabled="month === '2099-12'" @click="move(1)"><ChevronRight :size="20" /></button>
      </div>
      <p v-if="loading" class="pnl-message" role="status">正在读取月历…</p>
      <div v-if="data?.month === month" class="pnl-calendar" aria-label="日历">
        <span v-for="weekday in weekdays" :key="weekday" class="pnl-weekday">{{ weekday }}</span>
        <span v-for="position in offset" :key="`offset-${position}`" aria-hidden="true" />
        <RouterLink v-for="day in data.days" :key="day.date" class="pnl-day-tile"
          :class="{ 'pnl-closed': day.status === 'closed', 'pnl-today': day.date === shanghaiDate() }"
          :aria-label="tileLabel(day)"
          :title="[recordedTradeLabel(day), ...dayIssueLabels(day)].filter(Boolean).join('，')"
          :to="{ name: 'trading-pnl-day', params: { date: day.date }, query: resultQuery }">
          <span>{{ Number(day.date.slice(-2)) }}</span>
          <span v-if="day.status === 'estimated'" class="pnl-day-state">估算</span>
          <span v-if="dayPnl(day) !== null" class="pnl-day-amount"
            :class="{ 'pnl-positive': Number(dayPnl(day)) > 0, 'pnl-negative': Number(dayPnl(day)) < 0 }">{{ currency(dayPnl(day)) }}</span>
          <span v-else-if="day.status !== 'estimated'" class="pnl-day-state">{{ dayPnlLabel(day) }}</span>
          <span v-if="recordedTradeLabel(day)" class="pnl-day-state">{{ day.has_recorded_fills ? '有成交' : '零笔成交' }}</span>
        </RouterLink>
      </div>
      <p v-if="data?.month === month && data.days.some(day => day.status === 'estimated' && (!day.action_estimate_date || day.blocking_coverage_date))" class="pnl-muted">估算按已入账记录推算。无已入账成交时按零笔成交估算，交易流水待确认。</p>
      <p v-if="data?.month === month && data.days.some(day => day.status === 'estimated' && day.action_estimate_date)" class="pnl-muted">部分估算的公司行动待核，取得证据后自动重算。</p>
      <div v-if="monthRecovery" class="pnl-message">
        <RouterLink class="pnl-back" :to="{ name: 'trading-pnl-day', params: { date: monthRecovery.date }, query: resultQuery }">
          查看 {{ monthRecovery.date }} 持仓缺项
        </RouterLink>
        <p>本月有 {{ monthRecovery.affected_days }} 个已结算交易日受影响</p>
        <ul class="pnl-issues">
          <li v-for="fix in monthRecovery.fixes" :key="fix.issue">
            {{ issueLabel(fix.issue) }} · {{ fix.kind === 'retry' ? '待盘后重试' : '待人工核对' }}
          </li>
        </ul>
        <button v-if="monthRecovery.fixes.some(fix => fix.kind === 'review')" type="button" class="pnl-button"
          @click="openEvidence">补充已核验证据</button>
      </div>
      <p v-else-if="monthBlocker?.blocking_holdings_date && monthBlocker.blocking_holdings_date !== account?.holdings_gap?.date" class="pnl-muted">
        <RouterLink class="pnl-back" :to="{ name: 'trading-pnl-day', params: { date: monthBlocker.blocking_holdings_date }, query: resultQuery }">
          查看 {{ monthBlocker.blocking_holdings_date }} 持仓缺项
        </RouterLink>
        <span> · {{ monthBlocker.blocking_holdings_issues?.map(issueLabel).join('，') }}</span>
      </p>
      <p v-if="data?.opening_date" class="pnl-muted">期初 {{ data.opening_date }} 收盘</p>
    </div>
    <section v-if="data?.opening_date" class="pnl-panel">
      <h2>确认流水覆盖</h2>
      <p>核对截图或交易记录后，可一次确认一段日期。</p>
      <form class="pnl-form" @submit.prevent="confirmRange">
        <label>起始日期<input v-model="coverageStart" required type="date" :max="shanghaiDate()" /></label>
        <label>结束日期<input v-model="coverageEnd" required type="date" :min="coverageStart" :max="shanghaiDate()" /></label>
        <label>确认内容<select v-model="coverageKind"><option value="complete">期间流水已录全</option><option value="no-trades">期间无成交</option></select></label>
        <button type="submit" class="pnl-button" :disabled="saving">确认覆盖</button>
      </form>
    </section>
    <section v-if="marketBounds" class="pnl-panel" aria-labelledby="pnl-fuyao-title">
      <h2 id="pnl-fuyao-title">从 Fuyao 补齐行情</h2>
      <form class="pnl-form" aria-labelledby="pnl-fuyao-title" @submit.prevent="fillMarketEvidence">
        <label>起始日期<input v-model="marketStart" required type="date" :min="marketBounds.start" :max="marketBounds.end" /></label>
        <label>结束日期<input v-model="marketEnd" required type="date" :min="marketStart || marketBounds.start" :max="marketBounds.end" /></label>
        <button type="submit" class="pnl-button" :disabled="saving || !marketStart || !marketEnd">
          {{ backfilling ? '正在补齐…' : '补齐行情' }}
        </button>
      </form>
      <p v-if="backfilling" role="status">正在查询交易日历和收盘价…</p>
      <template v-if="backfill">
        <p role="status">{{ backfill.start }} 至 {{ backfill.end }}。{{ backfillTitle[backfill.status] }}。新增 {{ backfill.added.sessions }} 条交易日历、{{ backfill.added.valuations }} 条收盘价。</p>
        <details v-if="remainingByDate.length" open>
          <summary>剩余缺项（{{ remainingByDate.length }} 天）</summary>
          <ul class="pnl-positions">
            <li v-for="[day, issues] in remainingByDate" :key="day">
              <RouterLink class="pnl-back" :to="{ name: 'trading-pnl-day', params: { date: day }, query: resultQuery }">{{ day }}</RouterLink>
              <span>{{ issues.join('；') }}</span>
            </li>
          </ul>
        </details>
      </template>
    </section>
    <details ref="evidencePanel" class="pnl-panel">
      <summary>导入本地盘后证据</summary>
      <form class="pnl-form" @submit.prevent="uploadEvidence">
        <label>交易日历、收盘价或公司行动 JSON<input type="file" accept="application/json,.json" @change="evidence = ($event.target as HTMLInputElement).files?.[0] ?? null" /></label>
        <button type="submit" class="pnl-button" :disabled="!evidence || saving">导入证据</button>
      </form>
    </details>
  </section>
</template>
