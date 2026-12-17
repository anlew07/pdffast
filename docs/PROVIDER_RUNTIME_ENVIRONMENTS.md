# PDFFast V3 Provider Runtime 环境

本文是当前 V3 Provider Runtime 的操作说明。配置源为：

- `configs/providers.json`：Provider 身份、解释器、模型资产和环境变量；
- `pyproject.toml` / `uv.lock`：主环境依赖；
- `runtimes/<provider>/pyproject.toml` / `uv.lock`：隔离 Worker 依赖；
- `scripts/install_indra_runtime.sh`：Indra 独立运行时与模型安装；
- `scripts/freeze_production_assets.py`：Indra / MinerU 本地模型资产身份冻结。

不要从历史报告复制绝对路径、旧 checkout 路径或旧虚拟环境路径。运行时解释器必须由当前
checkout 根目录和 Provider 配置解析。

## 1. Runtime 拓扑

| Provider | 执行边界 | Python 环境 |
|---|---|---|
| RapidOCR | 常驻独立 Worker | 与 Core 相同的主环境 `.venv` |
| PaddleOCR 文本 | 主进程 | 仓库主环境 `.venv` |
| PaddleOCR-VL | 主进程 | 仓库主环境 `.venv` |
| Docling | 独立 Worker | `runtimes/docling/.venv` |
| MinerU | 独立 Worker | `runtimes/mineru/.venv` |
| Marker | 独立 Worker / 子进程组 | `runtimes/marker/.venv` |
| Indra | 独立 Worker | `runtimes/indra/.venv` |

配置中的解释器路径以项目根目录为基准。独立 Worker 脚本随 Python 包发布。Worker 的标准输出承载 JSONL 协议，标准错误的有界尾部按 Provider 记录。

macOS 上，Indra Worker 默认使用 `MallocSpaceEfficient=1`，减少推理之间保留的大块空闲内存。若部署环境或 Worker 配置已指定该变量，则沿用显式值。Indra 的设置只对该子进程生效。主进程和 RapidOCR 沿用各自的环境，MinerU 按下述规则独立设置。

