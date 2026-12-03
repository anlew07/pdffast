from __future__ import annotations

from typing import Any

from ..base import ProviderTask
from ._worker_programs import WORKER_PROGRAM_DIRECTORY
from ..runtime.workers import IsolatedWorkerProvider


WORKER_PROGRAM = WORKER_PROGRAM_DIRECTORY / "docling.py"
WORKER_CODE = WORKER_PROGRAM.read_text(encoding="utf-8")


class DoclingProvider(IsolatedWorkerProvider):
    default_python = ".venv-docling/bin/python"
    result_path_key = "markdown_path"
    worker_program = WORKER_PROGRAM
    dependency_probe_code = (
        "import importlib.metadata as md; import onnxruntime; "
        "from docling.document_converter import DocumentConverter; "
        "print('docling=' + md.version('docling') + "
        "' onnxruntime=' + md.version('onnxruntime'))"
    )

    def build_command(self, task: ProviderTask) -> dict[str, Any]:
        return super().build_command(task)
