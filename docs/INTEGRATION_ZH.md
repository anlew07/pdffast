# Python 与 HTTP 接入

## 选择入口

| 场景 | 入口 | 返回值 |
| --- | --- | --- |
| 普通本地 Python | `PDFFastParser.parse(pdf_path, run_id=...)` | `ParseResult` |
| 独立 HTTP 服务 | `python -m pdffast.service` 后调用 `POST /parse`，multipart 字段为 `file` | HTTP Schema `1.0`，含 `run_id`、`markdown`、`canonical` 和 `audit` |

命令行的首次运行步骤见 [快速上手](QUICKSTART_ZH.md)。

## Python API

```python
from pathlib import Path
from uuid import uuid4

from pdffast import PDFFastParser, ParseResult


class PdfParsingTool:
    def __init__(self, project_root: Path, output_root: Path) -> None:
        self._parser = PDFFastParser(
            project_root=project_root,
            output_root=output_root,
            output_mode="minimal",
        )

    def parse(self, pdf_path: Path, business_id: str) -> ParseResult:
        run_id = uuid4().hex
        return self._parser.parse(
            pdf_path,
            run_id=run_id,
            case_id=business_id,
        )
```

外部系统可以保存 `run_id`、`result.artifacts["result_manifest"]` 与业务状态。下游读取文档内容时，使用 `result.canonical` 或 `result.markdown`。

### 错误处理

```python
import logging
from pathlib import Path

from pdffast import ParseExecutionError, PDFFastError, PDFFastParser

logger = logging.getLogger(__name__)
parser = PDFFastParser(output_mode="diagnostic")

try:
    result = parser.parse(Path("./document.pdf"), run_id="job_001")
except ParseExecutionError as exc:
    logger.exception(
        "PDF 解析失败：run_dir=%s log_path=%s",
        exc.run_dir,
        exc.log_path,
    )
except PDFFastError:
    logger.exception("PDFFast 配置或运行错误")
```

程序可以根据 `ConfigurationError`、`ProviderUnavailableError`、`ParseExecutionError` 或它们的父类 `PDFFastError` 处理不同失败。需要调整单次解析预算时，设置 `PDFFastParser(max_wall_seconds=...)`。默认预算为 1800 秒，从解析入口开始计算；已经进入的单次原生调用在返回后才能检查预算。

### 并发与生命周期

- 每个调用必须使用独立 `run_id`，避免输出相互覆盖；
- 输入文件在执行完成前保持可读且内容不变；
- Indra、MinerU、Marker、Docling 使用 checkout 下的隔离 Worker；
- Executor 负责关闭其创建的 Provider；
- 模型可使用用户级缓存，解释器由当前项目的 Provider 配置解析。

## HTTP 服务

从 PDFFast 源码根目录安装服务依赖并启动：

```bash
uv sync --locked --extra service
uv run python -m pdffast.service
```

| 环境变量 | 默认值 |
| --- | --- |
| `PDFFAST_HOST` | `127.0.0.1` |
| `PDFFAST_PORT` | `8020` |
| `PDFFAST_PROJECT_ROOT` | 进程当前目录 |
| `PDFFAST_OUTPUT_ROOT` | 项目根目录下的 `outputs/service` |
| `PDFFAST_PROVIDER_PROFILE` | 未设置时沿用原服务配置。相对路径以项目根目录为准 |
| `PDFFAST_MAX_CONCURRENT_PARSES` | 每进程 2 个解析任务，最小为 1 |
| `PDFFAST_MAX_QUEUED_PARSES` | 每进程 8 个等待名额，设为 0 时忙则立即拒绝 |
| `PDFFAST_QUEUE_TIMEOUT_SECONDS` | 最长等待 30 秒，必须是有限正数 |

```bash
curl -fsS http://127.0.0.1:8020/health
curl -fsS -F 'file=@./document.pdf;type=application/pdf' \
  http://127.0.0.1:8020/parse
```

每个服务进程同一时刻只允许一次 PDFium 渲染。整页、区域和健康检查共用这把锁。并发请求仍可同时进行文本提取、OCR 和结果处理。Python 和 Embedded V1 也使用同一套渲染保护，独立进程之间互不等待。

`GET /health` 在当前进程内解析一页内置 PDF，渲染为 16 × 16 像素并核对黑白两个采样点。它不占解析队列名额，不读取用户文件、不写结果，也不加载或验证 OCR 模型。

