# PDFFast V3 Provider 量化与配置切换指南（第一版）

## 目的与边界

这次只做 **生产 Profile 的候选链配置化 + 独立 Provider Benchmark**。不改 Native / Quality Gate / Capability Routing / Canonical / Audit 的判断语义，也不清理历史 Stage 名字。

- Benchmark 可以独立测试多个 Provider，不限于以后生产保留的 2–4 个。
- Production 按配置文件只启用候选中的 2–4 个（正式数量需以评测决定）。**新任务**读到新配置；不提供运行中热更新。
- 完整路由必须写全，不能只关掉配置中的某个 Provider 却让它继续出现在未覆盖的硬编码链中。
- 已有的六个内置 Provider、冻结基准文件、默认运行行为在**未指定 profile**时保持原样。
- 仓库内不提交业务 PDF、人工标注、预测文本、模型权重或公开数据集原始文件。

## 1. 生产 Profile 切换

示例：`configs/profiles/examples/production.candidate.json`。这是 **未经 Benchmark 证明的示例组合**，不要当成最佳模型推荐。内容示意：

```json
{
  "schema_version": "1.0",
  "name": "production-candidate-NOT-benchmarked",
  "enabled_providers": ["rapidocr_ch_light", "mineru_local", "marker_local"],
  "chains": {
    "PAGE_DOCUMENT_OCR": ["rapidocr_ch_light", "mineru_local"],
    "PAGE_DOCUMENT_LAYOUT_PARSE": ["mineru_local", "marker_local"],
    "REGION_MULTIMODAL_PARSE": ["rapidocr_ch_light", "marker_local"],
    "INLINE_CONTEXT_PARSE": ["marker_local", "rapidocr_ch_light"]
  }
}
```

```bash
uv run python scripts/run_pipeline.py /private/input.pdf \
  --project-root . \
  --provider-profile configs/profiles/examples/production.candidate.json \
  --output-root /private/ab_runs
```

`PDFFastParser(provider_profile=Path("configs/profiles/examples/production.candidate.json"))` 也可直接使用。若生产配置本身另有 `provider_chain_overrides`，应只保留一种配置来源，避免冲突。

Profile 加载时检查四个 Capability Route 均有非空候选链、引用的 Provider 都在启用列表里、启用列表没有闲置模型。会复制配置并在本次解析中禁用其他 Provider；不会改写 `providers.json`。闭包检查和最终接受规则仍由原有执行器处理。

**注意：静态名单校验不等于每个模型真正满足 route 的能力合同。** 部署前还需独立 Preflight、结构通道检查及真实 PDF 回归。Profile 切换只对新任务生效。

## 2. 使用私有业务 PDF Pilot（推荐先做）

保留上一次私有 Pilot 包内的 `dataset/pilot_pages.jsonl`、`dataset/ground_truth.template.jsonl`；将原始 5 份 PDF 放在私有目录 `/private/pdfs`。制作 200 DPI 双格式视觉输入：

数据准备需要额外安装 PyMuPDF，长文本 CER 可选用 RapidFuzz 加速：`uv pip install pymupdf rapidfuzz`。这两个包仅服务 Benchmark；不要求所有生产 Provider 环境安装它们。

```bash
uv run python -m tools.provider_benchmark.prepare \
  --pages /private/pilot/dataset/pilot_pages.jsonl \
  --pdf-dir /private/pdfs \
  --out /private/provider_bench/inputs \
  --dpi 200
```

产生 `manifest.jsonl`、一张 PNG 和一个仅含光栅图片的单页 PDF。这里的 PDF 仅用于**视觉输入的 Provider 横向比较**，与原始矢量 PDF 的 Native-first 全链路测试是两件事。预览 JPG 不可当作正式 OCR 输入。

先预演任务分配并检查输入文件：

```bash
uv run python -m tools.provider_benchmark.run \
  --manifest /private/provider_bench/inputs/manifest.jsonl \
  --project-root . \
  --providers rapidocr_ch_light paddleocr_v5_mobile mineru_local marker_local docling_local paddleocr_vl_16 \
  --allow-unapproved --out /private/provider_bench/plan_001 --dry-run
```

