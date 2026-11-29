## Why

TrueNAS 上的普通发布即使只更新应用镜像，且 PostgreSQL 已处于目标 Alembic 版本，也会启动迁移 Job 并写入三次 Helm revision。发布前后还需要逐条执行检查和整理证据，增加了发布耗时和 Codex 的上下文用量。

## What Changes

- 在现有 TrueNAS 发布入口内自动判断是否可以走快速路径。已部署的完整 release 若只更新应用镜像，且能证明无需迁移，则执行一次完整 Helm 更新并禁用 hooks。
- 保留首次安装、已审阅的数据库升级和其他已审阅变更的现有组件流程。现场状态不明、证据冲突或发生漂移时停止。
- 把例行预检、配置好的 LAN 和 Tailscale 只读验收、分阶段计时和短回执纳入同一次发布执行，详细日志留在仓库外的私有目录。
- 首期沿用 Podman、归档校验、SCP 和 containerd 导入。用分阶段耗时和归档字节数判断后续是否值得优化传输。

## Capabilities

### New Capabilities

- `truenas-k3s-deployment` 定义完整 release 的快速路径判定、发布后只读验收和发布回执。

### Modified Capabilities

## Impact

- 涉及 `scripts/deploy-truenas-k3s.sh`、现有 Helm 清单比较工具、离线 TrueNAS 部署测试，以及运行手册、架构文档和执行计划。
- 继续使用现有发布授权、受审提交与完整 values、单一 Helm release、镜像来源校验、数据库备份与恢复要求和历史 CronJob、namespace Job 守卫。常规验收只读取部署和应用状态。
- 应用 API、数据采集和盘后调度、数据库 schema、网络入口及发布授权方式沿用现行契约。
