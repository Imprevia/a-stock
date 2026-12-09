# 盈亏日历默认计算累计净入金

## Stage

本地实施与验收完成。

## Status

OpenSpec 实施任务 4/4 完成，主规格已同步，变更已归档。盈亏日历在其他结算条件满足时自动显示总资产；资金确认仍由用户显式提交。

## Acceptance

- 期初现金及其他结算条件满足时，打开或切换月历即显示总资产；累计净入金无记录时取零，有记录时使用不晚于目标日的最近确认金额。
- 区分系统默认值、同日确认值及沿用值。只有显式确认有变更的金额才写入；保存成功即刷新总资产，其他指标不变。
- 隔离 PostgreSQL 与前端验证覆盖跨日、零值、缺项、只读及提交行为；校验桌面和 390px 视口。

## Completion Evidence

- [OpenSpec 提案](../../../openspec/changes/archive/2026-12-10-default-trading-pnl-net-funding/proposal.md)和[验收任务](../../../openspec/changes/archive/2026-12-10-default-trading-pnl-net-funding/tasks.md)已归档。归档前逐项核对了 [盈亏日历主规格](../../../openspec/specs/trading-pnl-calendar/spec.md)的两项需求；全库 23 份主规格校验通过，保留公司行动估算规则。
- 隔离 PostgreSQL 16.4 台账 HTTP、公司行动估算和架构回归共 89 项通过。覆盖默认零、跨结算日沿用、同日记录优先、负值转零、估值缺项、只读请求和确认审计。
- 前端 Vitest 192 项通过，Vite 生产构建成功。Chromium 使用固定月历数据验证 1440px 和 390px 视口，默认值和沿用日期可读，最小字号 14px，无横向溢出、重叠或截断；打开表单和编辑未发起写请求。
- 市场环境架构脚本、OpenSpec 严格校验和完整文档门禁通过。

## Remaining Gaps

- 两项需中文 Tesseract 的 OCR 用例跳过，与本变更无关。未跑全量后端和真实数据源检查。生产发布不在本次范围。

## Next Step

本变更没有待办实施任务。后续同步公司行动变更时，应以已更新的账户概览主规格为基准，保留默认净入金规则。生产发布另行授权。
