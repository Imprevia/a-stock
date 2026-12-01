<script setup lang="ts">
import { ArrowLeft, ChevronLeft, ChevronRight } from 'lucide-vue-next'
import { useRoute, useRouter, RouterLink } from 'vue-router'
import { useReviewMonth } from './useReviewMonth'

defineProps<{ title: string }>()
const { month, query } = useReviewMonth()
const route = useRoute()
const router = useRouter()

function shift(delta: number): void {
  const target = new Date(`${month.value}-01T00:00:00Z`)
  target.setUTCMonth(target.getUTCMonth() + delta)
  void router.push({ name: route.name, query: { ...query.value, month: target.toISOString().slice(0, 7) } })
}
</script>

<template>
  <RouterLink class="pnl-back" :to="{ name: 'trading-pnl-calendar', query }">
    <ArrowLeft :size="17" aria-hidden="true" /> 返回盈亏日历
  </RouterLink>
  <header class="pnl-panel">
    <h1 id="pnl-review-title">{{ title }}</h1>
    <slot />
    <div class="pnl-month-toolbar">
      <button type="button" class="pnl-button" aria-label="上一月" :disabled="month === '2000-01'" @click="shift(-1)">
        <ChevronLeft :size="17" aria-hidden="true" />
      </button>
      <h2>{{ month.replace('-', ' 年 ') }} 月</h2>
      <button type="button" class="pnl-button" aria-label="下一月" :disabled="month === '2099-12'" @click="shift(1)">
        <ChevronRight :size="17" aria-hidden="true" />
      </button>
    </div>
  </header>
</template>
