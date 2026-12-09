// @vitest-environment happy-dom
import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import TradingPnlCalendar from './TradingPnlCalendar.vue'
import TradingPnlDay from './TradingPnlDay.vue'
import TradingPnlImport from './TradingPnlImport.vue'
import TradingPnlTrades from './TradingPnlTrades.vue'
import TradingPnlDetails from './TradingPnlDetails.vue'
import type { CalculationResult, Draft, ImportResult } from '../../trading-pnl'

const date = '2026-01-21'
const batch = '1234567890abcdef1234567890abcdef'
const calculationPath = `/api/trading-pnl/calculations/${batch}`
const imported: ImportResult = {
  batch_id: batch, skipped: [], imported: [{ id: 9, date, security: '603019.SH', name: '测试股票', side: 'buy', quantity: 100, price: '98.15' }],
}
const partial: CalculationResult = {
  status: 'partial', start: date, end: '2026-02-20', revision: 8,
  missing: [{ date: '2026-02-20', security: '603019.SH', reason: 'fuyao-close-missing' }],
}
const day = {
  date, status: 'ok', pnl: '0.00', issues: [], previous_date: '2026-01-20', opening: [], closing: [],
  components: { buy_cost: '19621.00' }, executions: [], actions: [], trades: [], next_after: null, coverage: null, revision: 7,
}
const january = { month: '2026-01', opening_date: '2026-01-20', settled_through: '2026-11-27', revision: 7, days: [day] }
const draft: Draft = {
  id: 'draft-test', revision: 7,
  images: [{ digest: 'fixture', hints: ['2026年01月2笔'], rows: [{
    digest: 'fixture', row_number: 0, raw: '合成截图', region: [0, 0.4], issues: [], blocked: false, matches: [],
    fields: { date, security: '603019.SH', name: '测试股票', filled_quantity: 100, side: 'buy', status: 'filled', price: '98.15', amount: '9815.00' },
  }] }],
}

async function page(path: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/trading-pnl', name: 'trading-pnl-calendar', component: TradingPnlCalendar },
    { path: '/trading-pnl/day/:date', name: 'trading-pnl-day', component: TradingPnlDay },
    { path: '/trading-pnl/import', name: 'trading-pnl-import', component: TradingPnlImport },
    { path: '/trading-pnl/trades', name: 'trading-pnl-trades', component: TradingPnlTrades },
    { path: '/trading-pnl/details', name: 'trading-pnl-details', component: TradingPnlDetails },
  ] })
  await router.push(path)
  const wrapper = mount(defineComponent({ components: { RouterView }, template: '<RouterView />' }), { global: { plugins: [router] } })
  await flushPromises()
  return { wrapper, router }
}

function response(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status })
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
  sessionStorage.clear()
})

async function uploadAndReview(wrapper: Awaited<ReturnType<typeof page>>['wrapper']): Promise<void> {
  const file = wrapper.get('input[type="file"]')
  Object.defineProperty(file.element, 'files', { value: [new File(['fixture'], 'sample.png', { type: 'image/png' })] })
  await file.trigger('change')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
}

function button(wrapper: Awaited<ReturnType<typeof page>>['wrapper'], label: string) {
  return wrapper.findAll('button').find(item => item.text().includes(label))!
}