确认模型环境已安装并就绪后，移除 `--dry-run`，将 `--out` 改为新的 `/private/provider_bench/run_001`。每次预演和评测使用各自的新目录。当前仓库配置中 MinerU/Marker `benchmark_enabled=false`，可以使用独立评测配置，或用 `--allow-unapproved` 在本轮评测中启用。

`predictions.jsonl` 按页保存状态、文本、推理耗时、失败原因和结构可用性。`run_manifest.json` 保存整轮状态与实际输入指纹。整轮没有成功预测时，命令退出码为 `1`。部分任务失败时，状态为 `PARTIAL`，已完成的预测仍可使用。默认在每页处理完成后清理调试文件。加 `--keep-artifacts` 时，原始文件和完整 Canonical 结果保存在 `raw/`。

### 质量评分

仅使用 **人工完成并审核** 的 Ground Truth，不用 PDF 原生文本冒充标准答案：

```bash
uv run python -m tools.provider_benchmark.evaluate \
  --truth /private/pilot/dataset/ground_truth.template.jsonl \
  --predictions /private/provider_bench/run_001/predictions.jsonl \
  --out /private/provider_bench/score_001.json
```

首版量化字段：执行成功率、缺失/失败数、推理耗时 P50/P95、已审核文字的 CER（忽略空白）、关键字段**字面值出现召回**。最后一项只能表示文本中是否含该值，不等于字段识别正确，更不等于金额归属正确。

对表格（TEDS/Cell F1）、公式（CDM）和版面（mAP）的正式分数，必须另行使用与标注格式相匹配的评测器。**未提供真实 GT 时，不输出伪造的准确率。**

## 3. 使用已有公开测试集抽样

### OmniDocBench：文档完整解析（优先研究用）

