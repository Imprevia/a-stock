import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { calculationQuery, shanghaiDate } from '../../trading-pnl'

export function useReviewMonth() {
  const route = useRoute()
  const month = computed(() => typeof route.query.month === 'string' && /^20\d{2}-(0[1-9]|1[0-2])$/.test(route.query.month)
    ? route.query.month : shanghaiDate().slice(0, 7))
  const query = computed(() => ({ ...calculationQuery(route.query), month: month.value }))
  return { month, query }
}
