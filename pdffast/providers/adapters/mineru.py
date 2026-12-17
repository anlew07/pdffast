from __future__ import annotations

import base64
import hashlib
import os
import sys
import tempfile
from collections import ChainMap
from pathlib import Path
from typing import Any

from ..base import ProviderTask
from ._worker_programs import WORKER_PROGRAM_DIRECTORY
from .mineru_capture import CAPTURE_CODE
from .worker_logging import MINERU_LOGGING_CODE
from ..runtime.workers import IsolatedWorkerProvider, WorkerProtocol

WORKER_PROGRAM = WORKER_PROGRAM_DIRECTORY / "mineru.py"
WORKER_CODE = MINERU_LOGGING_CODE + CAPTURE_CODE + WORKER_PROGRAM.read_text(encoding="utf-8")


class MinerUProvider(IsolatedWorkerProvider):
    default_python = ".venv-mineru/bin/python"
    result_path_key = "markdown_path"
    worker_program = WORKER_PROGRAM
    checks_dependencies_before_ready = True
    dependency_probe_code = "import torch; import torchvision; from mineru.cli.common import do_parse, read_fn; from mineru.backend.pipeline.pipeline_analyze import doc_analyze_streaming; print('mineru=ok')"

    def __init__(self, name: str, config: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(name, config, **kwargs)
        self._tools_config_temp: tempfile.TemporaryDirectory[str] | None = None

    def _default_worker_factory(self, config: dict[str, Any]) -> WorkerProtocol:
        environment = dict(config.get("env") or {})
        if config.get("locked_runtime") is True:
            encoded = config.get("_pdffast_mineru_tools_config_b64")
            expected = config.get("_pdffast_mineru_tools_config_sha256")
            if not isinstance(encoded, str) or not isinstance(expected, str):
                raise ValueError("locked MinerU requires the preflight tools-config snapshot")
            payload = base64.b64decode(encoded, validate=True)
            if hashlib.sha256(payload).hexdigest() != expected:
                raise ValueError("locked MinerU tools-config snapshot digest mismatch")
            self._tools_config_temp = tempfile.TemporaryDirectory(prefix="pdffast-mineru-config-")
            snapshot_path = Path(self._tools_config_temp.name) / "mineru.json"
            snapshot_path.write_bytes(payload)
            snapshot_path.chmod(0o400)
            environment["MINERU_TOOLS_CONFIG_JSON"] = str(snapshot_path)
        if sys.platform == "darwin":
            # 在隔离解释器导入 ONNX Runtime 前设置。
            environment["ORT_DISABLE_TELEMETRY"] = "1"
            inherited = config.get("runtime_environment")
            settings = ChainMap(environment, os.environ if inherited is None else inherited)
            # 首次加载后尽早回收 MPS 空闲缓冲。只设软水位，保留部署方的水位组合。
            if (
                (config.get("backend") or "pipeline") == "pipeline"
                and settings.get("MINERU_DEVICE_MODE", "mps") == "mps"
                and "PYTORCH_MPS_LOW_WATERMARK_RATIO" not in settings
                and "PYTORCH_MPS_HIGH_WATERMARK_RATIO" not in settings
            ):
                environment["PYTORCH_MPS_LOW_WATERMARK_RATIO"] = "0.01"
                # MPS 水位不控制 macOS 分配器保留的空闲内存。
                if "MallocSpaceEfficient" not in settings:
                    environment["MallocSpaceEfficient"] = "1"
        return super()._default_worker_factory({**config, "env": environment})

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self._tools_config_temp is not None:
                self._tools_config_temp.cleanup()
                self._tools_config_temp = None

    def build_command(self, task: ProviderTask) -> dict[str, Any]:
        command = super().build_command(task)
        command.update(
            {
                "physical_page": task.metadata.get("page_number") if task.metadata.get("task_type") == "PAGE_FALLBACK" else None,
                "task_id": task.task_id,
                "backend": str(self.config.get("backend") or "pipeline"),
                "parse_method": str(self.config.get("parse_method") or "ocr"),
                "lang": str(self.config.get("lang") or "ch"),
                "formula_enable": bool(self.config.get("formula_enable", True)),
                "table_enable": bool(self.config.get("table_enable", True)),
            }
        )
        return command