describe('盈亏日历', () => {
  it.each([
    ['awaiting-evidence', '待补算', '今日补算窗口截至 17:00'],
    ['window-closed', '补算截止', '当日补算窗口已过'],
  ])('月历与单日明细一致显示无金额的补算状态 %s', async (same_day_retry, label, note) => {
    const waiting = { ...day, status: 'insufficient', pnl: null, same_day_retry,
      issues: ['action-observation-delayed:603019.SH'] }
    vi.stubGlobal('fetch', vi.fn(async (url: string) => response(url.includes('/months/')
      ? { ...january, days: [waiting] } : waiting)))
    const { wrapper, router } = await page('/trading-pnl?month=2026-01')
    const tile = wrapper.get(`[aria-label="${date} ${label}"]`)
    expect(tile.text()).toContain(label)
    expect(tile.attributes('title')).toContain(note)
    expect(tile.text()).not.toContain('¥')
    await router.push(`/trading-pnl/day/${date}`)
    await flushPromises()
    expect(wrapper.get('.pnl-total').text()).toBe(label)
    expect(wrapper.get('.pnl-issues').text()).toContain(note)
    expect(wrapper.get('.pnl-issues').text()).toContain('同日事件包尚未更新')
    wrapper.unmount()
  })
  it('从所选月份打开跨日流水并分页，切月可重试和返回', async () => {
    let fail = true
    const sample = { ...draft.images[0]!.rows[0]!.fields, id: 9 }
    const fetcher = vi.fn(async (url: string) => {
      if (url.endsWith('/months/2026-01')) return response(january)
      if (url.endsWith('/months/2026-02')) return response({ ...january, month: '2026-02', days: [] })
      if (url.includes('/days/')) return response(day)
      if (url.includes('before_id=9')) return response({ trades: [{ ...sample, id: 8, date: '2026-01-20' }], next_before: null })
      if (url.endsWith('month=2026-01')) return response({ trades: [sample], next_before: { date, id: 9 } })
      if (fail) {
        fail = false
        return response({ detail: '暂时无法读取' }, 503)
      }
      return response({ trades: [], next_before: null })
    })
    vi.stubGlobal('fetch', fetcher)
    const { wrapper, router } = await page('/trading-pnl?month=2026-01')
    const links = wrapper.get('[aria-label="交易复盘入口"]').findAll('a')
    expect(links.map(link => link.attributes('href'))).toEqual([
      '/trading-pnl/trades?month=2026-01', '/trading-pnl/details?month=2026-01', '/trading-pnl/import?month=2026-01',
    ])
    await links[0]!.trigger('click')
    await flushPromises()
    expect(wrapper.get('tbody a').attributes('href')).toBe('/trading-pnl/day/2026-01-21?month=2026-01')
    await button(wrapper, '加载更多记录').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('tbody a').map(link => link.text())).toEqual([date, '2026-01-20'])
    await wrapper.get('[aria-label="下一月"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('暂时无法读取')
    await button(wrapper, '重试').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('该月暂无已入账记录')
    await wrapper.get('a.pnl-back').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/trading-pnl?month=2026-02')
    wrapper.unmount()
    const refreshed = await page('/trading-pnl/trades?month=2026-02')
    expect(refreshed.wrapper.text()).toContain('该月暂无已入账记录')
    refreshed.wrapper.unmount()
  })

  it('逐股显示估算、零与缺项，备注以纯文本保存并处理冲突', async () => {
    let note = { text: '', revision: 0 }
    const row = { security: '603019.SH', name: '测试股票', pnl: '0.00', change_pct: '0.00', has_action: false }
    let offline = true
    const fetcher = vi.fn(async (_url: string, options?: RequestInit) => {
      if (options?.method === 'PUT') {
        if (offline) {
          offline = false
          throw new Error('网络不可用')
        }
        const data = JSON.parse(String(options.body))
        if (data.revision !== note.revision) return response({ detail: { message: '备注已被其他页面更新', note } }, 409)
        note = { text: data.text, revision: note.revision + 1 }
        return response(note)
      }
      return response({ days: [
        { date: '2026-01-23', status: 'insufficient', issues: ['calendar-missing'], securities: [
          { ...row, name: '历史测试股票', historical_name_date: date, note: { text: '', revision: 0 } },
          { ...row, security: '000001.SZ', name: '同日测试股票', historical_name_date: null, note: { text: '', revision: 0 } },
        ] },
        { date: '2026-01-22', status: 'estimated', issues: ['coverage-unconfirmed'], securities: [
          { ...row, name: null, change_pct: null, pnl: '-15.00', note: { text: '', revision: 0 },
            change_issues: [
              { side: 'previous', date, reason: 'fuyao-history-rate-limited', retry_on: '2026-01-23' },
              { side: 'current', date: '2026-01-22', reason: 'suspended-no-close' },
            ] },
        ] },
        { date, status: 'ok', issues: [], securities: [{ ...row, note }] },
      ] })
    })
    vi.stubGlobal('fetch', fetcher)
    const path = '/trading-pnl/details?month=2026-01'
    const { wrapper } = await page(path)
    expect(wrapper.findAll('section > div > h2').map(item => item.text())).toEqual(['2026-01-23', '2026-01-22', date])
    expect(wrapper.text()).toContain('交易日历待补')
    expect(wrapper.text()).toContain(`上一交易日（${date}）：收盘价待补，将自动重试`)
    expect(wrapper.text()).toContain('当日（2026-01-22）：停牌，无收盘价')
    expect(wrapper.text()).not.toContain('收盘价待核')
    expect(wrapper.text()).toContain('估算')
    expect(wrapper.text()).toContain('0.00%')
    expect(wrapper.text()).toContain('¥0.00')
    const section = () => wrapper.get(`[aria-labelledby="pnl-review-${date}"]`)
    expect(section().findAll('.pnl-review-security > *').map(item => item.text())).toEqual(['603019.SH', '测试股票'])
    expect(wrapper.findAll('[aria-labelledby="pnl-review-2026-01-22"] .pnl-review-security > *')
      .map(item => item.text())).toEqual(['603019.SH'])
    expect(wrapper.findAll('[aria-labelledby="pnl-review-2026-01-23"] .pnl-review-security > *')
      .map(item => item.text())).toEqual(['603019.SH', '历史测试股票（历史简称）', '000001.SZ', '同日测试股票'])
    await section().get('button').trigger('click')
    const input = () => section().get('textarea')
    const text = '<em>复盘原文</em>'
    await input().setValue(text)
    await section().get('form').trigger('submit')
    await flushPromises()
    expect(section().get('[role="alert"]').text()).toContain('网络不可用')
    expect((input().element as HTMLTextAreaElement).value).toBe(text)
    note = { text: '其他页面的备注', revision: 1 }
    await section().get('form').trigger('submit')
    await flushPromises()
    expect(section().get('[role="alert"]').text()).toContain(note.text)
    expect((input().element as HTMLTextAreaElement).value).toBe(text)
    await section().get('form').trigger('submit')
    await flushPromises()
    expect(section().text()).toContain(text)
    expect(section().find('em').exists()).toBe(false)
    wrapper.unmount()
    const refreshed = await page(path)
    const updated = refreshed.wrapper.get(`[aria-labelledby="pnl-review-${date}"]`)
    expect(updated.text()).toContain(text)
    await updated.get('button').trigger('click')
    await updated.get('textarea').setValue('')
    await updated.get('form').trigger('submit')
    await flushPromises()
    expect(updated.text()).toContain('备注已清空')
    expect(note).toEqual({ text: '', revision: 3 })
    refreshed.wrapper.unmount()
  })

  it('无需确认零净入金即可显示总资产，显式保存成功后才更新金额', async () => {
    const requests: unknown[] = []
    let saved = false
    const fetcher = vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith('/funding')) {
        requests.push(JSON.parse(String(options?.body)))
        if (requests.length === 1) return response({ detail: '暂时无法保存' }, 503)
        saved = true
        return response({ revision: 8 })
      }
      return response({
        ...january, month: url.split('/').at(-1), revision: saved ? 8 : 7,
        account_summary: {
          as_of: '2026-11-27', latest_verified: true, opening_cash: '100000.00', net_funding: saved ? '1000.00' : null,
          effective_net_funding: saved ? '1000.00' : '0.00', net_funding_confirmed_as_of: saved ? '2026-11-27' : null,
          total_assets: { amount: saved ? '100500.00' : '99500.00', status: 'ok', issues: [] },
          market_value: { amount: '39500.00', status: 'ok', issues: [] },
          total_pnl: { amount: '-500.00', status: 'estimated', issues: ['coverage-unconfirmed'] },
        },
      })
    })
    vi.stubGlobal('fetch', fetcher)
    const { wrapper } = await page('/trading-pnl?month=2026-01')
    const overview = () => wrapper.get('[aria-label="账户概览"]')
    expect(overview().text()).toContain('¥99,500.00')
    expect(overview().get('#pnl-funding-source').text()).toContain('默认为零')
    expect(overview().get('button[type="submit"]').attributes()).toHaveProperty('disabled')
    expect(overview().text()).toContain('估算 · 流水待确认')
    await wrapper.get('[aria-label="下一月"]').trigger('click')
    await flushPromises()
    expect(overview().text()).toContain('2026-11-27 收盘')
    expect(overview().text()).toContain('¥39,500.00')
    expect(overview().text()).toContain('¥99,500.00')
    expect(requests).toEqual([])
    const net = overview().findAll('input')[1]!
    expect(net.element.value).toBe('0.00')
    await net.setValue('1000')
    expect(overview().text()).toContain('¥99,500.00')
    expect(requests).toEqual([])
    await overview().get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('暂时无法保存')
    expect(overview().text()).toContain('¥99,500.00')
    expect(net.element.value).toBe('1000')
    await overview().get('form').trigger('submit')
    await flushPromises()
    const expected = { revision: 7, net_funding: '1000', as_of: '2026-11-27' }
    expect(requests).toEqual([expected, expected])
    expect(overview().text()).toContain('¥100,500.00')
    expect(overview().text()).toContain('¥39,500.00')
    expect(overview().text()).toContain('500.00')
    expect(overview().get('#pnl-funding-source').text()).toContain('当日已确认')
    wrapper.unmount()
  })

  it('结算日变化后重置旧日期的净入金草稿，单独保存期初现金', async () => {
    const requests: unknown[] = []
    const fetcher = vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith('/funding')) {
        requests.push(JSON.parse(String(options?.body)))
        return response({ revision: 8 })
      }
      const latest = url.endsWith('/2026-02')
      return response({
        ...january, month: url.split('/').at(-1), revision: requests.length ? 8 : 7,
        account_summary: {
          as_of: latest ? '2026-11-30' : '2026-11-27', latest_verified: true,
          opening_cash: requests.length ? '100000.00' : null, net_funding: null,
          effective_net_funding: '1000.00', net_funding_confirmed_as_of: '2026-11-26',
          total_assets: requests.length ? { amount: '101000.00', status: 'ok', issues: [] }
            : { amount: null, status: 'insufficient', issues: ['opening-cash-missing'] },
          market_value: { amount: '0.00', status: 'ok', issues: [] },
          total_pnl: { amount: '0.00', status: 'ok', issues: [] },
        },
      })
    })
    vi.stubGlobal('fetch', fetcher)
    const { wrapper } = await page('/trading-pnl?month=2026-01')
    const overview = () => wrapper.get('[aria-label="账户概览"]')
    expect(overview().get('#pnl-funding-source').text()).toContain('沿用 2026-11-26 确认值')
    await overview().findAll('input')[1]!.setValue('800')
    await wrapper.get('[aria-label="下一月"]').trigger('click')
    await flushPromises()
    expect(overview().text()).toContain('2026-11-30 收盘')
    expect(overview().findAll('input')[1]!.element.value).toBe('1000.00')
    expect(overview().get('button[type="submit"]').attributes()).toHaveProperty('disabled')
    await overview().findAll('input')[0]!.setValue('100000')
    await overview().get('form').trigger('submit')
    await flushPromises()
    expect(requests).toEqual([{ revision: 7, opening_cash: '100000' }])
    expect(overview().text()).toContain('¥101,000.00')
    wrapper.unmount()
  })

  it('区分休市、缺数据和零值，并从明细返回原月份', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/days/')) return response(day)
      const month = url.split('/').at(-1)
      return response({ ...january, month, days: [day,
        { date: '2026-01-22', status: 'insufficient', pnl: null, issues: ['coverage-unconfirmed'] },
        { date: '2026-01-24', status: 'closed', pnl: null, issues: [] },
      ] })
    }))
    const { wrapper, router } = await page('/trading-pnl?month=2026-01')
    expect(wrapper.get('.pnl-calendar').text()).toMatch(/¥0\.00.*待补证据.*休市/)
    await wrapper.get('.pnl-calendar [aria-label="2026-01-21 ¥0.00"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('h1').text()).toContain('2026-01-21')
    expect(wrapper.get('.pnl-total').text()).toBe('¥0.00')
    await wrapper.get('.pnl-back').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/trading-pnl?month=2026-01')
    await wrapper.get('[aria-label="下一月"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.month).toBe('2026-02')
    wrapper.unmount()
  })

  it('区分零笔成交的估算与有成交但待补证据，并定位持仓缺项', async () => {
    const blocked = { ...day, date: '2026-01-23', status: 'insufficient', pnl: null, has_recorded_fills: true,
      issues: ['prior-holdings-unconfirmed'], blocking_holdings_date: '2026-01-22',
      blocking_holdings_issues: ['missing-actions:603019.SH'] }
    const estimated = { ...day, status: 'estimated', pnl: null, estimated_pnl: '12.30',
      has_recorded_fills: false, issues: ['coverage-unconfirmed'] }
    const metric = { amount: null, status: 'insufficient', issues: ['prior-holdings-unconfirmed'] }
    vi.stubGlobal('fetch', vi.fn(async (url: string) => response(url.includes('/days/')
      ? { ...blocked, date: '2026-01-22', has_recorded_fills: false, issues: ['missing-actions:603019.SH'] }
      : { ...january, days: [estimated, blocked], account_summary: {
        as_of: '2026-01-23', latest_verified: true, total_assets: metric, market_value: metric, total_pnl: metric,
        holdings_gap: { date: '2026-01-22', issues: ['missing-actions:603019.SH'] },
      } })))
    const { wrapper, router } = await page('/trading-pnl?month=2026-01')
    expect(wrapper.get('.pnl-calendar [aria-label*="按零笔成交估算"]').text()).toContain('¥12.30')
    expect(wrapper.get('.pnl-calendar [aria-label*="有已入账成交"]').text()).toContain('待补证据')
    const overview = wrapper.get('[aria-label="账户概览"]')
    expect(overview.text()).toContain('603019.SH 公司行动待核对')
    await overview.get('a').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.params.date).toBe('2026-01-22')
    expect(wrapper.text()).toContain('603019.SH 公司行动待核对')
    wrapper.unmount()
  })

  it('月历和明细分别展示待核覆盖、待核权益、可重试失败和已有报价', async () => {
    const reasons = [
      { issue: 'fuyao-action-coverage-unknown:000001.SZ', kind: 'review' },
      { issue: 'fallback-action-entitlement-unverified:600000.SH', kind: 'review' },
      { issue: 'fallback-actions-unavailable:603019.SH', kind: 'retry' },
    ]
    const issues = [...reasons.map(({ issue }) => `missing-actions:${issue.split(':')[1]}`),
      ...reasons.map(({ issue }) => issue), 'coverage-unconfirmed']
    const blocked = { ...day, status: 'insufficient', pnl: null, issues, blocking_holdings_date: date,
      available_closes: [{ security: '000001.SZ', close: '10.12', source: '合成日线' }] }
    const fetcher = vi.fn(async (url: string) => response(url.includes('/days/') ? blocked : {
      ...january, days: [blocked], holdings_recovery: { date, affected_days: 1, fixes: reasons },
    }))
    vi.stubGlobal('fetch', fetcher)
    const { wrapper } = await page('/trading-pnl?month=2026-01')
    expect(wrapper.text()).toContain('000001.SZ Fuyao 公司行动覆盖待核验 · 待人工核对')
    expect(wrapper.text()).toContain('603019.SH 备用公司行动来源暂不可用')
    await wrapper.get('.pnl-day-tile').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('600000.SH 备用来源发现公司行动，实际权益待核验')
    expect(wrapper.text()).toContain('交易流水待确认')
    expect(wrapper.text()).toContain('000001.SZ · 10.12 · 合成日线')
    expect(fetcher.mock.calls.every(([url]) => /\/(days|months)\//.test(url))).toBe(true)
    wrapper.unmount()
  })

  it('修正后重新核对，遇到重复冲突时呈现匹配并只发送一次确认', async () => {
    let confirmCount = 0
    let reviewCount = 0
    let release: (() => void) | undefined
    vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith('/drafts')) return response(draft)
      if (url.endsWith('/preview')) {
        reviewCount++
        const next = structuredClone(draft)
        next.images[0].rows[0].fields = JSON.parse(String(options?.body)).rows[0].fields
        if (confirmCount) next.images[0].rows[0].matches = [{ kind: 'possible', id: 42, fields: draft.images[0].rows[0].fields }]
        return response(next)
      }
      confirmCount++
      if (confirmCount === 1) return response({ detail: '台账已更新，请重新核对截图及重复记录' }, 409)
      await new Promise<void>(resolve => { release = resolve })
      return response(imported)
    }))
    const { wrapper } = await page('/trading-pnl/import?month=2026-01')
    await uploadAndReview(wrapper)
    expect(wrapper.get('.pnl-line-preview img').attributes('src')).toContain('/images/fixture')
    await wrapper.get<HTMLInputElement>('.pnl-fields input[type="text"]').setValue('603019.sh')
    expect(wrapper.text()).toContain('字段有修改')
    const button = (label: string) => wrapper.findAll('button').find(item => item.text().includes(label))!
    await button('重新核对').trigger('click')
    await flushPromises()
    expect(reviewCount).toBe(1)
    await button('选择无疑问记录').trigger('click')
    await button('确认本批').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('已有相似记录')
    expect(wrapper.get('[role="alert"]').text()).toContain('台账已更新')
    await wrapper.get('.pnl-select-decision select').setValue('keep-distinct')
    await button('确认本批').trigger('click')
    await button('确认本批').trigger('click')
    expect(confirmCount).toBe(2)
    release?.()
    await flushPromises()
    expect(wrapper.text()).toContain('新增 1 笔')
    expect(wrapper.get('a.pnl-back[href*="/day/"]').text()).toBe('核对 2026-01-21 流水')
    wrapper.unmount()
  })

  it('显示名称核对结果，待核行可手动处理且不会批量选择', async () => {
    const specimen = structuredClone(draft)
    const image = specimen.images[0]
    image.legacy_recognition = true
    image.rows[0].name_review = { status: 'verified', ocr_name: '中科曙先', as_of: date,
      reference_name: '测试股票', sources: ['fuyao'] }
    image.rows.push({ ...image.rows[0], row_number: 1, fields: { ...image.rows[0].fields, name: '识别简称' },
      name_review: { status: 'missing', ocr_name: '识别简称' } })
    image.rows.push({ ...image.rows[0], row_number: 2, fields: { ...image.rows[0].fields, security: '', status: '' },
      name_review: { status: 'identity-needed', ocr_name: '待核简称' }, issues: ['请核对证券代码和委托状态'] })
    let sent: { rows: { fields: Record<string, string>; name_edited: boolean }[] } | undefined
    vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith('/preview')) {
        sent = JSON.parse(String(options?.body))
        const next = structuredClone(specimen)
        next.images[0].rows[1].fields.name = sent?.rows[1].fields.name ?? ''
        return response(next)
      }
      return response(specimen)
    }))
    const { wrapper } = await page('/trading-pnl/import?month=2026-01')
    await uploadAndReview(wrapper)
    expect(wrapper.text()).toContain('同花顺成分快照 2026-01-21')
    expect(wrapper.text()).toContain('中科曙先')
    expect(wrapper.text()).toContain('本地缺少同日名称')
    expect(wrapper.text()).toContain('请核对证券代码和委托状态')
    expect(wrapper.text()).toContain('重新截取包含月份标题和遗漏交易')
    const decision = () => wrapper.findAll<HTMLSelectElement>('.pnl-select-decision select')
    await button(wrapper, '选择无疑问记录').trigger('click')
    expect(decision().map(item => item.element.value)).toEqual(['add', '', ''])
    await decision()[1].setValue('add')
    expect(decision()[1].element.value).toBe('add')
    await decision()[2].setValue('skip')
    const name = wrapper.findAll('.pnl-edit')[1].findAll('input[type="text"]')[1]
    await name.setValue('')
    await button(wrapper, '重新核对').trigger('click')
    await flushPromises()
    expect(sent?.rows.map(row => row.name_edited)).toEqual([false, true, false])
    expect(sent?.rows[1].fields.name).toBe('')
    expect(decision().map(item => item.element.value)).toEqual(['add', 'add', 'skip'])
    wrapper.unmount()
  })

  it('按原图补填结算金额并保留未变更的入账选择', async () => {
    const specimen = structuredClone(draft)
    const first = specimen.images[0].rows[0]
    first.fields.amount = null
    first.issues = ['请核对结算金额']
    specimen.images[0].rows.push({ ...first, row_number: 1, issues: [], fields: { ...first.fields, amount: '9815.00' } })
    const fetcher = vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith('/drafts')) return response(specimen)
      const rows = JSON.parse(String(options?.body)).rows
      if (url.endsWith('/preview')) {
        expect(rows[0].fields).toMatchObject({ amount: null, settlement_amount: '9820.12', settlement_source: 'user-confirmed' })
        const next = structuredClone(specimen)
        next.images[0].rows[0] = { ...first, fields: { ...rows[0].fields, amount: '9815.00' }, issues: [], settlement_fee: '5.12' }
        return response(next)
      }
      expect(rows.map((row: { decision: string }) => row.decision)).toEqual(['add', 'add'])
      return response(imported)
    })
    vi.stubGlobal('fetch', fetcher)
    const { wrapper } = await page('/trading-pnl/import')
    await uploadAndReview(wrapper)
    const records = wrapper.findAll('.pnl-edit')
    await records[1].get('.pnl-select-decision select').setValue('add')
    await records[0].get('select[name="amount_basis"]').setValue('settlement')
    await records[0].get('input[name="settlement_amount"]').setValue('9820.12')
    expect(button(wrapper, '确认本批').attributes('disabled')).toBeDefined()
    await button(wrapper, '重新核对识别结果').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('费用合计 ¥5.12')
    expect((records[1].get('.pnl-select-decision select').element as HTMLSelectElement).value).toBe('add')
    await records[0].get('.pnl-select-decision select').setValue('add')
    expect(button(wrapper, '确认本批').attributes('disabled')).toBeUndefined()
    await button(wrapper, '确认本批').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('入账完成')
    wrapper.unmount()
  })

  it('只在提交补齐表单时请求 Fuyao，并列出仍待核对的日期', async () => {
    let finish: (() => void) | undefined
    const fetch = vi.fn(async (url: string, options?: RequestInit) => {
      if (url.includes('/days/')) return response({ ...day, date: '2026-01-23' })
      if (!url.endsWith('/evidence/fuyao')) return response(january)
      expect(options?.method).toBe('POST')
      expect(JSON.parse(String(options?.body))).toEqual({ start: date, end: '2026-01-23', revision: 7 })
      await new Promise<void>(resolve => { finish = resolve })
      return response({
        status: 'partial', revision: 8, added: { sessions: 2, valuations: 1 },
        remaining: [{ date: '2026-01-23', issues: ['coverage-unconfirmed'] }],
        missing_closes: [
          { date, security: '603019.SH', reason: 'fuyao-close-missing' },
          { date: '2026-01-22', security: '603019.SH', reason: 'fuyao-history-permission' },
          { date: '2026-01-23', security: '603019.SH', reason: 'fuyao-history-rate-limited' },
        ],
      })
    })
    vi.stubGlobal('fetch', fetch)
    const { wrapper } = await page('/trading-pnl?month=2026-01')
    expect(fetch.mock.calls).toHaveLength(1)
    const form = wrapper.get('form[aria-labelledby="pnl-fuyao-title"]')
    const [start, end] = form.findAll<HTMLInputElement>('input')
    expect(start.element.value).toBe(date)
    expect(end.element.value).toBe('2026-01-31')
    await end.setValue('2026-01-23')
    expect(fetch.mock.calls).toHaveLength(1)
    await form.trigger('submit')
    expect(form.text()).toContain('正在补齐…')
    finish?.()
    await flushPromises()
    expect(wrapper.text()).toContain('已补齐部分数据')
    expect(wrapper.text()).toContain('交易流水待确认')
    expect(wrapper.text()).toContain('603019.SH · Fuyao 缺可用的不复权收盘价')
    expect(wrapper.text()).toContain('603019.SH · Fuyao 日线凭据或权限有问题')
    expect(wrapper.text()).toContain('603019.SH · Fuyao 日线请求受限，请稍后重试')
    await wrapper.get('a[href*="/day/2026-01-23"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('h1').text()).toContain('2026-01-23')
    wrapper.unmount()
  })

  it('后续明细可返回导致盈亏待补的日期并确认流水', async () => {
    const blockedDay = '2026-03-20'
    let covered = false
    vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith('/coverage')) {
        expect(JSON.parse(String(options?.body))).toEqual({ start: blockedDay, end: blockedDay, kind: 'complete', revision: 7 })
        covered = true
        return response({ revision: 8 })
      }
      if (url.includes(blockedDay)) return response({
        ...day, date: blockedDay, status: covered ? 'ok' : 'insufficient', pnl: covered ? '8.00' : null,
        issues: covered ? [] : ['coverage-unconfirmed'], coverage: covered ? 'complete' : null,
      })
      return response({ ...day, status: 'insufficient', pnl: null, issues: ['prior-holdings-unconfirmed'],
        blocking_coverage_date: blockedDay, coverage: 'no-trades' })
    }))
    const { wrapper, router } = await page('/trading-pnl/day/2026-03-23?month=2026-03')
    await wrapper.get('a[href*="/day/2026-03-20"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.params.date).toBe(blockedDay)
    const button = wrapper.findAll('button').find(item => item.text() === '确认当日流水已录全')!
    await button.trigger('click')
    await flushPromises()
    expect(wrapper.get('.pnl-total').text()).toBe('+¥8.00')
    wrapper.unmount()
  })

  it('跨日更正后提供原日期和新日期的流水核对入口', async () => {
    const target = '2026-01-22'
    vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith('/correction')) {
        expect(JSON.parse(String(options?.body)).trade.date).toBe(target)
        return response({ revision: 8, affected_dates: [date, target] })
      }
      return response({
        ...day, trades: url.includes(target) ? [] : [{ ...draft.images[0].rows[0].fields, id: 4, revision: 7 }],
      })
    }))
    const { wrapper, router } = await page('/trading-pnl/day/2026-01-21?month=2026-01')
    await wrapper.findAll('button').find(item => item.text() === '更正')!.trigger('click')
    await wrapper.get<HTMLInputElement>('.pnl-edit input[type="date"]').setValue(target)
    await wrapper.get('.pnl-edit').trigger('submit')
    await flushPromises()
    expect(router.currentRoute.value.params.date).toBe(target)
    const links = wrapper.get('nav[aria-label="需要重新确认的日期"]').findAll('a')
    expect(links.map(link => link.text())).toEqual(['核对 2026-01-21 流水', '核对 2026-01-22 流水'])
    wrapper.unmount()
  })
})


