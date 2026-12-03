# 补充盈亏日历详情的股票简称

## Stage

本地实施和离线验收完成。

## Status

本地实施及验收完成，OpenSpec 任务 6/6，变更已归档。见 [OpenSpec 任务清单](../../../openspec/changes/archive/2026-12-03-fix-pnl-detail-missing-stock-names/tasks.md)。

## Acceptance

- 逐股详情优先使用同日简称。同日来源均缺失时，按完整代码使用严格早于详情日期的最近有效已入账简称，显示「历史简称」并返回流水日期。缺失和冲突保留代码。
- 隔离 PostgreSQL 验证跨月、先后改名、冲突、来源过滤、批量只读查询，以及盈亏、涨跌幅、备注和截图核对。
- Vitest、Vite 构建、桌面及 390px 浏览器布局、OpenSpec 严格校验和全量 docs-contract 均通过。

## Completion Evidence

- 产品规格记录历史简称来源和回退规则。执行计划已登记。
- 隔离 PostgreSQL 16.4 三项针对性回归通过，覆盖跨月、改名、排除无效与冲突来源、同日优先、单次批量只读查询、月历对账和截图同日核对。添加同日证据后回读的金额、涨跌幅和备注一致。
- 隔离 PostgreSQL 16.4 的三个盈亏后端测试文件合计 83 项通过，2 项中文 OCR 用例跳过。
- 前端 191 项 Vitest 通过，Vite 生产构建通过。Chromium 在 1440px 和 390px 使用固定响应验证代码在简称上方，历史标记正确，长简称分别换为 5 行和 3 行。可见文字最小 14px，无截断或页面级横向溢出。
- OpenSpec 严格校验、市场环境架构检查、全量 docs-contract 和 `git diff --check` 均通过。
- 2026-12-03 将简称回退规则及四个验收场景同步到[盈亏日历主规格](../../../openspec/specs/trading-pnl-calendar/spec.md)，核对合并内容后归档。主规格严格校验通过，OpenSpec 全量常规规格校验 23 项通过。全量严格模式报告其他规格中 7 处既有 Purpose 占位。

## Remaining Gaps

- 跳过 2 项需本地中文 Tesseract 的 OCR 用例。全仓后端、CI 权威棘轮和生产环境未在本次本地验收范围内运行。

## Next Step

生产发布及验收已完成，见[发布执行计划](deploy-pnl-stock-names-20261203.md)。
