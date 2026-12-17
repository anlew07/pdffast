# PDFFast

PDFFast 是一个可以独立运行的本地 PDF 解析项目。它从 PDF 提取正文、标题、段落、表格和阅读顺序，在原生内容不足时按需调用 OCR 或版面解析工具，输出可阅读的 Markdown、结构化 JSON 和审计结果。可以用命令行处理文件，在 Python 中嵌入，或启动 HTTP 服务供其他系统调用。

## 解析流程

```text
PDF → 提取原生文本与版面 → 判断内容质量 → 按需补解析 → 组装文档 → 渲染与审计
```

带有完整文本层的页面可以直接走原生解析。扫描件、图文混排和复杂版面可能需要配置相应的解析工具。章节发现基于文档内容和版面证据，支持处理不同版式。

## 安装

需要 Python 3.12+ 和 `uv`。在 PDFFast 源码根目录执行：

```bash
uv sync --locked
```

首次试用可以把一份文本可选中的 PDF 放到当前目录，命名为 `document.pdf`。需要解析扫描件时，再按实际使用的工具准备依赖和模型，见下文的「配置解析工具」。

## 使用方式

### 命令行

```bash
uv run python -m scripts.run_pipeline ./document.pdf \
  --output-root ./outputs \
  --run-id demo-cli
```

成功时，终端显示状态和结果文件路径，Markdown 位于 `outputs/demo-cli/result/document.md`。批量执行可以省略 `--run-id`，由命令为每次运行生成标识。

### Python API

```python
from pathlib import Path

from pdffast import PDFFastParser

parser = PDFFastParser(output_root=Path("./outputs"))
result = parser.parse(Path("./document.pdf"), run_id="demo-python")

print(result.markdown)
print(result.artifacts["result_document"])
```

`ParseResult` 提供 `markdown`、`canonical`、`audit` 和 `artifacts`。Python API 默认使用随包提供的配置；若要读取检出目录的 `configs/`，构造时传入 `project_root=Path.cwd()`。多个任务并行执行时，请为每次调用分配独立的 `run_id`。

### HTTP 服务

```bash
uv sync --locked --extra service
uv run python -m pdffast.service
```

在另一个终端检查服务并上传 PDF：

```bash
curl -fsS http://127.0.0.1:8020/health
curl -fsS -F 'file=@./document.pdf;type=application/pdf' \
  http://127.0.0.1:8020/parse > response.json
```

`POST /parse` 返回 `schema_version`、`run_id`、`markdown`、`canonical` 和 `audit`。服务默认把结果写到 `outputs/service/<run_id>/result/`。`GET /health` 会解析并渲染内置小页面，正常时返回 200，渲染异常或探测超时时返回 503。服务配置、错误处理和容器入口见 [Python 与 HTTP 接入](docs/INTEGRATION_ZH.md)。

## 输出文件

每次解析的稳定结果位于 `<output_root>/<run_id>/result/`。

| 文件 | 用途 |
| --- | --- |
| `document.md` | 阅读、检索和下游处理 |
| `document.json` | Canonical 结构化文档，供代码读取 |
| `audit.json` | 文档结构、来源和渲染边界的核对结果 |
| `manifest.json` | 结果索引和输入文件身份 |

默认使用 `minimal` 模式；排查异常可以通过 Python API 使用 `output_mode="diagnostic"` 获取日志，开发和回归检查可以使用 `full` 查看更多中间产物。详见 [输出模式](docs/OUTPUT_MODES_ZH.md)。

## 配置解析工具

- **配置已有工具。** 在 [`configs/providers.json`](configs/providers.json) 中管理 Provider、模型路径和运行环境。若要使用自己的配置文件，CLI 通过 `--provider-config` 指定，Python 通过 `provider_config_path` 指定。候选链通过 `provider_chain_overrides` 设置。
- **准备运行环境。** 使用 `production.indra-triple.json` 时，主环境可用 `uv sync --locked --python 3.12 --extra runtime-rapidocr`。需要同时使用 PaddleOCR 时选用 `--extra runtime-main`。Docling、MinerU、Marker 和 Indra 使用独立 Worker 环境。各工具的模型资产需单独准备，运行 HTTP 服务时在同步命令中保留 `--extra service`。 [运行环境与模型](docs/PROVIDER_RUNTIME_ENVIRONMENTS.md)
- **接入新工具。** 实现 Adapter 和 Normalizer，在本地配置里注册插件，再把该 Provider 加入所需任务的候选链。 [插件接入](docs/PROVIDER_PLUGINS_ZH.md) · [配置目录](configs/README.md)

复杂扫描件的识别质量取决于输入和所选模型。Audit 验收文档结构与输出边界；文字、表格和公式的准确率可以用带标注的样本单独评测。 [Provider 评测](docs/PROVIDER_BENCHMARK_ZH.md)

## 开发与文档

```bash
uv sync --locked --extra dev --extra service
uv run pytest -q
```

默认测试覆盖核心解析、接口和产物契约。[历史迁移测试](tests/migration/README.md)使用仓库自带的虚构申请书和固定对照值，无需旧项目。运行 `.venv/bin/python -m pytest -q -m migration tests/migration` 即可检查。[真实数据回归](tests/regression/README.md)另行使用本机私有样本和归档。

| 目录 | 内容 |
| --- | --- |
| [`pdffast/`](pdffast/) | 解析核心、Provider、文档输出和 HTTP 适配 |
| [`configs/`](configs/) · [`runtimes/`](runtimes/) | Provider 配置、路由策略和隔离运行环境 |
| [`scripts/`](scripts/) · [`tools/`](tools/) | 命令行、维护脚本和离线评测 |
| [`docs/`](docs/) · [`tests/`](tests/) | 使用文档、契约、测试和回归用例 |

[快速上手](docs/QUICKSTART_ZH.md) · [架构](docs/ARCHITECTURE.md) · [解析流程](docs/PIPELINE.md) · [排查常见问题](docs/TROUBLESHOOTING_ZH.md) · [完整文档索引](docs/README.md)

## JudgeAI 集成

JudgeAI 通过 Embedded Execution V1 调用 PDFFast，部署时固定 PDFFast 提交和生产 Profile，并根据回执、Audit 和产物摘要核验结果。请求格式、部署预检、退出码及升级流程见 [JudgeAI Embedded 接入指南](docs/integration/JUDGEAI_EMBEDDED_EXECUTION_CONTRACT_V1.md)。
