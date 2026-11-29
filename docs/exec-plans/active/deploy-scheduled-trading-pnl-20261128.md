# 发布账户概览和盘后自动盈亏到 TrueNAS k3s

## Stage

生产发布与只读验收完成（2026-11-28，上海时间）。

## Status

已按用户授权将 `4aff5a7636627953f92dd957a8751e63643bab07` 部署至既有 `a-stock` release，当前 Helm revision 为 167。

## Acceptance

- 保存现场配置和 PostgreSQL 备份，在隔离实例演练恢复与 `0011_pnl_account`。
- 使用普通组件发布入口，核验迁移、Pod、镜像和资源标识。
- 从 LAN 和 Tailscale 只读验证日历、账户概览和资金接口契约。

## Completion Evidence

候选提交已推送。推送门禁通过，后端 164 项、前端 182 项通过。

- 发布前为 revision 164，Alembic `0010_pnl_calculation`，无活动采集批次、任务或租约。仓库外发布目录保存 PostgreSQL custom dump（21,849,120 字节，SHA-256 `c5e1442b8137edf67c36fd3019c74b88742619b47fae5b18e6a6a255485deef4`）。使用 PostgreSQL 16.4 隔离实例单事务恢复并迁移到 `0011_pnl_account`，既有台账与采集计数一致。
- 生产 revisions 165、166、167 分别完成数据库迁移、应用发布和完整 release 收敛。唯一迁移 Job UID 为 `abc49da3-7856-4ff9-b309-e7ab84108502`，完成后 Job 与 CronJob 均为空。生产读回 Alembic `0011_pnl_account`，既有台账与采集计数一致。
- 镜像为 `localhost/a-stock-market-environment:20261128-225016-4aff5a7`，归档 SHA-256 为 `967827d3d5cffdd521c314b36b53cc0681398ff234186edc321a2eb55db17906`，containerd manifest digest 为 `sha256:dc1f76193d72e64d8a33be4e74f153fc4024c636dc5bbea4300aa124cc319f47`。
- 两个 Pod 就绪且重启次数为零。完整 values 仅更新应用镜像标签。Service、PVC 和数据库 Secret 标识核验通过。LAN 和 Tailscale 各通过 9 项只读 HTTP 验收，覆盖账户概览跨月一致性、日历与明细一致性及资金接口契约。

## Remaining Gaps

真实盘后定时采集和资金录入等待实际使用验证。

## Next Step

发布与只读验收完成。
