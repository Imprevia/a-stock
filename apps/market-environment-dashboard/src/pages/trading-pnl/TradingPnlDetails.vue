<script setup lang="ts">
import { ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { currency, dayIssueLabels, errorMessage, ledgerRequest, statusText, type ReviewChangeIssue, type ReviewDay } from '../../trading-pnl'
import ReviewHeader from './ReviewHeader.vue'
import ReviewNoteEditor from './ReviewNoteEditor.vue'
import { useReviewMonth } from './useReviewMonth'
import './trading-pnl.css'

const { month, query } = useReviewMonth()
const days = ref<ReviewDay[] | null>(null)
const error = ref('')
const loading = ref(false)
let request = 0

async function load() {
  const current = ++request
  days.value = null
  loading.value = true
  error.value = ''
  try {
    const result = await ledgerRequest<{ days: ReviewDay[] }>(`/details?month=${month.value}`)
    if (request === current) days.value = result.days
  } catch (cause) {
    if (request === current) error.value = errorMessage(cause)
  } finally {
    if (request === current) loading.value = false
  }
}

function direction(value: string | null) {
  return Number(value) > 0 ? 'pnl-positive' : Number(value) < 0 ? 'pnl-negative' : ''
}

function percent(value: string | null) {
  return value == null ? '—' : `${Number(value) > 0 ? '+' : ''}${value}%`
}

function changeIssueLabel(issue: ReviewChangeIssue) {
  if (issue.side === 'calendar') return '上一交易日待核'
  const side = issue.side === 'previous' ? '上一交易日' : '当日'
  const reason = issue.reason === 'suspended-no-close' ? '停牌，无收盘价'
    : issue.retry_on ? '收盘价待补，将自动重试' : '暂无合格收盘价'
  return `${side}（${issue.date}）：${reason}`
}

watch(month, () => void load(), { immediate: true })
</script>

<template>
  <section class="pnl-page" aria-labelledby="pnl-review-title">
    <ReviewHeader title="盈亏日历详情">
      <p class="pnl-muted">收盘涨跌幅按相邻交易日的不复权收盘价计算；账户盈亏包含成交费用。</p>
    </ReviewHeader>
    <p v-if="loading" role="status">正在读取盈亏详情…</p>
    <p v-if="error" class="pnl-message pnl-error" role="alert">{{ error }}
      <button type="button" class="pnl-button" @click="load">重试</button>
    </p>
    <p v-if="days?.length === 0" class="pnl-panel pnl-muted">该月暂无可显示的盈亏详情。</p>
    <section v-for="day in days" :key="day.date" class="pnl-panel" :aria-labelledby="`pnl-review-${day.date}`">
      <div class="pnl-heading">
        <h2 :id="`pnl-review-${day.date}`">{{ day.date }}</h2>
        <RouterLink class="pnl-back" :to="{ name: 'trading-pnl-day', params: { date: day.date }, query }">查看单日明细</RouterLink>
      </div>
      <ul v-if="dayIssueLabels(day).length" class="pnl-issues">
        <li v-for="issue in dayIssueLabels(day)" :key="issue">{{ issue }}</li>
      </ul>
      <p v-if="!day.securities.length" class="pnl-muted">暂无可识别的证券 · {{ statusText[day.status] }}</p>
      <ul v-else class="pnl-review-list">
        <li v-for="row in day.securities" :key="row.security" class="pnl-review-row">
          <div class="pnl-review-security">
            <strong>{{ row.security }}</strong>
            <p v-if="row.name" class="pnl-muted">
              {{ row.name }}<span v-if="row.historical_name_date">（历史简称）</span>
            </p>
          </div>
          <div>
            <p class="pnl-muted">收盘涨跌幅</p>
            <strong :class="direction(row.change_pct)">{{ percent(row.change_pct) }}</strong>
            <p v-for="issue in row.change_issues" :key="issue.side" class="pnl-muted pnl-review-change-issue">
              {{ changeIssueLabel(issue) }}
            </p>
            <p v-if="row.change_pct == null && !row.change_issues?.length" class="pnl-muted">暂无合格收盘价</p>
            <p v-if="row.has_action" class="pnl-muted">有公司行动，涨跌幅口径可能与行情终端不同。</p>
          </div>
          <div>
            <p class="pnl-muted">账户当日盈亏</p>
            <strong :class="direction(row.pnl)">{{ row.pnl == null ? '—（待补证据）' : currency(row.pnl) }}</strong>
            <p v-if="day.status === 'estimated'" class="pnl-muted">估算</p>
          </div>
          <ReviewNoteEditor :date="day.date" :security="row.security" :note="row.note" />
        </li>
      </ul>
    </section>
  </section>
</template>
