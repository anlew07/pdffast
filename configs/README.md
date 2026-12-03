# PDFFast 配置

| 位置 | 用途 |
| --- | --- |
| [providers.json](providers.json) | 仓库运行时的 Provider 注册、模型与环境参数、插件入口。普通解析可用同层的 `provider_chain_overrides` 指定候选链。 |
| [profiles/production.indra-triple.json](profiles/production.indra-triple.json) | JudgeAI Embedded 的 Indra、RapidOCR、MinerU 配置。 |
| [profiles/production.speed.json](profiles/production.speed.json) | RapidOCR、MinerU 的回滚配置。 |
| [profiles/examples/](profiles/examples/) | `production.quality.json` 与 `production.candidate.json` 用于对照实验。解析入口仍识别它们原先位于 `profiles/` 下的路径。 |
| [frozen/](frozen/) | 冻结的路由基准输入。解析策略读取其中的已审阅候选集合。 |

指定 `project_root` 或 CLI 的 `--project-root` 时读取该目录下的 `configs`。直接使用已安装的包时，默认读取包内资源，包内默认注册表少了 `indra_local`。使用 JudgeAI 的 Indra Profile 时应显式指定部署项目根目录。CLI 指定 `--provider-config` 后，Provider 注册、插件及候选链统一从该文件读取。配置中的相对模型路径仍以项目根目录为准。

## 任务从哪里来

Profile 只指定已有任务的候选引擎及其顺序。PDF 是否产生补解析任务，由质量判定决定。整页回退优先于同页区域任务。任务按用途分为四条路由。

| 路由 | 任务 |
| --- | --- |
| `PAGE_DOCUMENT_OCR` | 整页文字识别 |
| `PAGE_DOCUMENT_LAYOUT_PARSE` | 整页版面、阅读顺序及结构恢复 |
| `REGION_MULTIMODAL_PARSE` | 局部图像或非文本区域补解析 |
| `INLINE_CONTEXT_PARSE` | 图像片段和周边原生文本的局部上下文补解析 |

锁定 Profile 为四条路由分别配置候选链。整页版面路由需要能输出阅读块或表格的引擎。普通解析遇到可恢复的 Provider 启动失败会尝试下一候选。任务图在派发前按需生成，同一任务的后续候选复用该图。普通解析的覆盖项可以按路由或按更具体的策略设置，具体策略优先。诊断模式中的 `runtime_escalation_policy.md` 按本次实际计划汇总路由和候选链，最终采用的引擎以执行结果为准。
