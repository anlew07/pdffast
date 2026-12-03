# PDFFast V3 架构

PDFFast V3 使用对象化 Pipeline 解析 PDF。普通入口为 `PDFFastParser.parse(pdf_path)`，锁定生产的版本化入口为 `PDFFastParser.parse_request(pdf_path, request)`，两者都返回 `ParseResult`。

Core 不依赖 HTTP、FastAPI、Celery 等传输层对象；当前项目已有可选的 FastAPI 服务适配器，JudgeAI 也可以通过嵌入式调用接入。

## 核心运行链路

```text
PDF
  → Native：原生文本、章节、表格和阅读流
  → Evidence：来源与覆盖证据
  → Quality Gate：决定是否需要增强
  → Fallback Planning：准备待增强任务
  → Capability Routing：按任务需求选能力类别
  → Provider Policy：选择候选链与回退规则
  → Provider Executor：通过 Registry 调用 Provider
  → Runtime Normalizer：生成 CanonicalPrediction
  → Canonical Builder：生成规范文档
  → Markdown Renderer：输出 LLM-ready 文本
  → Audit：检查结构、来源与渲染合同
  → ParseResult
```

正式 Runtime 以 Python 对象作为主要的数据交接方式；运行中仍会落盘配置、模型输出和诊断 Artifact，以供追踪、回放和兼容既有工具，**但不把本次运行的中间 JSON 文件当作内部数据总线**。

## 代码组织

- pdffast/native/text_flow.py 负责编排正文流。噪声识别、阅读排序、段落重建、跨页续接和表格合入的实现位于同目录的 _text_flow/。
- pdffast/quality/evidence.py 汇总原始内容与已恢复内容的对应关系。gate.py 根据证据判断是否需要补解析。词和区域覆盖、栅格探针、行内上下文及报告各有对应模块。
- `pdffast/providers/` 下的 `adapters/` 放工具适配器，`adapters/_worker_programs/` 放独立的 Worker 脚本，`normalizers/` 放结果转换和补充证据整理，`runtime/` 放注册、配置、Worker 调度和模型资产检查。旧入口继续供现有配置和调用使用。
- 规范文档通过 `canonical/builder.py` 构建，输入校验、记录页码与几何、文档组装各自有对应模块。需要复查已有产物时可运行 `python -m pdffast.canonical.review`。
- `render/` 将 Markdown 格式、回退内容和图示呈现分在各自模块，由 `render/llm_ready.py` 提供入口。`audit/structure_boundary.py` 核对规范记录与 Markdown 的结构边界。离线命令为 `python -m pdffast.render.review` 和 `python -m pdffast.audit.review`。
- 注释和文档字符串使用中文，以模块职责和数据含义说明代码。已有产物名称、机器字段和兼容入口保留历史编号。
- 生产运行使用最小输出模式。文件保留范围见 [输出模式](OUTPUT_MODES_ZH.md)。

`structure_reconciliation/` 根据整页补解析结果补充文档标题和已确认的覆盖页。相邻页上的新标题是页内切换线索。只有已核实的边界证据或 PDF 的物理起止才能关闭覆盖范围的一侧，任一侧证据不足时保留 `PARTIAL`。

## Provider 扩展边界

Registry 创建 Provider 时检查实例名称和四个生命周期方法，并根据可信配置中的适配器类型或插件定义选择结果转换器。Adapter 返回原始结果，经转换后进入统一文档组装、渲染和审计。执行器负责候选切换、任务结果选择和 Worker 清理。

默认生产 Provider 集合和路由策略保持受控；新增插件必须从可信配置中显式注册，且只有配置候选链后才会参与生产路由。详见 [Provider 插件接入说明](PROVIDER_PLUGINS_ZH.md)。

RapidOCR 以常驻 Worker 运行，使用与 Core 相同的 Python 环境。Indra、MinerU、Marker 和 Docling 使用各自的 Worker 环境。对应模型缓存随部署配置提供。插件接入成功不代表已经通过真实 PDF 的内容质量或资源验收。

## 集成与部署

普通 Python、Embedded V1 与可选 HTTP 服务使用同一个 Core。Embedded 在进入 Core 前核验输入摘要和部署 Profile，解析完成后交付可验证结果及 Provider 证据。JudgeAI 固定 PDFFast Git 提交，按 [接入合同](integration/JUDGEAI_EMBEDDED_EXECUTION_CONTRACT_V1.md)验证回执。HTTP 服务使用自身的响应结构。
