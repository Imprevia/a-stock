## 1. 执行计划与发布契约

- [x] 1.1 在改代码前建立 active plan、登记索引并更新架构与运行手册，写明同一发布入口的路径判定、授权沿用、回执和恢复流程。核对计划具备 Stage、Status、Acceptance、Completion Evidence、Remaining Gaps 和 Next Step。

## 2. 快速路径判定与发布

- [x] 2.1 复用完整 manifest、hooks、values 与现场资源比较，加入只允许两个预期容器镜像字段变更的判定。用离线用例证明精确镜像差异可通过，而资源、配置、hook、所有权或 live 漂移均无法通过。
- [x] 2.2 从候选镜像读取 Alembic 唯一 head、revision 图和迁移材料，读取目标 PostgreSQL 的实际 revision，并同已验证的当前镜像核对迁移材料。用隔离数据库与夹具验证相同版本、有效前向迁移、同版本材料漂移、多 head、读回失败及非祖先版本。
- [x] 2.3 将判定接入普通 `--component all`。按目标 release 序列化写入，在 Helm 调用前复查冻结包、目标与镜像。用 fake target 证明合格发布仅一次完整 hook-free 更新、零迁移 Job。验证首次安装、已审阅的迁移和其他受审配置变更继续执行各自的原有流程，失败不会自动改走其他写入路径。

## 3. 自动验收与发布回执

- [x] 3.1 将完整 stored/live release、Ready Pod 镜像、PostgreSQL revision、PVC 与 Secret 身份及 Job/CronJob 读回整合到普通全量发布。在夹具中验证错镜像、资源身份改变和写后状态未知的退出结果。
- [x] 3.2 增加 LAN 和配置好的 Tailscale 首页、健康只读检查，验证只发有界 GET，能区分未配置、错误应用响应和入口失败。用 HTTP 夹具证明任一已配置入口验收失败会令本次调用非零退出。
- [x] 3.3 将一条 JSON 终态回执和仓库外私有日志接入普通全量发布，记录总耗时、各阶段耗时及归档字节数。用成功、构建失败、Helm 状态不明和写后验收失败样例核对回执可解析、失败阶段准确，且回执与日志无凭据、Secret 值或业务响应正文。

## 4. 离线验收与交付

- [x] 4.1 运行 shell 语法检查、Helm strict lint 和模板渲染、定向部署与守卫测试以及 docs-contract full。核对普通全量、独立 database/service 和受控配置切换的既有校验，验证历史 CronJob、残留 Job、镜像漂移和未授权条件下不会发出下一次 Helm 写入。
- [x] 4.2 在 active plan 更新状态、完成证据、剩余缺口和下一步。记录模拟执行的 Helm 写入次数、迁移 Job 数和回执样例，并把真实耗时与生产首验列为待独立授权的发布证据。
