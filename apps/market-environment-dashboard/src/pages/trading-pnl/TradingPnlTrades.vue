<script setup lang="ts">
import { ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { amount, errorMessage, ledgerRequest, statusLabel, type TradePage } from '../../trading-pnl'
import ReviewHeader from './ReviewHeader.vue'
import { useReviewMonth } from './useReviewMonth'
import './trading-pnl.css'

const { month, query } = useReviewMonth()
const data = ref<TradePage | null>(null)
const loading = ref(false)
const error = ref('')
let request = 0

async function load(before: TradePage['next_before'] = null) {
  const current = ++request
  error.value = ''
  loading.value = true
  if (!before) data.value = null
  const params = new URLSearchParams({ month: month.value })
  if (before) {
    params.set('before_date', before.date)
    params.set('before_id', String(before.id))
  }
  try {
    const page = await ledgerRequest<TradePage>(`/trades?${params}`)
    if (current === request) {
      data.value = { ...page, trades: before ? [...(data.value?.trades ?? []), ...page.trades] : page.trades }
    }
  } catch (cause) {
    if (current === request) error.value = errorMessage(cause)
  } finally {
    if (current === request) loading.value = false
  }
}

watch(month, () => void load(), { immediate: true })
</script>

<template>
  <section class="pnl-page" aria-labelledby="pnl-review-title">
    <ReviewHeader title="交易记录"><p class="pnl-muted">按交易日倒序查看已入账流水。</p></ReviewHeader>
    <p v-if="error" class="pnl-message pnl-error" role="alert">{{ error }}
      <button type="button" class="pnl-button" @click="load(data?.next_before)">重试</button>
    </p>
    <p v-if="loading" role="status">正在读取交易记录…</p>
    <section v-if="data" class="pnl-panel" aria-label="已入账流水">
      <p v-if="!data.trades.length" class="pnl-muted">该月暂无已入账记录。</p>
      <div v-else class="pnl-table-wrap" tabindex="0" role="region" aria-label="交易流水表">
        <table class="pnl-table">
          <thead><tr><th>交易日</th><th>证券</th><th>方向与状态</th><th>成交股数</th><th>成交价</th><th>未扣费成交额</th><th>结算金额</th></tr></thead>
          <tbody><tr v-for="trade in data.trades" :key="trade.id">
            <td><RouterLink class="pnl-back" :to="{ name: 'trading-pnl-day', params: { date: trade.date }, query }">{{ trade.date }}</RouterLink></td>
            <td><strong>{{ trade.name || trade.security }}</strong><small v-if="trade.name">{{ trade.security }}</small></td>
            <td>{{ trade.side === 'buy' ? '买入' : '卖出' }} · {{ statusLabel(trade.status) }}</td>
            <td>{{ trade.filled_quantity }}</td><td>{{ trade.price ?? '—' }}</td>
            <td>{{ amount(trade.amount) }}</td><td>{{ amount(trade.settlement_amount) }}</td>
          </tr></tbody>
        </table>
      </div>
      <button v-if="data.next_before" type="button" class="pnl-button" :disabled="loading" @click="load(data.next_before)">加载更多记录</button>
    </section>
  </section>
</template>
