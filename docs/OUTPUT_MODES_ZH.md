# 输出模式说明

PDFFast 的输出模式控制公开路径和诊断文件的保留范围。各模式共用同一套解析、质量判断和工具回退逻辑，业务结果都写入本次运行的 result/ 目录。

## 三种模式

| 模式 | 适用场景 | `result.artifacts` 公开内容 |
|---|---|---|
| `minimal` | 日常业务调用、批处理、服务接入 | `result/` 下的稳定结果，锁定解析另公开执行证据 |
| `diagnostic` | 联调、偶发失败定位、Provider 排查 | 稳定结果及运行日志 |
| `full` | 迁移回归、算法调试、完整证据审查 | 稳定结果、日志和内部产物路径 |

默认模式是 `minimal`。推荐业务系统只依赖以下稳定键：

```text
result_dir
result_document
result_markdown
result_audit
result_manifest
```

`diagnostic` 额外公开 `pipeline_log`。`full` 还会公开 `profile`、`quality_gate`、
`runtime_policy`、`production_manifest` 等内部路径；这些字段用于诊断，不属于长期业务契约。

锁定 Profile 发布 Execution Contract 时，三种模式都额外公开 `production_execution_manifest`、`selected_prediction_index`、`runtime_escalation_policy` 和 `selected_predictions_dir`。跨进程调用方使用 [Embedded 合同](contracts/embedded_execution_v1.md)中的 run-relative 路径和摘要来读取证据。

## 目录结构

```text
<output_root>/<run_id>/
  result/
    document.json              # Canonical 结构化结果
    document.md                # 面向阅读和下游 LLM 的 Markdown
    audit.json                 # 结构边界审计
    manifest.json              # 本次公开结果索引
  diagnostics/
    logs/
      pipeline.log             # 解析过程、工具标准输出和 Python 日志
  01_stage1/ ... 10_2_1/       # 过程数据和诊断文件
```

- 最小模式为每次运行单独保存补解析 PNG，完整成功后回收这些图片。失败或部分成功时，已生成的补解析图片保留用于排查。历史运行目录按原有策略保留。
- 页面证据在内存中传给后续阶段。`minimal` 跳过 `01_stage1/page_snapshot.jsonl` 的写入，`page_profile.json` 中的 `snapshot_file` 为 `null`。需要逐页回放原始证据时，使用 `diagnostic` 或 `full`。
- 快照未写入时，`07_stage7/evidence_manifest.json` 的 `inputs.stage1_snapshot` 同样为 `null`。最小模式对该清单和 `06_stage6/` 下的 `noise_candidates.json`、`reading_order.json`、`paragraphs.json` 使用紧凑 JSON。参与正式文档输入校验的 `normalized_text_flow.json` 保留原格式。
- 最小模式只在 result/ 写一份结构化文档、Markdown 和审计结果，跳过质量探针图片，以及表格、正文流、证据、质量判断和补解析计划的 Markdown 视图。跨页段落的诊断 JSON 也只在诊断和完整模式生成。最小模式的结构化文档使用紧凑 JSON，字段和内容与其他模式相同。
- 最小模式的逐任务 JSON 在 selected_canonical 保存一份选中结果。接受该结果的尝试保留工具、状态和诊断数据，复用这份内容。失败尝试仍保留自身的规范化结果。
- 最小模式的规范文档在 `fallback_overlays` 保存回退正文。原生记录通过 `fallback_task_ids` 引用对应任务。
- 诊断模式和完整模式保留详细的逐任务字段、补解析图片、探针裁图、诊断 Markdown 和结果快照。完整模式还会公开内部产物路径。

## 回放一次补识别尝试

在 `09_8_production_fallback/selected_predictions/<task_id>.json` 中查看 `attempts`。最小模式已采用的预测见 `selected_canonical`，其他已规范化的尝试见各自的 `canonical`。

新运行把每次尝试的输出分开存放，`chain_index` 从 0 开始。进入规范化阶段后，目录中会包含以下文件。

```text
09_8_production_fallback/provider_raw/<task_id>.attempt-<chain_index>/
  runtime_manifest.json
  task_result.json
  …                        # 引擎生成的原生文件，随引擎而异
```

回放时按预测的 `source_artifacts` 查找 `benchmark_manifest` 和 `task_result`，逐一核对相应的 SHA-256。旧运行可能共用根目录的 `runtime_manifest.json`。若该文件已被后续尝试覆盖，原摘要无法通过校验。新目录布局只适用于新运行，Embedded V1 的公开文件路径保持不变。

## 使用方式

```python
from pathlib import Path

from pdffast import PDFFastParser

parser = PDFFastParser(
    output_root=Path("./outputs"),
    output_mode="diagnostic",
)
result = parser.parse(Path("./document.pdf"), run_id="case_001")

print(result.artifacts["result_markdown"])
print(result.artifacts["pipeline_log"])
```

若要让解析过程的输出直接显示在当前终端，可设置 `capture_output=False`。业务运行不建议关闭
捕获，否则解析过程和第三方工具的输出可能干扰调用进程日志。

## 失败定位

解析失败会抛出 `ParseExecutionError`，其 `run_dir` 指向本次运行目录，`log_path` 指向
`diagnostics/logs/pipeline.log`。日志记录失败前已经产生的解析过程和工具输出；Python 异常链
仍通过 `raise ... from ...` 保留，调用方可使用标准异常日志记录 traceback。

日常生产建议使用 `minimal`；需要持续收集内部日志路径时使用 `diagnostic`；只有排查解析逻辑
或执行 reference-bound 回归时才使用 `full`。

## 旧 HTTP 任务的重复快照

历史维护工具只从指定的服务输出目录扫描 `api_<32 位小写十六进制>` 子目录。服务和解析流程均不会自动运行这个工具。先预览候选任务与重复字节数。

```bash
.venv/bin/python -m scripts.compact_service_artifacts outputs/service
```

默认保留最近修改的 5 个任务，只检查至少 30 天前发布的旧版 `minimal` 结果。可用 `--keep-latest` 和 `--older-than-days` 调整。目录含 `.keep` 或 `.lock` 时保留。脚本要求输入读取完成、公开路径与运行目录匹配、渲染和审计通过、执行成功且没有失败或终止保留任务。无法验证、含版本化回执、诊断模式和完整模式的任务均跳过。

只有添加 `--apply` 才会尝试写入。请在目录无其他写入者时使用。工具逐字节核对旧的规范文档、Markdown 和审计快照与 `result/` 的对应文件。它在同一目录中创建独立的写时复制副本，复核内容后原子替换旧快照，保留路径。公开文件、OCR 原始输出、选中结果、图片和证据清单保持原样。处理对象排除软链接、多重硬链接以及跨目录引用。

macOS 使用 `clonefile`，Linux 使用 `cp --reflink=always`。文件系统不支持时报告错误，保留原文件。`candidate_bytes` 反映内容相同的逻辑字节数。已经共享存储的文件仍可能计入，实际节省量需要从卷的空间变化判断。
