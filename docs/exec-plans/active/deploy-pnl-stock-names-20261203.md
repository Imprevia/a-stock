# 发布盈亏日历详情股票简称修复

## Stage

生产应用镜像发布与只读验收完成。

## Status

用户已授权将 `0bc0015` 发布至 TrueNAS k3s `a-stock` release。2026-12-03 23:04（上海时间）完成发布及回执验收，Helm revision 197 → 198。

## Acceptance

- 使用受审 Git 提交、干净检出和现场完整 values，经普通全量发布入口执行。候选沿用现有 Alembic 版本和发布配置。
- 发布回执验证应用镜像、PostgreSQL、PVC、Secret、Job/CronJob、LAN 和 Tailscale。
- 只读比较发布前后盈亏日历详情，核对历史简称及来源日期、金额、涨跌幅和备注。使用实际页面确认历史标记。

## Completion Evidence

- 提交门禁通过，后端 111 项和前端 191 项通过。详见[本地验收计划](fix-pnl-detail-missing-stock-names.md)。
- LAN 和 Tailscale 健康入口通过。应用和 PostgreSQL 各 1/1 Ready，namespace 无 Job 或 CronJob。已取得 revision 197 的现行完整 values。
- 普通发布回执为 `image_only`，镜像为 `localhost/a-stock-market-environment:20261203-225806-0bc0015`，manifest digest 为 `sha256:ba8c05299af3849e7c0ba273775fe78e8dfeca74e534b26128d0e0f8a3f57ebd`。stored/live release、Ready Pod、PostgreSQL、Alembic、PVC、Secret、Job/CronJob、LAN 和 Tailscale 检查全部通过。前后完整 Helm values 只差镜像标签。
- 从 LAN 和 Tailscale 各只读核对 2026 年 12 个月的 422 行逐股详情，两个入口结果一致。原先缺少简称的 313 行全部补齐，既有简称、金额、涨跌幅、备注及日状态逐项对照一致。每个补齐行的流水日期均早于详情交易日，抽查的简称可从来源日已入账流水读回。
- Chromium 在 1440px 和 390px 打开实际 Tailscale 页面，核对股票代码下的简称及「历史简称」标记、14px 字号和页面宽度。

## Remaining Gaps

- 发布与只读验收范围内无剩余缺口。

## Next Step

发布验收已结束，线上详情可直接使用。
