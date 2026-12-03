# PDFFast 快速上手

## 1. 准备环境

安装 Python 3.12+ 和 `uv`。从 PDFFast 源码根目录执行：

```bash
uv sync --locked
```

把一份文本可选中的本地 PDF 放在当前目录，命名为 `document.pdf`。这种 PDF 适合先确认基本链路。扫描件和需要模型恢复的页面见下面的 Provider 配置说明。

## 2. 解析一份 PDF

```bash
uv run python -m scripts.run_pipeline ./document.pdf \
  --output-root ./outputs \
  --run-id demo-cli
```

成功时，终端显示 `Status: PASS` 以及产物路径。省略 `--run-id` 时，CLI 会自动生成标识。

```text
outputs/demo-cli/result/
  document.md       Markdown 正文
  document.json     结构化文档
  audit.json        结构、来源与渲染检查
  manifest.json     本次结果索引及输入身份
```

## 3. 在 Python 中读取结果

```python
from pathlib import Path

from pdffast import PDFFastParser

parser = PDFFastParser(output_root=Path("./outputs"))
result = parser.parse(Path("./document.pdf"), run_id="demo-python")

markdown = result.markdown
document = result.canonical
audit = result.audit
result_dir = result.artifacts["result_dir"]
```

默认使用包内配置。要使用当前源码目录的 `configs/`，从该目录运行并传入 `project_root=Path.cwd()`。每个并行任务使用自己的 `run_id`。

## 4. 配置工具或选择其他入口

- 扫描件和复杂版面需要补解析时，按 [Provider 运行环境](PROVIDER_RUNTIME_ENVIRONMENTS.md) 安装所需依赖与模型，再参照 [配置说明](../configs/README.md) 配置候选工具。
- 自定义配置文件使用 CLI 的 `--provider-config` 或 Python 的 `provider_config_path`。需要增加解析引擎时，见 [Provider 插件接入](PROVIDER_PLUGINS_ZH.md)。
- 启动独立 HTTP 服务，见 [Python 与 HTTP 接入](INTEGRATION_ZH.md)。需要诊断日志时，见 [输出模式](OUTPUT_MODES_ZH.md) 和 [常见问题排查](TROUBLESHOOTING_ZH.md)。