- 探测通过时返回 HTTP 200 和 `{"status":"UP"}`。
- 解析或渲染异常、像素不符，或等待超过 2 秒时返回 HTTP 503 和 `{"status":"DOWN"}`。等待时间包含等候渲染锁的时间，长时间占用也可能导致短暂的 503。
- 并发健康请求共用正在执行的探测。超时后不会强行中断原生调用。探测结束后，下次检查会重新渲染。部署时建议结合连续探测结果和实际解析失败率判断服务状态。

`POST /parse` 使用 multipart 字段 `file`，服务将上传内容保存为临时文件并调用解析核心。响应 `schema_version` 当前为 `"1.0"`。`run_id` 由服务分配，稳定结果写在 `<PDFFAST_OUTPUT_ROOT>/<run_id>/result/`。

文件为空或文件名缺少 PDF 后缀时返回 HTTP 400。Core 解析失败通常返回 HTTP 500，运行预算用尽返回 HTTP 504。这两类 Core 错误的响应 `detail.error` 包含 `code` 和 `stage`。

解析名额按请求到达解析接口的顺序分配。排队已满、等待超时或服务正在关闭时，接口返回 HTTP 503 和 `Retry-After: 1`，客户端可退避重试。排队期间不启动解析线程和模型。请求取消后，运行名额保留到后台解析任务完成清理。排队时间与解析执行预算分别计时。

这些限制只作用于 HTTP 的解析阶段。上传内容在排队前已由框架接收，上传体积上限可在入口代理设置。多个服务进程或多个副本各有自己的名额。Python、CLI 和 Embedded V1 直启不经过这条队列。

### Docker 部署

[默认 Compose](../compose.yaml) 使用 [Dockerfile](../Dockerfile) 的 `full` 目标，保留原先的主环境、MinerU、Marker 和 Docling。HTTP 端口为 `8010`，结果写入 `pdffast_outputs` 卷。两种镜像都通过 `python -m pdffast.service` 启动，停止宽限期为 70 秒。

[轻量配置](../compose.lean.yaml) 使用 `lean` 目标，锁定 `production.indra-triple.json`。主环境安装服务和 RapidOCR，Indra 1.1.2 与 MinerU 各用独立解释器。它跳过 PaddleOCR、Marker 和 Docling。构建时仍需获取软件依赖，运行时离线使用已有模型。

先按 [Provider 运行环境](PROVIDER_RUNTIME_ENVIRONMENTS.md) 准备并冻结可信模型。轻量配置从宿主机只读挂载以下内容。

- `runtimes/indra/install_manifest.json` 和 `runtimes/indra/models/indra-ocr/`
- `runtimes/mineru/model_assets_manifest.json` 和 `$HOME/mineru.json`
- `$HOME/.cache/huggingface/hub/models--opendatalab--PDF-Extract-Kit-1.0/`，保留快照和对应的 `blobs`

```bash
docker compose -f compose.yaml -f compose.lean.yaml config --quiet
docker compose -f compose.yaml -f compose.lean.yaml up --build
```

轻量版每次启动时在容器内转换模型路径，核对已冻结的版本和文件摘要，按当前挂载生成文件身份清单。三引擎依赖预检通过后才开始监听。模型或清单不匹配时启动失败。回到默认构建可用 `docker compose -f compose.yaml up --build`。

## 输出契约

稳定文件契约位于 `<output_root>/<run_id>/result/`。推荐向下游传递 `document.json` 或
`document.md`；`audit.json` 用于判断结构边界是否满足要求；`manifest.json` 用于定位本次结果。

若业务需要集中采集诊断日志，使用 `output_mode="diagnostic"` 并读取
`result.artifacts["pipeline_log"]`。 [输出模式](OUTPUT_MODES_ZH.md)

## 嵌入式调用

如果调用方需要固定 Profile、逐次核对输入摘要并消费版本化回执，可使用 `PDFFastParser.parse_request(pdf_path, request)` 或 Embedded CLI。 [Embedded Execution V1](contracts/embedded_execution_v1.md) · [JudgeAI 接入指南](integration/JUDGEAI_EMBEDDED_EXECUTION_CONTRACT_V1.md) · [macOS 直启协议](contracts/direct_execution_v1.md)
