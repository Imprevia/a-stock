# 盈亏日历详情显示股票简称

## Stage

本地实施与验证。

## Status

本地实施与验收完成，OpenSpec 已归档。

## Acceptance

- 逐股详情先显示完整证券代码，下一行显示可用简称。
- 同一交易日及完整代码的合格板块成分简称优先，缺失时可使用唯一同日已入账简称。缺失或冲突时仅显示代码。
- 固定数据验证只读接口、前端渲染，以及桌面和 390px 布局。

## Completion Evidence

- 隔离 PostgreSQL 16.4 验证逐股详情只读、成分简称优先、同日流水补充、缺项与冲突、完整代码匹配，以及逐股金额与月历一致。
- 盈亏相关的三个后端测试文件首轮 70 项通过。补配容器内 Tesseract 后，首轮跳过的两项中文 OCR 用例也通过。
- 前端 Vitest 189 项通过，Vite 生产构建通过。Chromium 使用生产构建和固定详情响应在 1440px 及 390px 视口核对显示顺序、无名称时的单行、长简称换行及最小 14px 字号。两种宽度均无页面级横向溢出或简称截断。
- OpenSpec 严格校验与全量 docs-contract 通过。股票简称规则已同步到[盈亏日历主规格](../../../openspec/specs/trading-pnl-calendar/spec.md)，5 项任务全部完成并[归档](../../../openspec/changes/archive/2026-12-01-show-pnl-detail-stock-names/tasks.md)。

## Remaining Gaps

- 全仓后端测试、CI 权威棘轮和生产发布未在本次本地验收范围内执行。

## Next Step

实施与归档均已完成。
