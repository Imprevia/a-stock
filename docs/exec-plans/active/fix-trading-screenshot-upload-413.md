# 修复交易截图导入 413

## Stage

反向代理配置修复及验证。

## Status

候选配置已通过隔离验证，待管理员安装和线上验收。

## Acceptance

- Tailscale HTTP 入口的精确上传路径接受 API 支持的 6 张、每张 5 MiB 的批次及其 multipart 开销。
- 上传路径继续受 32 MiB 代理上限约束，其他路径继续使用 NGINX 默认上限。
- 上线前验证语法及隔离转发行为，上线后验证健康接口及一条在写入前被应用拒绝的合成 multipart 请求。

## Completion Evidence

- 2026-11-28 23:22（上海时间），线上 NGINX 日志记录 `POST /api/trading-pnl/drafts` 的 1,266,353 字节请求触发默认 1 MiB 限制并返回 413。
- NodePort 与 Tailscale HTTP 两个入口的 `/api/health` 均返回 200。线上应用对每张图片和整个批次均有独立限额。
- 两个线上入口使用同一个 1,266,353 字节合成 multipart 对照。Tailscale 返回 HTML `413`，NodePort 返回应用的 JSON `422`（校验文件字段失败，发生在创建草稿之前）。
- 使用本机 NGINX 1.18.0、回环端口和独立测试上游验证候选配置。上传路径转发 1,266,353 字节、六张各 5 MiB 的 multipart 批次（31,457,972 字节）及正好 32 MiB 的请求。超过 32 MiB 一个字节时返回 `413`，相邻草稿路径及健康路径仍拒绝 1,266,353 字节的请求。检查了查询参数、转发 Host 及健康 GET。
- `python3 scripts/check-docs-contract.py --mode=full` 和 `git diff --check` 通过。

## Remaining Gaps

- 用户已授权更新线上 NGINX。当前会话执行 `sudo -n -l` 返回 `sudo: a password is required`，现场配置尚未更新，线上上传验收待完成。

## Next Step

由 1.21 管理员在终端按运行手册安装候选配置。重载后复核健康端点，并用同等大小的合成 multipart 在 Tailscale 上确认返回应用的字段校验响应。
