# PDFFast 文档索引

## 安装与使用

- [项目 README](../README.md)介绍功能、安装和三种调用方式。
- [快速上手](QUICKSTART_ZH.md)从安装开始，解析第一份 PDF 并查看输出。
- [Python 与 HTTP 接入](INTEGRATION_ZH.md)覆盖接口约定、服务配置、错误处理和并发。
- [输出模式](OUTPUT_MODES_ZH.md)说明 `minimal`、`diagnostic` 和 `full` 的产物差异。
- [常见问题排查](TROUBLESHOOTING_ZH.md)按错误码、预检、模型环境和产物定位问题。

## 配置与评测

- [批量解析性能与稳定性实测（2026-12-17）](reviews/2026-12-17-pdffast-performance.md)汇总并发渲染、内存、吞吐量和发布前后输出对照。
- [配置目录](../configs/README.md)说明 Provider、候选链和 Profile。
- [Provider Runtime 环境](PROVIDER_RUNTIME_ENVIRONMENTS.md)说明主环境、隔离 Worker、模型资产和预检。
- [Provider 插件接入](PROVIDER_PLUGINS_ZH.md)说明 Adapter、Normalizer 和显式启用方式。
- [Provider 评测](PROVIDER_BENCHMARK_ZH.md)说明如何准备样本、横向比较及生成报告。
- [OmniDocBench 导出](OMNIDOCBENCH_OFFICIAL_EVAL_ZH.md)说明如何导出官方标注和预测。

## 开发与测试

- [架构](ARCHITECTURE.md)和 [解析流程](PIPELINE.md)说明模块职责、对象传递和结果语义。
- [脚本目录](../scripts/README.md)列出解析、安装和维护入口。
- 默认测试使用 `uv run pytest -q`。可选 Provider 测试使用 `uv run pytest -q -m provider`，需要相应运行环境。
- [真实数据回归](../tests/regression/README.md)和 [历史迁移测试](../tests/migration/README.md)分别说明专项数据与运行方式。
- [评审与实验记录](reviews/)保留历次设计、故障诊断和样本验收。

## 嵌入式调用与部署

- [Embedded Execution V1 规范](contracts/embedded_execution_v1.md)定义版本化请求、结果与错误。
- [生产解析身份合同](contracts/production_parser_identity_v1.md)与 [Parser Provenance 合同](contracts/parser_provenance_v1.md)定义环境身份和执行来源。
- [macOS 直启协议](contracts/direct_execution_v1.md)说明能力检查、启动授权、取消和进程回收。
- [JudgeAI 接入指南](integration/JUDGEAI_EMBEDDED_EXECUTION_CONTRACT_V1.md)覆盖固定版本、部署预检、退出码和产物核验。 [真实 PDF 验收记录](reviews/B06-A5_REAL_PDF_ACCEPTANCE.md)
