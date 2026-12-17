"""Indra OCR 的隔离常驻运行时适配器，处理 V3 的回退单元。

质量判定和回退计划确定需要 OCR 的栅格裁剪区域。
适配器只识别所分配任务的区域，不重新判定 PDF。
每个常驻 Worker 按需加载模型一次，并在多个回退任务之间复用。
"""
from __future__ import annotations

import os
import sys
from typing import Any

from ._worker_programs import WORKER_PROGRAM_DIRECTORY
from ..runtime.workers import IsolatedWorkerProvider, WorkerProtocol

WORKER_PROGRAM = WORKER_PROGRAM_DIRECTORY / "indra.py"
WORKER_CODE = WORKER_PROGRAM.read_text(encoding="utf-8")


class IndraProvider(IsolatedWorkerProvider):
    """使用 runtimes/indra/.venv，避免加载 PDFFast 或 JudgeAI 的 Python 环境。"""

    default_python = "runtimes/indra/.venv/bin/python"
    result_path_key = "markdown_path"
    worker_program = WORKER_PROGRAM
    checks_dependencies_before_ready = True
    dependency_probe_code = (
        "import indra_ocr; print('indra-ocr=' + indra_ocr.__version__)"
    )

    def _default_worker_factory(self, config: dict[str, Any]) -> WorkerProtocol:
        # macOS 在进程启动时读取此选项。只调整 Indra 的分配器，保留部署方设置。
        if sys.platform == "darwin":
            inherited = config.get("runtime_environment")
            if inherited is None:
                inherited = os.environ
            if "MallocSpaceEfficient" not in inherited:
                env = {"MallocSpaceEfficient": "1", **(config.get("env") or {})}
                config = {**config, "env": env}
        return super()._default_worker_factory(config)

    def build_command(self, task):
        from pathlib import Path
        command = super().build_command(task)
        model_dir = Path(str(self.config.get("model_dir") or "runtimes/indra/models/indra-ocr"))
        if not model_dir.is_absolute():
            model_dir = Path(__file__).resolve().parents[3] / model_dir
        command.update({
            "task_id": task.task_id,
            "model_dir": str(model_dir),
            "threads": int(self.config.get("threads", 4)),
            "math": bool(self.config.get("math", False)),
            "furniture": bool(self.config.get("furniture", True)),
        })
        return command
