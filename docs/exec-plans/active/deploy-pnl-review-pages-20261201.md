# 发布盈亏日历复盘页面

## Stage

生产发布、只读验收和采集恢复完成。

## Status

已将 `d31f817` 部署到 TrueNAS k3s。现网为 Helm revision 187、Alembic `0013_pnl_review_notes`。手工和自动采集已开启，外部盘后任务已恢复。

## Acceptance

- 发布已推送的 `d31f817`，在获准的维护窗口冻结采集写入口，并确认没有活动采集任务、租约、Job 或历史 CronJob。
- 确认当前完整配置、数据库身份和备份，按受控发布入口只运行一次 `0013_pnl_review_notes` 迁移。
- 从 LAN 和 Tailscale 只读核验健康、月历、交易流水和逐股详情；核对数据库、PVC 和 Secret 身份。

## Completion Evidence

- 现场为 revision 178，应用与 PostgreSQL 各 1/1 Ready。无 Job、CronJob 或活动采集 run/task/lease；手工和自动采集均开启。
- 从 revision 178 的完整 values 渲染，Helm 严格检查通过，候选与现场仅相差应用容器和 schema hook 的镜像引用。
- PostgreSQL custom 备份 23,211,358 字节，SHA-256 为 `1d673f3578ea4e65327b052042eb8e04f5b92b713c15b42cacbc1a9e5e628975`。在隔离 PostgreSQL 16.4 单事务恢复并迁移到 `0013_pnl_review_notes`，既有交易、日投影和采集批次计数一致，备注表为空。备份与现场证据在仓库外私有目录。
- 用户批准立即执行维护发布。暂停外部盘后任务，手工和自动采集分别经受控入口关闭（revisions 179、180）。停写后再次确认活动 run/task/lease 为零，生成不可覆盖的 PostgreSQL 备份（23,211,358 字节，SHA-256 `a8b2cb84943d8ecb5382708afaae790bc30cfeae5ae78ff21d0b647da0184a3b`）。隔离恢复、迁移和既有表计数复核均通过。
- 正式入口识别为前向迁移，唯一 `a-stock-schema-migration` Job UID 为 `5be3d78f-8f2d-465e-a5d2-71a3649023a6`，观测到 `Complete`；后续 service 与完整 release 收敛均禁用 hooks。上海时间 18:20 发布至 revision 183，镜像 `localhost/a-stock-market-environment:20261201-180115-d31f817`，manifest digest `sha256:ce777989399f499cbac66ff89bd58aa27a8e52f147d9a7c695104b4276cb9b11`。
- 发布回执的 stored/live release、Ready Pod、PostgreSQL、Alembic、PVC、Secret、Job、历史 CronJob、LAN 和 Tailscale 检查均通过。两个入口均读回新页面和 OpenAPI、倒序流水和逐日逐股详情，核对逐股金额合计与月历一致、备注可读。验收未写入生产备注或触发采集。
- 用户随后明确授权恢复。revision 184 用同一镜像和禁用 hooks 的受控入口恢复自动采集；普通全量配置发布升至 revision 187，恢复手工采集，镜像 manifest digest 与 revision 183 一致，数据库仍在 `0013_pnl_review_notes`。线上读回两个开关均为 `1`，应用 1/1 Ready，Job 和历史 CronJob 均为空，LAN 和 Tailscale 健康检查通过。外部盘后任务读回为 active，下次运行是 2026-12-02 15:30（上海时间）。

## Remaining Gaps

- 未手工触发采集；下次自然运行尚未到达。生产验收仅做只读验证，备注写入已在隔离环境验收。

## Next Step

留意下一次自然盘后任务结果。
