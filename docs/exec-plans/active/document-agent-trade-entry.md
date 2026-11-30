# 记录 AI Agent 录入模拟交易的操作方式

## Stage

文档编写和离线验证已完成。

## Status

已完成。操作手册、可复制提示词、接口示例和仓库入口均已更新。

## Acceptance

从仓库首页、Agent 指引及产品规格可以找到运行手册中的操作步骤。手册提供可复用的提示词、截图和文字输入的处理方式、逐笔查重及入账后读回方法。请求示例使用现有台账接口。

## Completion Evidence

- 核对 3 处入口链接、8 个 HTTP 方法和路径组合、2 段 Bash 示例及确认和预览 JSON 请求模型。
- 隔离 PostgreSQL 16.4 上 5 项台账回归通过，覆盖上传、预览、确认、查重、重试、并发、过期及日期明细读回。使用合成输入和固定证据。
- 5 项部署文档约束检查通过。`python scripts/check-docs-contract.py --mode=full` 和 `git diff --check` 通过。

## Remaining Gaps

此次验证覆盖文档和现有接口的选定回归。未运行全量测试、真实 OCR 和生产检查。

## Next Step

后续录入时可从仓库入口打开运行手册，使用提示词提交原始截图和录入范围。
