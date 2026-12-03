# PDFFast 脚本

| 用途 | 入口 |
| --- | --- |
| 日常解析与 Embedded 调用 | [run_pipeline.py](run_pipeline.py) |
| Indra 安装与资产冻结 | [install_indra_runtime.sh](install_indra_runtime.sh)、[freeze_production_assets.py](freeze_production_assets.py) |
| 回归与发布验收 | [verify_indra_runtime.py](verify_indra_runtime.py)、[run_indra_triple_regression.py](run_indra_triple_regression.py)、[verify_production_governance.py](verify_production_governance.py) |
| 故障复现 | [verify_mineru_shutdown.py](verify_mineru_shutdown.py)、[verify_process_supervision.py](verify_process_supervision.py) |

安装前在 `INDRA_MODEL_REVISION` 指定已批准的模型提交 SHA。模型和运行时的准备流程见 [Provider Runtime 环境说明](../docs/PROVIDER_RUNTIME_ENVIRONMENTS.md)。

回归、治理验证及 Indra 的 PDF 冒烟测试都支持 `--timeout-seconds`。超时回收子进程组并保留日志。批量回归同时核对已发布的结果清单、审计结果、Provider 任务计划与执行记录。

普通解析入口在 stderr 报告失败。退出码 2 表示配置或验收错误，3 表示预检或执行失败，5 表示取消，124 表示超时。Embedded JSON 调用沿用其版本化退出码。
