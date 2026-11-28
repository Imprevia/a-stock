# 盈亏日历账户概览和盘后自动计算

## Stage

本地实现与离线验证。

## Status

本地实现与验证完成。OpenSpec 任务 9/9，主规格已同步，变更已归档。

## Acceptance

- 日历上方按最新已结算日显示总资产、持股市值、累计总盈亏，支持补录资金并显示估算或缺项。
- 外部盘后全量采集在同一轮独立计算目标日盈亏，支持重复调用和中断恢复。
- 固定行情、隔离 PostgreSQL、前端测试及文档门禁通过。

## Completion Evidence

- 隔离 PostgreSQL 的台账与估算回归 33 项通过。固定行情通过全量采集入口验证当日计算、同日去重、租约过期、跨日恢复、日期明细和月历金额一致。
- 现有全量采集、状态读取和架构边界回归 43 项通过。全新隔离数据库通过 Alembic 全链路迁移，达到 `0011_pnl_account`。
- Vitest 182 项通过，Vite 构建通过。Chromium 在 390px 和 1440px 验证账目金额、资金表单和翻月行为，可见文字至少 14px，页面无横向溢出。
- OpenSpec 严格校验、文档门禁和补丁格式检查通过。三项新增需求已合入[盈亏日历主规格](../../../openspec/specs/trading-pnl-calendar/spec.md)，完成情况见[归档任务](../../../openspec/changes/archive/2026-11-28-add-scheduled-trading-pnl/tasks.md)。

## Remaining Gaps

独立的中文 OCR 真机用例因本地未配置 Tesseract 跳过。本轮为本地变更，生产发布与真实盘后运行尚未验证。

## Next Step

按现有发布流程安排后续部署。发布后通过现有盘后采集批次检查盈亏子任务进度，并在月历核对当日结果。