- 官方代码：[opendatalab/OmniDocBench](https://github.com/opendatalab/OmniDocBench)
- 数据：[Hugging Face opendatalab/OmniDocBench](https://huggingface.co/datasets/opendatalab/OmniDocBench)
- 目前包含约 1651 页，标注文本、表格、公式、阅读顺序及布局。按**固定数据集版本**抽取中文/研究报告/含表格页，不必一次下载整个模型评测资源。
- 官方明确：**研究用途，不得商业使用**。如果本次评测属于公司商业研发，先取得合规授权；不同镜像站的许可证标签不能取代官方内容版权声明。

取得并核验当地的 `OmniDocBench.json` 与 `images/` 后：

```bash
uv run python -m tools.provider_benchmark.prepare_omnidocbench \
  --annotations /private/OmniDocBench/OmniDocBench.json \
  --images-root /private/OmniDocBench/images \
  --out /private/provider_bench/omnidocbench_30 \
  --limit 30 --seed 42 --language simplified_chinese
```

官方该语言标签为 `simplified_chinese`（中英混合是 `en_ch_mixed`），不要写成 `chinese`。这个适配脚本只提取图像和写单页 PDF，保留官方标注文件原样；**暂未将 OmniDocBench 标注转成本项目的通用 GT**。高质量比较应使用官方评测器；其部分公式/CDM 指标还涉及额外系统依赖，若不允许 Docker，需要自行准备受支持的独立环境。可将本项目输出的每页 Markdown 与官方同名页映射后另行评估，不可混用结构分数。

### DocLayNet：页面布局

- 官方：[DS4SD/DocLayNet](https://github.com/DS4SD/DocLayNet)
- 约 80,863 页、11 类布局框，提供 COCO 标注；适合识别页面类别、标题/段落/表格/图片的布局位置。
- 它**不能直接代替中文整页文字 CER Ground Truth**。完整版数据很大（核心约 28 GiB），应先抽样或使用带过滤的数据集访问方法。官方许可证为 CDLA-Permissive-1.0，实际使用仍须核实协议与来源约束。
- 先拿本地已取得的 PNG 样本、COCO `test.json` 评估布局；**当前没有写 COCO mAP 评分适配器**。

### 中文专用 OCR

PaddleOCR 官方 [中文 OCR 数据集索引](https://www.paddleocr.ai/v3.6.0/datasets/datasets.html) 汇总 LSVT、RCTW 等，但这类数据偏街景文本，不是申报书整页版面。用于文字检测或识别单项能力验证，不能代替业务 PDF 样本；LSVT 测试集标注也未完全公开。

## 4. 最终选型原则

先按各 Capability Route 分组做 Provider 质量/耗时比较。保留一部分整份业务 PDF 作盲测，不要按同一 PDF 的不同页同时划入开发集和盲测集。

最后挑 2–4 个 Provider，要保证 OCR、复杂布局、局部图像及内联特殊内容的**真实表现**，而不是简单按平均 CER 选前四名。生产只安装入选 Provider 的运行环境；未入选模型留在 Benchmark 池，不随 JudgeAI 正式安装。

## 5. 当前验收状态

新增配置档与 Benchmark 脚本已经提交到 Draft PR。未在本机真实 Provider 模型环境跑通六模型推理、完整 pytest 或端到端 JudgeAI；**目前没有任何真实 Provider 排名**。公开数据集也未批量下载或提交到公开仓库。合并前应先用测试和本地模型环境验收。

## 6. 第七个候选 MiniCPM-OCR 与 Jev

首版 MiniCPM-OCR 1.0 已作为**可选本地插件**接入，不增加默认生产 Provider 个数。Jev 是独立 OCR 质量判别模型，不是第八个解析工具。详细安装、单页识别与 27 页量化实验命令参见 [MiniCPM-OCR Benchmark 使用指南](MINICPM_OCR_BENCHMARK_ZH.md)。

MiniCPM 插件当前使用官方 OpenAI 兼容 Chat Completions 的 `Text Recognition:`（单图识别），不是官方 SDK 完整文档版面解析模式。不同模式的分数要分开报告。


## 7. 七模型同页横向对照（27 × 7，离线输出）

原有 `evaluate.py` 只做 Provider 汇总，不方便逐页核验。新增 `tools/provider_benchmark/report.py`，按同一个 `page_id` 对齐所有已完成的预测。不会重新运行模型。

在 `pdffast-provider-benchmark` 根目录执行：

```bash
cd /Users/admin/Workspace/pdffast-provider-benchmark
deactivate 2>/dev/null || true

uv run --frozen python -m tools.provider_benchmark.report \
  --manifest /Users/admin/Downloads/pdffast_benchmark_27_ready/manifest.jsonl \
  --predictions \
    outputs/provider_benchmark/ocr_27_v1/predictions.jsonl \
    outputs/provider_benchmark/minicpm_27_v1/predictions.jsonl \
    outputs/provider_benchmark/other3_27_v1/predictions.jsonl \
    outputs/provider_benchmark/paddleocr_vl_27_v1/predictions.jsonl \
  --out outputs/provider_benchmark/compare_7providers_v1

open outputs/provider_benchmark/compare_7providers_v1/page_compare.html
```

输出目录：

| 文件 | 用途 |
|---|---|
| `page_compare.html` | 浏览器离线查看 27 页：原始页面 PNG、同页七模型完整识别文本、状态、耗时、字符数、结构通道、告警及 Canonical 链接 |
| `page_matrix.csv` | 27 行的同页七模型横向对齐矩阵，便于 Excel 筛选耗时和字符数 |
| `page_provider_details.csv` | 189 行的每页每模型细表：状态、耗时、长度、通道、文本预览、告警、Canonical 路径 |
| `overview.md` | 七模型整体表现、同页 27 行简表 |
| `report_manifest.json` | 数据集指纹、预测文件来源、环境信息及统计 |

报告会核对数据集清单和实际 PNG、PDF 的指纹，并拒绝重复预测。旧运行仅能核对已有的指纹。缺失预测标记为 `MISSING`，成功但空输出标记为 `EMPTY_TEXT`。CSV 对可能执行为公式的文本做防护，HTML 转义原始 OCR 文本。

注意：Markdown/CSV 中没有 CER 或准确率；Canonical 的 `AVAILABLE` 只代表模型提供了该通道，并不能证明表格、公式或阅读顺序正确。所有 OCR 原文属于私有业务数据，报告仅在本机保存，**不要提交 GitHub**。HTML 使用本地图片文件相对路径，因此需要保留 `assets/` 目录。


## 8. 六模型同页 A/B 差异与百分比报告

不重新执行 OCR。沿用已完成的 27 页、六个 Provider 原始预测。明确排除 paddleocr_vl_16，仅从新生成的报告中移除这个候选，不删除七模型基线数据。

先更新 Worktree，再运行针对性单测和报告：

~~~bash
cd /Users/admin/Workspace/pdffast-provider-benchmark
deactivate 2>/dev/null || true
git pull --ff-only
uv run --frozen pytest -q \
  tests/unit/test_provider_benchmark_report.py \
  tests/unit/test_provider_benchmark_comparison_metrics.py \
  tests/unit/test_provider_benchmark_metrics.py

uv run --frozen python -m tools.provider_benchmark.report \
  --manifest /Users/admin/Downloads/pdffast_benchmark_27_ready/manifest.jsonl \
  --predictions \
    outputs/provider_benchmark/ocr_27_v1/predictions.jsonl \
    outputs/provider_benchmark/minicpm_27_v1/predictions.jsonl \
    outputs/provider_benchmark/other3_27_v1/predictions.jsonl \
    outputs/provider_benchmark/paddleocr_vl_27_v1/predictions.jsonl \
  --exclude paddleocr_vl_16 \
  --truth /Users/admin/Downloads/pdffast_benchmark_27_ready/ground_truth.template.jsonl \
  --out outputs/provider_benchmark/compare_6providers_v2

open outputs/provider_benchmark/compare_6providers_v2/page_compare.html
~~~

报告目录：

- page_compare.html：离线浏览器展示原图和各模型全文；选择同一页任意 A / B Provider，自动标记不同的文字片段，统计百分比、字数差与耗时差。
- page_matrix.csv：27 行 × 6 模型的横向对照表，追加有审批 Ground Truth 时的 CER%、字段召回%、GT 三字片段召回%。
- page_provider_details.csv：162 行；每页每个 Provider 状态、字符数、结构通道、异常、GT 状态及可评分字段。
- pairwise_pages.csv：27 × C(6,2) = 405 行，逐页逐组合的字符重合%、三字片段重合%、A 被 B 词面覆盖%、B 被 A 词面覆盖%、耗时差和字符数量差。
- pairwise_summary.csv：C(6,2) = 15 行，对每组组合进行跨页平均重合度与方向性覆盖汇总。
- overview.md：完整表格，按页横向对比各模型耗时/字符数、模型间重合百分比和有 GT 时的质量指标。
- report_manifest.json：数据集校验指纹、预测来源、模型名单、被排除模型名单和汇总指标。

指标解释（百分比不要混用）：

1. 字符重合百分比：去空白后字符多重集 Dice 系数，忽略字符顺序，对称，仅用于比较两个输出有多像。
2. 三字片段重合百分比：去空白后的连续三字符片段多重集 Dice 系数，反映局部文字顺序，但不会验证全页阅读顺序。
3. A 片段在 B 中的覆盖百分比：A 的三字片段在 B 中出现的比例（方向性）；B 在 A 中同理。这些是文字片段召回代理，不等于文档事实完整率。
4. CER 字符错误率：仅人工审核页面 label_status 为 approved 或 reviewed，且 text_gt 非空时才计算，编辑距离 / GT 字符长度 × 100%。数值越低越好，可以超过 100%。
5. 关键字段字面召回：人工 GT 中列出的字段值在预测全文中是否出现，不能证明字段键值关联是否正确。
6. GT 三字片段召回率：仅已审核 GT 的词面局部覆盖代理；不能替代正文语义、表格结构或公式的人工/专业指标。
7. 差异高亮：先按语句和换行片段对齐，再细化不同区域的共同首尾字符；排版差异也可能被高亮，不能认为所有颜色都代表 OCR 错误。

目前 ground_truth.template.jsonl 尚未获得人工审核标注，所以 CER、字段召回及 GT 内容覆盖应为空或显示“未评分”，而模型间的相似度和方向性覆盖可立即计算。不能使用任何模型输出冒充 Ground Truth。报告包含业务原文，严格留在本机，不要提交 GitHub。
