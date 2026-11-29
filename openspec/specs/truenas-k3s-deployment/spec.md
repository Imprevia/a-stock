# truenas-k3s-deployment Specification

## Purpose

让操作者通过同一个受控入口更新 TrueNAS k3s 的完整 Helm release，依据可验证的数据库与现场证据选择发布路径，并用简短回执核对上线结果和耗时。

## Requirements

### Requirement: 按可验证的证据选择普通应用发布路径

对已授权的全量应用发布，入口 SHALL 在构建前验证受审的精确提交、干净工作树和完整发布包，并在写入前确认目标 release、namespace、运行资源和镜像来源符合发布契约。快速路径 MUST 同时证明既有 release 已部署且健康、现场与当前完整发布基线一致、候选完整包仅更新预期应用镜像，以及目标 PostgreSQL 的当前 Alembic revision 与候选镜像的唯一 head 一致且迁移执行材料未变。

#### Scenario: 只变更应用镜像且无需迁移
- **WHEN** 快速路径的全部条件成立，且写前复查确认现场和冻结镜像身份无漂移
- **THEN** 入口执行一次禁用 hooks 的完整 Helm 更新，保留现有 release 管理的完整资源集合，创建的迁移 Job 数为零

#### Scenario: 已审阅的首次安装或迁移发布
- **WHEN** 入口可靠识别为已授权的首次安装、候选包含已审阅且可从现场版本前向到达的新迁移，或包含其他已审阅的配置变更
- **THEN** 入口按该操作的既有授权和前置条件执行组件发布，先处理数据库再发布 Dashboard，整个流程至多执行一次获准的 schema hook

#### Scenario: 发布依据缺失或漂移
- **WHEN** 任一必要现场读回失败，release 不完整、健康或所有权不可证，迁移依据矛盾或不可判定，已有未知资源漂移，或写前复查发现基线变化
- **THEN** 入口以非零退出码停止于下一次 Helm 写入之前，并报告阻断阶段及原因

#### Scenario: 发现历史调度或残留 Job
- **WHEN** stored manifest 或 live 集群存在任一历史应用 CronJob，namespace 存在任一 Job，或无法证明上述条件满足
- **THEN** 入口在构建和写入前停止，保留现场资源与失败证据

### Requirement: 同次执行完成发布后验收

普通全量发布 SHALL 在同一次调用内复查 stored manifest 和现场资源，确认新 Deployment 对应的唯一 Ready Pod 运行经过校验的候选镜像，并确认 PostgreSQL 就绪、Alembic 达到目标 revision、未变更的 PVC 和 Secret 身份保持一致。入口 SHALL 核对历史 CronJob 与 namespace Job 均为空，并通过 LAN 和已配置的 Tailscale 入口执行有界、无需 provider 的只读 HTTP 验收。

#### Scenario: 线上回读和 HTTP 验收成功
- **WHEN** Helm 更新完成，完整 release、Pod、数据库、资源身份和已配置入口的只读验收均通过
- **THEN** 入口返回成功，并记录每个入口的验收结果及见到的 Helm revision

#### Scenario: 写入后状态未得到验证
- **WHEN** Helm 写入返回后，运行镜像、数据库、资源身份或任一已配置入口的验收失败或无法判定
- **THEN** 入口以非零退出码和短回执报告具体阶段、已知 Helm revision 与写入状态，保留证据供核对

### Requirement: 输出简短可追溯的发布回执

普通全量发布 SHALL 在正常结束时输出一条可机器解析的终态回执，包含选定路径或阻断原因、目标提交、目标镜像及其可得的 manifest digest、可得的 Helm revision、各项验收结果、分阶段耗时、总耗时、可得的镜像归档字节数以及详细日志路径。详细日志 SHALL 存在仓库外的私有目录。回执和日志 MUST 避免记录凭据、Secret 内容和业务数据响应正文。

#### Scenario: 成功发布可用单条回执核对
- **WHEN** 发布和验收成功
- **THEN** 调用者可从一条回执确认发布路径、目标产物、结果和耗时，无需读取详细日志

#### Scenario: 中途失败可定位阶段和证据
- **WHEN** 任一前置、构建、传输、Helm 或验收阶段返回失败
- **THEN** 入口输出有界的失败回执、阶段与原因以及可用日志路径，并标明哪些关键步骤已执行及哪些信息未获得
