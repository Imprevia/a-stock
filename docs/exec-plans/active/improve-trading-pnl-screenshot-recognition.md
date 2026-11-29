# 改进交易截图识别

## Stage

本地实现与隔离验收。对应 [OpenSpec 归档](../../../openspec/changes/archive/2026-11-29-improve-trading-pnl-screenshot-recognition/proposal.md)。

## Status

本地实现和隔离验收完成。OpenSpec 已归档（11/11）。

## Acceptance

- 可定位的交易保留为草稿，代码或状态缺失时可对照原图补正。账户摘要、标题及折叠分组仅供参考。
- 按完整代码和交易日期核对本地名称。合格同日名称一致时预填并展示来源，缺项和冲突可逐笔核对。
- 旧图及重复确认保留原来的行身份。草稿清理继续移除图片和识别原文。
- 使用带标注的合成截图、中文 Tesseract、隔离 PostgreSQL 和手机及桌面浏览器验收。

## Completion Evidence

- OpenSpec 四份规划文件已通过严格校验。
- 合成基线使用 28px 和 31px 两种字号，各含 3 笔交易。旧版各召回 2 笔，均漏掉代码和状态缺失的交易，非交易误检 0。完整代码正确的错名行在两种字号下均未显示目标名称（0/2），单张耗时分别为 2.06 秒和 0.99 秒。
- 新版使用相同两张合成截图和隔离 PostgreSQL。召回从 4/6 到 6/6，非交易误检 0，有唯一同日证据的错名纠正 2/2。两张图从 HTTP 上传到草稿分别为 1.30 秒和 1.37 秒。补正缺失代码、状态和股数后成功确认两笔。
- 独立 PostgreSQL 16.4 从空库完成 Alembic 升级至 `0012_pnl_recognition`。验证了迁移前有效草稿、已部分确认旧图重传、新图的重复上传、预览清理、旧未确认图片过期后采用新版，以及名称证据缺项、冲突和手工修改。
- Vitest 183 项通过，Vite 构建通过。Chromium 在 1440px 和 390px 逐行查看原图并补正，名称及来源可见，最小字号 14px，无页面级横向溢出。390px 实际确认入账两笔合成交易。
- 台账、Alembic、架构和装配定向 pytest 为 70 项通过、1 项失败。失败的采集装配对象身份断言在无工作树修改的原始 `HEAD` 独立复现。另补跑 OCR 像素与候选上限等 6 项定向用例，全部通过。
- 架构检查、docs-contract full、OpenSpec 严格校验和补丁空白检查均通过。
- 2026-11-29 将新增 1 条和修改 2 条要求同步到[盈亏日历主规格](../../../openspec/specs/trading-pnl-calendar/spec.md)。主规格校验 22 项通过，随后归档变更。

## Remaining Gaps

- 真实个人截图的准确率尚未测量。
- 未运行全仓 pytest。现有采集装配对象身份断言失败，详见完成证据。

## Next Step

生产已迁移到 `0012_pnl_recognition`，现场验收见[发布记录](deploy-trading-screenshot-recognition-20261129.md)。
