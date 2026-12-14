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

```bash
curl -fsS http://127.0.0.1:8020/health
curl -fsS -F 'file=@./document.pdf;type=application/pdf' \
  http://127.0.0.1:8020/parse
```

`GET /health` 返回 `{"status":"UP"}`，表示服务可访问。解析请求使用 multipart 字段 `file`，服务将上传内容保存为临时文件并调用解析核心。响应 `schema_version` 当前为 `"1.0"`。`run_id` 由服务分配，稳定结果写在 `<PDFFAST_OUTPUT_ROOT>/<run_id>/result/`。

文件为空或文件名缺少 PDF 后缀时返回 HTTP 400。Core 解析失败通常返回 HTTP 500，运行预算用尽返回 HTTP 504。这两类 Core 错误的响应 `detail.error` 包含 `code` 和 `stage`。

仓库也提供 [Dockerfile](../Dockerfile) 和 [Compose 配置](../compose.yaml)。Compose 的 HTTP 端口为 `8010`，结果挂载到 `pdffast_outputs` 卷。模型缓存需按 [Provider 运行环境](PROVIDER_RUNTIME_ENVIRONMENTS.md) 准备。

## 输出契约

稳定文件契约位于 `<output_root>/<run_id>/result/`。推荐向下游传递 `document.json` 或
`document.md`；`audit.json` 用于判断结构边界是否满足要求；`manifest.json` 用于定位本次结果。

若业务需要集中采集诊断日志，使用 `output_mode="diagnostic"` 并读取
`result.artifacts["pipeline_log"]`。 [输出模式](OUTPUT_MODES_ZH.md)

## 嵌入式调用

如果调用方需要固定 Profile、逐次核对输入摘要并消费版本化回执，可使用 `PDFFastParser.parse_request(pdf_path, request)` 或 Embedded CLI。 [Embedded Execution V1](contracts/embedded_execution_v1.md) · [JudgeAI 接入指南](integration/JUDGEAI_EMBEDDED_EXECUTION_CONTRACT_V1.md) · [macOS 直启协议](contracts/direct_execution_v1.md)
