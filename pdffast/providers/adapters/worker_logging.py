"""为调用 MinerU 日志初始化的旧接口提供源代码。"""

from ._worker_programs import WORKER_PROGRAM_DIRECTORY

MINERU_LOGGING_CODE = (WORKER_PROGRAM_DIRECTORY / "mineru_logging.py").read_text(encoding="utf-8")
