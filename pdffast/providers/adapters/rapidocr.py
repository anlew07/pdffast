"""RapidOCR 适配器，默认在同一解释器的独立常驻进程中识别图像。"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from typing import Any

from ._worker_programs import WORKER_PROGRAM_DIRECTORY
from ._worker_programs.rapidocr import recognize
from ..base import ProviderPreflight, ProviderTask, RawProviderResult, validate_asset_stat_snapshot
from ..runtime.workers import IsolatedWorkerProvider, WorkerProtocol, worker_timeout


DependencyProbe = Callable[[], tuple[bool, str]]
EngineFactory = Callable[[dict[str, Any]], Any]
WORKER_PROGRAM = WORKER_PROGRAM_DIRECTORY / "rapidocr.py"


def _default_probe() -> tuple[bool, str]:
    try:
        module = importlib.import_module("rapidocr")
        getattr(module, "RapidOCR")
        return True, f"rapidocr={getattr(module, '__version__', 'unknown')}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"



class RapidOCRProvider(IsolatedWorkerProvider):
    worker_program = WORKER_PROGRAM
    isolate_python = True
    dependency_probe_code = (
        "import importlib.metadata as md; from rapidocr import RapidOCR; import onnxruntime; "
        "print('rapidocr=' + md.version('rapidocr') + ' onnxruntime=' + md.version('onnxruntime'))"
    )

    def __init__(
        self,
        name: str,
        config: dict[str, Any],
        *,
        engine_factory: EngineFactory | None = None,
        dependency_probe: DependencyProbe | None = None,
    ) -> None:
        super().__init__(name, config)
        self._engine_factory = engine_factory
        self._dependency_probe = dependency_probe
        self._engine: Any = None

    def _default_worker_factory(self, config: dict[str, Any]) -> WorkerProtocol:
        # ONNX 资产与使用中的 Core 虚拟环境绑定，沿用其 Python 可执行路径。
        return super()._default_worker_factory({
            **config,
            "python_executable": sys.executable,
            "locked_runtime": config.get("locked_runtime") is True or config.get("locked_onnx") is True,
        })

    def preflight(self) -> ProviderPreflight:
        if self._dependency_probe is None and self._engine_factory is None:
            return super().preflight()
        validate_asset_stat_snapshot(self.config)
        worker_timeout(float(self.config.get("preflight_timeout_seconds", 60)), self._deadline)
        available, detail = (self._dependency_probe or _default_probe)()
        validate_asset_stat_snapshot(self.config)
        return ProviderPreflight(self.name, available, detail)

    def initialize(self) -> None:
        if self._started:
            return
        if self._engine_factory is not None:
            # 注入引擎用于已有调用方和测试。默认调用始终由 Worker 加载模型。
            validate_asset_stat_snapshot(self.config)
            worker_timeout(float(self.config.get("worker_init_timeout_seconds", 300)), self._deadline)
            self._engine = self._engine_factory(self.config)
            validate_asset_stat_snapshot(self.config)
            self._started = True
            self._closed = False
            return

        try:
            super().initialize()
            config_path = self.config.get("config_path")
            response = self._get_worker().request(
                {"op": "initialize", "config": {
                    "config_path": str(config_path) if config_path else None,
                    "params": self.config.get("params"),
                    "locked_onnx": self.config.get("locked_onnx"),
                }},
                timeout_seconds=worker_timeout(
                    float(self.config.get("worker_init_timeout_seconds", 300)), self._deadline,
                ),
            )
            validate_asset_stat_snapshot(self.config)
            if response.get("status") != "SUCCESS":
                raise RuntimeError(f"{self.name} initialize failed: {response.get('error')}")
        except BaseException:
            self.close()
            raise

    def _call_options(self) -> dict[str, Any]:
        options = self.config.get("predict_options") or {}
        if not isinstance(options, dict):
            raise ValueError(f"provider={self.name} predict_options must be an object")
        allowed = {
            "use_det",
            "use_cls",
            "use_rec",
            "return_word_box",
            "return_single_char_box",
            "text_score",
            "box_thresh",
            "unclip_ratio",
        }
        return {key: value for key, value in options.items() if key in allowed}

    def build_command(self, task: ProviderTask) -> dict[str, Any]:
        return {
            "op": "parse",
            "input": str(task.input_image.absolute()),
            "call_options": self._call_options(),
        }

    def execute(self, task: ProviderTask) -> RawProviderResult:
        if self._engine_factory is not None:
            worker_timeout(
                float(self.config.get("predict_timeout_seconds", 600)), self._deadline, task.deadline,
            )
            validate_asset_stat_snapshot(self.config)
            self.initialize()
            payload = recognize(self._engine, str(task.input_image), self._call_options())
        else:
            response = self.request_prediction(task)
            if response.get("status") != "SUCCESS":
                raise RuntimeError(f"{self.name} parse failed: {response.get('error')}")
            payload = response["payload"]
        validate_asset_stat_snapshot(self.config)
        return RawProviderResult(
            provider=self.name,
            task_id=task.task_id,
            status="SUCCESS",
            payload=payload,
            elapsed_seconds=payload["raw"]["elapse"],
            warnings=tuple(payload["warnings"]),
        )

    def close(self) -> None:
        self._engine = None
        super().close()
