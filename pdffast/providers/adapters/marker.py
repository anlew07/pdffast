from __future__ import annotations

from typing import Any

from ..base import ProviderTask
from ._worker_programs import WORKER_PROGRAM_DIRECTORY
from ..runtime.workers import IsolatedWorkerProvider


WORKER_PROGRAM = WORKER_PROGRAM_DIRECTORY / "marker.py"
WORKER_CODE = WORKER_PROGRAM.read_text(encoding="utf-8")


class MarkerProvider(IsolatedWorkerProvider):
    default_python = ".venv-marker/bin/python"
    result_path_key = "result_path"
    worker_program = WORKER_PROGRAM
    dependency_probe_code = "import importlib.metadata as md; print('marker-pdf=' + md.version('marker-pdf'))"

    def build_command(self, task: ProviderTask) -> dict[str, Any]:
        command = super().build_command(task)
        command.update(
            {
                "mode": str(self.config.get("mode") or "fast"),
                "output_format": str(self.config.get("output_format") or "markdown"),
                "force_ocr": bool(self.config.get("force_ocr", True)),
                "disable_image_extraction": bool(self.config.get("disable_image_extraction", False)),
                "paginate_output": bool(self.config.get("paginate_output", False)),
                "use_llm": bool(self.config.get("use_llm", False)),
            }
        )
        return command
