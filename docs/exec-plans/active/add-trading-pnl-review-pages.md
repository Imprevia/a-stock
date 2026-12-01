# 盈亏日历复盘页面

## Stage

本地实现与验证。

## Status

本地实现与验收完成，OpenSpec 已归档。

## Acceptance

- 月历可进入交易记录与逐日逐股详情，切换和返回时保留所选月份。
- 逐股金额与月历一致，独立展示收盘涨跌及缺项；备注可保存、清空并跨重算读回。
- 使用固定证据、隔离 PostgreSQL、桌面和 390px 视口验证。

## Completion Evidence

- [已归档的 OpenSpec 任务清单](../../../openspec/changes/archive/2026-12-01-add-trading-pnl-review-pages/tasks.md) 共 8 项，全部完成。跨日流水、逐股盈亏和备注需求已同步到[盈亏日历主规格](../../../openspec/specs/trading-pnl-calendar/spec.md)。
- 独立 PostgreSQL 16.4 验证旧台账迁移、交易流水分页、逐股涨跌与月历金额对账，以及备注读回、冲突、清空与重算保留。盈亏相关后端回归 61 项通过，无数据库用例跳过。
- 前端 Vitest 189 项通过，Vite 生产构建通过。Chromium 以生产构建、固定台账和真实 FastAPI 接口验证 1440px 与 390px：两入口、原单日明细、返回月份、逐股和月历金额一致、备注保存刷新及清空均通过；可见文字至少 14px，页面无横向溢出。
- OpenSpec 严格校验和本地文档门禁全量模式通过。
- 提交门禁补充核对交易记录、逐股详情和备注写入三个新接口的路径、方法及成功状态。

## Remaining Gaps

- 未运行全仓后端测试及 CI 权威棘轮。两项未改动的本地中文 OCR 测试因未配置 Tesseract 跳过；未请求生产迁移或发布。

## Next Step

审阅本地变更；需要发布时按运行手册先执行增量数据库迁移。
