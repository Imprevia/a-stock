# 发布 TrueNAS k3s 全量发布优化

## Stage

生产发布与现场验收完成。

## Status

2026-11-29 12:13（上海时间），已按授权将 `d46bc42c30b91a35e0ebb0d0f07402432625b821` 发布到既有 `a-stock` release。当前为 Helm revision 171。

## Acceptance

- 核对受审提交、完整有效 values、live release、数据库版本、保留资源和现有 Job/CronJob。
- 证据支持时经普通全量入口执行一次禁用 hooks 的完整更新，迁移 Job 数为零。
- 核对新 revision、镜像、数据库及保留资源，完成 LAN 和 Tailscale 的首页与健康验收并保存脱敏回执。

## Completion Evidence

- 候选提交通过提交门禁和本地发布验证，详见[实现计划](optimize-truenas-k3s-deployment.md)。
- 写前 Helm revision 170 为 deployed，完整 stored manifest 与 live 资源一致。namespace Job 和两个历史 CronJob 均为空。完整候选包只修改 Dashboard 和 schema hook 的镜像字段。现有镜像、候选构建镜像与 PostgreSQL 证据一致，Alembic 为 `0012_pnl_recognition`。
- 普通全量入口进入 `image_only`，执行一次 `helm upgrade`，带 `--no-hooks --atomic --wait`，revision 170 → 171，迁移 Job 数为零。候选镜像为 `localhost/a-stock-market-environment:20261129-120524-d46bc42`，manifest digest 为 `sha256:c3aa54b07f5caf3f3933a95556a1923cc244cb8e724428ead19a9e7e76c274e5`。
- 终态回执为 `passed`、`written`。完整 stored/live release、Ready Pod、PostgreSQL、Alembic、PVC、Secret、Job、历史 CronJob 全部通过。LAN 和 Tailscale 首页、健康均为 HTTP 200。两个入口的盈亏页面、导入页面、月历 API 和日期明细 API 均通过只读验收。
- 发布入口总耗时 458.56 秒。归档 723,207,168 字节。预检 12.12 秒、构建 108.03 秒、本机烟测 19.30 秒、归档校验 204.41 秒、传输 3.82 秒、导入与写前复核 67.69 秒、Helm 33.89 秒、验收 9.31 秒。
- 原始终态回执、阶段日志与额外 HTTP 验收结果保存在部署机的仓库外私有目录。

## Remaining Gaps

- 本次生产验收为只读。截图上传、真实交易入账和历史重放修改流程使用此前的本地合成数据验证。

## Next Step

生产发布和只读验收完成。