macOS 上，MinerU 的 `pipeline` Worker 在自动选择设备或显式使用 MPS 时，默认设置 `PYTORCH_MPS_LOW_WATERMARK_RATIO=0.01`，让 MPS 尽早回收空闲缓冲。该值是[内存分配器的软水位](https://docs.pytorch.org/docs/2.14/mps_environment_variables.html)，实际占用可以超过这个值。同一子进程默认使用 `MallocSpaceEfficient=1`，减少 macOS 分配器保留的空闲内存。硬上限、设备选择、批次大小和并发数保持原样。

若启动环境已指定 MPS 高水位或低水位，则 MinerU 沿用部署配置，以上两个默认值都不注入。显式指定 `MallocSpaceEfficient` 时保留该值，MPS 水位仍按原有规则处理。macOS 记录的内存占用（footprint）和常驻内存（RSS）可能向不同方向变化。按 RSS 设置资源限额时，应在目标机器上复测并发峰值。

主进程沿用 pdfplumber 的坐标投影，跳过绘图标注副本，保存任务图后立即关闭像素缓冲。macOS 上，在释放整页缓存、完成单次裁剪或保存整页图后，主进程还会提示系统回收进程内的空闲内存。其他系统及缺少该接口的环境使用默认内存管理。以上 macOS 优化均不需要额外依赖。

## 2. 安装 Python 环境

开发和 HTTP 服务：

```bash
uv sync --locked --extra dev --extra service
```

使用 `configs/profiles/production.indra-triple.json` 直启时，主环境只需承担 RapidOCR。新建该环境可用

```bash
uv sync --locked --python 3.12 --extra runtime-rapidocr
```

这个选项包含 RapidOCR 和 ONNX Runtime。Indra 与 MinerU 仍需分别准备隔离环境和模型资产，RapidOCR 的模型也需通过下方的预检。依赖选项不会改变候选链或自动启用 Profile。

主环境同时使用 RapidOCR 和 PaddleOCR 时，沿用原有组合

```bash
uv sync --locked --extra dev --extra service --extra runtime-main
```

后续同步同一个 `.venv` 时保留所需的 OCR 选项，开发和 HTTP 服务分别追加 `--extra dev` 和 `--extra service`。精确同步会移除未选中的依赖。
需要同时运行数据准备测试时，按[评测指南](PROVIDER_BENCHMARK_ZH.md)补装 PyMuPDF。
已有环境可以用以下命令增量补齐依赖，并检查各 Provider 的实际可用状态。

```bash
uv sync --locked --inexact --extra dev --extra service --extra runtime-main
uv pip install --python .venv/bin/python pymupdf
uv pip check --python .venv/bin/python
.venv/bin/python -m pytest -q -m provider
```

查看测试摘要中的 `SKIPPED` 原因。依赖预检通过后，还需要用真实 PDF 验证模型推理和结果产物。

隔离 Worker：

```bash
uv sync --project runtimes/docling
uv sync --project runtimes/mineru
uv sync --project runtimes/marker
```

Indra：

```bash
INDRA_MODEL_REVISION="填入已批准的40位模型提交SHA" bash scripts/install_indra_runtime.sh
```

主环境和隔离 Worker 的 `uv sync` 安装 Python 依赖。Indra 安装脚本还会获取配置的模型 revision；离线目标机应预先准备批准的资产。安装后仍需冻结资产、预检和运行验收。

## 3. 模型资产与缓存

模型文件和第三方缓存不提交到 Git。Provider 配置使用 `${HOME}` 等变量引用用户级缓存，
并通过 `required_artifacts`、`required_artifact_trees`、`required_artifact_manifests`
验证实际运行所需文件。

Indra 和 MinerU 还声明 `model_asset_manifest`。在批准的模型版本安装完成后，使用：

```bash
.venv/bin/python -B scripts/freeze_production_assets.py --root "$PWD"
```

脚本只读取本地模型和配置，不下载、不修改模型文件；它为 Indra / MinerU 生成 SHA-256
及文件身份清单。Git 会忽略 `runtimes/indra/model_assets_manifest.json` 和
`runtimes/mineru/model_assets_manifest.json`，因为它们包含本机文件身份。
换机器、替换模型或重建运行时后，在目标 checkout 重新冻结。

发布前应使用正式 Profile 做完整预检，确认 Profile、Provider 配置、模型资产清单、解释器
和运行环境身份一致。预检失败必须阻止正式解析。JudgeAI 的调用与校验流程见 [Embedded 接入合同](integration/JUDGEAI_EMBEDDED_EXECUTION_CONTRACT_V1.md)。

```bash
.venv/bin/python -m pdffast.preflight \
  --project-root "$PWD" \
  --provider-profile "$PWD/configs/profiles/production.indra-triple.json" \
  --json
```

常规预检验证身份与资产状态。正式发布验收使用 `--verify-assets` 重算冻结模型的摘要；`--probe` 额外调用 Provider 的依赖探测。真实推理验收另用代表性 PDF。

解析首次调用 Indra 或 MinerU 时，由各自的 Worker 导入依赖并返回 `READY`，该进程在本次运行内复用。导入同时受预检、启动和整次解析的时限约束。收到 `READY` 后，推理使用剩余的解析预算和单次预测时限。独立部署预检和 RapidOCR 仍按原流程检查。继承这两个适配器的插件默认单独预检，避免漏掉插件新增的依赖。

同一份文档按引擎分组执行。每组结束后，执行器会检查所有未完成任务的剩余候选。只要还有任务可能使用某个引擎，就保留已启动的 Worker 供后续轮次复用。确定不再需要时，在下一组启动前回收。普通清理错误在本轮结束时上报，不会发布成功结果。明确取消或中断时，立即停止派发新任务，并清理其余已启动的进程。

## 4. Marker Worker HOME 隔离

Marker 的 Worker HOME 使用独立 nonce 目录：

```text
${HOME}/Library/Caches/pdffast/marker-workers/${PDFFAST_WORKER_ID}
```

该目录只隔离 Worker 自身 HOME、server sentinel 和临时运行状态；Surya 模型、Hugging Face
缓存和 Datalab 模型仍通过配置中的显式路径共享。不要把 Worker HOME 与模型缓存目录混为一谈。

Worker 的进程组与 sentinel 所有权由 Process Supervision 管理。不要手动删除运行中的 Worker
目录或 sentinel，也不要用宽泛的进程名匹配终止其他 Worker。

## 5. 离线与预检原则

- Provider 解释器必须来自当前 V3 checkout；
- Worker 环境由各自 lock 文件管理；
- 模型路径必须指向已批准的本地缓存或固定 revision；
- 缺失资产必须在 Provider 初始化前报告；
- 离线配置必须阻止意外下载型 fallback；
- 预检、生产解析和身份记录必须使用同一配置快照；
- 不允许通过旧 checkout、旧虚拟环境或历史输出目录补齐当前运行依赖。

真实模型推理、并发资源边界、进程回收和 OCR 内容准确率需要在目标部署环境单独验收。
单元测试、Provider SUCCESS 和 Audit PASS 均不能代替真实 PDF 内容核验。

## 6. 解析时限

Core 开始处理 PDF 时计算一次截止时间。默认预算为 1,800 秒，可通过 `ParserConfig(max_wall_seconds=...)` 或 CLI 的 `--max-wall-seconds` 设置。Worker 以剩余预算限制等待时间，执行器在耗尽后停止派发并返回失败。预算内正常耗尽候选链时，继续按任务策略处理。

JudgeAI 的外层进程监管继续提供硬超时和进程组清理。进程内的原生库计算或不支持截止时间的自定义调用，需要外层监管才能强制结束。部署预检有自己的运行边界。

## 7. 当前配置如何变更

新增或替换 Provider Runtime 时，先审阅对应 `pyproject.toml`、`uv.lock`、Adapter、
Normalizer、Registry、Preflight 和模型资产合同。变更配置后必须重新计算配置身份并执行
治理测试；不要只修改文档中的版本号，也不要把历史安装报告当作当前环境证据。