describe('入账批次计算', () => {
  it('确认与计算分开提交，运行中防止重复点击，部分完成后打开终点月并可回入账结果重试', async () => {
    let finishStart: (() => void) | undefined
    let running = true
    const fetch = vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith('/drafts')) return response(draft)
      if (url.endsWith('/confirm')) return response({ ...imported, imported: [...imported.imported,
        { ...imported.imported[0], id: 10, date: '2026-02-03', side: 'sell' }], skipped: [{ date: '2026-01-05' }] })
      if (url.endsWith('/coverage')) return response({ revision: 2, pending_dates: [date, '2026-02-03'] })
      if (url.includes('/months/')) return response({ ...january, month: url.split('/').at(-1) })
      expect(url).toBe(calculationPath)
      if (options?.method === 'POST') {
        await new Promise<void>(resolve => { finishStart = resolve })
        return response({ ...partial, status: 'running' })
      }
      return response(running ? { ...partial, status: 'running' } : {
        ...partial, missing: [...partial.missing, { date: '2026-02-21', reason: 'fuyao-calendar-coverage' }],
      })
    })
    vi.stubGlobal('fetch', fetch)
    const { wrapper, router } = await page('/trading-pnl/import?month=2026-01')
    await uploadAndReview(wrapper)
    await button(wrapper, '选择无疑问记录').trigger('click')
    await button(wrapper, '确认本批').trigger('click')
    await flushPromises()
    expect(fetch.mock.calls.map(([url]) => url.split('/').at(-1))).toEqual(['drafts', 'confirm', 'coverage'])
    expect(wrapper.get('[aria-label="已入账记录"]').text()).toMatch(/测试股票.*买入.*100.*98\.15.*2026-02-03.*卖出/)
    expect(wrapper.text()).toContain('新增 2 笔，跳过 1 笔')
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const calculate = button(wrapper, '计算盈亏')
    await calculate.trigger('click')
    await calculate.trigger('click')
    expect(button(wrapper, '正在计算').attributes('disabled')).toBeDefined()
    finishStart?.()
    await flushPromises()
    await vi.advanceTimersByTimeAsync(1500)
    expect(wrapper.text()).toContain('正在读取或计算')
    running = false
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(fetch.mock.calls.filter(([url, options]) => url === calculationPath && options?.method === 'POST')).toHaveLength(1)
    expect(router.currentRoute.value.query).toEqual({ batch, start: date, end: partial.end, month: '2026-02' })
    expect(wrapper.text()).toContain('已完成部分计算')
    expect(wrapper.get('.pnl-issues').text()).toContain('603019.SH · Fuyao 缺可用的不复权收盘价')
    expect(wrapper.get('.pnl-issues').text()).toContain('2026-02-21 · 缺少可核实的 Fuyao 交易日关系')
    await wrapper.findAll('a').find(link => link.text() === '查看起始月')!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ batch, start: date, end: partial.end, month: '2026-01' })
    await wrapper.findAll('a').find(link => link.text() === '返回入账结果以重试')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[aria-label="已入账记录"]').text()).toContain('2026-02-03')
    expect(button(wrapper, '重新计算盈亏')).toBeDefined()
    wrapper.unmount()
  })

  it('断线后通过 GET 恢复完成状态，期间无重复计算提交', async () => {
    let statusReads = 0
    const fetch = vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith('/drafts')) return response(draft)
      if (url.endsWith('/confirm')) return response(imported)
      if (url.endsWith('/coverage')) return response({ revision: 2, pending_dates: [date] })
      if (url.includes('/months/')) return response({ ...january, month: '2026-02' })
      expect(url).toBe(calculationPath)
      if (options?.method === 'POST' || ++statusReads === 1) throw new TypeError('网络中断')
      return response({ ...partial, status: 'complete', missing: [] })
    })
    vi.stubGlobal('fetch', fetch)
    const { wrapper, router } = await page('/trading-pnl/import')
    await uploadAndReview(wrapper)
    await button(wrapper, '选择无疑问记录').trigger('click')
    await button(wrapper, '确认本批').trigger('click')
    await flushPromises()
    await button(wrapper, '计算盈亏').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('无法读取计算状态')
    await button(wrapper, '恢复查询').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('trading-pnl-calendar')
    expect(router.currentRoute.value.query.month).toBe('2026-02')
    expect(fetch.mock.calls.filter(([url, options]) => url === calculationPath && options?.method === 'POST')).toHaveLength(1)
    wrapper.unmount()
  })

  it('未结算或结果无终点时保留入账结果，无新增批次没有计算入口', async () => {
    let attempts = 0
    const fetch = vi.fn(async (url: string, options?: RequestInit) => {
      if (url.endsWith('/drafts')) return response(draft)
      if (url.endsWith('/confirm')) return response({ batch_id: null, imported: [], skipped: [{}] })
      if (url.endsWith('/coverage')) return response({ revision: 2, pending_dates: [date] })
      expect(url).toBe(calculationPath)
      if (options?.method === 'POST') {
        return response(++attempts === 1
          ? { ...partial, status: 'waiting-settlement', end: null, missing: [] }
          : { ...partial, end: null, missing: [{ date, reason: 'fuyao-calendar-coverage' }] })
      }
      return response({ detail: '不存在' }, 404)
    })
    vi.stubGlobal('fetch', fetch)
    sessionStorage.setItem('trading-pnl:last-import', JSON.stringify(imported))
    const { wrapper, router } = await page(`/trading-pnl/import?batch=${batch}`)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    await button(wrapper, '计算盈亏').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('尚无已结算交易日')
    expect(wrapper.get('[aria-label="已入账记录"]').text()).toContain('测试股票')
    expect(router.currentRoute.value.name).toBe('trading-pnl-import')
    await button(wrapper, '重新计算盈亏').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('当前无法确定已结算范围')
    expect(wrapper.text()).toContain(`${date} · 缺少可核实的 Fuyao 交易日关系`)
    expect(router.currentRoute.value.name).toBe('trading-pnl-import')
    await uploadAndReview(wrapper)
    await wrapper.get('.pnl-select-decision select').setValue('skip')
    await button(wrapper, '确认本批').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('新增 0 笔，跳过 1 笔')
    expect(button(wrapper, '计算盈亏')).toBeUndefined()
    expect(fetch.mock.calls.filter(([url, options]) => url === calculationPath && options?.method === 'POST')).toHaveLength(2)
    wrapper.unmount()
  })

  it('刷新后读取当前待核日期，提交时只确认用户勾选的日期', async () => {
    const later = '2026-02-03'
    let saved = false
    const fetch = vi.fn(async (url: string, options?: RequestInit) => {
      if (url === calculationPath) return response({ detail: '未计算' }, 404)
      expect(url).toBe(`/api/trading-pnl/batches/${batch}/coverage`)
      if (options?.method === 'POST') {
        expect(JSON.parse(String(options.body))).toEqual({ revision: 4, dates: [later] })
        saved = true
        return response({ revision: 5, confirmed_days: 1 })
      }
      return response({ revision: saved ? 5 : 4, pending_dates: saved ? [date] : [date, later] })
    })
    vi.stubGlobal('fetch', fetch)
    const { wrapper } = await page(`/trading-pnl/import?batch=${batch}`)
    await wrapper.get(`[aria-label="选择 ${later}"]`).setValue(true)
    await wrapper.get('.pnl-coverage-review').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('已确认 1 个交易日的流水')
    expect(wrapper.find(`[aria-label="选择 ${later}"]`).exists()).toBe(false)
    expect(wrapper.get<HTMLInputElement>(`[aria-label="选择 ${date}"]`).element.checked).toBe(false)
    wrapper.unmount()
  })

  it('月历与明细使用相同金额和状态，返回时保留范围和缺项，普通读取只有 GET', async () => {
    const estimated = { ...day, status: 'estimated', pnl: null, estimated_pnl: '-126.50', issues: ['coverage-blocked:2026-02-18'], date: '2026-02-19' }
    const missing = {
      ...day, status: 'insufficient', pnl: null, estimated_pnl: null, issues: ['missing-close:603019.SH:2026-02-20'], date: '2026-02-20',
      blocking_holdings_date: '2026-02-18', blocking_holdings_issues: ['fuyao-action-entitlement-unverified:603019.SH'],
    }
    const fetch = vi.fn(async (url: string, options?: RequestInit) => {
      expect(options?.method).toBeUndefined()
      if (url === calculationPath) return response(partial)
      if (url.includes('/days/')) return response(url.includes(estimated.date) ? estimated : missing)
      return response({ ...january, month: '2026-02', days: [estimated, missing] })
    })
    vi.stubGlobal('fetch', fetch)
    const query = { batch, start: date, end: partial.end!, month: '2026-02' }
    const { wrapper, router } = await page(`/trading-pnl?${new URLSearchParams(query)}`)
    expect(wrapper.text()).toContain(`${date} 至 ${partial.end}`)
    expect(wrapper.text()).toContain('交易流水待确认')
    const estimatedTile = wrapper.get(`[aria-label="${estimated.date} 估算 -¥126.50"]`)
    expect(estimatedTile.attributes('title')).toBe('2026-02-18 的交易流水待确认')
    await estimatedTile.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual(query)
    expect(wrapper.get('.pnl-total').text()).toBe('估算 -¥126.50')
    expect(wrapper.text()).toContain('2026-02-18 的交易流水待确认')
    await wrapper.get('.pnl-back').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual(query)
    await wrapper.get(`[aria-label="${missing.date} 待补证据"]`).trigger('click')
    await flushPromises()
    expect(wrapper.get('.pnl-total').text()).toBe('待补证据')
    expect(wrapper.text()).toContain('当日计算缺项（1 项）')
    expect(wrapper.text()).toContain('Fuyao 缺可用的不复权收盘价')
    expect(wrapper.text()).toContain('603019.SH 2026-02-20 缺收盘价')
    expect(wrapper.text()).toContain('2026-02-18 · 603019.SH 公司行动的实际权益待核验')
    expect(wrapper.get('a[href*="/day/2026-02-18"]').text()).toContain('持仓缺项')
    wrapper.unmount()
  })
})
