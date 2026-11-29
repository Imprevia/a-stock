# 发布交易截图识别改进到 TrueNAS k3s

## Stage

生产发布与现场验收完成。

## Status

已按用户授权将 `85056d48fc1c9a6ffbc3200c174cad7d0910c6f1` 发布到现有 `a-stock` release。当前为 Helm revision 170。

## Acceptance

- 冻结提交、当前完整 Helm values 和资源标识，确认无现存 Job、历史 CronJob 或活动采集写入。
- 保存 PostgreSQL custom dump，以隔离实例验证恢复、`0012_pnl_recognition` 迁移和台账计数。
- 走普通组件发布入口，验证 migration Job 唯一成功，应用就绪且配置只变更镜像。
- 从两条入口验证健康和盈亏日历，运行容器内合成截图 OCR 验收。

## Completion Evidence

- 用户于 2026-11-29 授权部署已提交的截图识别改进。
- 现场为 Helm revision 167、Alembic `0011_pnl_account`，两个 Pod Ready，活动采集 run/task/lease 为零，Job 和历史 CronJob 均为空。
- PostgreSQL custom dump 为 22,870,509 字节，SHA-256 为 `d035069b860a5f2b28e9bacefc39ea97b8b2ecbfaa0316ba0dd3a90fd3c6a461`。以隔离 PostgreSQL 16.4 单事务恢复并迁移至 `0012_pnl_recognition`，新列为可空整数，既有台账和采集计数核对一致。
- 用当前完整 values 渲染三个发布组件。完整清单仅变更应用镜像，数据库组件只有一个 `alembic upgrade head` Job，服务组件没有 Job 或 CronJob。
- 以现场版本 `1.26.6+k3s-6a894050-dirty` 复核三个渲染包后执行 `--component all`。00:38（上海时间），revisions 168、169、170 完成数据库迁移、应用发布和完整清单收敛。唯一迁移 Job UID 为 `01e3d637-cfd0-4eb1-abbc-49b6f8f4dc60`，观测到 `Complete`，后两个阶段禁用 hooks。
- 新镜像为 `localhost/a-stock-market-environment:20261129-002814-85056d4`。镜像归档 SHA-256 为 `6198cad6c8cedc13ebbb09f6caf54383f609ba9c690c1491fe1a8d1056a59425`，containerd manifest digest 为 `sha256:ac71ce4360a410783cd717052c0124aa801f6a453269e513d6178a185ad6ed72`，应用 Pod imageID 为 `sha256:3f74d3a712a6f92f099fd52526959a084f7d44da99d4b7d26787b9e777d99ae7`。
- 线上读回 Alembic `0012_pnl_recognition` 及可空整数列。两个 Pod 都 Ready，重启为零，Job/CronJob 为空。完整 values 仅改镜像标签，台账与采集计数、PostgreSQL StatefulSet、Service、PVC 及两个业务 Secret 的标识核对通过。
- LAN、Tailscale 各通过 9 项只读检查，覆盖应用页面、健康、OpenAPI 及盈亏月历与明细一致性。两条入口的约 1.2 MiB 合成 multipart 均抵达应用并被字段校验拒绝（422），未创建草稿。线上 Pod 用相同合成截图读出 3/3 笔，旧解析为 2/3，耗时 1.70 秒。
- 备份、校验和发布日志保存在仓库外的私有发布目录。

## Remaining Gaps

- 未上传或确认真实个人截图，真实使用准确率仍待观察。

## Next Step

发布和现场验收完成。
