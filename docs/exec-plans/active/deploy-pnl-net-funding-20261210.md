# 发布盈亏日历自动计算总资产

## Stage

生产镜像发布及只读验收完成。

## Status

QTS-04 文档提交 `827a069` 已推送到 `origin/main`。2026-12-10 00:56（上海时间），该提交已发布到 TrueNAS k3s，Helm revision 198 → 199。

## Acceptance

- 使用干净检出的受审提交和当前生产完整 Helm values，经普通全量入口部署到 TrueNAS k3s 的既有 `a-stock` release。
- 仅接受应用镜像更新；核对应用、PostgreSQL、数据库版本、PVC、Secret、旧 CronJob 与 Job、LAN 和 Tailscale 状态。不调整调度和配置，不触发采集。
- 从生产月历 API 和页面只读核对总资产、累计净入金的计算值和来源；不提交真实资金记录。

## Completion Evidence

- QTS-04 文档提交和推送门禁通过。账户概览修复的本地验证见[默认计算累计净入金执行计划](default-trading-pnl-net-funding.md)。
- 发布前按 revision 198 的完整生产配置生成候选，Helm lint 和镜像差异检查通过。基础镜像下载缓慢时重试构建，前两次回执均为 `not_written`。成功流程通过本地首页和健康检查。
- 普通全量发布回执为 `image_only`，镜像为 `localhost/a-stock-market-environment:20261210-004151-827a069`，manifest digest 为 `sha256:bb8b818eb2f79876b4d33144b63b93b7e790867a085754cbeb0ececb9ce8188a`。应用和 PostgreSQL 各 1/1 Ready、0 重启。Alembic、PVC、Secret、Job/CronJob、LAN 和 Tailscale 验收均通过，完整 Helm values 只改变镜像标签。
- 从 LAN 和 Tailscale 只读查询同一月历，响应一致。最近结算日为 12 月 9 日，已有当日资金确认。API 返回实际采用的金额和确认日期，账本版本以及总资产、持股市值和盈亏与发布前一致。Tailscale 的实际页面在 1440px 和 390px 视口均显示总资产与「当日已确认」，文字至少 14px，无横向溢出、重叠或截断。验证请求均为 GET。

## Remaining Gaps

- 最近线上结算日已有资金确认，默认零和跨日沿用已用隔离 PostgreSQL 验证。本次线上验收使用现有记录。

## Next Step

发布验收结束，后续结算日由日历自动选择适用的资金值。
