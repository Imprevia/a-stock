# TrueNAS k3s 普通全量发布优化

## Stage

本地实现与离线验收。

## Status

本地实施与验收完成。OpenSpec 任务 9/9。

## Acceptance

- 证明确切镜像差异、完整 release 与现场一致、数据库已在候选唯一 Alembic head 且迁移材料一致后，执行一次禁用 hooks 的完整 Helm 更新，创建零个迁移 Job。
- 经授权且具备原有前置证据的首次安装、前向迁移和配置更新沿用组件流程。必要证据缺失或漂移时停止写入。
- 核验完整 release、Ready Pod 镜像、数据库版本、PVC 与 Secret 身份、Job 和历史 CronJob，以及 LAN 和已配置的 Tailscale 入口。
- 输出一条终态 JSON 回执和仓库外私有日志。通过 shell 语法、Helm strict lint/render、定向部署与守卫测试及 docs-contract full。

## Completion Evidence

- [OpenSpec 任务](../../../openspec/changes/archive/2026-11-29-optimize-truenas-k3s-deployment/tasks.md) 定义验收范围。9 项任务已完成，发布契约已同步至 [TrueNAS k3s 主规格](../../../openspec/specs/truenas-k3s-deployment/spec.md)，变更已归档。
- [整入口模拟](../../../tests/test_truenas_ordinary_release_entry.py) 12 项和[调度守卫](../../../tests/test_truenas_scheduling_guard.py) 49 项通过。整入口使用真实发布脚本与本地 HTTP 夹具。快速路径执行 **1 次** `component=all --no-hooks --atomic --wait`，运行 **0 次**迁移 hook。首次安装、前向迁移和配置更新各执行 **3 次** Helm 写入，分别为 database、service 和最终 all，均只运行 **1 次**迁移 hook。
- 移除受审提交、写前镜像摘要漂移、已有历史 CronJob 或 namespace Job 均阻断下一次 Helm 写入。Helm 写入失败、写后状态不可读、Ready Pod 镜像错误、Secret 身份变动和配置入口失败均返回非零。整入口用例核对回执和日志不含夹具凭据及 HTTP 正文。
- PostgreSQL 16.4 环回隔离环境和定向部署套件通过 230 项。覆盖 Alembic 只读事务和 search path、镜像差异、Helm 清单、HTTP 验收、回执及受控配置切换。
- Shell 语法、Helm strict lint、Kubernetes 1.26.6 模板渲染和 OpenSpec strict 校验通过。
- 快速路径模拟回执摘录，耗时单位为毫秒。

```json
{"path":"image_only","status":"passed","write_state":"written","helm_revision":8,"archive_bytes":15,"durations_ms":{"preflight":6597,"build":649,"local_smoke":402,"archive":255,"transfer":173,"import":3720,"helm":3793,"acceptance":3952}}
```

## Remaining Gaps

- 首次生产快速路径已于 2026-11-29 验收。真实耗时、归档字节数、一次 Helm 更新及零迁移 Job 证据见[发布记录](deploy-release-optimization-20261129.md)。

## Next Step

生产首验已完成。后续普通全量发布通过终态回执记录实际 revision、验收结果和各阶段耗时。
