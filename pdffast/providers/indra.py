"""保留现有的 indra 导入入口。"""

from .adapters.indra import (
    IndraProvider as IndraProvider,
    WORKER_CODE as WORKER_CODE,
    WORKER_PROGRAM as WORKER_PROGRAM,
)
