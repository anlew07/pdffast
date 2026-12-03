"""为调用独立 MinerU 捕获逻辑的旧接口提供源代码。"""

from ._worker_programs import WORKER_PROGRAM_DIRECTORY

CAPTURE_CODE = (WORKER_PROGRAM_DIRECTORY / "mineru_capture.py").read_text(encoding="utf-8")
